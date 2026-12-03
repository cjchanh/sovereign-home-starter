#!/usr/bin/env python3
"""Read-only Signal Check -> Buddy OS privacy filter -> local Mosquitto bridge.

Reads `body_state_lifeops.json` (produced by Signal Check's `body_state_to_lifeops.py`),
validates every record through `buddy_os/privacy_policy.py` (fail-closed on unknown or
missing privacy_class), and publishes ONLY a 3-state coarse recovery enum
(`GREEN` | `YELLOW` | `RED`) to Mosquitto (`vigil/body/recovery_band`).

Privacy guarantees:
- NEVER emits mission titles, raw Apple Health metrics, sleep durations, heart rates,
  medication names, or personal note text across the Mac -> Pi boundary.
- Maps `UNKNOWN` to `YELLOW` per Signal Check training contract.
- Refuses any MQTT broker outside loopback (`127.0.0.1`, `::1`) or Tailscale CGNAT
  (`100.64.0.0/10`), enforcing 0 cloud egress for `restricted` body signals.
"""

from __future__ import annotations

import argparse
import importlib.util
import ipaddress
import json
import os
import re
import socket
import stat
import struct
import sys
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "vigil.body.recovery_band/v1"
ALLOWED_BANDS = frozenset({"GREEN", "YELLOW", "RED"})
_BAND_TITLE_RE = re.compile(r"\bTraining band (GREEN|YELLOW|RED|UNKNOWN)\b")
_FALLBACK_PRIVACY_CLASSES = frozenset(
    {"internal", "private", "restricted", "food_media", "clinical_phi"}
)
_TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")


class PrivacyGateError(ValueError):
    """Raised when input fails Buddy OS privacy validation or egress checks."""


def _assert_safe_parent_chain(path: Path) -> None:
    abs_parent = Path(os.path.abspath(os.fspath(path.parent)))
    cur = Path(abs_parent.anchor)
    for part in abs_parent.parts[1:]:
        cur = cur / part
        try:
            pst = os.lstat(os.fspath(cur))
        except FileNotFoundError:
            break
        if stat.S_ISLNK(pst.st_mode) and pst.st_uid != 0:
            raise PrivacyGateError(f"unsafe_symlink_parent:{cur}")
        if pst.st_uid != 0 and (pst.st_mode & 0o022):
            raise PrivacyGateError(f"insecure_parent_permissions:{cur}")


