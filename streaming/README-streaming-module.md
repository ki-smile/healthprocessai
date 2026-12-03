# HealthProcessAI — Local Airlock Streaming Module (Sprint 1)

Containerized, CPU-only streaming adapter and privacy airlock for `ki-smile/healthprocessai`. It ingests live pseudonymized clinical events over **HTTP** or **MQTT**, buffers them in memory using tumbling or sliding windows, and invokes `core/step2_process_mining.py` (`ProcessMiner`) with **zero modifications to `core/`**.

## Architecture & Privacy Boundary

```text
[Hospital Telemetry / replayer.py]
        │  HTTP POST /events  OR  MQTT (healthprocessai/events)
        ▼
┌──────────────────────────────────────────────────────────┐
│  LOCAL AIRLOCK (RAM-only, strict Pydantic extra="forbid")│
│  Allowed ingress keys: {case, activity, timestamp}       │
│  Any extra/PHI key -> HTTP 422 (no value echo) / drop    │
│                                                          │
│  WindowBuffer (sliding / tumbling, clock-aligned)        │
│        │  sorted pandas.DataFrame                        │
│        ▼                                                 │
│  Step2PipelineAdapter -> core.step2_process_mining       │
│  + configurable min_edge_count (k-threshold) suppression │
└──────────────────────────────────────────────────────────┘
        │  GET /window/latest (aggregated JSON only)
        ▼
[Downstream Dashboards / Local or External LLMs]