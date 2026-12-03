#!/usr/bin/env python3
"""Wire 1: Single `home.event.v1` Pi <-> Mac MQTT event contract.

Establishes ONE validated event schema as the sole seam across:
  - `vigil/body/recovery_band`  (kind: `body.recovery_band`)
  - `vigil/p2s/status`          (kind: `p2s.status`)
  - `vigil/frigate/event`       (kind: `frigate.event`)
  - `vigil/ha/mode`             (kind: `ha.house_mode`)
  - `vigil/fault/event`         (kind: `home.fault`)

Hard fail-closed invariants:
- Rejects unknown topics, topic/kind mismatches, invalid timestamps, and
  unknown Buddy OS privacy classes.
- Blocks forbidden raw PII / health / credential keys anywhere inside `payload`.
- Deterministic UUID5 `event_id` + canonical SHA-256 content hash so downstream
  consumers (`spine`, `temporal-memory-graph`) deduplicate idempotently.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timezone
from typing import Any

SCHEMA_VERSION = "home.event.v1"

TOPIC_TO_KIND: dict[str, str] = {
    "vigil/body/recovery_band": "body.recovery_band",
    "vigil/p2s/status": "p2s.status",
    "vigil/frigate/event": "frigate.event",
    "vigil/ha/mode": "ha.house_mode",
    "vigil/fault/event": "home.fault",
}
KIND_TO_TOPIC: dict[str, str] = {v: k for k, v in TOPIC_TO_KIND.items()}

ALLOWED_PRIVACY_CLASSES = frozenset(
    {"internal", "private", "restricted", "food_media", "clinical_phi"}
)
ALLOWED_RECOVERY_BANDS = frozenset({"GREEN", "YELLOW", "RED"})
ALLOWED_HOUSE_MODES = frozenset({"Home", "Away", "Sleep", "Guest", "Vacation"})
ALLOWED_FAULT_SEVERITIES = frozenset({"S1", "S2", "S3"})

NOMEN_COORD_RE = re.compile(r"\Ahome\.[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*\Z")
_EVENT_NAMESPACE = uuid.UUID("6b18f362-5d47-4a92-9f4c-0f2d9cb77c10")

# Hard-blocked keys anywhere inside an event payload (Buddy OS + TMG F-01/F-02).
FORBIDDEN_PAYLOAD_KEYS = frozenset(
    {
        "email",
        "phone",
        "full_name",
        "address",
        "password",
        "token",
        "secret",
        "raw_text",
        "raw_health",
        "heart_rate",
        "hrv",
        "sleep_hours",
        "medication",
        "rx",
        "dosage",
        "title",
    }
)


class EventContractError(ValueError):
    """Raised when an event violates the `home.event.v1` contract."""


def utc_now_iso() -> str:
    """Return current UTC timestamp in RFC 3339 format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_rfc3339_utc(ts: str) -> datetime:
    if not isinstance(ts, str) or not ts.strip():
        raise EventContractError("emitted_at_utc_missing")
    norm = ts.strip()
    if norm.endswith("Z"):
        norm = norm[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(norm)
    except ValueError as exc:
        raise EventContractError(f"invalid_rfc3339_timestamp:{ts}") from exc
    if dt.tzinfo is None:
        raise EventContractError(f"timestamp_missing_timezone:{ts}")
    return dt.astimezone(timezone.utc)


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def event_content_sha256(event: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json(event).encode("utf-8")).hexdigest()


def _scan_forbidden_keys(obj: Any, *, allow_keys: frozenset[str] = frozenset()) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            low = str(k).strip().lower()
            if low in FORBIDDEN_PAYLOAD_KEYS and low not in allow_keys:
                raise EventContractError(f"forbidden_payload_key:{low}")
            _scan_forbidden_keys(v, allow_keys=allow_keys)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _scan_forbidden_keys(item, allow_keys=allow_keys)


def make_home_event(
    *,
    topic: str,
    producer: str,
    payload: dict[str, Any],
    privacy_class: str = "internal",
    nomen_coordinate: str | None = None,
    emitted_at_utc: str | None = None,
) -> dict[str, Any]:
    """Construct and strictly validate a canonical `home.event.v1` envelope."""
    if topic not in TOPIC_TO_KIND:
        raise EventContractError(f"unknown_topic:{topic}")
    kind = TOPIC_TO_KIND[topic]
    ts = emitted_at_utc or utc_now_iso()
    seed = canonical_json(
        {
            "topic": topic,
            "kind": kind,
            "producer": producer,
            "emitted_at_utc": ts,
            "nomen_coordinate": nomen_coordinate,
            "payload": payload,
        }
    )
    event_id = str(uuid.uuid5(_EVENT_NAMESPACE, seed))
    envelope: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "event_id": event_id,
        "topic": topic,
        "kind": kind,
        "producer": producer,
        "emitted_at_utc": ts,
        "privacy_class": privacy_class,
        "nomen_coordinate": nomen_coordinate,
        "payload": payload,
    }
    return validate_home_event(envelope)


