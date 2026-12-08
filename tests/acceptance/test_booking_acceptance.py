import pytest

pytestmark = pytest.mark.integration

START = "2030-06-02T10:00:00+03:00"
END = "2030-06-02T11:00:00+03:00"


def create_facility(client, name, sport="tennis", capacity=4):
    response = client.post(
        "/api/v1/facilities",
        json={
            "name": name,
            "sport": sport,
            "capacity": capacity,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def create_booking(client, facility_id, start=START, end=END):
    response = client.post(
        "/api/v1/bookings",
        json={
            "facility_id": facility_id,
            "customer_ref": "acceptance-customer",
            "participants": 2,
            "starts_at": start,
            "ends_at": end,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def test_availability_combined_filters(client):
    free = create_facility(client, "Free court")
    occupied = create_facility(client, "Occupied court")
    inactive = create_facility(client, "Inactive court")
    create_facility(client, "Small court", capacity=1)
    create_facility(client, "Football field", sport="football")
    adjacent = create_facility(client, "Adjacent court")
    cancelled = create_facility(client, "Cancelled court")

    create_booking(client, occupied)

    response = client.patch(
        f"/api/v1/facilities/{inactive}/status",
        json={"is_active": False},
    )
    assert response.status_code == 200

    create_booking(
        client,
        adjacent,
        start="2030-06-02T09:00:00+03:00",
        end=START,
    )

    booking_id = create_booking(client, cancelled)
    response = client.post(f"/api/v1/bookings/{booking_id}/cancel")
    assert response.status_code == 200

    response = client.get(
        "/api/v1/availability",
        params={
            "sport": "tennis",
            "participants": 2,
            "starts_at": START,
            "ends_at": END,
        },
    )

    assert response.status_code == 200

    result = response.json()
    actual_ids = {item["id"] for item in result["items"]}
    expected_ids = {free, adjacent, cancelled}

    assert actual_ids == expected_ids
    assert result["total"] == 3


def test_booking_pagination_and_stable_order(client):
    bookings = []

    for i in range(6):
        facility_id = create_facility(client, f"Pagination court {i}")

        start = START
        end = END

        if i == 5:
            start = END
            end = "2030-06-02T12:00:00+03:00"

        response = client.post(
            "/api/v1/bookings",
            json={
                "facility_id": facility_id,
                "customer_ref": "customer-b" if i == 4 else "customer-a",
                "participants": 2,
                "starts_at": start,
                "ends_at": end,
            },
        )

        assert response.status_code == 201, response.text
        bookings.append(response.json())

    # Cancel one booking to test status filtering
    cancelled_id = bookings[0]["id"]
    response = client.post(f"/api/v1/bookings/{cancelled_id}/cancel")
    assert response.status_code == 200

    # Expected order: start time, then booking ID
    expected_ids = [
        booking["id"]
        for booking in sorted(
            bookings,
            key=lambda booking: (
                booking["starts_at"],
                booking["id"],
            ),
        )
    ]

    # Read all three pages
    actual_ids = []

    for offset in range(0, 6, 2):
        response = client.get(
            "/api/v1/bookings",
            params={"limit": 2, "offset": offset},
        )

        assert response.status_code == 200
        result = response.json()

        assert result["total"] == 6
        assert len(result["items"]) == 2

        actual_ids.extend(item["id"] for item in result["items"])

        # Repeated request must return the same page
        repeated = client.get(
            "/api/v1/bookings",
            params={"limit": 2, "offset": offset},
        )

        assert repeated.status_code == 200
        assert repeated.json() == result

    # No duplicates, missing records or incorrect sorting
    assert len(set(actual_ids)) == 6
    assert actual_ids == expected_ids

    # Combined filtering by customer, status and period
    response = client.get(
        "/api/v1/bookings",
        params={
            "customer_ref": "customer-a",
            "status": "cancelled",
            "starts_at": START,
            "ends_at": END,
        },
    )

    assert response.status_code == 200
    result = response.json()

    assert result["total"] == 1
    assert result["items"][0]["id"] == cancelled_id


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-API-Key": "invalid-test-key"},
    ],
)
def test_unauthorized_write_operations(client, application, headers):
    from fastapi.testclient import TestClient

    facility_id = create_facility(client, "Protected court")
    booking_id = create_booking(client, facility_id)

    facility_before = client.get(f"/api/v1/facilities/{facility_id}").json()

    booking_before = client.get(f"/api/v1/bookings/{booking_id}").json()

    facilities_before = client.get("/api/v1/facilities").json()["total"]

    bookings_before = client.get("/api/v1/bookings").json()["total"]

    with TestClient(application, headers=headers) as unauthorized:
        response = unauthorized.post(
            "/api/v1/facilities",
            json={
                "name": "Unauthorized court",
                "sport": "tennis",
                "capacity": 4,
            },
        )
        assert response.status_code == 401

        response = unauthorized.post(
            "/api/v1/bookings",
            json={
                "facility_id": facility_id,
                "customer_ref": "unauthorized-customer",
                "participants": 2,
                "starts_at": END,
                "ends_at": "2030-06-02T12:00:00+03:00",
            },
        )
        assert response.status_code == 401

        response = unauthorized.patch(
            f"/api/v1/facilities/{facility_id}/status",
            json={"is_active": False},
        )
        assert response.status_code == 401

        response = unauthorized.post(f"/api/v1/bookings/{booking_id}/cancel")
        assert response.status_code == 401

    assert client.get(f"/api/v1/facilities/{facility_id}").json() == facility_before

    assert client.get(f"/api/v1/bookings/{booking_id}").json() == booking_before

    assert client.get("/api/v1/facilities").json()["total"] == facilities_before

    assert client.get("/api/v1/bookings").json()["total"] == bookings_before


@pytest.mark.parametrize(
    "error_type",
    [
        "operational",
        "timeout",
    ],
)
def test_database_errors_return_safe_response(client, application, monkeypatch, error_type):
    from sqlalchemy.exc import OperationalError
    from sqlalchemy.exc import TimeoutError as DatabaseTimeout

    from app.main import session_dependency

    private_details = "private-database-test-details"

    def failing_session():
        if error_type == "operational":
            raise OperationalError(
                "SELECT secret_column FROM private_table",
                {},
                RuntimeError(private_details),
            )

        raise DatabaseTimeout(private_details)

    monkeypatch.setitem(
        application.dependency_overrides,
        session_dependency,
        failing_session,
    )

    response = client.get("/api/v1/facilities")

    assert response.status_code == 503

    result = response.json()

    assert result["code"] == "database_unavailable"
    assert result["message"] == "Database temporarily unavailable"

    assert result["request_id"]
    assert result["request_id"] == response.headers["X-Request-ID"]

    assert private_details not in response.text
    assert "secret_column" not in response.text
    assert "private_table" not in response.text

    assert application.state.metrics.registry.get_sample_value("app_ready") == 0


def test_concurrent_cancel_and_rebook(client, application):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from fastapi.testclient import TestClient

    from tests.conftest import TEST_KEY

    facility_id = create_facility(client, "Concurrent court")
    old_booking_id = create_booking(client, facility_id)

    new_payload = {
        "facility_id": facility_id,
        "customer_ref": "new-customer",
        "participants": 2,
        "starts_at": START,
        "ends_at": END,
    }

    barrier = Barrier(2)

    def cancel_old_booking():
        with TestClient(
            application,
            headers={"X-API-Key": TEST_KEY},
        ) as concurrent_client:
            barrier.wait(timeout=10)
            return concurrent_client.post(f"/api/v1/bookings/{old_booking_id}/cancel")

    def create_new_booking():
        with TestClient(
            application,
            headers={"X-API-Key": TEST_KEY},
        ) as concurrent_client:
            barrier.wait(timeout=10)
            return concurrent_client.post(
                "/api/v1/bookings",
                json=new_payload,
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        cancel_future = pool.submit(cancel_old_booking)
        create_future = pool.submit(create_new_booking)

        cancel_response = cancel_future.result(timeout=30)
        create_response = create_future.result(timeout=30)

    assert cancel_response.status_code == 200
    assert cancel_response.json()["status"] == "cancelled"

    assert create_response.status_code in (201, 409)

    # Retry if the first request encountered the old booking
    if create_response.status_code == 409:
        assert create_response.json()["code"] == "booking_conflict"

        create_response = client.post(
            "/api/v1/bookings",
            json=new_payload,
        )

    assert create_response.status_code == 201
    new_booking_id = create_response.json()["id"]

    response = client.get(
        "/api/v1/bookings",
        params={
            "facility_id": facility_id,
            "status": "confirmed",
            "starts_at": START,
            "ends_at": END,
        },
    )

    assert response.status_code == 200

    result = response.json()

    assert result["total"] == 1
    assert len(result["items"]) == 1
    assert result["items"][0]["id"] == new_booking_id
    assert new_booking_id != old_booking_id

    old_booking = client.get(f"/api/v1/bookings/{old_booking_id}")

    assert old_booking.status_code == 200
    assert old_booking.json()["status"] == "cancelled"


def test_equivalent_timezone_intervals_conflict(client):
    facility_id = create_facility(client, "Timezone court")

    first_booking_id = create_booking(
        client,
        facility_id,
        start="2030-06-02T10:00:00+03:00",
        end="2030-06-02T11:00:00+03:00",
    )

    response = client.post(
        "/api/v1/bookings",
        json={
            "facility_id": facility_id,
            "customer_ref": "utc-customer",
            "participants": 2,
            "starts_at": "2030-06-02T07:00:00Z",
            "ends_at": "2030-06-02T08:00:00Z",
        },
    )

    assert response.status_code == 409
    assert response.json()["code"] == "booking_conflict"

    response = client.get(
        "/api/v1/bookings",
        params={"facility_id": facility_id},
    )

    assert response.status_code == 200
    result = response.json()

    assert result["total"] == 1
    assert len(result["items"]) == 1
    assert result["items"][0]["id"] == first_booking_id


def test_booking_cannot_start_at_current_time(client, clock):
    from datetime import UTC, datetime, timedelta

    facility_id = create_facility(client, "Current time court")

    clock["now"] = datetime(2030, 6, 2, 7, tzinfo=UTC)

    response = client.post(
        "/api/v1/bookings",
        json={
            "facility_id": facility_id,
            "customer_ref": "current-time-customer",
            "participants": 2,
            "starts_at": clock["now"].isoformat(),
            "ends_at": (clock["now"] + timedelta(hours=1)).isoformat(),
        },
    )

    assert response.status_code == 422

    response = client.get(
        "/api/v1/bookings",
        params={"facility_id": facility_id},
    )

    assert response.status_code == 200
    assert response.json()["total"] == 0
