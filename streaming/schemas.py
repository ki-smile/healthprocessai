#Strict Pydantic v2 schemas for the HealthProcessAI Local Airlock.

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator


class EventPayload(BaseModel):
    #Pseudonymized single clinical event permitted across the airlock boundary.

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    case: StrictStr = Field(..., min_length=1, description="Pseudonymized case identifier")
    activity: StrictStr = Field(..., min_length=1, description="Discrete clinical state/activity")
    timestamp: datetime = Field(..., description="ISO-8601 or YYYY-MM-DD HH:MM:SS[.ffffff] timestamp")

    @field_validator("timestamp", mode="before")
    @classmethod
    def validate_timestamp_strict(cls, value: Any) -> datetime:
        #Accept datetime or ISO-formatted string; reject raw ints/floats and malformed text.
        if isinstance(value, datetime):
            return value
        if not isinstance(value, str):
            raise ValueError("timestamp must be an ISO-8601 formatted string")

        cleaned = value.strip()
        if not cleaned or cleaned.isdigit():
            raise ValueError("timestamp must be a valid ISO-8601 datetime string")

        try:
            # Supports both '2024-01-01 00:27:43.287776', '2070-12-21 04:43:20', and trailing 'Z'
            return datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"malformed timestamp: {value!r}") from exc


class HealthResponse(BaseModel):
    #Container health and airlock telemetry.

    status: str = "ok"
    mqtt_enabled: bool
    mqtt_connected: bool
    events_accepted: int
    events_rejected: int
    buffered_events: int


class IngestResponse(BaseModel):
    #HTTP 202 acknowledgement returned on valid event ingestion.

    status: str = "accepted"
    buffered_events: int


class ActivityCount(BaseModel):
    #Step 3-compatible top activity entry

    activity: str
    count: int


class WindowMetrics(BaseModel):
    #Aggregated, de-identified window KPIs aligned with core/step3_llm_integration.py

    num_cases: int = 0
    total_events: int = 0
    num_activities: int = 0
    avg_events_per_case: float = 0.0
    avg_case_duration_hours: Optional[float] = None
    median_case_duration_hours: Optional[float] = None
    min_case_duration_hours: Optional[float] = None
    max_case_duration_hours: Optional[float] = None
    top_5_activities: List[ActivityCount] = Field(default_factory=list)


class WindowSnapshotResponse(BaseModel):
    """Strictly aggregated, de-identified JSON egress (zero raw patient rows)."""

    model_config = ConfigDict(extra="forbid")

    status: str
    window_mode: str
    time_basis: str = "event_time"
    min_edge_count: int = 1
    suppressed_edges: int = 0
    window_start: Optional[str] = None
    window_end: Optional[str] = None
    dfg_frequency: Dict[str, int] = Field(default_factory=dict)
    dfg_performance_hours: Dict[str, float] = Field(default_factory=dict)
    start_activities: Dict[str, int] = Field(default_factory=dict)
    end_activities: Dict[str, int] = Field(default_factory=dict)
    process_matrix: Dict[str, Dict[str, int]] = Field(default_factory=dict)
    metrics: WindowMetrics = Field(default_factory=WindowMetrics)