def validate_home_event(event: dict[str, Any]) -> dict[str, Any]:
    """Fail-closed validator for `home.event.v1` envelopes."""
    if not isinstance(event, dict):
        raise EventContractError("event_must_be_object")

    required = {
        "schema",
        "event_id",
        "topic",
        "kind",
        "producer",
        "emitted_at_utc",
        "privacy_class",
        "payload",
    }
    missing = sorted(required - set(event.keys()))
    if missing:
        raise EventContractError(f"missing_required_fields:{','.join(missing)}")

    allowed_top = required | {"nomen_coordinate"}
    extra = sorted(set(event.keys()) - allowed_top)
    if extra:
        raise EventContractError(f"unexpected_top_fields:{','.join(extra)}")

    if event["schema"] != SCHEMA_VERSION:
        raise EventContractError(f"invalid_schema:{event['schema']}")

    try:
        uuid.UUID(str(event["event_id"]))
    except ValueError as exc:
        raise EventContractError("invalid_event_id_uuid") from exc

    topic = str(event["topic"])
    kind = str(event["kind"])
    if topic not in TOPIC_TO_KIND:
        raise EventContractError(f"unknown_topic:{topic}")
    if TOPIC_TO_KIND[topic] != kind:
        raise EventContractError(f"topic_kind_mismatch:{topic}!={kind}")

    producer = event["producer"]
    if not isinstance(producer, str) or not producer.strip():
        raise EventContractError("producer_required")

    _parse_rfc3339_utc(str(event["emitted_at_utc"]))

    privacy_class = str(event["privacy_class"])
    if privacy_class not in ALLOWED_PRIVACY_CLASSES:
        raise EventContractError(f"unknown_privacy_class:{privacy_class}")

    coord = event.get("nomen_coordinate")
    if coord is not None:
        if not isinstance(coord, str) or not NOMEN_COORD_RE.match(coord):
            raise EventContractError(f"invalid_nomen_coordinate:{coord!r}")

    payload = event["payload"]
    if not isinstance(payload, dict):
        raise EventContractError("payload_must_be_object")

    _scan_forbidden_keys(payload)

    # Kind-specific payload validation.
    if kind == "body.recovery_band":
        allowed_keys = {"band", "source_stale", "policy_version"}
        if not set(payload.keys()).issubset(allowed_keys):
            raise EventContractError("body_payload_not_minimized")
        if payload.get("band") not in ALLOWED_RECOVERY_BANDS:
            raise EventContractError(f"invalid_recovery_band:{payload.get('band')!r}")
        if not isinstance(payload.get("source_stale"), bool):
            raise EventContractError("body_source_stale_must_be_bool")
        pv = payload.get("policy_version")
        if not isinstance(pv, str) or not pv.strip():
            raise EventContractError("body_policy_version_required")

    elif kind == "p2s.status":
        for req_k in ("state", "available", "nozzle_temp", "bed_temp", "telemetry_stale"):
            if req_k not in payload:
                raise EventContractError(f"p2s_missing_field:{req_k}")
        if not isinstance(payload["state"], str) or not payload["state"].strip():
            raise EventContractError("p2s_state_must_be_nonempty_str")
        if not isinstance(payload["available"], bool):
            raise EventContractError("p2s_available_must_be_bool")
        if not isinstance(payload["telemetry_stale"], bool):
            raise EventContractError("p2s_telemetry_stale_must_be_bool")

    elif kind == "frigate.event":
        for req_k in ("camera", "label", "event_type"):
            val = payload.get(req_k)
            if not isinstance(val, str) or not val.strip():
                raise EventContractError(f"frigate_missing_field:{req_k}")
        if payload["event_type"] not in {"new", "update", "end"}:
            raise EventContractError(f"invalid_frigate_event_type:{payload['event_type']}")

    elif kind == "ha.house_mode":
        if payload.get("mode") not in ALLOWED_HOUSE_MODES:
            raise EventContractError(f"invalid_house_mode:{payload.get('mode')!r}")

    elif kind == "home.fault":
        for req_k in ("fault_code", "severity", "component", "summary"):
            val = payload.get(req_k)
            if not isinstance(val, str) or not val.strip():
                raise EventContractError(f"fault_missing_field:{req_k}")
        if payload["severity"] not in ALLOWED_FAULT_SEVERITIES:
            raise EventContractError(f"invalid_fault_severity:{payload['severity']}")

    return event


