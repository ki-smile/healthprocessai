"""FastAPI application exposing the Local Airlock ingress and aggregated egress."""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from streaming.ingress import AirlockIngress, run_mqtt_subscriber
from streaming.schemas import (
    EventPayload,
    HealthResponse,
    IngestResponse,
    WindowMetrics,
    WindowSnapshotResponse,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("healthprocessai.streaming.api")


def create_app(
    mqtt_enabled: Optional[bool] = None,
    mqtt_host: Optional[str] = None,
    mqtt_port: Optional[int] = None,
    mqtt_topic: Optional[str] = None,
) -> FastAPI:
    """Build a FastAPI app instance with isolated AirlockIngress state."""
    use_mqtt = (
        mqtt_enabled
        if mqtt_enabled is not None
        else os.getenv("MQTT_ENABLED", "true").lower() == "true"
    )
    broker_host = mqtt_host or os.getenv("MQTT_BROKER_HOST", "mosquitto")
    broker_port = mqtt_port or int(os.getenv("MQTT_BROKER_PORT", "1883"))
    topic = mqtt_topic or os.getenv("MQTT_TOPIC", "healthprocessai/events")

    ingress = AirlockIngress()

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
        version="0.1.0-sprint1",
        description="Privacy-preserving local streaming adapter for ki-smile/healthprocessai.",
        lifespan=lifespan,
    )
    app.state.ingress = ingress

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError):
        # Record rejection cleanly without echoing raw input values back in logs
        summary = "; ".join(
            f"{'.'.join(str(p) for p in err['loc'])}:{err['type']}" for err in exc.errors()
        )
        ingress.record_rejection("http", f"schema violation [{summary}]")
        # Strip raw 'input' values from HTTP 422 body to prevent PHI reflection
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

    @app.post("/events", response_model=IngestResponse, status_code=status.HTTP_202_ACCEPTED)
    async def ingest_event(payload: EventPayload) -> IngestResponse:
        buffered = ingress.accept_event(payload)
        return IngestResponse(status="accepted", buffered_events=buffered)

    @app.get("/window/latest", response_model=WindowSnapshotResponse)
    async def get_latest_window() -> WindowSnapshotResponse:
        # Day 1 airlock contract stub (wired to WindowBuffer + ProcessMiner on Days 2-3).
        # Guarantees strictly aggregated, de-identified JSON egress with zero raw events.
        return WindowSnapshotResponse(
            status="awaiting_window_flush" if ingress.buffered_count > 0 else "empty",
            window_mode="sliding",
            metrics=WindowMetrics(total_events=ingress.buffered_count),
        )

    return app


app = create_app()