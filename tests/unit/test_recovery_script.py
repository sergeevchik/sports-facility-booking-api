import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import check_recovery as recovery

COMMAND = [
    "docker",
    "compose",
    "-p",
    "sports-booking-adelya",
]


@pytest.mark.parametrize(
    "arguments",
    [
        [],
        [
            "--project",
            "sports-booking",
            "--base-url",
            "http://127.0.0.1:8000",
            "--output",
            "result.json",
            "--confirm-disposable",
        ],
        [
            "--project",
            "sports-booking-adelya",
            "--base-url",
            "http://127.0.0.1:8000",
            "--output",
            "result.json",
        ],
    ],
)
def test_unsafe_arguments_rejected(arguments):
    with pytest.raises(SystemExit) as error:
        recovery.parse_args(arguments)

    assert error.value.code == 2


def test_help_is_safe(capsys):
    with pytest.raises(SystemExit) as error:
        recovery.parse_args(["--help"])

    assert error.value.code == 0
    assert "--dry-run" in capsys.readouterr().out


def test_dry_run_arguments():
    args = recovery.parse_args(
        [
            "--project",
            "sports-booking-adelya",
            "--base-url",
            "http://127.0.0.1:8000",
            "--output",
            "plan.json",
            "--dry-run",
        ]
    )

    assert args.dry_run is True
    assert args.confirm_disposable is False


@pytest.mark.parametrize(
    "failure",
    [
        None,
        "stop",
        "health",
        "interrupt",
        "start",
        "readiness",
    ],
)
def test_database_outage_and_restoration(monkeypatch, failure):
    calls = []
    result = {}

    def fake_compose(command, action, service):
        assert command == COMMAND
        assert service == "db"

        calls.append((action, service))

        if failure == action:
            raise RuntimeError("Simulated Docker failure")

    def fake_wait(client):
        calls.append(("wait", "api"))

        if failure == "readiness":
            raise RuntimeError("API not ready")

    def fake_get(path):
        if path == "/health":
            if failure == "health":
                raise RuntimeError("Simulated HTTP failure")

            if failure == "interrupt":
                raise KeyboardInterrupt

        if path == "/metrics":
            return SimpleNamespace(
                status_code=200,
                text="app_ready 0.0\n",
            )

        return SimpleNamespace(
            status_code=503,
            text="",
        )

    monkeypatch.setattr(recovery, "compose_change", fake_compose)
    monkeypatch.setattr(recovery, "wait_healthy", fake_wait)

    client = SimpleNamespace(get=fake_get)

    if failure is None:
        recovery.check_database_outage(client, COMMAND, result)

        assert result["database_outage"]["status"] == "PASS"
        assert result["database_restoration"]["status"] == "PASS"
    else:
        with pytest.raises(RuntimeError):
            recovery.check_database_outage(client, COMMAND, result)

    # Восстановление должно быть предпринято
    # даже после ошибки или прерывания.
    assert calls[:2] == [
        ("stop", "db"),
        ("start", "db"),
    ]

    if failure in ("start", "readiness"):
        assert result["database_restoration"]["status"] == "FAIL"
    else:
        assert result["database_restoration"]["status"] == "PASS"


def test_report_creation(tmp_path):
    output = tmp_path / "recovery" / "result.json"

    recovery.write_report(
        output,
        {"status": "PASS"},
    )

    assert output.exists()
    assert '"status": "PASS"' in output.read_text(encoding="utf-8")

    # Старые результаты нельзя перезаписывать.
    with pytest.raises(FileExistsError):
        recovery.write_report(
            output,
            {"status": "FAIL"},
        )


