#!/usr/bin/env python3
"""Deterministic physical-actuator safety gate for Home Assistant (HARDENING.md §2.1).

The model proposes; this gate disposes.
- Pure Python 3 stdlib (zero third-party runtime dependencies).
- Fail-closed default deny on any missing, malformed, symlinked, or insecure policy.
- HTTP server authenticates every caller via per-origin Bearer token (`hmac.compare_digest`)
  and derives `origin` server-side so vision/OCR callers cannot spoof `ha-mcp`.
- Hard-rejects Home Assistant target selectors (`area_id`, `device_id`, `floor_id`,
  `label_id`, `entity_id`) inside `data` and enforces strict per-service key allowlists.
- Requires persistent SQLite replay/cooldown DB in live mode (`--live` / `dry_run=False`)
  plus single-use HMAC-SHA256 confirmation nonces bound to canonical `data`.
- Binds loopback (`127.0.0.1` / `::1`) only, validates loopback `ha_base_url`, blocks
  HTTP redirects (no Authorization header leak), enforces 2s socket timeouts + 32-thread cap.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import math
import os
import re
import sqlite3
import stat
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

# Use \Z (not $) so trailing newlines never bypass identifier validation.
_IDENT_RE = re.compile(r"\A[a-z][a-z0-9_]{0,63}\Z")
_ENTITY_RE = re.compile(r"\A[a-z][a-z0-9_]{0,63}\.[a-z0-9_]{1,127}\Z")
_ORIGIN_RE = re.compile(r"\A[a-z][a-z0-9_-]{0,31}\Z")
_NONCE_RE = re.compile(r"\A[A-Za-z0-9_-]{16,128}\Z")
_SIG_RE = re.compile(r"\A[0-9a-f]{64}\Z")
_ALLOWED_REQUEST_KEYS = frozenset(
    {"origin", "domain", "service", "entity_id", "data", "confirmation"}
)
_ALLOWED_CONFIRMATION_KEYS = frozenset({"nonce", "issued_at", "signature"})
_FORBIDDEN_DATA_TARGET_KEYS = frozenset(
    {"entity_id", "device_id", "area_id", "floor_id", "label_id"}
)
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})
_LOOPBACK_URL_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_MAX_BODY_BYTES = 16384
_MIN_HMAC_SECRET_BYTES = 32
_MIN_BEARER_TOKEN_BYTES = 24
_MAX_CONCURRENT_REQUESTS = 32
_SOCKET_TIMEOUT_SECONDS = 2.0


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str
    origin: str = ""
    domain: str = ""
    service: str = ""
    entity_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Block all HTTP redirects so Authorization headers can never leak off-host."""

    def redirect_request(  # type: ignore[override]
        self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> None:
        raise urllib.error.HTTPError(newurl, code, "redirects_refused", headers, fp)


def _is_finite_number(val: Any) -> bool:
    if isinstance(val, bool):
        return False
    if not isinstance(val, (int, float)):
        return False
    return math.isfinite(float(val))


def _canonical_data_json(data: dict[str, Any]) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _canonical_confirmation_message(
    nonce: str,
    issued_at: int,
    domain: str,
    service: str,
    entity_id: str,
    data: dict[str, Any] | None = None,
) -> bytes:
    canonical_data = _canonical_data_json({} if data is None else data)
    return f"{nonce}|{issued_at}|{domain}|{service}|{entity_id}|{canonical_data}".encode(
        "utf-8"
    )


def _validate_loopback_ha_url(ha_base_url: str) -> str:
    parsed = urllib.parse.urlparse(ha_base_url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("ha_base_url must use http or https")
    if parsed.hostname not in _LOOPBACK_URL_HOSTS:
        raise ValueError("ha_base_url must target loopback (127.0.0.1, ::1, or localhost)")
    if parsed.username or parsed.password:
        raise ValueError("ha_base_url must not contain credentials")
    return ha_base_url.rstrip("/")


def issue_confirmation(
    *,
    secret: str,
    nonce: str,
    issued_at: int,
    domain: str,
    service: str,
    entity_id: str,
    data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate a signed confirmation payload for a human_biometric_ui act."""
    secret_bytes = secret.encode("utf-8")
    if len(secret_bytes) < _MIN_HMAC_SECRET_BYTES:
        raise ValueError("HMAC secret must be at least 32 bytes")
    if not _NONCE_RE.match(nonce):
        raise ValueError("invalid nonce format")
    if isinstance(issued_at, bool) or not isinstance(issued_at, int):
        raise ValueError("issued_at must be an integer unix timestamp")
    payload_data = {} if data is None else data
    if not isinstance(payload_data, dict):
        raise ValueError("data must be a dict")
    msg = _canonical_confirmation_message(
        nonce, issued_at, domain, service, entity_id, payload_data
    )
    sig = hmac.new(secret_bytes, msg, hashlib.sha256).hexdigest()
    return {"nonce": nonce, "issued_at": issued_at, "signature": sig}


def load_policy_strict(policy_path: Path) -> dict[str, Any]:
    """Load policy JSON fail-closed, rejecting symlinks and group/world-writable files."""
    raw_path = os.fspath(policy_path)
    st = os.lstat(raw_path)
    if stat.S_ISLNK(st.st_mode):
        raise PermissionError("policy_symlink_refused")
    if not stat.S_ISREG(st.st_mode):
        raise PermissionError("policy_not_regular_file")
    if st.st_mode & 0o022:
        raise PermissionError("policy_insecure_permissions")

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(raw_path, flags)
    try:
        fst = os.fstat(fd)
        if fst.st_ino != st.st_ino or fst.st_dev != st.st_dev:
            raise PermissionError("policy_toctou_mismatch")
        if fst.st_mode & 0o022:
            raise PermissionError("policy_insecure_permissions")
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            data = json.load(fh)
    finally:
        if fd >= 0:
            os.close(fd)

    if not isinstance(data, dict):
        raise ValueError("policy_root_not_object")
    if data.get("default_action") != "deny":
        raise ValueError("policy_default_action_must_be_deny")
    for req_key in (
        "zero_tool_origins",
        "safe_origins",
        "privileged_origins",
        "forbid_domains",
        "safe_domain_services",
        "privileged_domain_services",
        "privileged_entities",
        "confirmation",
    ):
        if req_key not in data:
            raise ValueError(f"policy_missing_key:{req_key}")
    return data


def _check_secure_state_db_path(db_path: Path) -> None:
    """Reject symlinked or group/world-writable state DB files fail-closed."""
    raw = os.fspath(db_path)
    try:
        st = os.lstat(raw)
    except FileNotFoundError:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(raw, flags, 0o600)
            os.close(fd)
        except FileExistsError:
            st = os.lstat(raw)
        else:
            return
    if stat.S_ISLNK(st.st_mode):
        raise PermissionError("state_db_symlink_refused")
    if not stat.S_ISREG(st.st_mode):
        raise PermissionError("state_db_not_regular_file")
    if st.st_mode & 0o022:
        raise PermissionError("state_db_insecure_permissions")


class _ReplayStore:
    """Thread-safe SQLite store for single-use nonces and per-entity cooldowns."""

    def __init__(self, db_path: Path | None) -> None:
        self._lock = threading.Lock()
        self.is_persistent = db_path is not None
        if db_path is not None:
            _check_secure_state_db_path(db_path)
            target = os.fspath(db_path)
        else:
            target = ":memory:"
        self._conn = sqlite3.connect(target, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS used_nonces ("
            "  nonce TEXT PRIMARY KEY,"
            "  issued_at INTEGER NOT NULL,"
            "  recorded_at INTEGER NOT NULL"
            ")"
        )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS entity_cooldowns ("
            "  entity_id TEXT PRIMARY KEY,"
            "  last_allowed_at REAL NOT NULL"
            ")"
        )
        self._conn.commit()
        if db_path is not None and db_path.exists():
            os.chmod(db_path, 0o600)

    def claim_nonce_and_cooldown(
        self,
        *,
        nonce: str,
        issued_at: int,
        entity_id: str,
        now: float,
        ttl_seconds: int,
        cooldown_seconds: int,
    ) -> tuple[bool, str]:
        with self._lock:
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                prune_before = int(now) - max(ttl_seconds * 2, 120)
                cur.execute("DELETE FROM used_nonces WHERE issued_at < ?", (prune_before,))

                row = cur.execute(
                    "SELECT last_allowed_at FROM entity_cooldowns WHERE entity_id = ?",
                    (entity_id,),
                ).fetchone()
                if row is not None and (now - float(row[0])) < float(cooldown_seconds):
                    self._conn.rollback()
                    return False, "entity_cooldown_active"

                try:
                    cur.execute(
                        "INSERT INTO used_nonces (nonce, issued_at, recorded_at) VALUES (?, ?, ?)",
                        (nonce, int(issued_at), int(now)),
                    )
                except sqlite3.IntegrityError:
                    self._conn.rollback()
                    return False, "nonce_replayed"

                cur.execute(
                    "INSERT INTO entity_cooldowns (entity_id, last_allowed_at) VALUES (?, ?) "
                    "ON CONFLICT(entity_id) DO UPDATE SET last_allowed_at = excluded.last_allowed_at",
                    (entity_id, float(now)),
                )
                self._conn.commit()
                return True, "ok"
            except Exception:
                self._conn.rollback()
                return False, "replay_store_error"

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class GateEngine:
    """Deterministic fail-closed evaluator for Home Assistant actuator proposals."""

    def __init__(
        self,
        policy_path: Path,
        *,
        state_db: Path | None = None,
        audit_log: Path | None = None,
        hmac_secret: str | None = None,
        clock: Any = time.time,
    ) -> None:
        self._policy_path = Path(policy_path)
        self._audit_log = Path(audit_log) if audit_log is not None else None
        self._explicit_hmac_secret = hmac_secret
        self._clock = clock
        self._store = _ReplayStore(state_db)

    @property
    def is_persistent_store(self) -> bool:
        return self._store.is_persistent

    def close(self) -> None:
        self._store.close()

    def _get_hmac_secret(self) -> bytes | None:
        raw = (
            self._explicit_hmac_secret
            if self._explicit_hmac_secret is not None
            else os.environ.get("GATE_HMAC_SECRET", "")
        )
        encoded = raw.encode("utf-8")
        if len(encoded) < _MIN_HMAC_SECRET_BYTES:
            return None
        return encoded

    def _write_audit(self, decision: Decision) -> None:
        if self._audit_log is None:
            return
        try:
            self._audit_log.parent.mkdir(parents=True, exist_ok=True)
            entry = {
                "ts": int(self._clock()),
                "allowed": decision.allowed,
                "reason": decision.reason,
                "origin": decision.origin,
                "domain": decision.domain,
                "service": decision.service,
                "entity_id": decision.entity_id,
            }
            line = (json.dumps(entry, sort_keys=True) + "\n").encode("utf-8")
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(os.fspath(self._audit_log), flags, 0o600)
            try:
                os.write(fd, line)
            finally:
                os.close(fd)
        except OSError:
            pass

    def _deny(
        self,
        reason: str,
        *,
        origin: str = "",
        domain: str = "",
        service: str = "",
        entity_id: str = "",
    ) -> Decision:
        decision = Decision(
            allowed=False,
            reason=reason,
            origin=origin,
            domain=domain,
            service=service,
            entity_id=entity_id,
        )
        self._write_audit(decision)
        return decision

    def _allow(
        self,
        reason: str,
        *,
        origin: str,
        domain: str,
        service: str,
        entity_id: str,
    ) -> Decision:
        decision = Decision(
            allowed=True,
            reason=reason,
            origin=origin,
            domain=domain,
            service=service,
            entity_id=entity_id,
        )
        self._write_audit(decision)
        return decision

    def evaluate(self, request: Any) -> Decision:
        """Evaluate a proposed Home Assistant service call fail-closed."""
        try:
            return self._evaluate_inner(request)
        except Exception:
            return self._deny("internal_error_fail_closed")

    def _evaluate_inner(self, request: Any) -> Decision:
        try:
            policy = load_policy_strict(self._policy_path)
        except PermissionError as exc:
            return self._deny(str(exc))
        except Exception:
            return self._deny("policy_load_failed")

        if not isinstance(request, dict):
            return self._deny("request_not_object")
        extra_keys = set(request.keys()) - _ALLOWED_REQUEST_KEYS
        if extra_keys:
            return self._deny("unexpected_request_keys")

        origin = request.get("origin")
        domain = request.get("domain")
        service = request.get("service")
        entity_id = request.get("entity_id")
        data = request.get("data", {})

        if not isinstance(origin, str) or not _ORIGIN_RE.match(origin):
            return self._deny("invalid_origin")
        if not isinstance(domain, str) or not _IDENT_RE.match(domain):
            return self._deny("invalid_domain", origin=origin)
        if not isinstance(service, str) or not _IDENT_RE.match(service):
            return self._deny("invalid_service", origin=origin, domain=domain)
        if not isinstance(entity_id, str) or not _ENTITY_RE.match(entity_id):
            return self._deny(
                "invalid_entity_id", origin=origin, domain=domain, service=service
            )
        if entity_id.split(".", 1)[0] != domain:
            return self._deny(
                "cross_domain_entity_mismatch",
                origin=origin,
                domain=domain,
                service=service,
                entity_id=entity_id,
            )
        if data is None:
            data = {}
        if not isinstance(data, dict):
            return self._deny(
                "invalid_data_object",
                origin=origin,
                domain=domain,
                service=service,
                entity_id=entity_id,
            )

        # Hard-block Home Assistant target-selector smuggling inside `data`.
        if set(data.keys()) & _FORBIDDEN_DATA_TARGET_KEYS:
            return self._deny(
                "forbidden_target_selector_in_data",
                origin=origin,
                domain=domain,
                service=service,
                entity_id=entity_id,
            )

        # Vision/OCR origins are hard-isolated with zero tool access.
        if origin in set(policy["zero_tool_origins"]):
            return self._deny(
                "vision_origin_zero_tools",
                origin=origin,
                domain=domain,
                service=service,
                entity_id=entity_id,
            )

        safe_origins = set(policy["safe_origins"])
        privileged_origins = set(policy["privileged_origins"])
        if origin not in safe_origins and origin not in privileged_origins:
            return self._deny(
                "unknown_origin",
                origin=origin,
                domain=domain,
                service=service,
                entity_id=entity_id,
            )

        # Privileged path (human_biometric_ui only) for physical security actuators.
        privileged_services = policy["privileged_domain_services"]
        if domain in privileged_services:
            if origin not in privileged_origins:
                return self._deny(
                    "forbid_domain_for_origin",
                    origin=origin,
                    domain=domain,
                    service=service,
                    entity_id=entity_id,
                )
            return self._evaluate_privileged(
                policy=policy,
                origin=origin,
                domain=domain,
                service=service,
                entity_id=entity_id,
                data=data,
                confirmation=request.get("confirmation"),
            )

        # Hard-forbid any non-privileged forbidden domains.
        if domain in set(policy["forbid_domains"]):
            return self._deny(
                "forbid_domain",
                origin=origin,
                domain=domain,
                service=service,
                entity_id=entity_id,
            )

        # Safe allowlist path.
        safe_services = policy["safe_domain_services"]
        if domain not in safe_services:
            return self._deny(
                "domain_not_allowlisted",
                origin=origin,
                domain=domain,
                service=service,
                entity_id=entity_id,
            )
        if service not in set(safe_services[domain]):
            return self._deny(
                "service_not_allowlisted",
                origin=origin,
                domain=domain,
                service=service,
                entity_id=entity_id,
            )

        constraint_err = self._check_safe_constraints(
            policy=policy,
            domain=domain,
            service=service,
            entity_id=entity_id,
            data=data,
        )
        if constraint_err is not None:
            return self._deny(
                constraint_err,
                origin=origin,
                domain=domain,
                service=service,
                entity_id=entity_id,
            )

        return self._allow(
            "safe_allowlist_match",
            origin=origin,
            domain=domain,
            service=service,
            entity_id=entity_id,
        )

    def _check_safe_constraints(
        self,
        *,
        policy: dict[str, Any],
        domain: str,
        service: str,
        entity_id: str,
        data: dict[str, Any],
    ) -> str | None:
        constraints = policy.get("safe_constraints", {})
        if domain == "input_select":
            cfg = constraints.get("input_select", {})
            allowed_entities = set(cfg.get("allowed_entities", []))
            allowed_options = set(cfg.get("allowed_options", []))
            if entity_id not in allowed_entities:
                return "input_select_entity_not_allowed"
            if set(data.keys()) != {"option"}:
                return "input_select_invalid_data_keys"
            option = data.get("option")
            if not isinstance(option, str) or option not in allowed_options:
                return "input_select_option_not_allowed"
            return None

        if domain == "climate" and service == "set_temperature":
            # Strictly allow ONLY {"temperature"} in Fahrenheit (matches tool_policy.json).
            # Rejects hvac_mode, target_temp_low/high, unit overrides, or extra keys.
            if set(data.keys()) != {"temperature"}:
                return "climate_invalid_data_keys"
            cfg = constraints.get("climate", {})
            temp = data.get("temperature")
            if not _is_finite_number(temp):
                return "climate_temperature_invalid"
            lo = float(cfg.get("min_temp_f", 60.0))
            hi = float(cfg.get("max_temp_f", 78.0))
            tval = float(temp)
            if tval < lo or tval > hi:
                return "climate_temperature_out_of_bounds"
            return None

        if domain == "media_player":
            if service == "volume_set":
                if set(data.keys()) != {"volume_level"}:
                    return "media_invalid_data_keys"
                cfg = constraints.get("media_player", {})
                vol = data.get("volume_level")
                if not _is_finite_number(vol):
                    return "media_volume_invalid"
                max_vol = float(cfg.get("max_volume_level", 0.65))
                vval = float(vol)
                if vval < 0.0 or vval > max_vol:
                    return "media_volume_out_of_bounds"
                return None
            if data:
                return "media_invalid_data_keys"
            return None

        if domain == "light":
            if service == "turn_on":
                allowed_keys = {"brightness_pct", "color_temp_kelvin", "rgb_color", "transition"}
                if not set(data.keys()).issubset(allowed_keys):
                    return "light_invalid_data_keys"
                if "brightness_pct" in data:
                    bp = data["brightness_pct"]
                    if not _is_finite_number(bp) or float(bp) < 0.0 or float(bp) > 100.0:
                        return "light_brightness_invalid"
                if "color_temp_kelvin" in data:
                    ct = data["color_temp_kelvin"]
                    if not _is_finite_number(ct) or float(ct) < 1500.0 or float(ct) > 9000.0:
                        return "light_color_temp_invalid"
                if "rgb_color" in data:
                    rgb = data["rgb_color"]
                    if (
                        not isinstance(rgb, list)
                        or len(rgb) != 3
                        or any(
                            isinstance(c, bool) or not isinstance(c, int) or c < 0 or c > 255
                            for c in rgb
                        )
                    ):
                        return "light_rgb_invalid"
                if "transition" in data:
                    tr = data["transition"]
                    if not _is_finite_number(tr) or float(tr) < 0.0 or float(tr) > 300.0:
                        return "light_transition_invalid"
                return None
            # turn_off / toggle: optional bounded transition only
            if not set(data.keys()).issubset({"transition"}):
                return "light_invalid_data_keys"
            if "transition" in data:
                tr = data["transition"]
                if not _is_finite_number(tr) or float(tr) < 0.0 or float(tr) > 300.0:
                    return "light_transition_invalid"
            return None

        return "unsupported_safe_domain"

    def _evaluate_privileged(
        self,
        *,
        policy: dict[str, Any],
        origin: str,
        domain: str,
        service: str,
        entity_id: str,
        data: dict[str, Any],
        confirmation: Any,
    ) -> Decision:
        allowed_services = set(policy["privileged_domain_services"].get(domain, []))
        if service not in allowed_services:
            return self._deny(
                "privileged_service_not_allowed",
                origin=origin,
                domain=domain,
                service=service,
                entity_id=entity_id,
            )

        # Privileged acts must carry an empty data payload (no extra parameters or selectors).
        if data:
            return self._deny(
                "privileged_data_must_be_empty",
                origin=origin,
                domain=domain,
                service=service,
                entity_id=entity_id,
            )

        if entity_id not in set(policy.get("privileged_entities", [])):
            return self._deny(
                "privileged_entity_not_allowlisted",
                origin=origin,
                domain=domain,
                service=service,
                entity_id=entity_id,
            )

        secret = self._get_hmac_secret()
        if secret is None:
            return self._deny(
                "hmac_secret_missing_or_weak",
                origin=origin,
                domain=domain,
                service=service,
                entity_id=entity_id,
            )

        if not isinstance(confirmation, dict):
            return self._deny(
                "confirmation_missing",
                origin=origin,
                domain=domain,
                service=service,
                entity_id=entity_id,
            )
        if set(confirmation.keys()) != _ALLOWED_CONFIRMATION_KEYS:
            return self._deny(
                "confirmation_invalid_keys",
                origin=origin,
                domain=domain,
                service=service,
                entity_id=entity_id,
            )

        nonce = confirmation.get("nonce")
        issued_at = confirmation.get("issued_at")
        signature = confirmation.get("signature")
        if not isinstance(nonce, str) or not _NONCE_RE.match(nonce):
            return self._deny(
                "confirmation_invalid_nonce",
                origin=origin,
                domain=domain,
                service=service,
                entity_id=entity_id,
            )
        if isinstance(issued_at, bool) or not isinstance(issued_at, int):
            return self._deny(
                "confirmation_invalid_timestamp",
                origin=origin,
                domain=domain,
                service=service,
                entity_id=entity_id,
            )
        if not isinstance(signature, str) or not _SIG_RE.match(signature):
            return self._deny(
                "confirmation_invalid_signature_format",
                origin=origin,
                domain=domain,
                service=service,
                entity_id=entity_id,
            )

        cfg = policy["confirmation"]
        ttl = int(cfg.get("ttl_seconds", 60))
        max_skew = int(cfg.get("max_future_skew_seconds", 5))
        cooldown = int(cfg.get("cooldown_seconds", 10))

        now = float(self._clock())
        age = now - float(issued_at)
        if age < -float(max_skew):
            return self._deny(
                "confirmation_future_timestamp",
                origin=origin,
                domain=domain,
                service=service,
                entity_id=entity_id,
            )
        if age > float(ttl):
            return self._deny(
                "confirmation_expired",
                origin=origin,
                domain=domain,
                service=service,
                entity_id=entity_id,
            )

        msg = _canonical_confirmation_message(
            nonce, issued_at, domain, service, entity_id, data
        )
        expected = hmac.new(secret, msg, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signature):
            return self._deny(
                "confirmation_bad_signature",
                origin=origin,
                domain=domain,
                service=service,
                entity_id=entity_id,
            )

        ok, store_reason = self._store.claim_nonce_and_cooldown(
            nonce=nonce,
            issued_at=issued_at,
            entity_id=entity_id,
            now=now,
            ttl_seconds=ttl,
            cooldown_seconds=cooldown,
        )
        if not ok:
            return self._deny(
                store_reason,
                origin=origin,
                domain=domain,
                service=service,
                entity_id=entity_id,
            )

        return self._allow(
            "privileged_human_confirmed",
            origin=origin,
            domain=domain,
            service=service,
            entity_id=entity_id,
        )

    def dispatch_to_ha(
        self,
        request: dict[str, Any],
        *,
        ha_base_url: str = "http://127.0.0.1:8123",
        dry_run: bool = True,
    ) -> tuple[Decision, int]:
        """Evaluate request; only forward to local HA when allowed and dry_run=False."""
        safe_url = _validate_loopback_ha_url(ha_base_url)
        if not dry_run and not self._store.is_persistent:
            raise ValueError("persistent state_db is required when dry_run=False")

        decision = self.evaluate(request)
        if not decision.allowed:
            return decision, 403
        if dry_run:
            return decision, 200

        token = os.environ.get("HA_ACTUATOR_TOKEN", "")
        if not token:
            return (
                self._deny(
                    "ha_token_unset",
                    origin=decision.origin,
                    domain=decision.domain,
                    service=decision.service,
                    entity_id=decision.entity_id,
                ),
                503,
            )

        payload = dict(request.get("data") or {})
        payload["entity_id"] = decision.entity_id
        url = f"{safe_url}/api/services/{decision.domain}/{decision.service}"
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
        )
        # Disable env/system proxies so HTTP_PROXY can never exfiltrate HA_ACTUATOR_TOKEN.
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirectHandler()
        )
        try:
            with opener.open(req, timeout=5) as resp:
                return decision, int(resp.status)
        except urllib.error.HTTPError as exc:
            return decision, int(exc.code)
        except Exception:
            return decision, 502


def _authenticate_origin(
    auth_header: str, origin_tokens: dict[str, bytes]
) -> str | None:
    """Authenticate Bearer token in constant time and return its bound origin name."""
    if not auth_header.startswith("Bearer "):
        return None
    supplied = auth_header[7:].encode("utf-8")
    if len(supplied) < _MIN_BEARER_TOKEN_BYTES:
        return None
    matched_origin: str | None = None
    for origin_name, expected in origin_tokens.items():
        if hmac.compare_digest(supplied, expected):
            matched_origin = origin_name
    return matched_origin


class _BoundedLoopbackHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def create_server(
    host: str,
    port: int,
    engine: GateEngine,
    *,
    origin_tokens: dict[str, str],
    ha_base_url: str = "http://127.0.0.1:8123",
    dry_run: bool = True,
    max_concurrent: int = _MAX_CONCURRENT_REQUESTS,
) -> ThreadingHTTPServer:
    """Create a loopback-only, bearer-authenticated, bounded HTTP server."""
    if host not in _LOOPBACK_HOSTS:
        raise ValueError("non-loopback bind refused: use 127.0.0.1 or ::1")
    safe_ha_url = _validate_loopback_ha_url(ha_base_url)
    if not dry_run and not engine.is_persistent_store:
        raise ValueError("persistent state_db is required when dry_run=False")
    if not origin_tokens:
        raise ValueError("origin_tokens must define at least one authenticated origin")

    validated_tokens: dict[str, bytes] = {}
    for origin_name, raw_tok in origin_tokens.items():
        if not isinstance(origin_name, str) or not _ORIGIN_RE.match(origin_name):
            raise ValueError(f"invalid origin name in origin_tokens: {origin_name!r}")
        tok_bytes = raw_tok.encode("utf-8") if isinstance(raw_tok, str) else b""
        if len(tok_bytes) < _MIN_BEARER_TOKEN_BYTES:
            raise ValueError(f"bearer token for {origin_name!r} must be >= 24 bytes")
        validated_tokens[origin_name] = tok_bytes

    concurrency_sem = threading.BoundedSemaphore(max_concurrent)

    class _Handler(BaseHTTPRequestHandler):
        def setup(self) -> None:
            self.request.settimeout(_SOCKET_TIMEOUT_SECONDS)
            super().setup()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, status: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            if not concurrency_sem.acquire(blocking=False):
                self._send_json(503, {"error": "server_busy"})
                return
            try:
                if self.path == "/health":
                    self._send_json(200, {"status": "ok", "dry_run": dry_run})
                    return
                self._send_json(404, {"error": "not_found"})
            finally:
                concurrency_sem.release()

        def do_POST(self) -> None:  # noqa: N802
            if not concurrency_sem.acquire(blocking=False):
                self._send_json(503, {"allowed": False, "reason": "server_busy"})
                return
            try:
                if self.path != "/evaluate":
                    self._send_json(404, {"error": "not_found"})
                    return

                authed_origin = _authenticate_origin(
                    self.headers.get("Authorization", ""), validated_tokens
                )
                if authed_origin is None:
                    self._send_json(
                        401, {"allowed": False, "reason": "unauthorized_origin_token"}
                    )
                    return

                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    self._send_json(
                        400, {"allowed": False, "reason": "invalid_content_length"}
                    )
                    return
                if length <= 0 or length > _MAX_BODY_BYTES:
                    self._send_json(
                        413, {"allowed": False, "reason": "body_size_out_of_bounds"}
                    )
                    return
                try:
                    raw = self.rfile.read(length)
                except TimeoutError:
                    self._send_json(408, {"allowed": False, "reason": "read_timeout"})
                    return
                except OSError:
                    return
                if len(raw) != length:
                    self._send_json(400, {"allowed": False, "reason": "truncated_body"})
                    return

                try:
                    payload = json.loads(raw.decode("utf-8"))
                except Exception:
                    self._send_json(400, {"allowed": False, "reason": "invalid_json"})
                    return
                if not isinstance(payload, dict):
                    self._send_json(
                        400, {"allowed": False, "reason": "request_not_object"}
                    )
                    return

                # Never trust self-asserted origin over HTTP: reject mismatches and bind
                # the server-authenticated origin from the verified Bearer token.
                claimed_origin = payload.get("origin")
                if claimed_origin is not None and claimed_origin != authed_origin:
                    self._send_json(
                        403, {"allowed": False, "reason": "origin_spoof_mismatch"}
                    )
                    return
                payload["origin"] = authed_origin

                decision, status = engine.dispatch_to_ha(
                    payload, ha_base_url=safe_ha_url, dry_run=dry_run
                )
                self._send_json(status, decision.to_dict())
            finally:
                concurrency_sem.release()

    return _BoundedLoopbackHTTPServer((host, port), _Handler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Deterministic Home Assistant actuator gate")
    parser.add_argument(
        "--policy",
        type=Path,
        default=Path(__file__).with_name("policy.json"),
        help="Path to gate policy JSON (non-symlink, non-group/world-writable)",
    )
    parser.add_argument(
        "--state-db",
        type=Path,
        default=None,
        help="Persistent SQLite replay/cooldown DB (REQUIRED when --live is set)",
    )
    parser.add_argument("--audit-log", type=Path, default=None, help="Append-only JSONL audit log")
    parser.add_argument("--host", default="127.0.0.1", help="Loopback bind host only")
    parser.add_argument("--port", type=int, default=8124, help="Loopback port")
    parser.add_argument("--ha-url", default="http://127.0.0.1:8123", help="Local HA loopback URL")
    parser.add_argument(
        "--live",
        action="store_true",
        help="Forward allowed calls to HA using HA_ACTUATOR_TOKEN (requires --state-db)",
    )
    args = parser.parse_args(argv)

    raw_tokens = os.environ.get("GATE_ORIGIN_TOKENS_JSON", "")
    try:
        origin_tokens = json.loads(raw_tokens) if raw_tokens else {}
    except Exception:
        print("error: GATE_ORIGIN_TOKENS_JSON must be valid JSON", file=sys.stderr)
        return 2
    if not isinstance(origin_tokens, dict) or not origin_tokens:
        print("error: GATE_ORIGIN_TOKENS_JSON must map origin -> bearer token (>=24B)", file=sys.stderr)
        return 2

    if args.live and args.state_db is None:
        print("error: --live requires a persistent --state-db path", file=sys.stderr)
        return 2

    engine = GateEngine(args.policy, state_db=args.state_db, audit_log=args.audit_log)
    server = create_server(
        args.host,
        args.port,
        engine,
        origin_tokens=origin_tokens,
        ha_base_url=args.ha_url,
        dry_run=not args.live,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    finally:
        server.server_close()
        engine.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
