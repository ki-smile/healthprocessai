"""In-memory tumbling and sliding event window buffer for HealthProcessAI."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterable, List, Literal, Optional

import pandas as pd

from streaming.schemas import EventPayload

WindowMode = Literal["sliding", "tumbling"]
TimeBasis = Literal["event_time", "ingestion_time"]

REQUIRED_DF_COLUMNS = ["case", "activity", "timestamp"]


def _to_utc_naive(dt: datetime) -> datetime:
    """Normalize aware or naive datetimes to UTC-naive for consistent Pandas/PM4Py handling."""
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt

_UTC_EPOCH = datetime(1970, 1, 1)


def _align_bucket_start(ts: datetime, window_size: timedelta) -> datetime:
    """Floor a UTC-naive timestamp to its fixed clock-aligned tumbling bucket start."""
    steps = (ts - _UTC_EPOCH) // window_size
    return _UTC_EPOCH + (steps * window_size)

@dataclass(frozen=True)
class WindowConfig:
    """Configuration for tumbling or sliding clinical event windows."""

    mode: WindowMode = "sliding"
    time_basis: TimeBasis = "event_time"
    window_size: timedelta = timedelta(hours=72)
    slide_interval: timedelta = timedelta(hours=6)
    flush_every_events: Optional[int] = None
    max_buffer_events: int = 100_000

    def __post_init__(self) -> None:
        if self.window_size <= timedelta(0):
            raise ValueError("window_size must be positive")
        if self.slide_interval <= timedelta(0):
            raise ValueError("slide_interval must be positive")
        if self.flush_every_events is not None and self.flush_every_events < 1:
            raise ValueError("flush_every_events must be >= 1")
        if self.max_buffer_events < 1:
            raise ValueError("max_buffer_events must be >= 1")


@dataclass(frozen=True)
class _BufferedRecord:
    """Internal immutable event record stored strictly in local RAM."""

    seq: int
    case: str
    activity: str
    event_ts: datetime
    ingest_ts: datetime

    def basis_ts(self, time_basis: TimeBasis) -> datetime:
        return self.event_ts if time_basis == "event_time" else self.ingest_ts


@dataclass(frozen=True)
class WindowFrame:
    """Materialized, chronologically sorted window slice ready for ProcessMiner."""

    df: pd.DataFrame
    window_mode: WindowMode
    time_basis: TimeBasis
    window_start: Optional[datetime]
    window_end: Optional[datetime]
    event_count: int
    case_count: int


class WindowBuffer:
    """Thread-safe tumbling & sliding window manager feeding core/step2_process_mining.py."""

    def __init__(self, config: Optional[WindowConfig] = None) -> None:
        self.config = config or WindowConfig()
        self._lock = threading.Lock()
        self._seq: int = 0
        self._records: List[_BufferedRecord] = []

        # High-watermark & rollover state
        self._anchor_ts: Optional[datetime] = None
        self._last_eval_anchor: Optional[datetime] = None
        self._events_since_eval: int = 0

        # Tumbling bucket state
        self._tumbling_start: Optional[datetime] = None
        self._last_completed_frame: Optional[WindowFrame] = None

    @property
    def active_event_count(self) -> int:
        with self._lock:
            return len(self._records)

    @property
    def evaluation_due(self) -> bool:
        """True when a slide interval or event-count threshold has been reached."""
        with self._lock:
            if not self._records or self._anchor_ts is None:
                return False
            if (
                self.config.flush_every_events is not None
                and self._events_since_eval >= self.config.flush_every_events
            ):
                return True
            if self._last_eval_anchor is None:
                return True
            return (self._anchor_ts - self._last_eval_anchor) >= self.config.slide_interval

    def add_event(
        self, event: EventPayload, received_at: Optional[datetime] = None
    ) -> Optional[WindowFrame]:
        """Ingest one validated EventPayload; returns a flushed WindowFrame if tumbling rolled over."""
        ingest_dt = _to_utc_naive(received_at or datetime.now(timezone.utc))
        event_dt = _to_utc_naive(event.timestamp)

        with self._lock:
            self._seq += 1
            rec = _BufferedRecord(
                seq=self._seq,
                case=event.case,
                activity=event.activity,
                event_ts=event_dt,
                ingest_ts=ingest_dt,
            )
            basis_dt = rec.basis_ts(self.config.time_basis)

            if self.config.mode == "sliding":
                return self._ingest_sliding(rec, basis_dt)
            return self._ingest_tumbling(rec, basis_dt)

    def add_events(
        self, events: Iterable[EventPayload], received_at: Optional[datetime] = None
    ) -> Optional[WindowFrame]:
        """Ingest a batch of validated EventPayloads, returning the latest flushed frame if any."""
        latest_flushed: Optional[WindowFrame] = None
        for event in events:
            flushed = self.add_event(event, received_at=received_at)
            if flushed is not None:
                latest_flushed = flushed
        return latest_flushed

    def _ingest_sliding(self, rec: _BufferedRecord, basis_dt: datetime) -> None:
        self._records.append(rec)
        self._events_since_eval += 1

        if self._anchor_ts is None or basis_dt > self._anchor_ts:
            self._anchor_ts = basis_dt

        cutoff = self._anchor_ts - self.config.window_size
        self._records = [
            r for r in self._records if r.basis_ts(self.config.time_basis) >= cutoff
        ]
        if len(self._records) > self.config.max_buffer_events:
            self._records = self._records[-self.config.max_buffer_events :]
        return None

    def _ingest_tumbling(
        self, rec: _BufferedRecord, basis_dt: datetime
    ) -> Optional[WindowFrame]:
        flushed: Optional[WindowFrame] = None

        if self._tumbling_start is None:
            self._tumbling_start = _align_bucket_start(basis_dt, self.config.window_size)

        # Time-based rollover when incoming timestamp crosses [tumbling_start, tumbling_start + window_size)
        window_end = self._tumbling_start + self.config.window_size
        if basis_dt >= window_end and self._records:
            flushed = self._build_frame(
                self._records, window_start=self._tumbling_start, window_end=window_end
            )
            self._last_completed_frame = flushed
            self._records = []
            self._tumbling_start = _align_bucket_start(basis_dt, self.config.window_size)
            window_end = self._tumbling_start + self.config.window_size

        self._records.append(rec)
        self._anchor_ts = basis_dt if self._anchor_ts is None else max(self._anchor_ts, basis_dt)
        self._events_since_eval += 1

        # Count-based rollover (K events)
        if (
            self.config.flush_every_events is not None
            and len(self._records) >= self.config.flush_every_events
        ):
            actual_end = max(r.basis_ts(self.config.time_basis) for r in self._records)
            flushed = self._build_frame(
                self._records, window_start=self._tumbling_start, window_end=actual_end
            )
            self._last_completed_frame = flushed
            self._records = []
            self._tumbling_start = None
            self._events_since_eval = 0

        return flushed

    def snapshot(self, include_pending: bool = False) -> WindowFrame:
        """Return a deterministic, chronologically sorted WindowFrame for ProcessMiner."""
        with self._lock:
            if self.config.mode == "tumbling":
                if include_pending and self._records:
                    end_ts = (
                        self._tumbling_start + self.config.window_size
                        if self._tumbling_start is not None
                        else None
                    )
                    return self._build_frame(
                        self._records, window_start=self._tumbling_start, window_end=end_ts
                    )
                if self._last_completed_frame is not None:
                    return self._last_completed_frame
                return self._empty_frame(None, None)

            # Sliding mode: materialize current rolling window [anchor - window_size, anchor]
            self._events_since_eval = 0
            self._last_eval_anchor = self._anchor_ts
            if not self._records or self._anchor_ts is None:
                return self._empty_frame(None, None)

            window_start = self._anchor_ts - self.config.window_size
            return self._build_frame(
                self._records, window_start=window_start, window_end=self._anchor_ts
            )

    def _empty_frame(
        self, window_start: Optional[datetime], window_end: Optional[datetime]
    ) -> WindowFrame:
        empty_df = pd.DataFrame(columns=REQUIRED_DF_COLUMNS)
        return WindowFrame(
            df=empty_df,
            window_mode=self.config.mode,
            time_basis=self.config.time_basis,
            window_start=window_start,
            window_end=window_end,
            event_count=0,
            case_count=0,
        )

    def _build_frame(
        self,
        records: List[_BufferedRecord],
        window_start: Optional[datetime],
        window_end: Optional[datetime],
    ) -> WindowFrame:
        if not records:
            return self._empty_frame(window_start, window_end)

        # Deterministic sort by case, timestamp, and arrival sequence (breaks microsecond ties)
        ordered = sorted(records, key=lambda r: (r.case, r.event_ts, r.seq))
        df = pd.DataFrame(
            {
                "case": [r.case for r in ordered],
                "activity": [r.activity for r in ordered],
                "timestamp": pd.to_datetime([r.event_ts for r in ordered]),
            }
        )
        return WindowFrame(
            df=df,
            window_mode=self.config.mode,
            time_basis=self.config.time_basis,
            window_start=window_start,
            window_end=window_end,
            event_count=len(df),
            case_count=int(df["case"].nunique()),
        )