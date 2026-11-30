# HealthProcessAI — Local Airlock Streaming Adapter (Sprint 1)

CPU-only Dockerized ingestion & privacy airlock wrapping `core/step2_process_mining.py` with **zero edits** to `core/step1`–`step5`.

## Architecture
```text
HTTP POST /events | MQTT (healthprocessai/events)
        │
        ▼
[Pydantic v2 Gate: extra="forbid"] -> drops PHI / malformed payloads
        │
        ▼
[Local RAM Buffer -> Windowed ProcessMiner (step2)]
        │
        ▼
GET /window/latest (Aggregated DFG, metrics, process matrix ONLY)