@pytest.mark.parametrize(
    "problem",
    [
        None,
        "remote",
        "project",
        "service",
        "directory",
        "config",
        "port",
        "not_running",
    ],
)
def test_preflight_safety(monkeypatch, tmp_path, problem):
    root = Path(recovery.__file__).resolve().parents[1]
    compose_file = root / "docker-compose.yml"
    mutations = []

    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)

    monkeypatch.setattr(recovery.shutil, "which", lambda name: "docker")

    def forbidden(*args, **kwargs):
        mutations.append("unexpected operation")
        raise AssertionError("Operation must not execute")

    def fake_read(command):
        if command[1:3] == ["context", "show"]:
            return "desktop-linux"

        if command[1:3] == ["context", "inspect"]:
            if problem == "remote":
                return "tcp://192.0.2.1:2376"

            return "npipe:////./pipe/dockerDesktopLinuxEngine"

        if "ps" in command:
            assert command[command.index("-p") + 1] == ("sports-booking-adelya")
            return command[-1] + "-id"

        if "inspect" in command:
            service = command[-1].removesuffix("-id")

            project = "sports-booking-adelya"
            directory = str(root)
            config = str(compose_file)
            running = "true"

            if problem == "project":
                project = "another-project"

            if problem == "service":
                service = "wrong-service"

            if problem == "directory":
                directory = str(tmp_path)

            if problem == "config":
                config = str(tmp_path / "other.yml")

            if problem == "not_running":
                running = "false"

            return "|".join([project, service, directory, config, running])

        if "port" in command:
            if problem == "port":
                return "127.0.0.1:9000"

            return "127.0.0.1:8000"

        raise AssertionError("Unexpected Docker command")

    monkeypatch.setattr(recovery, "docker_read", fake_read)
    monkeypatch.setattr(recovery, "compose_change", forbidden)
    monkeypatch.setattr(recovery, "run_recovery", forbidden)
    monkeypatch.setattr(recovery, "dotenv_values", forbidden)
    monkeypatch.setattr(recovery.httpx, "Client", forbidden)
    monkeypatch.setattr(recovery.subprocess, "run", forbidden)

    output = tmp_path / "result.json"

    arguments = [
        "--project",
        "sports-booking-adelya",
        "--base-url",
        "http://127.0.0.1:8000",
        "--output",
        str(output),
    ]

    if problem is None:
        arguments.append("--dry-run")
    else:
        arguments.append("--confirm-disposable")

    exit_code = recovery.main(arguments)

    result = json.loads(output.read_text(encoding="utf-8"))

    assert mutations == []
    assert result["mutation_attempted"] is False

    if problem is None:
        assert exit_code == 0
        assert result["status"] == "PASS"
        assert result["preflight"] == "PASS"
    else:
        assert exit_code == 1
        assert result["status"] == "FAIL"
        assert result["preflight"] == "FAIL"


def test_main_preserves_existing_report(monkeypatch, tmp_path):
    output = tmp_path / "result.json"
    output.write_text("original evidence", encoding="utf-8")

    calls = []

    def forbidden(*args, **kwargs):
        calls.append("preflight")
        raise AssertionError("Must not execute")

    monkeypatch.setattr(recovery, "preflight", forbidden)

    exit_code = recovery.main(
        [
            "--project",
            "sports-booking-adelya",
            "--base-url",
            "http://127.0.0.1:8000",
            "--output",
            str(output),
            "--dry-run",
        ]
    )

    assert exit_code == 1
    assert calls == []
    assert output.read_text(encoding="utf-8") == "original evidence"


