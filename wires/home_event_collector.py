#!/usr/bin/env python3
"""Always-on stdlib MQTT 3.1.1 collector wiring home events into TMG, Spine, and Day Atlas.

Subscribes to loopback or Tailscale (`100.64.0.0/10`) Mosquitto topics:
  - `frigate/events` (and canonical `vigil/frigate/event`)
  - `vigil/p2s/status`
  - `vigil/ha/mode`
  - `vigil/fault/event`
  - `vigil/body/recovery_band`

Normalizes raw messages into validated `home.event.v1` envelopes and routes
each event deterministically to:
  1. `temporal_memory_sink.write_temporal_bundle` (TMG v1.0 JSONL + EvidenceRef)
  2. `spine_fault_emitter.emit_fault_to_spine` (faults + auto-S1 `p2s_telemetry_stale`)
  3. `nudge_budget.write_day_atlas_home_digest` (`day_atlas.home_health.v1` daily JSON)

Zero third-party dependencies (100% Python 3 stdlib). Supports offline
`--replay-jsonl` for deterministic testing and ingestion of Pi sentinel JSONL.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import math
import os
import signal
import socket
import stat
import struct
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NoReturn
from zoneinfo import ZoneInfo

try:
    from .home_event_contract import (
        ALLOWED_HOUSE_MODES,
        TOPIC_TO_KIND,
        EventContractError,
        build_fault_event,
        build_frigate_event,
        build_house_mode_event,
        build_p2s_status_event,
        build_recovery_band_event,
        make_home_event,
        utc_now_iso,
        validate_home_event,
    )
    from .id_map import CanonicalIdMap
    from .nudge_budget import ALLOWED_CHANNELS, MAX_DAILY_NUDGES, NudgeBudgetLedger, write_day_atlas_home_digest
    from .spine_fault_emitter import DEFAULT_SPINE_SCRIPT, emit_fault_to_spine
    from .temporal_memory_sink import write_temporal_bundle
except ImportError:
    from home_event_contract import (
        ALLOWED_HOUSE_MODES,
        TOPIC_TO_KIND,
        EventContractError,
        build_fault_event,
        build_frigate_event,
        build_house_mode_event,
        build_p2s_status_event,
        build_recovery_band_event,
        make_home_event,
        utc_now_iso,
        validate_home_event,
    )
    from id_map import CanonicalIdMap
    from nudge_budget import ALLOWED_CHANNELS, MAX_DAILY_NUDGES, NudgeBudgetLedger, write_day_atlas_home_digest
    from spine_fault_emitter import DEFAULT_SPINE_SCRIPT, emit_fault_to_spine
    from temporal_memory_sink import write_temporal_bundle

MAX_MQTT_PAYLOAD_BYTES = 256 * 1024  # 262,144 B hard payload cap
MAX_MQTT_FRAME_BYTES = MAX_MQTT_PAYLOAD_BYTES + 4096
MAX_REPLAY_LINE_BYTES = MAX_MQTT_PAYLOAD_BYTES + 4096
MAX_STATE_CAMERAS = 128
MAX_STATE_FAULTS = 256
MAX_KEY_LEN = 128
TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")
DEFAULT_KEEPALIVE = 30
INITIAL_BACKOFF_S = 1.0
MAX_BACKOFF_S = 60.0
DAY_TZ = ZoneInfo("UTC")

SUBSCRIBED_TOPICS: tuple[str, ...] = (
    "frigate/events",
    "frigate/stats",
    "vigil/frigate/event",
    "vigil/p2s/status",
    "vigil/ha/mode",
    "vigil/fault/event",
    "vigil/body/recovery_band",
)

ALLOWED_P2S_DIGEST_STATES = frozenset({"IDLE", "RUNNING", "PAUSE", "FINISH", "FAILED", "unavailable"})
_P2S_STATE_ALIASES: dict[str, str] = {
    "printing": "RUNNING",
    "running": "RUNNING",
    "idle": "IDLE",
    "pause": "PAUSE",
    "paused": "PAUSE",
    "finish": "FINISH",
    "finished": "FINISH",
    "failed": "FAILED",
    "unavailable": "unavailable",
}


class CollectorError(RuntimeError):
    """Base error for home event collector operational failures."""


class MqttProtocolError(CollectorError):
    """Raised on malformed, oversized, or protocol-violating MQTT frames."""


@dataclass
class CollectorState:
    house_mode: str = "Home"
    cameras_fps: dict[str, float] = field(default_factory=dict)
    p2s_state: str = "unavailable"
    unavailable_entities: int = 0
    open_faults: set[str] = field(default_factory=set)
    current_day_key: str = ""
    processed: int = 0
    valid: int = 0
    rejected: int = 0
    faults_emitted: int = 0
    digests_written: int = 0


def validate_broker_host(host: str) -> str:
    """Allow strictly loopback (127.0.0.1 / ::1) or Tailscale IPv4 (100.64.0.0/10)."""
    raw = str(host).strip()
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError as exc:
        raise ValueError(f"broker_host_must_be_ip_literal:{host!r}") from exc
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        raise ValueError(f"ipv4_mapped_broker_host_refused:{host!r}")
    if addr.is_loopback:
        return str(addr)
    if isinstance(addr, ipaddress.IPv4Address) and addr in TAILSCALE_NET:
        return str(addr)
    raise ValueError(f"broker_host_outside_loopback_or_tailscale:{host!r}")


def _assert_safe_parent_chain(path: Path) -> Path:
    """Refuse user-owned symlinks or group/world-writable dirs in ancestor chain (L4-safe)."""
    abs_path = Path(os.path.abspath(os.fspath(path)))
    cur = Path(abs_path.anchor)
    for part in abs_path.parts[1:-1]:
        cur = cur / part
        try:
            pst = os.lstat(os.fspath(cur))
        except FileNotFoundError:
            break
        if stat.S_ISLNK(pst.st_mode) and pst.st_uid != 0:
            raise PermissionError(f"symlink_parent_refused:{cur}")
        if pst.st_uid != 0 and (pst.st_mode & 0o022):
            raise PermissionError(f"insecure_parent_permissions:{cur}")
    real_parent = Path(os.path.realpath(os.fspath(abs_path.parent)))
    return real_parent / abs_path.name


def _open_safe_regular_file_fd(path: Path, *, mode_mask_reject: int = 0) -> tuple[int, Path]:
    """Single-open regular file with O_NOFOLLOW | O_NONBLOCK and live fstat validation."""
    target = _assert_safe_parent_chain(path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(os.fspath(target), flags)
    except OSError as exc:
        raise PermissionError(f"unsafe_or_missing_file:{target}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PermissionError(f"non_regular_file_refused:{target}")
        if mode_mask_reject and (st.st_mode & mode_mask_reject):
            raise PermissionError(f"insecure_file_permissions:{target}")
    except Exception:
        os.close(fd)
        raise
    return fd, target


def _assert_safe_dir_or_file(path: Path) -> Path:
    """Refuse symlink target and unsafe ancestors for output directories/files."""
    target = _assert_safe_parent_chain(path)
    if target.exists() or target.is_symlink():
        st = os.lstat(os.fspath(target))
        if stat.S_ISLNK(st.st_mode):
            raise PermissionError(f"symlink_target_refused:{target}")
    return target


def read_password_file(path: Path) -> str:
    """Read an MQTT password from a 0600 regular file via single O_NOFOLLOW open."""
    fd, _ = _open_safe_regular_file_fd(path, mode_mask_reject=0o077)
    try:
        raw = os.read(fd, 4096)
    finally:
        os.close(fd)
    return raw.decode("utf-8", errors="strict").rstrip("\r\n")


# ---------------------------------------------------------------------------
# Minimal MQTT 3.1.1 Wire Framing (Pure Stdlib, Buffered Partial-Read Safe)
# ---------------------------------------------------------------------------


def _encode_remaining_length(length: int) -> bytes:
    if length < 0 or length > 268_435_455:
        raise ValueError(f"invalid_mqtt_remaining_length:{length}")
    out = bytearray()
    while True:
        encoded = length % 128
        length //= 128
        if length > 0:
            encoded |= 0x80
        out.append(encoded)
        if length == 0:
            break
    return bytes(out)


def _encode_utf8(text: str) -> bytes:
    raw = text.encode("utf-8")
    if len(raw) > 65535:
        raise ValueError("mqtt_utf8_string_too_long")
    return struct.pack("!H", len(raw)) + raw


def _recv_exact(sock: socket.socket, count: int) -> bytes:
    if count == 0:
        return b""
    if count < 0:
        raise ValueError(f"negative_recv_count:{count}")
    buf = bytearray()
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            raise EOFError("mqtt_socket_eof")
        buf.extend(chunk)
    return bytes(buf)


def _read_remaining_length(sock: socket.socket) -> int:
    multiplier = 1
    value = 0
    for _ in range(4):
        byte = _recv_exact(sock, 1)[0]
        if multiplier > 1 and byte == 0:
            raise MqttProtocolError("non_minimal_remaining_length")
        value += (byte & 0x7F) * multiplier
        if value > MAX_MQTT_FRAME_BYTES:
            raise MqttProtocolError(f"oversized_mqtt_frame:{value}")
        if (byte & 0x80) == 0:
            return value
        multiplier *= 128
    raise MqttProtocolError("malformed_remaining_length")


def try_pop_mqtt_packet(rx_buf: bytearray) -> tuple[int, bytes] | None:
    """Parse and pop one complete MQTT packet from `rx_buf`, or return None if incomplete."""
    if len(rx_buf) < 2:
        return None
    header = rx_buf[0]
    multiplier = 1
    rem_len = 0
    idx = 1
    while True:
        if idx >= len(rx_buf):
            return None
        if idx > 4:
            raise MqttProtocolError("malformed_remaining_length")
        byte = rx_buf[idx]
        idx += 1
        if multiplier > 1 and byte == 0:
            raise MqttProtocolError("non_minimal_remaining_length")
        rem_len += (byte & 0x7F) * multiplier
        if rem_len > MAX_MQTT_FRAME_BYTES:
            raise MqttProtocolError(f"oversized_mqtt_frame:{rem_len}")
        if (byte & 0x80) == 0:
            break
        multiplier *= 128
    total_len = idx + rem_len
    if len(rx_buf) < total_len:
        return None
    body = bytes(rx_buf[idx:total_len])
    del rx_buf[:total_len]
    return header, body


def recv_mqtt_packet_buffered(sock: socket.socket, rx_buf: bytearray) -> tuple[int, bytes]:
    """Read into persistent `rx_buf` until one complete MQTT frame arrives.

    Preserves partial frames cleanly across `socket.timeout` without stream desync.
    """
    while True:
        pkt = try_pop_mqtt_packet(rx_buf)
        if pkt is not None:
            return pkt
        chunk = sock.recv(4096)
        if not chunk:
            raise EOFError("mqtt_socket_eof")
        rx_buf.extend(chunk)


def recv_mqtt_packet(sock: socket.socket) -> tuple[int, bytes]:
    """Read one bounded MQTT packet (fixed header byte, body bytes)."""
    header = _recv_exact(sock, 1)[0]
    rem_len = _read_remaining_length(sock)
    body = _recv_exact(sock, rem_len)
    return header, body


def build_mqtt_connect_packet(
    client_id: str,
    *,
    username: str = "",
    password: str = "",
    keepalive: int = DEFAULT_KEEPALIVE,
) -> bytes:
    if not client_id or not client_id.strip():
        raise ValueError("client_id_required")
    if password and not username:
        raise ValueError("MQTT-3.1.2-22: password flag requires username")
    if not (1 <= int(keepalive) <= 65535):
        raise ValueError(f"invalid_keepalive:{keepalive}")

    flags = 0x02  # Clean Session
    payload = _encode_utf8(client_id)
    if username:
        flags |= 0x80
        payload += _encode_utf8(username)
    if password:
        flags |= 0x40
        payload += _encode_utf8(password)
    var_header = _encode_utf8("MQTT") + bytes([0x04, flags]) + struct.pack("!H", int(keepalive))
    body = var_header + payload
    return b"\x10" + _encode_remaining_length(len(body)) + body


def build_mqtt_subscribe_packet(
    packet_id: int,
    topics: tuple[str, ...] = SUBSCRIBED_TOPICS,
) -> bytes:
    if not (1 <= int(packet_id) <= 65535):
        raise ValueError(f"invalid_packet_id:{packet_id}")
    if not topics:
        raise ValueError("subscribe_topics_required")
    payload = bytearray()
    for topic in topics:
        payload.extend(_encode_utf8(topic))
        payload.append(0x00)  # QoS 0
    body = struct.pack("!H", int(packet_id)) + bytes(payload)
    # [MQTT-3.8.1-1] SUBSCRIBE fixed header must have bits 3..0 == 0010 -> 0x82
    return b"\x82" + _encode_remaining_length(len(body)) + body


def build_mqtt_pingreq_packet() -> bytes:
    return b"\xc0\x00"


def build_mqtt_puback_packet(packet_id: int) -> bytes:
    if not (1 <= int(packet_id) <= 65535):
        raise ValueError(f"invalid_packet_id:{packet_id}")
    return struct.pack("!BBH", 0x40, 0x02, int(packet_id))


def build_mqtt_disconnect_packet() -> bytes:
    return b"\xe0\x00"


def parse_mqtt_publish_frame(header_byte: int, body: bytes) -> tuple[str, bytes, int | None, int]:
    """Decode MQTT 3.1.1 PUBLISH body -> (topic, payload, packet_id, qos)."""
    packet_type = (header_byte >> 4) & 0x0F
    if packet_type != 3:
        raise MqttProtocolError(f"expected_publish_got_type:{packet_type}")
    qos = (header_byte >> 1) & 0x03
    if qos in (2, 3):
        raise MqttProtocolError(f"unsupported_or_invalid_qos:{qos}")
    if len(body) < 2:
        raise MqttProtocolError("truncated_publish_topic_length")
    topic_len = struct.unpack("!H", body[:2])[0]
    if len(body) < 2 + topic_len:
        raise MqttProtocolError("truncated_publish_topic")
    try:
        topic = body[2 : 2 + topic_len].decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise MqttProtocolError("invalid_utf8_topic") from exc
    if not topic:
        raise MqttProtocolError("empty_publish_topic")

    offset = 2 + topic_len
    packet_id: int | None = None
    if qos > 0:
        if len(body) < offset + 2:
            raise MqttProtocolError("truncated_publish_packet_id")
        packet_id = struct.unpack("!H", body[offset : offset + 2])[0]
        if packet_id == 0:
            raise MqttProtocolError("zero_packet_id_for_qos_gt_0")
        offset += 2

    payload = body[offset:]
    if len(payload) > MAX_MQTT_PAYLOAD_BYTES:
        raise MqttProtocolError(f"oversized_mqtt_payload:{len(payload)}")
    return topic, payload, packet_id, qos


# ---------------------------------------------------------------------------
# Strict JSON Parsing & Raw-to-Canonical Event Adaptation
# ---------------------------------------------------------------------------


def _reject_nonfinite(token: str) -> NoReturn:
    raise ValueError(f"non_finite_json_constant:{token}")


def _assert_finite_floats(obj: Any) -> None:
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"non_finite_float:{obj!r}")
    elif isinstance(obj, dict):
        for v in obj.values():
            _assert_finite_floats(v)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _assert_finite_floats(item)


def parse_json_object(raw_bytes: bytes) -> dict[str, Any]:
    if len(raw_bytes) > MAX_MQTT_PAYLOAD_BYTES:
        raise ValueError(f"oversized_json_payload:{len(raw_bytes)}")
    text = raw_bytes.decode("utf-8", errors="strict")
    parsed = json.loads(text, parse_constant=_reject_nonfinite)
    if not isinstance(parsed, dict):
        raise ValueError("json_payload_must_be_object")
    _assert_finite_floats(parsed)
    return parsed


def _epoch_to_utc_iso(value: Any) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        val = float(value)
    except OverflowError:
        return None
    if not math.isfinite(val) or val <= 0:
        return None
    try:
        return datetime.fromtimestamp(val, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return None


def _parse_rfc3339_dt(ts: Any) -> datetime | None:
    if not isinstance(ts, str) or not ts.strip():
        return None
    norm = ts.strip()
    if norm.endswith("Z"):
        norm = norm[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(norm)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt


def _event_local_day_key(emitted_at_utc: str) -> str:
    """Bucket an event timestamp into a YYYY-MM-DD calendar day matching Day Atlas."""
    dt = _parse_rfc3339_dt(emitted_at_utc)
    if dt is None:
        raise EventContractError(f"invalid_rfc3339_timestamp:{emitted_at_utc!r}")
    return dt.astimezone(DAY_TZ).strftime("%Y-%m-%d")


def _normalize_raw_p2s(raw_obj: dict[str, Any]) -> dict[str, Any]:
    """Normalize raw P2S JSON while preserving incoming telemetry_stale & stale_seconds."""
    state_raw = str(raw_obj.get("state", "unavailable")).strip()
    state_norm = _P2S_STATE_ALIASES.get(
        state_raw.lower(),
        "unavailable" if not state_raw else state_raw.upper(),
    )
    available = (
        bool(raw_obj["available"])
        if "available" in raw_obj
        else (state_norm != "unavailable")
    )

    def _safe_int(key: str) -> int:
        val = raw_obj.get(key, 0)
        if isinstance(val, bool):
            raise EventContractError(f"p2s_bool_not_allowed:{key}")
        return int(val or 0)

    def _safe_float(key: str) -> float:
        val = raw_obj.get(key, 0.0)
        if isinstance(val, bool):
            raise EventContractError(f"p2s_bool_not_allowed:{key}")
        try:
            num = float(val or 0.0)
        except OverflowError as exc:
            raise EventContractError(f"p2s_overflow:{key}") from exc
        if not math.isfinite(num):
            raise EventContractError(f"p2s_nonfinite:{key}")
        return num

    return {
        "ts": str(raw_obj.get("ts", "")),
        "state": state_norm,
        "available": available,
        "progress": _safe_int("progress"),
        "layer": _safe_int("layer"),
        "total_layers": _safe_int("total_layers"),
        "nozzle_temp": _safe_float("nozzle_temp"),
        "nozzle_target": _safe_float("nozzle_target"),
        "bed_temp": _safe_float("bed_temp"),
        "bed_target": _safe_float("bed_target"),
        "filename": str(raw_obj.get("filename", "")),
        "fan_speed": _safe_int("fan_speed"),
        "stale_seconds": max(0, _safe_int("stale_seconds")),
        "telemetry_stale": bool(raw_obj.get("telemetry_stale", False)),
    }


def _normalize_camera_key(camera: str) -> str:
    return camera.strip().lower().replace("-", "_")[:MAX_KEY_LEN]


def _resolve_camera_nomen(camera: str, id_map: CanonicalIdMap | None) -> str | None:
    if id_map is None or not camera:
        return None
    norm = _normalize_camera_key(camera)
    for candidate in (f"camera.{norm}", f"camera.{camera.strip()}"):
        entry = id_map.by_ha_entity(candidate)
        if entry is not None and entry.get("nomen_coordinate"):
            return str(entry["nomen_coordinate"])
    return None


def adapt_mqtt_message(
    topic: str,
    raw_obj: dict[str, Any],
    *,
    id_map: CanonicalIdMap | None = None,
    emitted_at_utc: str | None = None,
) -> dict[str, Any]:
    """Adapt a raw or canonical MQTT JSON object into a validated `home.event.v1` envelope."""
    if not isinstance(raw_obj, dict):
        raise EventContractError("mqtt_payload_must_be_object")
    _assert_finite_floats(raw_obj)

    # Canonical `home.event.v1` pass-through (also handles HA templates missing `event_id`).
    if raw_obj.get("schema") == "home.event.v1":
        declared_topic = str(raw_obj.get("topic", ""))
        expected_topics = {topic}
        if topic == "frigate/events":
            expected_topics.add("vigil/frigate/event")
        if declared_topic not in expected_topics:
            raise EventContractError(f"topic_spoof_mismatch:{topic}!={declared_topic}")
        if raw_obj.get("event_id"):
            return validate_home_event(raw_obj)
        declared_kind = raw_obj.get("kind")
        if declared_kind is not None and declared_kind != TOPIC_TO_KIND.get(declared_topic):
            raise EventContractError(f"topic_kind_mismatch:{declared_topic}!={declared_kind}")
        payload_obj = raw_obj.get("payload")
        if not isinstance(payload_obj, dict):
            raise EventContractError("payload_must_be_object")
        raw_ts = raw_obj.get("emitted_at_utc")
        ts_clean = str(raw_ts).strip() if isinstance(raw_ts, str) and raw_ts.strip() else (emitted_at_utc or utc_now_iso())
        return make_home_event(
            topic=declared_topic,
            producer=str(raw_obj.get("producer") or "homeassistant.mqtt"),
            payload=payload_obj,
            privacy_class=str(raw_obj.get("privacy_class") or "internal"),
            nomen_coordinate=raw_obj.get("nomen_coordinate"),
            emitted_at_utc=ts_clean,
        )

    if topic in {"frigate/events", "vigil/frigate/event"}:
        ev_type = raw_obj.get("type")
        after = raw_obj.get("after")
        if ev_type not in {"new", "update", "end"} or not isinstance(after, dict):
            raise EventContractError("invalid_raw_frigate_event")
        camera = str(after.get("camera") or "").strip()
        label = str(after.get("label") or "").strip()
        if not camera or not label:
            raise EventContractError("frigate_camera_and_label_required")
        raw_score = after.get("top_score")
        if raw_score is None:
            raw_score = after.get("score", 0.0)
        if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
            raise EventContractError("invalid_frigate_score")
        try:
            score_f = float(raw_score)
        except OverflowError as exc:
            raise EventContractError("invalid_frigate_score_overflow") from exc
        zones_raw = after.get("current_zones")
        zone_str = ""
        if isinstance(zones_raw, list):
            zone_str = ",".join(str(z).strip() for z in zones_raw if str(z).strip())
        elif isinstance(zones_raw, str):
            zone_str = zones_raw.strip()
        ts = (
            emitted_at_utc
            or _epoch_to_utc_iso(after.get("frame_time"))
            or _epoch_to_utc_iso(after.get("start_time"))
            or utc_now_iso()
        )
        return build_frigate_event(
            camera=camera,
            label=label,
            event_type=str(ev_type),
            score=score_f,
            zone=zone_str,
            frigate_id=str(after.get("id") or ""),
            nomen_coordinate=_resolve_camera_nomen(camera, id_map),
            emitted_at_utc=ts,
        )

    if topic == "vigil/p2s/status":
        normalized = _normalize_raw_p2s(raw_obj)
        ts = emitted_at_utc or (
            str(raw_obj["ts"]).strip() if _parse_rfc3339_dt(raw_obj.get("ts")) is not None else utc_now_iso()
        )
        return build_p2s_status_event(normalized, emitted_at_utc=ts)

    if topic == "vigil/ha/mode":
        mode = str(raw_obj.get("mode") or raw_obj.get("state") or "").strip()
        if mode not in ALLOWED_HOUSE_MODES:
            raise EventContractError(f"invalid_house_mode:{mode!r}")
        return build_house_mode_event(
            mode=mode,
            previous_mode=str(raw_obj.get("previous_mode") or ""),
            trigger_source=str(raw_obj.get("trigger_source") or "mqtt"),
            emitted_at_utc=emitted_at_utc or utc_now_iso(),
        )

    if topic == "vigil/fault/event":
        component = str(raw_obj.get("component") or "").strip()
        coord = raw_obj.get("nomen_coordinate") or _resolve_camera_nomen(component, id_map)
        details = raw_obj.get("details") if isinstance(raw_obj.get("details"), dict) else None
        return build_fault_event(
            fault_code=str(raw_obj.get("fault_code") or "").strip(),
            severity=str(raw_obj.get("severity") or "").strip(),
            component=component,
            summary=str(raw_obj.get("summary") or "").strip(),
            nomen_coordinate=coord,
            details=details,
            emitted_at_utc=emitted_at_utc or utc_now_iso(),
        )

    if topic == "vigil/body/recovery_band":
        return build_recovery_band_event(
            band=str(raw_obj.get("band") or "").strip(),
            source_stale=bool(raw_obj.get("source_stale", False)),
            policy_version=str(raw_obj.get("policy_version") or "recovery-band-v1"),
            emitted_at_utc=emitted_at_utc or utc_now_iso(),
        )

    raise EventContractError(f"unknown_topic:{topic}")


# ---------------------------------------------------------------------------
# Routing to TMG, Spine, and Day Atlas Digest
# ---------------------------------------------------------------------------


def _empty_budget_summary(day_key: str) -> dict[str, Any]:
    return {
        "schema": "home.nudge_budget.v1",
        "day_key": day_key,
        "daily_cap": MAX_DAILY_NUDGES,
        "used_today": 0,
        "remaining": MAX_DAILY_NUDGES,
        "by_channel": {ch: 0 for ch in sorted(ALLOWED_CHANNELS)},
    }


def _bounded_cameras_fps(cameras: dict[str, float]) -> dict[str, float]:
    out: dict[str, float] = {}
    for key in sorted(cameras):
        clean = key.strip()[:MAX_KEY_LEN]
        if not clean:
            continue
        out[clean] = max(0.0, float(cameras[key]))
        if len(out) >= MAX_STATE_CAMERAS:
            break
    return out


def _bounded_fault_codes(faults: set[str]) -> list[str]:
    cleaned = sorted({f.strip()[:MAX_KEY_LEN] for f in faults if f.strip()})
    return cleaned[:MAX_STATE_FAULTS]


def route_home_event(
    event: dict[str, Any],
    *,
    state: CollectorState,
    id_map: CanonicalIdMap | None = None,
    tmg_dir: Path | None = None,
    digest_dir: Path | None = None,
    spine_script: Path = DEFAULT_SPINE_SCRIPT,
    spine_home: Path | None = None,
    spine_jsonl: Path | None = None,
    budget_db: Path | None = None,
    budget_ledger: NudgeBudgetLedger | None = None,
    submit_spine: bool = False,
) -> dict[str, Any]:
    """Validate and route one `home.event.v1` envelope across TMG, Spine, and Day Atlas."""
    ev = validate_home_event(event)
    day_key = _event_local_day_key(ev["emitted_at_utc"])
    if state.current_day_key and state.current_day_key != day_key:
        state.open_faults.clear()
    state.current_day_key = day_key

    receipt: dict[str, Any] = {
        "event_id": ev["event_id"],
        "kind": ev["kind"],
        "tmg_written": False,
        "spine_emitted": [],
        "digest_path": None,
    }

    # (a) Temporal Memory Graph bundle
    if tmg_dir is not None:
        safe_tmg = _assert_safe_dir_or_file(tmg_dir)
        write_temporal_bundle([ev], safe_tmg, id_map=id_map)
        receipt["tmg_written"] = True

    # Update live state from event
    kind = ev["kind"]
    payload = ev["payload"]
    synthetic_faults: list[dict[str, Any]] = []

    if kind == "ha.house_mode":
        state.house_mode = str(payload["mode"])
    elif kind == "p2s.status":
        p2s_st = str(payload["state"])
        state.p2s_state = p2s_st if p2s_st in ALLOWED_P2S_DIGEST_STATES else "unavailable"
        if payload.get("telemetry_stale") is True:
            stale_s = int(payload.get("stale_seconds") or 0)
            stale_fault = build_fault_event(
                fault_code="p2s_telemetry_stale",
                severity="S1",
                component="bambu_p2s",
                summary=f"Bambu P2S telemetry stale ({stale_s}s) while {p2s_st}",
                nomen_coordinate="home.office.bambu_p2s",
                details={"stale_seconds": stale_s, "source_event_id": ev["event_id"]},
                emitted_at_utc=ev["emitted_at_utc"],
            )
            synthetic_faults.append(stale_fault)
            state.open_faults.add("p2s_telemetry_stale")
        else:
            state.open_faults.discard("p2s_telemetry_stale")
    elif kind == "frigate.event":
        # Real per-camera FPS comes from `frigate/stats` or explicit `camera_zero_fps` faults,
        # never fabricated from detection events.
        pass
    elif kind == "home.fault":
        code = str(payload["fault_code"]).strip()[:MAX_KEY_LEN]
        comp = str(payload["component"]).strip()
        if code and len(state.open_faults) < MAX_STATE_FAULTS:
            state.open_faults.add(code)
        if code == "camera_zero_fps":
            cam_key = _normalize_camera_key(comp)
            if cam_key and "." not in cam_key and (
                len(state.cameras_fps) < MAX_STATE_CAMERAS or cam_key in state.cameras_fps
            ):
                state.cameras_fps[cam_key] = 0.0
        elif code == "ha_unavailable_spike":
            details = payload.get("details") if isinstance(payload.get("details"), dict) else {}
            cnt = details.get("unavailable_entities")
            if isinstance(cnt, int) and not isinstance(cnt, bool) and cnt >= 0:
                state.unavailable_entities = cnt

    # (b) Spine fault emitter
    faults_to_emit: list[dict[str, Any]] = []
    if kind == "home.fault":
        faults_to_emit.append(ev)
    for sf in synthetic_faults:
        if tmg_dir is not None:
            safe_tmg = _assert_safe_dir_or_file(tmg_dir)
            write_temporal_bundle([sf], safe_tmg, id_map=id_map)
        faults_to_emit.append(sf)

    for fault_ev in faults_to_emit:
        spine_res = emit_fault_to_spine(
            fault_ev,
            id_map=id_map,
            spine_script=spine_script,
            spine_home=spine_home,
            jsonl_out=spine_jsonl,
            submit=submit_spine,
        )
        state.faults_emitted += 1
        receipt["spine_emitted"].append(
            {
                "key": spine_res["finding"]["key"],
                "severity": spine_res["finding"]["severity"],
                "submitted": spine_res["submitted"],
                "deduplicated": spine_res.get("deduplicated", False),
                "jsonl_path": spine_res["jsonl_path"],
            }
        )

    # (c) Day Atlas home-health daily JSON digest
    if digest_dir is not None:
        safe_digest_dir = _assert_safe_dir_or_file(digest_dir)
        if budget_ledger is not None:
            budget_summary = budget_ledger.summary(day_key)
        elif budget_db is not None:
            safe_db = _assert_safe_dir_or_file(budget_db)
            tmp_ledger = NudgeBudgetLedger(safe_db)
            try:
                budget_summary = tmp_ledger.summary(day_key)
            finally:
                tmp_ledger.close()
        else:
            budget_summary = _empty_budget_summary(day_key)
        written = write_day_atlas_home_digest(
            safe_digest_dir / f"{day_key}.json",
            day_key=day_key,
            house_mode=state.house_mode,
            cameras_fps=_bounded_cameras_fps(state.cameras_fps),
            p2s_state=state.p2s_state,
            unavailable_entities=state.unavailable_entities,
            open_faults=_bounded_fault_codes(state.open_faults),
            budget_summary=budget_summary,
        )
        state.digests_written += 1
        receipt["digest_path"] = os.fspath(written)

    state.valid += 1
    return receipt


# ---------------------------------------------------------------------------
# Offline Replay & Live MQTT Collector Loop
# ---------------------------------------------------------------------------


def _flush_day_atlas_digest(
    *,
    day_key: str,
    state: CollectorState,
    digest_dir: Path | None,
    budget_ledger: NudgeBudgetLedger | None = None,
    budget_db: Path | None = None,
) -> Path | None:
    """Atomically write the Day Atlas daily home-health digest when `digest_dir` is configured."""
    if digest_dir is None:
        return None
    safe_digest_dir = _assert_safe_dir_or_file(digest_dir)
    if budget_ledger is not None:
        budget_summary = budget_ledger.summary(day_key)
    elif budget_db is not None:
        safe_db = _assert_safe_dir_or_file(budget_db)
        tmp_ledger = NudgeBudgetLedger(safe_db)
        try:
            budget_summary = tmp_ledger.summary(day_key)
        finally:
            tmp_ledger.close()
    else:
        budget_summary = _empty_budget_summary(day_key)
    written = write_day_atlas_home_digest(
        safe_digest_dir / f"{day_key}.json",
        day_key=day_key,
        house_mode=state.house_mode,
        cameras_fps=_bounded_cameras_fps(state.cameras_fps),
        p2s_state=state.p2s_state,
        unavailable_entities=state.unavailable_entities,
        open_faults=_bounded_fault_codes(state.open_faults),
        budget_summary=budget_summary,
    )
    state.digests_written += 1
    return written


def apply_frigate_stats(
    raw_obj: dict[str, Any],
    *,
    state: CollectorState,
    digest_dir: Path | None = None,
    budget_ledger: NudgeBudgetLedger | None = None,
    budget_db: Path | None = None,
    emitted_at_utc: str | None = None,
) -> dict[str, float]:
    """Extract real measured per-camera FPS from `frigate/stats` and flush Day Atlas digest."""
    _assert_finite_floats(raw_obj)
    cameras = raw_obj.get("cameras")
    if not isinstance(cameras, dict):
        raise EventContractError("invalid_frigate_stats_cameras")
    updated: dict[str, float] = {}
    for raw_cam, info in sorted(cameras.items()):
        if not isinstance(info, dict):
            continue
        cam = _normalize_camera_key(str(raw_cam))
        if not cam or (len(state.cameras_fps) >= MAX_STATE_CAMERAS and cam not in state.cameras_fps):
            continue
        raw_fps = info.get("camera_fps")
        if raw_fps is None:
            raw_fps = info.get("fps")
        if raw_fps is None or isinstance(raw_fps, bool) or not isinstance(raw_fps, (int, float)):
            continue
        fps = float(raw_fps)
        if math.isfinite(fps) and fps >= 0.0:
            state.cameras_fps[cam] = fps
            updated[cam] = fps
    if updated and digest_dir is not None:
        ts_val = emitted_at_utc or utc_now_iso()
        day_key = _event_local_day_key(ts_val)
        _flush_day_atlas_digest(
            day_key=day_key,
            state=state,
            digest_dir=digest_dir,
            budget_ledger=budget_ledger,
            budget_db=budget_db,
        )
    return updated


def _iter_bounded_lines(fh: Any, max_bytes: int):
    """Yield `(lineno, raw_line_or_None_if_oversized)` without buffering huge lines into RAM."""
    lineno = 0
    while True:
        chunk = fh.readline(max_bytes + 2)
        if not chunk:
            break
        lineno += 1
        if len(chunk) > max_bytes and not chunk.endswith(b"\n"):
            # Drain remainder of the oversized line in fixed chunks without retaining it.
            while True:
                drain = fh.readline(65536)
                if not drain or drain.endswith(b"\n"):
                    break
            yield lineno, None
            continue
        if len(chunk.strip()) > max_bytes:
            yield lineno, None
            continue
        yield lineno, chunk


def replay_jsonl(
    jsonl_path: Path,
    *,
    state: CollectorState | None = None,
    id_map: CanonicalIdMap | None = None,
    tmg_dir: Path | None = None,
    digest_dir: Path | None = None,
    spine_script: Path = DEFAULT_SPINE_SCRIPT,
    spine_home: Path | None = None,
    spine_jsonl: Path | None = None,
    budget_db: Path | None = None,
    submit_spine: bool = False,
    max_events: int | None = None,
) -> dict[str, Any]:
    """Replay MQTT wrapper or canonical `home.event.v1` JSONL lines offline."""
    fd, _ = _open_safe_regular_file_fd(jsonl_path)
    st_obj = state if state is not None else CollectorState()
    errors: list[dict[str, Any]] = []
    ledger: NudgeBudgetLedger | None = None
    if budget_db is not None:
        ledger = NudgeBudgetLedger(_assert_safe_dir_or_file(budget_db))

    try:
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            for lineno, raw_line in _iter_bounded_lines(fh, MAX_REPLAY_LINE_BYTES):
                if max_events is not None and st_obj.processed >= max_events:
                    break
                if raw_line is None:
                    st_obj.processed += 1
                    st_obj.rejected += 1
                    errors.append({"line": lineno, "error": "oversized_replay_line"})
                    continue
                stripped = raw_line.strip()
                if not stripped:
                    continue
                st_obj.processed += 1
                try:
                    obj = parse_json_object(stripped)
                    if obj.get("topic") == "frigate/stats" and isinstance(obj.get("payload"), dict):
                        apply_frigate_stats(
                            obj["payload"],
                            state=st_obj,
                            digest_dir=digest_dir,
                            budget_ledger=ledger,
                            emitted_at_utc=obj.get("emitted_at_utc"),
                        )
                        st_obj.valid += 1
                        continue
                    if obj.get("schema") == "home.event.v1":
                        topic = str(obj.get("topic") or "")
                        ev = adapt_mqtt_message(topic, obj, id_map=id_map)
                    elif "topic" in obj and isinstance(obj.get("payload"), dict):
                        topic = str(obj["topic"])
                        ev = adapt_mqtt_message(
                            topic,
                            obj["payload"],
                            id_map=id_map,
                            emitted_at_utc=obj.get("emitted_at_utc"),
                        )
                    else:
                        raise EventContractError("replay_line_missing_topic_or_schema")

                    route_home_event(
                        ev,
                        state=st_obj,
                        id_map=id_map,
                        tmg_dir=tmg_dir,
                        digest_dir=digest_dir,
                        spine_script=spine_script,
                        spine_home=spine_home,
                        spine_jsonl=spine_jsonl,
                        budget_ledger=ledger,
                        submit_spine=submit_spine,
                    )
                except (
                    EventContractError,
                    ValueError,
                    UnicodeDecodeError,
                    subprocess.SubprocessError,
                ) as exc:
                    st_obj.rejected += 1
                    errors.append({"line": lineno, "error": str(exc)})
                    print(
                        json.dumps({"level": "warn", "line": lineno, "error": str(exc)}),
                        file=sys.stderr,
                    )
    finally:
        if fd >= 0:
            os.close(fd)
        if ledger is not None:
            ledger.close()

    return {
        "processed": st_obj.processed,
        "valid": st_obj.valid,
        "rejected": st_obj.rejected,
        "faults_emitted": st_obj.faults_emitted,
        "digests_written": st_obj.digests_written,
        "open_faults": _bounded_fault_codes(st_obj.open_faults),
        "errors": errors,
    }


def run_mqtt_collector(
    *,
    host: str,
    port: int = 1883,
    client_id: str = "sovereign-home-collector",
    username: str = "",
    password: str = "",
    keepalive: int = DEFAULT_KEEPALIVE,
    topics: tuple[str, ...] = SUBSCRIBED_TOPICS,
    state: CollectorState | None = None,
    id_map: CanonicalIdMap | None = None,
    tmg_dir: Path | None = None,
    digest_dir: Path | None = None,
    spine_script: Path = DEFAULT_SPINE_SCRIPT,
    spine_home: Path | None = None,
    spine_jsonl: Path | None = None,
    budget_db: Path | None = None,
    submit_spine: bool = False,
    max_events: int | None = None,
    max_reconnects: int | None = None,
) -> dict[str, Any]:
    """Connect to loopback/Tailscale Mosquitto, subscribe, and route events until stopped."""
    safe_host = validate_broker_host(host)
    st_obj = state if state is not None else CollectorState()
    stop_requested = False

    def _handle_signal(_signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True

    old_int = signal.getsignal(signal.SIGINT)
    old_term = signal.getsignal(signal.SIGTERM)
    try:
        signal.signal(signal.SIGINT, _handle_signal)
        signal.signal(signal.SIGTERM, _handle_signal)
    except ValueError:
        old_int = None
        old_term = None

    ledger: NudgeBudgetLedger | None = None
    if budget_db is not None:
        ledger = NudgeBudgetLedger(_assert_safe_dir_or_file(budget_db))

    backoff_s = INITIAL_BACKOFF_S
    attempts = 0
    packet_id_counter = 1

    try:
        while not stop_requested:
            if max_events is not None and st_obj.processed >= max_events:
                break
            if max_reconnects is not None and attempts > max_reconnects:
                break
            attempts += 1
            sock: socket.socket | None = None
            rx_buf = bytearray()
            try:
                sock = socket.create_connection((safe_host, int(port)), timeout=5.0)
                poll_timeout = min(5.0, max(0.5, float(keepalive) * 0.5))
                sock.settimeout(poll_timeout)

                sock.sendall(
                    build_mqtt_connect_packet(
                        client_id,
                        username=username,
                        password=password,
                        keepalive=keepalive,
                    )
                )
                hdr, body = recv_mqtt_packet_buffered(sock, rx_buf)
                if hdr != 0x20 or len(body) != 2 or (body[0] & 0xFE) != 0 or body[1] != 0x00:
                    rc_val = body[1] if len(body) >= 2 else -1
                    raise MqttProtocolError(f"mqtt_connack_rejected:rc={rc_val}")

                sub_pid = packet_id_counter
                packet_id_counter = (packet_id_counter % 65535) + 1
                sock.sendall(build_mqtt_subscribe_packet(sub_pid, topics=topics))
                sub_hdr, sub_body = recv_mqtt_packet_buffered(sock, rx_buf)
                if (
                    sub_hdr != 0x90
                    or len(sub_body) != 2 + len(topics)
                    or struct.unpack("!H", sub_body[:2])[0] != sub_pid
                ):
                    raise MqttProtocolError("mqtt_suback_invalid")
                if any(b not in (0x00, 0x01, 0x02) for b in sub_body[2:]):
                    raise MqttProtocolError("mqtt_subscribe_denied")

                backoff_s = INITIAL_BACKOFF_S
                last_tx = time.monotonic()
                ping_sent_at: float | None = None

                while not stop_requested:
                    if max_events is not None and st_obj.processed >= max_events:
                        break
                    now_m = time.monotonic()
                    if ping_sent_at is not None and (now_m - ping_sent_at) > float(keepalive) * 0.75:
                        raise MqttProtocolError("mqtt_pingresp_timeout")
                    if ping_sent_at is None and (now_m - last_tx) >= float(keepalive) * 0.75:
                        sock.sendall(build_mqtt_pingreq_packet())
                        last_tx = now_m
                        ping_sent_at = now_m

                    try:
                        pkt_hdr, pkt_body = recv_mqtt_packet_buffered(sock, rx_buf)
                    except socket.timeout:
                        continue

                    pkt_type = (pkt_hdr >> 4) & 0x0F
                    if pkt_type == 13:  # PINGRESP
                        ping_sent_at = None
                        continue
                    if pkt_type != 3:
                        continue

                    pub_topic, pub_payload, pub_pid, pub_qos = parse_mqtt_publish_frame(
                        pkt_hdr, pkt_body
                    )
                    if pub_qos == 1 and pub_pid is not None:
                        sock.sendall(build_mqtt_puback_packet(pub_pid))
                        last_tx = time.monotonic()

                    st_obj.processed += 1
                    try:
                        raw_obj = parse_json_object(pub_payload)
                        if pub_topic == "frigate/stats":
                            apply_frigate_stats(
                                raw_obj,
                                state=st_obj,
                                digest_dir=digest_dir,
                                budget_ledger=ledger,
                            )
                            st_obj.valid += 1
                            continue
                        ev = adapt_mqtt_message(pub_topic, raw_obj, id_map=id_map)
                        route_home_event(
                            ev,
                            state=st_obj,
                            id_map=id_map,
                            tmg_dir=tmg_dir,
                            digest_dir=digest_dir,
                            spine_script=spine_script,
                            spine_home=spine_home,
                            spine_jsonl=spine_jsonl,
                            budget_ledger=ledger,
                            submit_spine=submit_spine,
                        )
                    except (
                        EventContractError,
                        ValueError,
                        UnicodeDecodeError,
                        subprocess.SubprocessError,
                        PermissionError,
                    ) as exc:
                        st_obj.rejected += 1
                        print(
                            json.dumps(
                                {"level": "warn", "topic": pub_topic, "error": str(exc)}
                            ),
                            file=sys.stderr,
                        )

                try:
                    sock.sendall(build_mqtt_disconnect_packet())
                except OSError:
                    pass
                break
            except (OSError, EOFError, MqttProtocolError) as exc:
                print(
                    json.dumps(
                        {"level": "warn", "event": "mqtt_reconnect", "error": str(exc), "backoff_s": backoff_s}
                    ),
                    file=sys.stderr,
                )
                if max_reconnects is not None and attempts > max_reconnects:
                    break
                if not stop_requested:
                    time.sleep(min(backoff_s, MAX_BACKOFF_S))
                    backoff_s = min(backoff_s * 2.0, MAX_BACKOFF_S)
            finally:
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
    finally:
        if ledger is not None:
            ledger.close()
        if old_int is not None:
            signal.signal(signal.SIGINT, old_int)
        if old_term is not None:
            signal.signal(signal.SIGTERM, old_term)

    return {
        "processed": st_obj.processed,
        "valid": st_obj.valid,
        "rejected": st_obj.rejected,
        "faults_emitted": st_obj.faults_emitted,
        "digests_written": st_obj.digests_written,
        "open_faults": _bounded_fault_codes(st_obj.open_faults),
    }


def _resolve_credentials(args: argparse.Namespace) -> tuple[str, str]:
    username = (
        os.environ.get(args.username_env, "").strip()
        or os.environ.get("P2S_MQTT_USER", "").strip()
    )
    password = ""
    if args.password_file is not None:
        password = read_password_file(args.password_file)
    else:
        password = (
            os.environ.get(args.password_env, "").strip()
            or os.environ.get("FRIGATE_MQTT_PASSWORD", "").strip()
        )
    if password and not username:
        username = "frigate"
    return username, password


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Always-on stdlib MQTT collector for sovereign-home-starter"
    )
    parser.add_argument("--host", default="127.0.0.1", help="Loopback or Tailscale IPv4 broker host")
    parser.add_argument("--port", type=int, default=1883, help="Mosquitto TCP port")
    parser.add_argument("--client-id", default="sovereign-home-collector")
    parser.add_argument("--keepalive", type=int, default=DEFAULT_KEEPALIVE)
    parser.add_argument("--username-env", default="MQTT_USER")
    parser.add_argument("--password-env", default="MQTT_PASS")
    parser.add_argument("--password-file", type=Path, default=None, help="0600 file containing MQTT password")
    parser.add_argument("--tmg-dir", type=Path, default=None, help="Output directory for TMG v1.0 bundle")
    parser.add_argument("--digest-dir", type=Path, default=None, help="Output directory for day_atlas.home_health.v1 JSON")
    parser.add_argument("--budget-db", type=Path, default=None, help="Shared SQLite nudge budget DB")
    parser.add_argument("--spine-script", type=Path, default=DEFAULT_SPINE_SCRIPT)
    parser.add_argument("--spine-home", type=Path, default=None)
    parser.add_argument("--spine-jsonl", type=Path, default=None, help="Optional spine audit JSONL sink")
    parser.add_argument("--replay-jsonl", type=Path, default=None, help="Offline JSONL replay input file")
    parser.add_argument("--dry-run", action="store_true", help="Do not invoke spine.py add (default safe mode)")
    parser.add_argument("--submit-spine", action="store_true", help="Explicitly invoke spine.py add on faults")
    parser.add_argument("--max-events", type=int, default=None, help="Stop after processing N events")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.dry_run and args.submit_spine:
        raise SystemExit("cannot pass both --dry-run and --submit-spine")
    submit_spine = bool(args.submit_spine and not args.dry_run)
    id_map = CanonicalIdMap.load()

    if args.replay_jsonl is not None:
        summary = replay_jsonl(
            args.replay_jsonl,
            id_map=id_map,
            tmg_dir=args.tmg_dir,
            digest_dir=args.digest_dir,
            spine_script=args.spine_script,
            spine_home=args.spine_home,
            spine_jsonl=args.spine_jsonl,
            budget_db=args.budget_db,
            submit_spine=submit_spine,
            max_events=args.max_events,
        )
        print(json.dumps(summary, indent=2, sort_keys=True))
        return 0

    username, password = _resolve_credentials(args)
    summary = run_mqtt_collector(
        host=args.host,
        port=args.port,
        client_id=args.client_id,
        username=username,
        password=password,
        keepalive=args.keepalive,
        id_map=id_map,
        tmg_dir=args.tmg_dir,
        digest_dir=args.digest_dir,
        spine_script=args.spine_script,
        spine_home=args.spine_home,
        spine_jsonl=args.spine_jsonl,
        budget_db=args.budget_db,
        submit_spine=submit_spine,
        max_events=args.max_events,
    )
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
