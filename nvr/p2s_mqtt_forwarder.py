#!/usr/bin/env python3
"""Forward Bambu Lab P2S telemetry from /mnt/hdd/vigil/p2s-status.json to local Mosquitto.

Reads the atomic JSON written by live `vigil-p2s-mqtt.service` on home-hub (avoiding a
second MQTT connection to 192.0.2.15) and publishes retained updates to loopback Mosquitto
(`127.0.0.1:1883`, topic `vigil/p2s/status`) for Home Assistant (`packages/bambu_p2s.yaml`).

Pure Python 3 stdlib (implements minimal MQTT 3.1.1 CONNECT + PUBLISH + DISCONNECT over
loopback TCP, so zero pip installs are required on home-hub).
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import stat
import struct
import sys
import time
from pathlib import Path
from typing import Any

_ALLOWED_HOSTS = frozenset({"127.0.0.1", "::1"})


def _encode_remaining_length(length: int) -> bytes:
    out = bytearray()
    while True:
        digit = length % 128
        length //= 128
        if length > 0:
            digit |= 0x80
        out.append(digit)
        if length == 0:
            break
    return bytes(out)


def _encode_utf8(text: str) -> bytes:
    raw = text.encode("utf-8")
    return struct.pack("!H", len(raw)) + raw


def build_mqtt_connect_packet(
    client_id: str, username: str = "", password: str = "", keepalive: int = 30
) -> bytes:
    """Build a standard MQTT 3.1.1 CONNECT packet."""
    if password and not username:
        raise ValueError("MQTT 3.1.1 forbids Password Flag without User Name Flag")
    flags = 0x02  # Clean Session
    payload = _encode_utf8(client_id)
    if username:
        flags |= 0x80
        payload += _encode_utf8(username)
    if password:
        flags |= 0x40
        payload += _encode_utf8(password)
    var_header = _encode_utf8("MQTT") + bytes([0x04, flags]) + struct.pack("!H", keepalive)
    body = var_header + payload
    return bytes([0x10]) + _encode_remaining_length(len(body)) + body


def build_mqtt_publish_packet(topic: str, payload: bytes, *, retain: bool = True) -> bytes:
    """Build a QoS 0 MQTT 3.1.1 PUBLISH packet."""
    if not topic or not topic.strip() or "+" in topic or "#" in topic:
        raise ValueError("MQTT publish topic must be non-empty and free of wildcards (+/#)")
    header_byte = 0x31 if retain else 0x30
    body = _encode_utf8(topic) + payload
    return bytes([header_byte]) + _encode_remaining_length(len(body)) + body


def _recv_exact(sock: socket.socket, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


def publish_loopback_mqtt(
    *,
    host: str,
    port: int,
    topic: str,
    payload: bytes,
    username: str,
    password: str,
    client_id: str = "vigil-p2s-forwarder",
    timeout: float = 3.0,
) -> None:
    """Publish one retained QoS-0 message strictly to a loopback Mosquitto broker."""
    if host not in _ALLOWED_HOSTS:
        raise ValueError("non-loopback MQTT broker refused: bind 127.0.0.1 or ::1")
    connect_pkt = build_mqtt_connect_packet(client_id, username=username, password=password)
    publish_pkt = build_mqtt_publish_packet(topic, payload, retain=True)
    disconnect_pkt = b"\xe0\x00"

    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(connect_pkt)
        connack = _recv_exact(sock, 4)
        if len(connack) != 4 or connack[0] != 0x20 or connack[1] != 0x02 or connack[3] != 0x00:
            code = connack[3] if len(connack) == 4 else -1
            raise RuntimeError(f"MQTT CONNACK rejected (rc={code})")
        sock.sendall(publish_pkt)
        sock.sendall(disconnect_pkt)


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


def normalize_p2s_status(
    raw: dict[str, Any],
    *,
    file_mtime: float | None = None,
    now: float | None = None,
    stale_after_seconds: float = 90.0,
) -> dict[str, Any]:
    """Normalize p2s-status.json fields, measure freshness, and gate cooldown power-off."""
    state_raw = str(raw.get("state", "unavailable")).strip()
    state_norm = _P2S_STATE_ALIASES.get(
        state_raw.lower(),
        "unavailable" if not state_raw else state_raw.upper(),
    )
    available = (
        bool(raw["available"])
        if "available" in raw
        else (state_norm != "unavailable")
    )
    now_ts = time.time() if now is None else float(now)
    stale_seconds = max(0, int(now_ts - file_mtime)) if file_mtime is not None else 0
    fresh_enough = file_mtime is None or (now_ts - file_mtime) <= float(stale_after_seconds)
    telemetry_stale = (
        state_norm == "RUNNING"
        and not fresh_enough
    )

    raw_nozzle = raw.get("nozzle_temp")
    if isinstance(raw_nozzle, bool) or raw_nozzle is None:
        nozzle_temp = 0.0
        has_numeric_nozzle = False
    else:
        nozzle_temp = float(raw_nozzle)
        has_numeric_nozzle = True

    if "nozzle_temp_measured" in raw:
        nozzle_temp_measured = bool(raw["nozzle_temp_measured"]) and has_numeric_nozzle
    else:
        # Reject default-filled 0.0C readings from partial reports unless explicitly measured.
        nozzle_temp_measured = has_numeric_nozzle and nozzle_temp > 5.0

    progress = int(raw.get("progress", 0) or 0)
    if "print_completed" in raw:
        print_completed = bool(raw["print_completed"])
    else:
        print_completed = state_norm == "FINISH"

    cooldown_safe = (
        available
        and fresh_enough
        and not telemetry_stale
        and print_completed
        and state_norm in ("FINISH", "IDLE")
        and nozzle_temp_measured
        and 5.0 < nozzle_temp <= 50.0
    )
    return {
        "ts": str(raw.get("ts", "")),
        "state": state_norm,
        "available": available,
        "progress": progress,
        "layer": int(raw.get("layer", 0) or 0),
        "total_layers": int(raw.get("total_layers", 0) or 0),
        "nozzle_temp": nozzle_temp,
        "nozzle_temp_measured": nozzle_temp_measured,
        "nozzle_target": float(raw.get("nozzle_target", 0.0) or 0.0),
        "bed_temp": float(raw.get("bed_temp", 0.0) or 0.0),
        "bed_target": float(raw.get("bed_target", 0.0) or 0.0),
        "filename": str(raw.get("filename", "")),
        "fan_speed": int(raw.get("fan_speed", 0) or 0),
        "print_completed": print_completed,
        "stale_seconds": stale_seconds,
        "telemetry_stale": telemetry_stale,
        "cooldown_safe": cooldown_safe,
    }


def to_home_event(
    raw: dict[str, Any],
    *,
    file_mtime: float | None = None,
    now: float | None = None,
    stale_after_seconds: float = 90.0,
    emitted_at_utc: str | None = None,
) -> dict[str, Any]:
    """Wrap normalized Bambu P2S telemetry in the canonical `home.event.v1` envelope."""
    wires_dir = Path(__file__).resolve().parent.parent / "wires"
    if str(wires_dir) not in sys.path:
        sys.path.insert(0, str(wires_dir))
    from home_event_contract import build_p2s_status_event

    normalized = normalize_p2s_status(
        raw,
        file_mtime=file_mtime,
        now=now,
        stale_after_seconds=stale_after_seconds,
    )
    return build_p2s_status_event(normalized, emitted_at_utc=emitted_at_utc)


def forward_once(
    *,
    status_file: Path,
    host: str,
    port: int,
    topic: str,
    username: str,
    password: str,
    dry_run: bool = False,
    now: float | None = None,
    stale_after_seconds: float = 90.0,
) -> dict[str, Any]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(os.fspath(status_file), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("p2s status path must be a regular file")
        mtime = st.st_mtime
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            raw = json.loads(fh.read())
    finally:
        if fd >= 0:
            os.close(fd)
    if not isinstance(raw, dict):
        raise ValueError("p2s status JSON root must be an object")
    normalized = normalize_p2s_status(
        raw, file_mtime=mtime, now=now, stale_after_seconds=stale_after_seconds
    )
    encoded = json.dumps(normalized, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if not dry_run:
        publish_loopback_mqtt(
            host=host,
            port=port,
            topic=topic,
            payload=encoded,
            username=username,
            password=password,
        )
    return normalized


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Bridge Bambu P2S status JSON to local Mosquitto")
    parser.add_argument(
        "--status-file",
        type=Path,
        default=Path("/mnt/hdd/vigil/p2s-status.json"),
        help="Path to p2s-status.json written by vigil-p2s-mqtt.service",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Loopback Mosquitto host")
    parser.add_argument("--port", type=int, default=1883, help="Mosquitto port")
    parser.add_argument("--topic", default="vigil/p2s/status", help="MQTT publish topic")
    parser.add_argument("--interval", type=float, default=10.0, help="Poll interval seconds")
    parser.add_argument("--once", action="store_true", help="Publish once and exit")
    parser.add_argument("--dry-run", action="store_true", help="Parse and print without publishing")
    parser.add_argument(
        "--stale-seconds",
        type=float,
        default=90.0,
        help="Flag telemetry_stale=true if p2s-status.json stops updating mid-print",
    )
    args = parser.parse_args(argv)

    username = os.environ.get("P2S_MQTT_USER", "frigate")
    password = os.environ.get("P2S_MQTT_PASS", os.environ.get("FRIGATE_MQTT_PASSWORD", ""))

    last_mtime: float | None = None
    last_state = ""
    last_stale_sent = False
    last_cooldown_safe = False
    while True:
        try:
            if not args.status_file.exists():
                if args.once:
                    print(f"p2s_mqtt_forwarder error: missing {args.status_file}", file=sys.stderr)
                    return 1
            else:
                mtime = os.lstat(os.fspath(args.status_file)).st_mtime
                now_ts = time.time()
                running_went_stale = (
                    last_state == "RUNNING"
                    and (now_ts - mtime) > args.stale_seconds
                    and not last_stale_sent
                )
                cooldown_went_stale = (
                    last_cooldown_safe
                    and (now_ts - mtime) > args.stale_seconds
                )
                should_send = args.once or last_mtime != mtime or running_went_stale or cooldown_went_stale
                if should_send:
                    payload = forward_once(
                        status_file=args.status_file,
                        host=args.host,
                        port=args.port,
                        topic=args.topic,
                        username=username,
                        password=password,
                        dry_run=args.dry_run,
                        now=now_ts,
                        stale_after_seconds=args.stale_seconds,
                    )
                    last_mtime = mtime
                    last_state = str(payload.get("state", ""))
                    last_stale_sent = bool(payload.get("telemetry_stale", False))
                    last_cooldown_safe = bool(payload.get("cooldown_safe", False))
                    if args.dry_run:
                        print(json.dumps(payload, sort_keys=True))
        except Exception as exc:
            print(f"p2s_mqtt_forwarder error: {exc}", file=sys.stderr)
            if args.once:
                return 1
        if args.once:
            return 0
        time.sleep(max(1.0, args.interval))


if __name__ == "__main__":
    sys.exit(main())
