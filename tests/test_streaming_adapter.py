"""BDD verification suite for the HealthProcessAI Local Airlock (Sprint 1)."""

from __future__ import annotations

import json
import pytest
from fastapi.testclient import TestClient

from streaming.api import create_app


PHI_FORBIDDEN_KEYS = {
    "patient_name",
    "personnummer",
    "dob",
    "Age",
    "Gender",
    "SepsisLabel",
    "HR",
}


@pytest.fixture
def client() -> TestClient:
    app = create_app(mqtt_enabled=False)
    with TestClient(app) as test_client:
        yield test_client


def test_health_endpoint_reports_clean_startup(client: TestClient) -> None:
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["events_accepted"] == 0
    assert body["events_rejected"] == 0


@pytest.mark.parametrize(
    "payload",
    [
        {
            "case": "P0001",
            "activity": "Admission",
            "timestamp": "2024-01-01 00:27:43.287776",
        },
        {
            "case": "p000007",
            "activity": "High Temperature",
            "timestamp": "2070-12-21 04:43:20",
        },
    ],
)
def test_valid_pseudonymized_events_are_accepted(client: TestClient, payload: dict) -> None:
    resp = client.post("/events", json=payload)
    assert resp.status_code == 202
    assert resp.json()["status"] == "accepted"
    assert resp.json()["buffered_events"] == 1


@pytest.mark.parametrize(
    "phi_field,phi_value",
    [
        ("patient_name", "Anna Svensson"),
        ("personnummer", "19850101-1234"),
        ("dob", "1985-01-01"),
        ("Age", 64.24),
        ("Gender", 1),
    ],
)
def test_http_airlock_rejects_phi_and_does_not_echo_values(
    client: TestClient, phi_field: str, phi_value
) -> None:
    payload = {
        "case": "P0001",
        "activity": "Admission",
        "timestamp": "2024-01-01 00:27:43.287776",
        phi_field: phi_value,
    }
    resp = client.post("/events", json=payload)
    assert resp.status_code == 422
    # Ensure rejected PHI value is never reflected back in error payload
    assert str(phi_value) not in resp.text

    health = client.get("/health").json()
    assert health["events_accepted"] == 0
    assert health["events_rejected"] == 1


@pytest.mark.parametrize("bad_timestamp", ["not-a-date", "", "1700000000", 1700000000, None])
def test_http_airlock_rejects_malformed_timestamps(client: TestClient, bad_timestamp) -> None:
    payload = {
        "case": "P0001",
        "activity": "Admission",
        "timestamp": bad_timestamp,
    }
    resp = client.post("/events", json=payload)
    assert resp.status_code == 422


def test_mqtt_airlock_drops_phi_and_malformed_payloads() -> None:
    app = create_app(mqtt_enabled=False)
    ingress = app.state.ingress

    phi_msg = json.dumps(
        {
            "case": "P0001",
            "activity": "Admission",
            "timestamp": "2024-01-01 00:27:43.287776",
            "personnummer": "19850101-1234",
        }
    ).encode("utf-8")
    assert ingress.ingest_raw_json(phi_msg, source="mqtt") is None
    assert ingress.ingest_raw_json(b"{broken json", source="mqtt") is None
    assert ingress.events_accepted == 0
    assert ingress.events_rejected == 2


def test_egress_window_contains_zero_raw_events_or_phi_keys(client: TestClient) -> None:
    client.post(
        "/events",
        json={
            "case": "P0001",
            "activity": "Admission",
            "timestamp": "2024-01-01 00:27:43.287776",
        },
    )
    resp = client.get("/window/latest")
    assert resp.status_code == 200
    body = resp.json()
    serialized = json.dumps(body)

    assert "P0001" not in serialized
    for key in PHI_FORBIDDEN_KEYS:
        assert key not in body