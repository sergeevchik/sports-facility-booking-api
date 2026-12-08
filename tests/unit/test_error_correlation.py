import logging
from uuid import UUID

from fastapi.testclient import TestClient

from app.main import create_app, session_dependency
from tests.conftest import TEST_KEY


def test_unexpected_error_correlates_response_logs_and_metrics(settings, caplog):
    application = create_app(settings)
    private_detail = "synthetic-private-exception-detail"

    def fail_session():
        raise RuntimeError(private_detail)

    application.dependency_overrides[session_dependency] = fail_session
    identifiers = []
    with (
        caplog.at_level(logging.INFO),
        TestClient(
            application,
            raise_server_exceptions=False,
            headers={"X-API-Key": TEST_KEY},
        ) as client,
    ):
        for _ in range(2):
            response = client.get("/api/v1/facilities")
            assert response.status_code == 500
            identifier = response.json()["request_id"]
            assert str(UUID(identifier)) == identifier
            assert response.headers["X-Request-ID"] == identifier
            assert response.json() == {
                "code": "internal_error",
                "message": "Unexpected internal error",
                "request_id": identifier,
            }
            identifiers.append(identifier)
            assert private_detail not in response.text

    assert len(set(identifiers)) == 2
    for identifier in identifiers:
        assert any(
            record.name == "booking.errors" and identifier in record.getMessage()
            for record in caplog.records
        )
        assert any(
            record.name == "booking.http" and identifier in record.getMessage()
            for record in caplog.records
        )
    assert private_detail not in caplog.text
    assert TEST_KEY not in caplog.text
    assert (
        application.state.metrics.registry.get_sample_value(
            "http_requests_total",
            {"method": "GET", "route": "/api/v1/facilities", "status": "500"},
        )
        == 2
    )