@pytest.mark.parametrize(
    "failure",
    [None, "persistence", "restoration", "cleanup", "api_restart"],
)
def test_complete_recovery_scenario(monkeypatch, tmp_path, failure):
    calls = []
    bookings = {}

    state = {
        "db_running": True,
        "api_restarted": False,
        "api_running": True,
    }

    secret = "synthetic-secret-for-recovery-test"

    def fake_preflight(args):
        return {
            "project": args.project,
            "base_url": args.base_url,
            "preflight": "PASS",
            "command": COMMAND,
        }

    def fake_compose(command, action, service):
        assert command == COMMAND
        calls.append((action, service))

        if action == "restart":
            state["api_restarted"] = True
            if failure == "api_restart":
                state["api_running"] = False
                raise RuntimeError(secret)

        elif action == "stop":
            state["db_running"] = False

        elif action == "start" and service == "api":
            state["api_running"] = True

        elif action == "start":
            if failure == "restoration":
                raise RuntimeError(secret)

            state["db_running"] = True

    def fake_http(request):
        path = request.url.path
        method = request.method
        httpx = recovery.httpx

        if path == "/metrics":
            ready = 1.0 if state["db_running"] else 0.0

            return httpx.Response(200, text=f"app_ready {ready}\n")

        if not state["api_running"]:
            raise httpx.ConnectError(secret, request=request)

        if not state["db_running"]:
            return httpx.Response(503, json={})

        if path == "/health":
            return httpx.Response(200, json={"status": "ok"})

        if path == "/api/v1/facilities":
            if method == "POST":
                return httpx.Response(201, json={"id": "facility-1"})

            return httpx.Response(200, json={"items": []})

        if path == "/api/v1/bookings" and method == "POST":
            payload = json.loads(request.content)
            identifier = f"booking-{len(bookings) + 1}"

            bookings[identifier] = {
                **payload,
                "id": identifier,
                "status": "confirmed",
            }

            return httpx.Response(201, json=bookings[identifier])

        if path.startswith("/api/v1/bookings/"):
            identifier = path.split("/")[4]

            if path.endswith("/cancel"):
                bookings[identifier]["status"] = "cancelled"

                return httpx.Response(200, json=bookings[identifier])

            data = bookings[identifier].copy()

            if failure == "persistence" and state["api_restarted"]:
                data["participants"] = 999

            return httpx.Response(200, json=data)

        if path == "/api/v1/facilities/facility-1/status":
            if failure == "cleanup":
                return httpx.Response(500, json={})

            return httpx.Response(200, json={"is_active": False})

        raise AssertionError("Unexpected HTTP request")

    real_client = recovery.httpx.Client

    transport = recovery.httpx.MockTransport(fake_http)

    def fake_client(**kwargs):
        return real_client(
            **kwargs,
            transport=transport,
        )

    def forbidden(*args, **kwargs):
        raise AssertionError("Real Docker is forbidden")

    monkeypatch.setattr(recovery, "preflight", fake_preflight)
    monkeypatch.setattr(recovery, "compose_change", fake_compose)
    monkeypatch.setattr(
        recovery,
        "dotenv_values",
        lambda *args, **kwargs: {"API_KEY": secret},
    )
    monkeypatch.setattr(recovery.httpx, "Client", fake_client)
    monkeypatch.setattr(recovery.subprocess, "run", forbidden)

    output = tmp_path / "recovery" / "result.json"

    exit_code = recovery.main(
        [
            "--project",
            "sports-booking-adelya",
            "--base-url",
            "http://127.0.0.1:8000",
            "--output",
            str(output),
            "--confirm-disposable",
        ]
    )

    report = output.read_text(encoding="utf-8")
    result = json.loads(report)

    assert secret not in report
    assert result["mutation_attempted"] is True

    if failure is None:
        assert exit_code == 0
        assert result["status"] == "PASS"

        assert calls == [
            ("restart", "api"),
            ("stop", "db"),
            ("start", "db"),
        ]

        assert state["db_running"] is True
        assert len(bookings) == 2

        assert all(item["status"] == "cancelled" for item in bookings.values())

        assert result["cleanup"]["facility"] == "PASS"

    else:
        assert exit_code == 1
        assert result["status"] == "FAIL"

        if failure == "persistence":
            assert calls == [("restart", "api")]

        elif failure == "restoration":
            assert ("start", "db") in calls
            assert result["database_restoration"]["status"] == "FAIL"

        elif failure == "cleanup":
            assert result["cleanup"]["facility"] == "FAIL"

        elif failure == "api_restart":
            assert calls == [("restart", "api"), ("start", "api")]
            assert result["failed_stage"] == "restart_api"
            assert result["api_restoration"]["status"] == "PASS"
            assert result["cleanup"] == {"booking-1": "PASS", "facility": "PASS"}
            assert state["api_running"] is True


@pytest.mark.parametrize(
    "failure",
    [None, "command", "timeout", "interrupt", "readiness", "start", "restore_readiness"],
)
def test_api_restart_restoration_preserves_original_failure(monkeypatch, failure):
    calls = []
    waits = []
    secret = "synthetic-detail-must-not-appear"
    original = KeyboardInterrupt(secret) if failure == "interrupt" else RuntimeError(secret)
    if failure == "timeout":
        original = recovery.subprocess.TimeoutExpired("docker", 60, output=secret)

    def fake_compose(command, action, service):
        assert command == COMMAND
        assert service == "api"
        calls.append(action)
        if action == "restart" and failure not in (None, "readiness", "restore_readiness"):
            raise original
        if action == "start" and failure == "start":
            raise RuntimeError(secret)

    def fake_wait(client):
        waits.append(client)
        if failure in ("readiness", "restore_readiness") and len(waits) == 1:
            raise original
        if failure == "restore_readiness":
            raise AssertionError(secret)

    monkeypatch.setattr(recovery, "compose_change", fake_compose)
    monkeypatch.setattr(recovery, "wait_healthy", fake_wait)
    result = {}
    client = object()
    if failure is None:
        recovery.restart_api(client, COMMAND, result)
        assert calls == ["restart"]
        assert result["api_restart"]["status"] == "PASS"
        assert "api_restoration" not in result
    else:
        with pytest.raises(type(original)) as error:
            recovery.restart_api(client, COMMAND, result)
        assert error.value is original
        assert calls == ["restart", "start"]
        assert result["api_restart"]["status"] == "FAIL"
        expected = "FAIL" if failure in ("start", "restore_readiness") else "PASS"
        assert result["api_restoration"]["status"] == expected
    assert secret not in json.dumps(result)
