"""Verify persistence and a reversible database outage on the dedicated Compose project."""

import argparse
import json
import os
import re
import shutil
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
from dotenv import dotenv_values


def run_recovery(client, command, result):
    run_id = uuid4().hex[:12]
    result["run_id"] = run_id

    steps = {}
    cleanup = {}

    result["steps"] = steps
    result["cleanup"] = cleanup

    facility_id = None
    booking_ids = []
    failed = False
    stage = "create_facility"

    try:
        facility = client.post(
            "/api/v1/facilities",
            json={
                "name": f"Recovery-{run_id}",
                "sport": "tennis",
                "capacity": 4,
            },
        )
        facility.raise_for_status()
        facility_id = facility.json()["id"]
        steps[stage] = "PASS"

        stage = "create_booking"

        start = (datetime.now(UTC) + timedelta(days=3)).replace(
            hour=7, minute=0, second=0, microsecond=0
        )

        payload = {
            "facility_id": facility_id,
            "customer_ref": f"recovery-{run_id}",
            "participants": 2,
            "starts_at": start.isoformat(),
            "ends_at": (start + timedelta(hours=1)).isoformat(),
        }

        booking = client.post(
            "/api/v1/bookings",
            json=payload,
        )
        booking.raise_for_status()

        identifier = booking.json()["id"]
        booking_ids.append(identifier)
        steps[stage] = "PASS"

        response = client.get(f"/api/v1/bookings/{identifier}")
        response.raise_for_status()
        original = response.json()

        fields = (
            "id",
            "facility_id",
            "customer_ref",
            "participants",
            "starts_at",
            "ends_at",
            "status",
        )

        snapshot = {field: original[field] for field in fields}

        stage = "restart_api"
        restart_api(client, command, result)
        steps[stage] = "PASS"

        stage = "persistence_after_restart"

        response = client.get(f"/api/v1/bookings/{identifier}")
        response.raise_for_status()

        current = {field: response.json()[field] for field in fields}

        if current != snapshot:
            raise RuntimeError("Booking changed after restart")

        steps[stage] = "PASS"

        stage = "database_outage"
        check_database_outage(client, command, result)
        steps[stage] = "PASS"

        stage = "persistence_after_outage"

        response = client.get(f"/api/v1/bookings/{identifier}")
        response.raise_for_status()

        current = {field: response.json()[field] for field in fields}

        if current != snapshot:
            raise RuntimeError("Booking changed after outage")

        steps[stage] = "PASS"

        stage = "cancel_booking"

        response = client.post(f"/api/v1/bookings/{identifier}/cancel")
        response.raise_for_status()

        if response.json()["status"] != "cancelled":
            raise RuntimeError("Booking was not cancelled")

        steps[stage] = "PASS"

        stage = "rebook_released_interval"

        response = client.post(
            "/api/v1/bookings",
            json=payload,
        )
        response.raise_for_status()
        booking_ids.append(response.json()["id"])

        steps[stage] = "PASS"

    except (Exception, KeyboardInterrupt) as error:
        failed = True
        steps[stage] = "FAIL"
        result["failed_stage"] = stage
        result["error_type"] = type(error).__name__

    finally:
        for booking_id in booking_ids:
            try:
                response = client.post(f"/api/v1/bookings/{booking_id}/cancel")
                response.raise_for_status()
                cleanup[booking_id] = "PASS"

            except (Exception, KeyboardInterrupt):
                cleanup[booking_id] = "FAIL"
                failed = True

        if facility_id is not None:
            try:
                response = client.patch(
                    f"/api/v1/facilities/{facility_id}/status",
                    json={"is_active": False},
                )
                response.raise_for_status()
                cleanup["facility"] = "PASS"

            except (Exception, KeyboardInterrupt):
                cleanup["facility"] = "FAIL"
                failed = True

    result["status"] = "FAIL" if failed else "PASS"

    if failed:
        raise RuntimeError("Recovery validation failed")


def restart_api(client, command, result):
    """Restore the selected API after a failed restart, without hiding the failure."""
    restart = {}
    result["api_restart"] = restart
    stage = "restart"
    try:
        compose_change(command, "restart", "api")
        restart["restart"] = "PASS"
        stage = "wait_healthy"
        wait_healthy(client)
        restart["status"] = "PASS"
    except (Exception, KeyboardInterrupt) as error:
        restart.update(status="FAIL", failed_stage=stage, error_type=type(error).__name__)
        restoration = {}
        result["api_restoration"] = restoration
        stage = "start_api"
        try:
            compose_change(command, "start", "api")
            restoration["start"] = "PASS"
            stage = "wait_healthy"
            wait_healthy(client)
            restoration.update(readiness="PASS", status="PASS")
        except (Exception, KeyboardInterrupt) as restoration_error:
            restoration.update(
                status="FAIL",
                failed_stage=stage,
                error_type=type(restoration_error).__name__,
            )
        # A recovered environment does not turn a failed validation into PASS.
        raise


