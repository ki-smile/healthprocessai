"""Unified HTTP/MQTT ingestion gate and async Mosquitto subscriber."""

from __future__ import annotations

import asyncio
import json
import logging
from collections import deque
from dataclasses import dataclass, field
from typing import Deque, Optional

import aiomqtt
from pydantic import ValidationError

from streaming.schemas import EventPayload

logger = logging.getLogger("healthprocessai.streaming.ingress")


@dataclass
class AirlockIngress:
    """Thread-safe in-memory ingress queue (replaced by WindowBuffer in Day 2)."""

    max_buffer_events: int = 100_000
    events_accepted: int = 0
    events_rejected: int = 0
    mqtt_connected: bool = False
    _buffer: Deque[EventPayload] = field(init=False)

    def __post_init__(self) -> None:
        self._buffer = deque(maxlen=self.max_buffer_events)

    @property
    def buffered_count(self) -> int:
        return len(self._buffer)

    def accept_event(self, event: EventPayload) -> int:
        """Store an already-validated EventPayload in local RAM."""
        self._buffer.append(event)
        self.events_accepted += 1
        return len(self._buffer)

    def record_rejection(self, source: str, reason: str) -> None:
        """Track rejected payloads without logging raw PHI values."""
        self.events_rejected += 1
        logger.warning("Airlock rejected payload via %s: %s", source, reason)

    def ingest_raw_json(self, raw_payload: bytes | str, source: str = "mqtt") -> Optional[EventPayload]:
        """Validate raw JSON payload through the strict Pydantic airlock gate."""
        try:
            text = raw_payload.decode("utf-8") if isinstance(raw_payload, (bytes, bytearray)) else raw_payload
            parsed = json.loads(text)
            if not isinstance(parsed, dict):
                raise ValueError("payload must be a JSON object")
            event = EventPayload.model_validate(parsed)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            self.record_rejection(source, f"malformed JSON ({type(exc).__name__})")
            return None
        except ValidationError as exc:
            # Log only field names and error types—never raw rejected values (potential PHI)
            error_summary = "; ".join(
                f"{'.'.join(str(p) for p in err['loc'])}:{err['type']}" for err in exc.errors()
            )
            self.record_rejection(source, f"schema violation [{error_summary}]")
            return None

        self.accept_event(event)
        return event


async def run_mqtt_subscriber(
    ingress: AirlockIngress,
    broker_host: str,
    broker_port: int,
    topic: str,
    reconnect_interval: float = 3.0,
) -> None:
    """Background MQTT subscriber feeding payloads into AirlockIngress."""
    while True:
        try:
            logger.info("Connecting to MQTT broker at %s:%s (topic=%s)", broker_host, broker_port, topic)
            async with aiomqtt.Client(hostname=broker_host, port=broker_port) as client:
                ingress.mqtt_connected = True
                await client.subscribe(topic)
                logger.info("Subscribed to MQTT topic: %s", topic)
                async for message in client.messages:
                    ingress.ingest_raw_json(message.payload, source="mqtt")
        except asyncio.CancelledError:
            ingress.mqtt_connected = False
            logger.info("MQTT subscriber cancelled; shutting down cleanly.")
            raise
        except Exception as exc:
            ingress.mqtt_connected = False
            logger.warning("MQTT connection error (%s); retrying in %.1fs", exc, reconnect_interval)
            await asyncio.sleep(reconnect_interval)