def _load_buddy_privacy_module(buddy_repo: Path | None = None) -> Any | None:
    """Dynamically load buddy_os/privacy_policy.py when present on the host."""
    explicit = buddy_repo is not None
    candidates: list[Path] = []
    if buddy_repo is not None:
        candidates.append(buddy_repo / "buddy_os" / "privacy_policy.py")
    else:
        env_repo = os.environ.get("BUDDY_OS_REPO_PATH", "").strip()
        if env_repo:
            candidates.append(Path(env_repo) / "buddy_os" / "privacy_policy.py")
        sibling = Path(__file__).resolve().parent.parent.parent / "lifeops-policy-service"
        candidates.append(sibling / "buddy_os" / "privacy_policy.py")

    for mod_path in candidates:
        try:
            st = os.lstat(os.fspath(mod_path))
        except FileNotFoundError:
            if explicit:
                raise PrivacyGateError(f"explicit_privacy_policy_missing:{mod_path}")
            continue
        _assert_safe_parent_chain(mod_path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise PrivacyGateError(f"unsafe_privacy_policy_file:{mod_path}")
        if st.st_uid != os.getuid() or (st.st_mode & 0o022):
            raise PrivacyGateError(f"insecure_privacy_policy_permissions:{mod_path}")
        spec = importlib.util.spec_from_file_location("buddy_privacy_policy", mod_path)
        if spec and spec.loader:
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    return None


def _validate_records_privacy(records: list[dict[str, Any]], buddy_repo: Path | None = None) -> str:
    """Validate all input records fail-closed through buddy_os/privacy_policy.py."""
    mod = _load_buddy_privacy_module(buddy_repo)
    if mod is not None:
        # Adapt signal_id -> mission_id for buddy_os.privacy_policy.privacy_errors()
        adapted = [
            {
                "mission_id": str(r.get("signal_id", f"idx-{i}")),
                "privacy_class": r.get("privacy_class"),
            }
            for i, r in enumerate(records)
            if isinstance(r, dict)
        ]
        if len(adapted) != len(records):
            raise PrivacyGateError("records_must_be_objects")
        errs = mod.privacy_errors(adapted)
        if errs:
            raise PrivacyGateError(f"buddy_privacy_rejected:{','.join(errs)}")
        # Confirm restricted band signal stays blocked from cloud egress.
        if mod.cloud_egress_allowed("restricted"):
            raise PrivacyGateError("privacy_policy_inconsistency:restricted_cloud_allowed")
        return str(getattr(mod, "POLICY_VERSION", "buddy.privacy-policy/v1"))

    # Standalone fail-closed fallback (same PRIVACY_CLASSES contract).
    for i, rec in enumerate(records):
        if not isinstance(rec, dict) or rec.get("privacy_class") not in _FALLBACK_PRIVACY_CLASSES:
            raise PrivacyGateError(f"UNKNOWN_PRIVACY_CLASS:idx-{i}")
    return "buddy.privacy-policy/v1-fallback"


def _validate_private_broker_host(host: str) -> str:
    """Allow strictly loopback (127.0.0.1/::1) or Tailscale CGNAT (100.64.0.0/10)."""
    try:
        addr = ipaddress.ip_address(host)
    except ValueError as exc:
        raise PrivacyGateError(f"broker_host_must_be_ip:{host}") from exc
    if addr.is_loopback:
        return host
    if isinstance(addr, ipaddress.IPv4Address) and addr in _TAILSCALE_NET:
        return host
    raise PrivacyGateError(f"broker_host_outside_loopback_or_tailnet:{host}")


def extract_coarse_recovery_band(
    lifeops_event: dict[str, Any],
    *,
    buddy_repo: Path | None = None,
) -> dict[str, Any]:
    """Filter a Signal Check lifeops event down to ONLY the 3-state coarse band enum."""
    if not isinstance(lifeops_event, dict):
        raise PrivacyGateError("lifeops_event_not_object")
    records = lifeops_event.get("records")
    if not isinstance(records, list) or not records:
        raise PrivacyGateError("lifeops_records_missing")

    policy_ver = _validate_records_privacy(records, buddy_repo=buddy_repo)

    band_record = next(
        (r for r in records if isinstance(r, dict) and r.get("signal_id") == "body-state-band"),
        None,
    )
    if band_record is None:
        raise PrivacyGateError("body_state_band_record_missing")

    title = str(band_record.get("title", ""))
    match = _BAND_TITLE_RE.search(title)
    if not match:
        raise PrivacyGateError("recovery_band_unparseable")
    raw_band = match.group(1)
    # Per Signal Check contract, UNKNOWN defaults to YELLOW training/recovery rules.
    coarse_band = "YELLOW" if raw_band == "UNKNOWN" else raw_band
    if coarse_band not in ALLOWED_BANDS:
        raise PrivacyGateError(f"invalid_coarse_band:{coarse_band}")

    source_stale = "(data stale)" in title.lower()

    # Minimized projection: strictly coarse enum + stale bool + policy version.
    # ZERO titles, ZERO health numbers, ZERO dates, ZERO personal strings.
    return {
        "schema": SCHEMA_VERSION,
        "band": coarse_band,
        "source_stale": source_stale,
        "policy_version": policy_ver,
    }


def extract_home_event(
    lifeops_event: dict[str, Any],
    *,
    buddy_repo: Path | None = None,
    emitted_at_utc: str | None = None,
) -> dict[str, Any]:
    """Filter a Signal Check lifeops event directly into a `home.event.v1` envelope."""
    wires_dir = Path(__file__).resolve().parent.parent / "wires"
    if str(wires_dir) not in sys.path:
        sys.path.insert(0, str(wires_dir))
    from home_event_contract import build_recovery_band_event

    coarse = extract_coarse_recovery_band(lifeops_event, buddy_repo=buddy_repo)
    return build_recovery_band_event(
        band=coarse["band"],
        source_stale=coarse["source_stale"],
        policy_version=coarse["policy_version"],
        emitted_at_utc=emitted_at_utc,
    )


def load_lifeops_event_readonly(path: Path) -> dict[str, Any]:
    """Read body_state_lifeops.json fail-closed via O_NOFOLLOW (zero TOCTOU)."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(os.fspath(path), flags)
    except OSError as exc:
        if os.path.islink(os.fspath(path)):
            raise PrivacyGateError("lifeops_symlink_refused") from exc
        raise PrivacyGateError(f"lifeops_open_failed:{exc.strerror}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PrivacyGateError("lifeops_not_regular_file")
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            return json.loads(fh.read())
    finally:
        if fd >= 0:
            os.close(fd)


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


def _recv_exact(sock: socket.socket, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


def publish_recovery_band(
    *,
    host: str,
    port: int,
    topic: str,
    payload: dict[str, Any],
    username: str,
    password: str,
    timeout: float = 3.0,
) -> None:
    """Publish retained coarse recovery band over loopback or Tailscale only."""
    safe_host = _validate_private_broker_host(host)
    if not topic or not topic.strip() or "+" in topic or "#" in topic:
        raise PrivacyGateError("invalid_mqtt_publish_topic")
    if password and not username:
        raise PrivacyGateError("mqtt_password_requires_username")
    if payload.get("band") not in ALLOWED_BANDS:
        raise PrivacyGateError("refusing_unvalidated_band_payload")
    # Enforce minimized schema keys and primitive value types before transmission.
    allowed_keys = {"schema", "band", "source_stale", "policy_version"}
    if not set(payload.keys()).issubset(allowed_keys):
        raise PrivacyGateError("payload_contains_non_minimized_keys")
    if not isinstance(payload.get("schema"), str) or not isinstance(payload.get("policy_version"), str):
        raise PrivacyGateError("payload_field_types_invalid")
    if not isinstance(payload.get("source_stale"), bool):
        raise PrivacyGateError("payload_source_stale_must_be_bool")

    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    flags = 0x02
    conn_payload = _encode_utf8("signal-check-band-bridge")
    if username:
        flags |= 0x80
        conn_payload += _encode_utf8(username)
    if password:
        flags |= 0x40
        conn_payload += _encode_utf8(password)
    var_header = _encode_utf8("MQTT") + bytes([0x04, flags]) + struct.pack("!H", 30)
    conn_body = var_header + conn_payload
    connect_pkt = bytes([0x10]) + _encode_remaining_length(len(conn_body)) + conn_body
    pub_body = _encode_utf8(topic) + encoded
    publish_pkt = bytes([0x31]) + _encode_remaining_length(len(pub_body)) + pub_body

    with socket.create_connection((safe_host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(connect_pkt)
        connack = _recv_exact(sock, 4)
        if len(connack) != 4 or connack[0] != 0x20 or connack[1] != 0x02 or connack[3] != 0x00:
            code = connack[3] if len(connack) == 4 else -1
            raise RuntimeError(f"MQTT CONNACK rejected (rc={code})")
        sock.sendall(publish_pkt)
        sock.sendall(b"\xe0\x00")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Publish privacy-filtered coarse recovery band (GREEN/YELLOW/RED) to Mosquitto"
    )
    parser.add_argument(
        "--input",
        type=Path,
        default=Path(
            os.environ.get(
                "SIGNAL_CHECK_LIFEOPS_JSON",
                os.path.expanduser("~/.config/sovereign-home/body_state_lifeops.json"),
            )
        ),
        help="Read-only path to body_state_lifeops.json",
    )
    parser.add_argument("--buddy-repo", type=Path, default=None, help="Path to buddy-os repo")
    parser.add_argument("--host", default="127.0.0.1", help="Loopback or Tailscale MQTT host")
    parser.add_argument("--port", type=int, default=1883, help="MQTT port")
    parser.add_argument("--topic", default="vigil/body/recovery_band", help="MQTT topic")
    parser.add_argument("--dry-run", action="store_true", help="Print minimized JSON only")
    args = parser.parse_args(argv)

    try:
        event = load_lifeops_event_readonly(args.input)
        projection = extract_coarse_recovery_band(event, buddy_repo=args.buddy_repo)
        if args.dry_run:
            sys.stdout.write(json.dumps(projection, sort_keys=True) + "\n")
            return 0
        publish_recovery_band(
            host=args.host,
            port=args.port,
            topic=args.topic,
            payload=projection,
            username=os.environ.get("BODY_MQTT_USER", "frigate"),
            password=os.environ.get("BODY_MQTT_PASS", os.environ.get("FRIGATE_MQTT_PASSWORD", "")),
        )
        return 0
    except Exception as exc:
        sys.stderr.write(json.dumps({"error": str(exc)}) + "\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