def wait_healthy(client):
    for _ in range(40):
        try:
            if client.get("/health").status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(1)
    raise AssertionError("API did not become healthy within 40 attempts")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Safe recovery validation")

    parser.add_argument("--project", required=True)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--output", required=True, type=Path)

    parser.add_argument(
        "--dry-run",
        action="store_true",
    )

    parser.add_argument(
        "--confirm-disposable",
        action="store_true",
    )

    args = parser.parse_args(argv)

    if args.project in {"sports-booking", "sports-booking-test"}:
        parser.error("Default projects are not allowed")

    if not args.dry_run and not args.confirm_disposable:
        parser.error("Explicit confirmation is required")

    return args


def docker_read(command):
    result = subprocess.run(
        command,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        timeout=20,
    )
    return result.stdout.strip()


def preflight(args):
    root = Path(__file__).resolve().parents[1]
    compose_file = root / "docker-compose.yml"

    if not compose_file.is_file():
        raise ValueError("Compose file not found")

    # Проверяем название проекта
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", args.project):
        raise ValueError("Invalid project name")

    if args.project in {
        "sports-booking",
        "sports-booking-test",
        "main",
        "default",
    } or args.project.endswith(("-test", "-tests")):
        raise ValueError("Protected project")

    # Разрешаем только локальный адрес API
    match = re.fullmatch(
        r"http://127\.0\.0\.1:([0-9]{1,5})/?",
        args.base_url,
    )

    if not match:
        raise ValueError("Only local HTTP API is allowed")

    port = int(match.group(1))

    if not 1 <= port <= 65535:
        raise ValueError("Invalid API port")

    # Проверяем Docker Engine
    docker = shutil.which("docker")

    if not docker:
        raise ValueError("Docker executable not found")

    if os.environ.get("DOCKER_HOST") or os.environ.get("DOCKER_CONTEXT"):
        raise ValueError("Docker environment overrides are not allowed")

    context = docker_read([docker, "context", "show"])

    endpoint = docker_read(
        [
            docker,
            "context",
            "inspect",
            context,
            "--format",
            "{{.Endpoints.docker.Host}}",
        ]
    )

    local_endpoints = {
        "npipe:////./pipe/docker_engine",
        "npipe:////./pipe/dockerdesktoplinuxengine",
        "unix:///var/run/docker.sock",
        f"unix://{Path.home()}/.docker/desktop/docker.sock",
        f"unix://{Path.home()}/.docker/run/docker.sock",
    }

    if endpoint.lower() not in {value.lower() for value in local_endpoints}:
        raise ValueError("Docker endpoint is not allowed")

    docker_command = [docker, "--context", context]

    command = [
        *docker_command,
        "compose",
        "-p",
        args.project,
        "-f",
        str(compose_file),
        "--project-directory",
        str(root),
    ]

    containers = {}

    # Проверяем принадлежность API и БД проекту
    for service in ("api", "db"):
        ids = docker_read([*command, "ps", "-q", service]).splitlines()

        if len(ids) != 1:
            raise ValueError(f"Expected one running {service} container")

        container_id = ids[0]

        template = (
            '{{index .Config.Labels "com.docker.compose.project"}}|'
            '{{index .Config.Labels "com.docker.compose.service"}}|'
            '{{index .Config.Labels "com.docker.compose.project.working_dir"}}|'
            '{{index .Config.Labels "com.docker.compose.project.config_files"}}|'
            "{{.State.Running}}"
        )

        details = docker_read(
            [
                *docker_command,
                "inspect",
                "--type",
                "container",
                "--format",
                template,
                container_id,
            ]
        )

        project, actual_service, directory, config, running = details.split("|")

        if project != args.project or actual_service != service:
            raise ValueError("Container ownership mismatch")

        if Path(directory).resolve() != root:
            raise ValueError("Compose directory mismatch")

        if Path(config).resolve() != compose_file.resolve():
            raise ValueError("Compose file mismatch")

        if running != "true":
            raise ValueError("Container is not running")

        containers[service] = container_id

    # Проверяем соответствие опубликованного порта
    published_port = docker_read([*command, "port", "api", "8000"])

    if published_port != f"127.0.0.1:{port}":
        raise ValueError("API port mismatch")

    return {
        "project": args.project,
        "base_url": f"http://127.0.0.1:{port}",
        "docker_context": context,
        "containers": containers,
        "preflight": "PASS",
        "command": command,
    }


