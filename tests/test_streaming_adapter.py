"""BDD verification suite for the HealthProcessAI Local Airlock (Sprint 1)."""

from __future__ import annotations

import json
import pytest
from fastapi.testclient import TestClient

from streaming.api import create_app
from collections.abc import Iterator
from streaming.replayer import PHI_PROBE_PAYLOAD, load_projected_events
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
def client() -> Iterator[TestClient]:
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


def test_window_latest_runs_step2_process_miner_end_to_end(client: TestClient) -> None:
    """Ingested pseudonymized traces yield real PM4Py DFG, durations, matrix, and Step 3 metrics."""
    events = [
        {"case": "P0001", "activity": "Admission", "timestamp": "2024-01-01 00:00:00"},
        {"case": "P0001", "activity": "Infection", "timestamp": "2024-01-01 04:00:00"},
        {"case": "P0001", "activity": "Sepsis", "timestamp": "2024-01-01 10:00:00"},
        {"case": "P0002", "activity": "Admission", "timestamp": "2024-01-01 01:00:00"},
        {"case": "P0002", "activity": "Infection", "timestamp": "2024-01-01 05:00:00"},
    ]
    for ev in events:
        assert client.post("/events", json=ev).status_code == 202

    resp = client.get("/window/latest")
    assert resp.status_code == 200
    body = resp.json()

    assert body["status"] == "ok"
    assert body["dfg_frequency"]["Admission -> Infection"] == 2
    assert body["dfg_frequency"]["Infection -> Sepsis"] == 1
    assert body["dfg_performance_hours"]["Admission -> Infection"] == 4.0
    assert body["process_matrix"]["Admission"]["Infection"] == 2
    assert body["metrics"]["num_cases"] == 2
    assert body["metrics"]["total_events"] == 5
    assert body["metrics"]["avg_case_duration_hours"] == 7.0
    serialized = json.dumps(body)
    assert "P0001" not in serialized
    assert "P0002" not in serialized

def test_k_threshold_suppresses_rare_edges_in_dfg_and_matrix(client: TestClient) -> None:
    """Configurable min_edge_count filters rare count=1 transitions across DFG and matrix."""
    events = [
        {"case": "P0001", "activity": "High Temperature", "timestamp": "2070-12-21 04:00:00"},
        {"case": "P0001", "activity": "Normal Temperature", "timestamp": "2070-12-21 06:00:00"},
        {"case": "P0001", "activity": "Sepsis", "timestamp": "2070-12-21 09:00:00"},
        {"case": "P0002", "activity": "High Temperature", "timestamp": "2070-12-21 05:00:00"},
        {"case": "P0002", "activity": "Normal Temperature", "timestamp": "2070-12-21 07:00:00"},
    ]
    for ev in events:
        assert client.post("/events", json=ev).status_code == 202

    resp = client.get("/window/latest", params={"min_edge_count": 2})
    assert resp.status_code == 200
    body = resp.json()

    assert body["min_edge_count"] == 2
    assert body["suppressed_edges"] == 1
    assert body["dfg_frequency"] == {"High Temperature -> Normal Temperature": 2}
    assert "Normal Temperature -> Sepsis" not in body["dfg_performance_hours"]
    assert body["process_matrix"]["Normal Temperature"]["Sepsis"] == 0
    assert body["process_matrix"]["High Temperature"]["Normal Temperature"] == 2


def test_empty_window_returns_clean_empty_snapshot(client: TestClient) -> None:
    resp = client.get("/window/latest")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "empty"
    assert body["dfg_frequency"] == {}
    assert body["metrics"]["num_cases"] == 0
def test_replayer_projects_public_sepsis_csv_strictly_and_populates_window(
    client: TestClient,
) -> None:
    """BDD Scenario 1: Replaying public sepsis_event_log.csv populates aggregated DFG & matrix."""
    events = load_projected_events(
        "sepsis_event_log.csv", limit=150, chronological=True
    )
    assert len(events) == 150

    for ev in events:
        assert set(ev.keys()) == {"case", "activity", "timestamp"}
        assert client.post("/events", json=ev).status_code == 202

    # Inject a synthetic PHI probe mid-stream to verify live airlock rejection
    assert client.post("/events", json=PHI_PROBE_PAYLOAD).status_code == 422

    resp = client.get("/window/latest")
    assert resp.status_code == 200
    body = resp.json()

    assert body["status"] == "ok"
    assert len(body["dfg_frequency"]) > 0
    assert len(body["process_matrix"]) > 0
    assert body["metrics"]["num_cases"] > 0
    assert body["metrics"]["total_events"] > 0

    serialized = json.dumps(body)
    assert "P_PHI_PROBE" not in serialized
    assert "19850101-1234" not in serialized
    for ev in events[:10]:
        assert ev["case"] not in serialized