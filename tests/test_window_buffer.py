"""Unit and BDD tests for streaming/window_buffer.py (Sprint 1)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pandas as pd

from streaming.schemas import EventPayload
from streaming.window_buffer import REQUIRED_DF_COLUMNS, WindowBuffer, WindowConfig


def _evt(case: str, activity: str, ts: str) -> EventPayload:
    return EventPayload(case=case, activity=activity, timestamp=ts)


def test_empty_buffer_returns_valid_step2_schema() -> None:
    buf = WindowBuffer()
    frame = buf.snapshot()
    assert list(frame.df.columns) == REQUIRED_DF_COLUMNS
    assert frame.event_count == 0
    assert frame.case_count == 0


def test_deterministic_sorting_and_microsecond_tie_breaking() -> None:
    """Matches sepsis_event_log.csv where simultaneous events share identical microsecond timestamps."""
    buf = WindowBuffer()
    buf.add_event(_evt("P0002", "Admission", "2024-01-01 01:00:00.000000"))
    # Out-of-order arrival for P0001 + identical timestamp tie
    buf.add_event(_evt("P0001", "Lab_Test_WBC", "2024-01-01 07:35:35.740002"))
    buf.add_event(_evt("P0001", "Admission", "2024-01-01 00:27:43.287776"))
    buf.add_event(_evt("P0001", "SpO2_High", "2024-01-01 00:27:43.287776"))

    frame = buf.snapshot()
    p1_activities = frame.df[frame.df["case"] == "P0001"]["activity"].tolist()
    assert p1_activities == ["Admission", "SpO2_High", "Lab_Test_WBC"]
    assert pd.api.types.is_datetime64_any_dtype(frame.df["timestamp"])


def test_sliding_window_preserves_multiday_patient_trace_continuity() -> None:
    """BDD Scenario 3: Multi-day stay spanning consecutive slide boundaries stays intact."""
    buf = WindowBuffer(
        WindowConfig(
            mode="sliding",
            time_basis="event_time",
            window_size=timedelta(hours=72),
            slide_interval=timedelta(hours=24),
        )
    )

    # Day 1 -> Day 2 -> Day 3 trajectory for P_MULTIDAY (spans 49 hours across 2 slide steps)
    buf.add_event(_evt("P_MULTIDAY", "Admission", "2024-01-01 08:00:00"))
    snap_day1 = buf.snapshot()
    assert snap_day1.df["activity"].tolist() == ["Admission"]

    buf.add_event(_evt("P_MULTIDAY", "Infection", "2024-01-02 14:00:00"))
    assert buf.evaluation_due is True
    snap_day2 = buf.snapshot()
    assert snap_day2.df["activity"].tolist() == ["Admission", "Infection"]

    buf.add_event(_evt("P_MULTIDAY", "Sepsis", "2024-01-03 09:00:00"))
    snap_day3 = buf.snapshot()
    assert snap_day3.df["activity"].tolist() == ["Admission", "Infection", "Sepsis"]
    assert snap_day3.case_count == 1

    # Once clock advances past Jan 4 08:00 (>72h after Day 1 Admission), only Day 1 event evicts
    buf.add_event(_evt("P_OTHER", "Admission", "2024-01-04 10:00:00"))
    snap_day4 = buf.snapshot()
    p_multi_remaining = snap_day4.df[snap_day4.df["case"] == "P_MULTIDAY"]["activity"].tolist()
    assert p_multi_remaining == ["Infection", "Sepsis"]


def test_tumbling_window_flushes_non_overlapping_batches_by_count_and_time() -> None:
    # 1. Count-based tumbling flush (K=2)
    count_buf = WindowBuffer(
        WindowConfig(
            mode="tumbling",
            window_size=timedelta(hours=24),
            flush_every_events=2,
        )
    )
    assert count_buf.add_event(_evt("P1", "A", "2024-01-01 01:00:00")) is None
    flushed = count_buf.add_event(_evt("P1", "B", "2024-01-01 02:00:00"))
    assert flushed is not None
    assert flushed.event_count == 2
    assert count_buf.active_event_count == 0

    # 2. Time-based tumbling flush (1-hour buckets)
    time_buf = WindowBuffer(
        WindowConfig(
            mode="tumbling",
            time_basis="event_time",
            window_size=timedelta(hours=1),
        )
    )
    assert time_buf.add_event(_evt("P1", "A", "2024-01-01 00:10:00")) is None
    assert time_buf.add_event(_evt("P1", "B", "2024-01-01 00:45:00")) is None
    rolled = time_buf.add_event(_evt("P2", "A", "2024-01-01 01:05:00"))
    assert rolled is not None
    assert rolled.df["case"].tolist() == ["P1", "P1"]
    assert time_buf.active_event_count == 1


def test_ingestion_time_basis_retains_historical_events_by_arrival_clock() -> None:
    buf = WindowBuffer(
        WindowConfig(
            mode="sliding",
            time_basis="ingestion_time",
            window_size=timedelta(minutes=10),
        )
    )
    t0 = datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc)
    # Historical 2024 and 2070 date-shifted events arriving within 2 minutes of each other
    buf.add_event(_evt("P1", "Admission", "2024-01-01 00:00:00Z"), received_at=t0)
    buf.add_event(
        _evt("P2", "High Temperature", "2070-12-21 04:43:20"),
        received_at=t0 + timedelta(minutes=2),
    )

    frame = buf.snapshot()
    assert frame.event_count == 2
    assert frame.case_count == 2    