"""FastAPI application exposing the Local Airlock ingress and aggregated PM4Py egress."""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Optional

from fastapi import FastAPI, Query, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from streaming.ingress import AirlockIngress, run_mqtt_subscriber
from streaming.pipeline_adapter import Step2PipelineAdapter
from streaming.schemas import (
    EventPayload,
    HealthResponse,
    IngestResponse,
    WindowSnapshotResponse,
)
from streaming.window_buffer import WindowConfig

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("healthprocessai.streaming.api")


def _window_config_from_env() -> WindowConfig:
    mode = os.getenv("WINDOW_MODE", "sliding").lower()
    time_basis = os.getenv("WINDOW_TIME_BASIS", "event_time").lower()
    window_hours = float(os.getenv("WINDOW_SIZE_HOURS", "72"))
    slide_hours = float(os.getenv("WINDOW_SLIDE_HOURS", "6"))
    flush_raw = os.getenv("WINDOW_FLUSH_EVENTS", "").strip()
    flush_events = int(flush_raw) if flush_raw else None
    return WindowConfig(
        mode=mode,  # type: ignore[arg-type]
        time_basis=time_basis,  # type: ignore[arg-type]
        window_size=timedelta(hours=window_hours),
        slide_interval=timedelta(hours=slide_hours),
        flush_every_events=flush_events,
    )


def create_app(
    mqtt_enabled: Optional[bool] = None,
    mqtt_host: Optional[str] = None,
    mqtt_port: Optional[int] = None,
    mqtt_topic: Optional[str] = None,
    window_config: Optional[WindowConfig] = None,
    default_min_edge_count: Optional[int] = None,
) -> FastAPI:
    """Build a FastAPI app instance with isolated AirlockIngress and Step2 adapter."""
    use_mqtt = (
        mqtt_enabled
        if mqtt_enabled is not None
        else os.getenv("MQTT_ENABLED", "true").lower() == "true"
    )
    broker_host = mqtt_host or os.getenv("MQTT_BROKER_HOST", "mosquitto")
    broker_port = mqtt_port or int(os.getenv("MQTT_BROKER_PORT", "1883"))
    topic = mqtt_topic or os.getenv("MQTT_TOPIC", "healthprocessai/events")
    min_edge_default = (
        default_min_edge_count
        if default_min_edge_count is not None
        else int(os.getenv("MIN_EDGE_COUNT", "1"))
    )

    cfg = window_config or _window_config_from_env()
    ingress = AirlockIngress(window_config=cfg)
    adapter = Step2PipelineAdapter()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        mqtt_task: Optional[asyncio.Task] = None
        if use_mqtt:
            mqtt_task = asyncio.create_task(
                run_mqtt_subscriber(ingress, broker_host, broker_port, topic)
            )
        try:
            yield
        finally:
            if mqtt_task is not None:
                mqtt_task.cancel()
                try:
                    await mqtt_task
                except asyncio.CancelledError:
                    pass

    app = FastAPI(
        title="HealthProcessAI Local Airlock",
        version="0.2.0-sprint1",
        description="Privacy-preserving local streaming adapter for ki-smile/healthprocessai.",
        lifespan=lifespan,
    )
    app.state.ingress = ingress
    app.state.adapter = adapter

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        request: Request, exc: RequestValidationError
    ):
        summary = "; ".join(
            f"{'.'.join(str(p) for p in err['loc'])}:{err['type']}"
            for err in exc.errors()
        )
        ingress.record_rejection("http", f"schema violation [{summary}]")
        sanitized_errors = [
            {"loc": err["loc"], "msg": err["msg"], "type": err["type"]}
            for err in exc.errors()
        ]
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content={"detail": sanitized_errors},
        )

    @app.get("/health", response_model=HealthResponse)
    async def health() -> HealthResponse:
        return HealthResponse(
            status="ok",
            mqtt_enabled=use_mqtt,
            mqtt_connected=ingress.mqtt_connected,
            events_accepted=ingress.events_accepted,
            events_rejected=ingress.events_rejected,
            buffered_events=ingress.buffered_count,
        )

    @app.post(
        "/events", response_model=IngestResponse, status_code=status.HTTP_202_ACCEPTED
    )
    async def ingest_event(payload: EventPayload) -> IngestResponse:
        buffered = ingress.accept_event(payload)
        return IngestResponse(status="accepted", buffered_events=buffered)

    @app.get("/window/latest", response_model=WindowSnapshotResponse)
    async def get_latest_window(
        min_edge_count: int = Query(
            default=min_edge_default,
            ge=1,
            description="Minimum transition frequency (k-threshold) to include in egress",
        ),
        include_pending: bool = Query(
            default=False,
            description="In tumbling mode, inspect active unflushed bucket if True",
        ),
    ) -> WindowSnapshotResponse:
        frame = ingress.buffer.snapshot(include_pending=include_pending)
        return await asyncio.to_thread(
            adapter.evaluate_window, frame, min_edge_count
        )

    return app


app = create_app()