"""Replay public sepsis CSV event logs over HTTP or MQTT into the Local Airlock."""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

import aiomqtt
import httpx

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("healthprocessai.streaming.replayer")

REQUIRED_CSV_COLUMNS = ("case", "activity", "timestamp")

PHI_PROBE_PAYLOAD: Dict[str, str] = {
    "case": "P_PHI_PROBE",
    "activity": "Admission",
    "timestamp": "2024-01-01 00:00:00",
    "personnummer": "19850101-1234",
}


def load_projected_events(
    csv_path: str | Path,
    limit: Optional[int] = None,
    chronological: bool = True,
) -> List[Dict[str, str]]:
    """Read a public CSV and project strictly to {case, activity, timestamp}."""
    path = Path(csv_path)
    if not path.exists():
        raise FileNotFoundError(f"CSV file not found: {path}")

    projected: List[Dict[str, str]] = []
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            raise ValueError(f"CSV file has no header row: {path}")
        missing = [c for c in REQUIRED_CSV_COLUMNS if c not in reader.fieldnames]
        if missing:
            raise ValueError(f"CSV missing required columns {missing}: {path}")

        for row in reader:
            case = (row.get("case") or "").strip()
            activity = (row.get("activity") or "").strip()
            timestamp = (row.get("timestamp") or "").strip()
            if not (case and activity and timestamp):
                continue
            projected.append(
                {
                    "case": case,
                    "activity": activity,
                    "timestamp": timestamp,
                }
            )

    if chronological:
        projected.sort(
            key=lambda item: datetime.fromisoformat(
                item["timestamp"].replace("Z", "+00:00")
            )
        )

    if limit is not None:
        return projected[:limit]
    return projected


async def replay_http(
    events: List[Dict[str, str]],
    url: str,
    delay_ms: float = 0.0,
    include_phi_probe: bool = False,
) -> Dict[str, int]:
    """Stream projected events via HTTP POST /events."""
    stats = {"sent": 0, "accepted": 0, "rejected": 0, "errors": 0}
    payloads = list(events)
    if include_phi_probe:
        payloads.append(PHI_PROBE_PAYLOAD)

    delay_sec = delay_ms / 1000.0
    async with httpx.AsyncClient(timeout=15.0) as client:
        for payload in payloads:
            stats["sent"] += 1
            try:
                resp = await client.post(url, json=payload)
                if resp.status_code == 202:
                    stats["accepted"] += 1
                elif resp.status_code == 422:
                    stats["rejected"] += 1
                else:
                    stats["errors"] += 1
                    logger.warning("Unexpected HTTP %s from %s", resp.status_code, url)
            except httpx.HTTPError as exc:
                stats["errors"] += 1
                logger.error("HTTP replay error: %s", exc)

            if delay_sec > 0:
                await asyncio.sleep(delay_sec)

    return stats


async def replay_mqtt(
    events: List[Dict[str, str]],
    broker_host: str,
    broker_port: int,
    topic: str,
    delay_ms: float = 0.0,
    include_phi_probe: bool = False,
) -> Dict[str, int]:
    """Stream projected events over MQTT to the local Mosquitto broker."""
    stats = {"published": 0, "phi_probes_sent": 0}
    payloads = list(events)
    if include_phi_probe:
        payloads.append(PHI_PROBE_PAYLOAD)
        stats["phi_probes_sent"] = 1

    delay_sec = delay_ms / 1000.0
    async with aiomqtt.Client(hostname=broker_host, port=broker_port) as client:
        for payload in payloads:
            await client.publish(topic, json.dumps(payload).encode("utf-8"))
            stats["published"] += 1
            if delay_sec > 0:
                await asyncio.sleep(delay_sec)

    return stats


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Stream public HealthProcessAI sepsis CSV events into the Local Airlock."
    )
    parser.add_argument(
        "--csv",
        default="sepsis_event_log.csv",
        help="Path to public sepsis CSV (default: sepsis_event_log.csv)",
    )
    parser.add_argument(
        "--transport",
        choices=("http", "mqtt"),
        default="http",
        help="Transport protocol (default: http)",
    )
    parser.add_argument(
        "--url",
        default="http://localhost:8000/events",
        help="Target FastAPI POST /events URL (for --transport http)",
    )
    parser.add_argument(
        "--mqtt-host",
        default="mosquitto",
        help="MQTT broker hostname (default: mosquitto)",
    )
    parser.add_argument(
        "--mqtt-port",
        type=int,
        default=1883,
        help="MQTT broker port (default: 1883)",
    )
    parser.add_argument(
        "--topic",
        default="healthprocessai/events",
        help="MQTT topic (default: healthprocessai/events)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Optional max number of events to replay",
    )
    parser.add_argument(
        "--delay-ms",
        type=float,
        default=0.0,
        help="Optional pacing delay in milliseconds between events (default: 0)",
    )
    parser.add_argument(
        "--no-chronological",
        action="store_true",
        help="Preserve raw CSV row order instead of sorting chronologically",
    )
    parser.add_argument(
        "--phi-probe",
        action="store_true",
        help="Append 1 synthetic PHI record (personnummer) to verify live airlock rejection",
    )
    return parser


def main() -> None:
    args = _build_parser().parse_args()
    events = load_projected_events(
        csv_path=args.csv,
        limit=args.limit,
        chronological=not args.no_chronological,
    )
    logger.info(
        "Loaded %d projected events from %s (transport=%s)",
        len(events),
        args.csv,
        args.transport,
    )

    if args.transport == "http":
        summary = asyncio.run(
            replay_http(
                events=events,
                url=args.url,
                delay_ms=args.delay_ms,
                include_phi_probe=args.phi_probe,
            )
        )
    else:
        summary = asyncio.run(
            replay_mqtt(
                events=events,
                broker_host=args.mqtt_host,
                broker_port=args.mqtt_port,
                topic=args.topic,
                delay_ms=args.delay_ms,
                include_phi_probe=args.phi_probe,
            )
        )

    logger.info("Replay complete: %s", json.dumps(summary))


if __name__ == "__main__":
    main()