def write_report(output, result):
    output.parent.mkdir(parents=True, exist_ok=True)

    with output.open("x", encoding="utf-8") as file:
        json.dump(result, file, indent=2, ensure_ascii=False)
        file.write("\n")


def main(argv=None):
    args = parse_args(argv)

    result = {
        "mode": "dry-run" if args.dry_run else "recovery",
        "started_at": datetime.now(UTC).isoformat(),
        "status": "NOT_RUN",
        "mutation_attempted": False,
    }

    stage = "preflight"
    started = time.monotonic()

    try:
        args.output.parent.mkdir(parents=True, exist_ok=True)

        # Не перезаписываем предыдущие результаты
        with args.output.open("x", encoding="utf-8") as file:
            json.dump(result, file, indent=2)
            file.flush()

            try:
                target = preflight(args)
                command = target.pop("command")
                result.update(target)

                if args.dry_run:
                    result["containers_modified"] = False
                    result["database_modified"] = False
                    result["status"] = "PASS"

                else:
                    stage = "load_settings"

                    root = Path(__file__).resolve().parents[1]
                    settings = dotenv_values(
                        root / ".env",
                        interpolate=False,
                    )

                    api_key = settings.get("API_KEY")

                    if not api_key:
                        raise RuntimeError("API key is missing")

                    with httpx.Client(
                        base_url=result["base_url"],
                        timeout=15,
                        trust_env=False,
                        follow_redirects=False,
                        headers={"X-API-Key": api_key},
                    ) as client:
                        stage = "initial_health"

                        wait_healthy(client)

                        response = client.get("/api/v1/facilities")
                        response.raise_for_status()

                        stage = "recovery"
                        result["mutation_attempted"] = True

                        run_recovery(client, command, result)

            except (Exception, KeyboardInterrupt) as error:
                result["status"] = "FAIL"
                result.setdefault("failed_stage", stage)
                result.setdefault("error_type", type(error).__name__)

                if stage == "preflight":
                    result["preflight"] = "FAIL"

            finally:
                result["finished_at"] = datetime.now(UTC).isoformat()

                result["total_duration_seconds"] = round(time.monotonic() - started, 3)

                file.seek(0)
                json.dump(result, file, indent=2)
                file.write("\n")
                file.truncate()
                file.flush()

    except OSError:
        print("Report creation or writing failed")
        return 1

    print(json.dumps(result, indent=2))

    return 0 if result["status"] == "PASS" else 1


def compose_change(command, action, service):
    subprocess.run(
        [*command, action, service],
        check=True,
        capture_output=True,
        timeout=60,
    )


def check_database_outage(client, command, result):
    outage = {}
    restoration = {}

    result["database_outage"] = outage
    result["database_restoration"] = restoration

    started = time.monotonic()
    failure = False
    stage = "stop_database"

    try:
        compose_change(command, "stop", "db")
        outage["stop"] = "PASS"

        stage = "check_health"
        health = client.get("/health")
        outage["health_status"] = health.status_code

        if health.status_code != 503:
            raise RuntimeError("Expected HTTP 503")

        stage = "check_business"
        business = client.get("/api/v1/facilities")
        outage["business_status"] = business.status_code

        if business.status_code != 503:
            raise RuntimeError("Expected HTTP 503")

        stage = "check_metrics"
        metrics = client.get("/metrics")
        outage["metrics_status"] = metrics.status_code

        if metrics.status_code != 200:
            raise RuntimeError("Metrics unavailable")

        ready_zero = any(
            line.split()
            in (
                ["app_ready", "0"],
                ["app_ready", "0.0"],
            )
            for line in metrics.text.splitlines()
        )

        outage["app_ready_zero"] = ready_zero

        if not ready_zero:
            raise RuntimeError("Incorrect readiness metric")

        outage["status"] = "PASS"

    except (Exception, KeyboardInterrupt) as error:
        failure = True
        outage["status"] = "FAIL"
        outage["failed_stage"] = stage
        outage["error_type"] = type(error).__name__

    finally:
        stage = "start_database"

        try:
            compose_change(command, "start", "db")
            restoration["start"] = "PASS"

            stage = "wait_healthy"
            wait_healthy(client)

            restoration["readiness"] = "PASS"
            restoration["status"] = "PASS"

        except (Exception, KeyboardInterrupt) as error:
            failure = True
            restoration["status"] = "FAIL"
            restoration["failed_stage"] = stage
            restoration["error_type"] = type(error).__name__

        result["duration_seconds"] = round(time.monotonic() - started, 3)

    if failure:
        raise RuntimeError("Database outage or restoration check failed")


if __name__ == "__main__":
    raise SystemExit(main())
