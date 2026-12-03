#!/usr/bin/env python3
"""Minimal stdio MCP upstream for Nomen -> gate/actuator_gate.py (127.0.0.1:8124).

Exposes 5 locked, non-privileged home tools over JSON-RPC 2.0 stdio so `nomen serve`
wraps Home Assistant controls behind canonical Nomen coordinates, signed lock hashes,
and receipts — while every actuation still passes through `gate/actuator_gate.py`.

Security invariants:
- NEVER holds `HA_ACTUATOR_TOKEN` (only `GATE_ORIGIN_TOKEN` for `ha-mcp`).
- Refuses non-loopback `GATE_URL` and disables proxies/redirects (no token leak).
- Exposes 0 lock, alarm, cover, switch, script, or shell tools.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

MAX_RESPONSE_BYTES = 65536
MAX_STATUS_BYTES = 65536

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "home_climate_set",
        "description": "Set indoor thermostat target temperature in Fahrenheit (60-78 F).",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["entity_id", "temperature"],
            "properties": {
                "entity_id": {"type": "string", "pattern": "^climate\\.[a-z0-9_]+$"},
                "temperature": {"type": "number", "minimum": 60.0, "maximum": 78.0},
            },
        },
    },
    {
        "name": "home_light_set",
        "description": "Turn a home light on, off, or toggle with optional bounded brightness.",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["entity_id", "service"],
            "properties": {
                "entity_id": {"type": "string", "pattern": "^light\\.[a-z0-9_]+$"},
                "service": {"type": "string", "enum": ["turn_on", "turn_off", "toggle"]},
                "brightness_pct": {"type": "number", "minimum": 0, "maximum": 100},
            },
        },
    },
    {
        "name": "home_media_set",
        "description": "Play, pause, or cap volume (<= 0.65) on a Sonos media player.",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["entity_id", "service"],
            "properties": {
                "entity_id": {"type": "string", "pattern": "^media_player\\.[a-z0-9_]+$"},
                "service": {"type": "string", "enum": ["media_play", "media_pause", "volume_set"]},
                "volume_level": {"type": "number", "minimum": 0.0, "maximum": 0.65},
            },
        },
    },
    {
        "name": "home_mode_set",
        "description": "Set input_select.house_mode to Home, Away, Sleep, Guest, or Vacation.",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["option"],
            "properties": {
                "option": {"type": "string", "enum": ["Home", "Away", "Sleep", "Guest", "Vacation"]}
            },
        },
    },
    {
        "name": "home_printer_get",
        "description": "Read Bambu Lab P2S status JSON written by vigil-p2s-mqtt.service.",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {},
        },
    },
]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(  # type: ignore[override]
        self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> None:
        raise urllib.error.HTTPError(newurl, code, "redirects_refused", headers, fp)


def tool_definition_sha256(defn: dict[str, Any]) -> str:
    """Compute canonical SHA-256 definition hash for Nomen lock parity."""
    canonical = json.dumps(defn, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(canonical).hexdigest()


def _validate_gate_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or parsed.hostname not in _LOOPBACK_HOSTS:
        raise ValueError("GATE_URL must target loopback (127.0.0.1, ::1, or localhost)")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("GATE_URL must not embed credentials")
    return url


def call_gate(
    payload: dict[str, Any],
    *,
    gate_url: str | None = None,
    bearer_token: str | None = None,
) -> dict[str, Any]:
    target = _validate_gate_url(gate_url or os.environ.get("GATE_URL", "http://127.0.0.1:8124/evaluate"))
    token = bearer_token if bearer_token is not None else os.environ.get("GATE_ORIGIN_TOKEN", "")
    if not token:
        return {"allowed": False, "reason": "gate_origin_token_unset"}
    body = json.dumps(payload, allow_nan=False).encode("utf-8")
    req = urllib.request.Request(
        target,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(req, timeout=3) as resp:
            raw = resp.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                return {"allowed": False, "reason": "gate_response_too_large"}
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                return {"allowed": False, "reason": "gate_response_not_object"}
            return parsed
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read(MAX_RESPONSE_BYTES + 1)
            parsed = json.loads(raw[:MAX_RESPONSE_BYTES].decode("utf-8"))
            if isinstance(parsed, dict):
                parsed["allowed"] = False
                return parsed
        except Exception:
            pass
        return {"allowed": False, "reason": f"gate_http_{exc.code}"}
    except Exception:
        return {"allowed": False, "reason": "gate_unreachable"}


def _read_regular_json_capped(path: Path) -> dict[str, Any]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(os.fspath(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_STATUS_BYTES:
            raise ValueError("unsafe_or_oversized_status_file")
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            parsed = json.loads(fh.read(MAX_STATUS_BYTES))
    finally:
        if fd >= 0:
            os.close(fd)
    if not isinstance(parsed, dict):
        raise ValueError("status_json_not_object")
    return parsed


def execute_tool(
    name: str,
    arguments: dict[str, Any],
    *,
    gate_url: str | None = None,
    bearer_token: str | None = None,
    p2s_status_path: Path | None = None,
) -> dict[str, Any]:
    if name == "home_printer_get":
        target = p2s_status_path or Path(
            os.environ.get("P2S_STATUS_PATH", "/mnt/hdd/vigil/p2s-status.json")
        )
        try:
            return _read_regular_json_capped(target)
        except Exception:
            return {"available": False, "state": "unavailable"}

    if name == "home_mode_set":
        req = {
            "origin": "ha-mcp",
            "domain": "input_select",
            "service": "select_option",
            "entity_id": "input_select.house_mode",
            "data": {"option": arguments.get("option")},
        }
        return call_gate(req, gate_url=gate_url, bearer_token=bearer_token)

    if name == "home_light_set":
        data = {}
        if "brightness_pct" in arguments:
            data["brightness_pct"] = arguments["brightness_pct"]
        req = {
            "origin": "ha-mcp",
            "domain": "light",
            "service": arguments.get("service"),
            "entity_id": arguments.get("entity_id"),
            "data": data,
        }
        return call_gate(req, gate_url=gate_url, bearer_token=bearer_token)

    if name == "home_media_set":
        data = {}
        if "volume_level" in arguments:
            data["volume_level"] = arguments["volume_level"]
        req = {
            "origin": "ha-mcp",
            "domain": "media_player",
            "service": arguments.get("service"),
            "entity_id": arguments.get("entity_id"),
            "data": data,
        }
        return call_gate(req, gate_url=gate_url, bearer_token=bearer_token)

    if name == "home_climate_set":
        req = {
            "origin": "ha-mcp",
            "domain": "climate",
            "service": "set_temperature",
            "entity_id": arguments.get("entity_id"),
            "data": {"temperature": arguments.get("temperature")},
        }
        return call_gate(req, gate_url=gate_url, bearer_token=bearer_token)

    return {"allowed": False, "reason": "unknown_tool"}


def handle_rpc(msg: Any) -> dict[str, Any] | None:
    if not isinstance(msg, dict):
        return {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "invalid request"},
        }
    req_id = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "serverInfo": {"name": "home_gate", "version": "1.0.0"},
                "capabilities": {"tools": {}},
            },
        }
    if method == "notifications/initialized":
        return None
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOL_DEFINITIONS}}
    if method == "tools/call":
        params = msg.get("params")
        if not isinstance(params, dict):
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "params must be an object"},
            }
        tool_name = params.get("name")
        if not isinstance(tool_name, str) or not tool_name:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "tool name must be a non-empty string"},
            }
        tool_args = params.get("arguments", {})
        if not isinstance(tool_args, dict):
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "arguments must be an object"},
            }
        try:
            res = execute_tool(tool_name, tool_args)
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32603, "message": str(exc)},
            }
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"content": [{"type": "text", "text": json.dumps(res, sort_keys=True)}]},
        }
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"method not found: {method}"},
    }


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        reply = handle_rpc(msg)
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