def build_recovery_band_event(
    *,
    band: str,
    source_stale: bool,
    policy_version: str,
    emitted_at_utc: str | None = None,
) -> dict[str, Any]:
    return make_home_event(
        topic="vigil/body/recovery_band",
        producer="lifeops.recovery_band_bridge",
        privacy_class="restricted",
        nomen_coordinate=None,
        emitted_at_utc=emitted_at_utc,
        payload={
            "band": band,
            "source_stale": bool(source_stale),
            "policy_version": policy_version,
        },
    )


def build_p2s_status_event(
    normalized_status: dict[str, Any],
    *,
    nomen_coordinate: str = "home.office.bambu_p2s",
    emitted_at_utc: str | None = None,
) -> dict[str, Any]:
    return make_home_event(
        topic="vigil/p2s/status",
        producer="nvr.p2s_mqtt_forwarder",
        privacy_class="internal",
        nomen_coordinate=nomen_coordinate,
        emitted_at_utc=emitted_at_utc,
        payload=dict(normalized_status),
    )


def build_frigate_event(
    *,
    camera: str,
    label: str,
    event_type: str,
    score: float = 0.0,
    zone: str = "",
    frigate_id: str = "",
    nomen_coordinate: str | None = None,
    emitted_at_utc: str | None = None,
) -> dict[str, Any]:
    return make_home_event(
        topic="vigil/frigate/event",
        producer="nvr.frigate",
        privacy_class="private",
        nomen_coordinate=nomen_coordinate,
        emitted_at_utc=emitted_at_utc,
        payload={
            "camera": camera,
            "label": label,
            "event_type": event_type,
            "score": round(float(score), 4),
            "zone": zone,
            "frigate_id": frigate_id,
        },
    )


def build_house_mode_event(
    *,
    mode: str,
    previous_mode: str = "",
    trigger_source: str = "automation",
    emitted_at_utc: str | None = None,
) -> dict[str, Any]:
    return make_home_event(
        topic="vigil/ha/mode",
        producer="homeassistant.house_mode",
        privacy_class="internal",
        nomen_coordinate=None,
        emitted_at_utc=emitted_at_utc,
        payload={
            "mode": mode,
            "previous_mode": previous_mode,
            "trigger_source": trigger_source,
        },
    )


def build_fault_event(
    *,
    fault_code: str,
    severity: str,
    component: str,
    summary: str,
    nomen_coordinate: str | None = None,
    details: dict[str, Any] | None = None,
    emitted_at_utc: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "fault_code": fault_code,
        "severity": severity,
        "component": component,
        "summary": summary,
    }
    if details:
        payload["details"] = dict(details)
    return make_home_event(
        topic="vigil/fault/event",
        producer="homeassistant.watchdog",
        privacy_class="internal",
        nomen_coordinate=nomen_coordinate,
        emitted_at_utc=emitted_at_utc,
        payload=payload,
    )
