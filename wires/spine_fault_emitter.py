#!/usr/bin/env python3
"""Wire 4: Home fault emitter into the shared CDS `spine` findings queue.

Routes `home.event.v1` faults (`camera_zero_fps`, `p2s_telemetry_stale`,
`p2s_thermal_runaway`, `disk_pressure`, `backup_failed`, `mediamtx_down`) into
Owner's existing `~/.agents/spine/spine.py` CLI instead of leaving them buried in
ephemeral `ntfy` text notifications.

Obeys `~/.agents/spine/adapters/agents.md`:
- NEVER copies `spine.py` into this repository.
- NEVER creates a second queue SQLite database.
- NEVER writes directly to spine's SQLite database; always delegates to the
  shared `spine.py add` CLI (treating exit 3 duplicate findings as idempotent)
  or emits an audit JSONL / `{"findings": [...]}` bundle for `spine.py ingest`.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

try:
    from .home_event_contract import (
        EventContractError,
        canonical_json,
        event_content_sha256,
        validate_home_event,
    )
    from .id_map import CanonicalIdMap
except ImportError:
    from home_event_contract import (
        EventContractError,
        canonical_json,
        event_content_sha256,
        validate_home_event,
    )
    from id_map import CanonicalIdMap

DEFAULT_SPINE_SCRIPT = Path.home() / ".agents" / "spine" / "spine.py"
SPINE_SOURCE = "sovereign-home"
ALLOWED_FAULT_CODES = frozenset(
    {
        "camera_zero_fps",
        "p2s_telemetry_stale",
        "p2s_thermal_runaway",
        "disk_pressure",
        "backup_failed",
        "mediamtx_down",
        "mqtt_down",
        "frigate_down",
        "ops_sentinel_failure",
        "ha_unavailable_spike",
    }
)


def _assert_safe_append_path(path: Path) -> Path:
    if not path.name or path.name in (".", ".."):
        raise ValueError(f"invalid_output_filename:{path}")
    abs_parent = Path(os.path.abspath(os.fspath(path.parent)))
    cur = Path(abs_parent.anchor)
    for part in abs_parent.parts[1:]:
        cur = cur / part
        try:
            pst = os.lstat(os.fspath(cur))
        except FileNotFoundError:
            break
        if stat.S_ISLNK(pst.st_mode) and pst.st_uid != 0:
            raise ValueError(f"symlink_parent_refused:{cur}")
    real_parent = Path(os.path.realpath(os.fspath(abs_parent)))
    real_parent.mkdir(parents=True, exist_ok=True)
    target = real_parent / path.name
    if target.exists() or target.is_symlink():
        st = os.lstat(os.fspath(target))
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"symlink_output_refused:{target}")
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"non_regular_output_refused:{target}")
    return target


def fault_event_to_spine_finding(
    event: dict[str, Any],
    *,
    id_map: CanonicalIdMap | None = None,
) -> dict[str, Any]:
    """Translate a validated `home.event.v1` fault into a canonical spine finding."""
    ev = validate_home_event(event)
    if ev["topic"] != "vigil/fault/event" or ev["kind"] != "home.fault":
        raise EventContractError(f"expected_home_fault_event_got:{ev['kind']}")

    payload = ev["payload"]
    fault_code = str(payload["fault_code"]).strip()
    if fault_code not in ALLOWED_FAULT_CODES:
        raise EventContractError(f"unknown_fault_code:{fault_code}")

    severity = str(payload["severity"]).strip()
    component = str(payload["component"]).strip()
    summary = str(payload["summary"]).strip()
    coord = ev.get("nomen_coordinate")

    mapped = id_map.by_nomen(coord) if (id_map is not None and coord) else None
    path_ref = coord or component
    dedupe_key = f"home:{fault_code}:{component}"

    data_obj: dict[str, Any] = {
        "schema": ev["schema"],
        "event_id": ev["event_id"],
        "event_sha256": event_content_sha256(ev),
        "fault_code": fault_code,
        "component": component,
        "emitted_at_utc": ev["emitted_at_utc"],
        "nomen_coordinate": coord,
    }
    if mapped is not None:
        data_obj["ha_entity_id"] = mapped.get("ha_entity_id")
        data_obj["quartermaster_bin"] = mapped.get("quartermaster_bin")
        data_obj["floorplan_zone"] = mapped.get("floorplan_zone")
    if isinstance(payload.get("details"), dict):
        data_obj["details"] = payload["details"]

    return {
        "source": SPINE_SOURCE,
        "key": dedupe_key,
        "severity": severity,
        "path": path_ref,
        "summary": summary,
        "data": data_obj,
    }


def build_spine_add_argv(
    finding: dict[str, Any],
    *,
    spine_script: Path = DEFAULT_SPINE_SCRIPT,
    spine_home: Path | None = None,
) -> list[str]:
    """Build exact `python3 -B spine.py add ...` argv (no shell interpolation)."""
    argv = [sys.executable, "-B", os.fspath(spine_script)]
    if spine_home is not None:
        argv.extend(["--home", os.fspath(spine_home)])
    argv.extend(
        [
            "add",
            f"--source={finding['source']}",
            f"--key={finding['key']}",
            f"--severity={finding['severity']}",
            f"--path={finding['path']}",
            f"--summary={finding['summary']}",
            f"--data={canonical_json(finding['data'])}",
        ]
    )
    return argv


def append_spine_jsonl(out_path: Path, finding: dict[str, Any]) -> Path:
    """Append one finding line for `spine.py ingest --source file` (O_NOFOLLOW, 0600)."""
    target = _assert_safe_append_path(out_path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(os.fspath(target), flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"non_regular_output_refused:{target}")
        os.fchmod(fd, 0o600)
        line = (canonical_json(finding) + "\n").encode("utf-8")
        view = memoryview(line)
        written = 0
        while written < len(line):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short_write_to_spine_jsonl")
            written += n
    finally:
        os.close(fd)
    return target


def emit_fault_to_spine(
    event: dict[str, Any],
    *,
    id_map: CanonicalIdMap | None = None,
    spine_script: Path = DEFAULT_SPINE_SCRIPT,
    spine_home: Path | None = None,
    jsonl_out: Path | None = None,
    submit: bool = False,
) -> dict[str, Any]:
    """Convert a `home.event.v1` fault and optionally emit to JSONL and/or spine CLI."""
    finding = fault_event_to_spine_finding(event, id_map=id_map)
    argv = build_spine_add_argv(finding, spine_script=spine_script, spine_home=spine_home)

    result: dict[str, Any] = {
        "finding": finding,
        "argv": argv,
        "submitted": False,
        "jsonl_path": None,
    }
    if jsonl_out is not None:
        written = append_spine_jsonl(jsonl_out, finding)
        result["jsonl_path"] = os.fspath(written)

    if submit:
        try:
            st = os.lstat(os.fspath(spine_script))
        except FileNotFoundError as exc:
            raise FileNotFoundError(f"spine_cli_not_found:{spine_script}") from exc
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise PermissionError(f"spine_cli_unsafe_file:{spine_script}")
        if st.st_mode & 0o022:
            raise PermissionError(f"spine_cli_insecure_permissions:{spine_script}")
        proc = subprocess.run(
            argv,
            shell=False,
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
        combined = f"{proc.stdout or ''}\n{proc.stderr or ''}".lower()
        if proc.returncode == 3 and "duplicate finding" in combined:
            result["submitted"] = False
            result["deduplicated"] = True
            result["stdout"] = (proc.stdout or "").strip()
        elif proc.returncode != 0:
            raise subprocess.CalledProcessError(
                proc.returncode, argv, output=proc.stdout, stderr=proc.stderr
            )
        else:
            result["submitted"] = True
            result["deduplicated"] = False
            result["stdout"] = (proc.stdout or "").strip()
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Emit home.event.v1 faults to the CDS spine queue")
    parser.add_argument("--event-file", type=Path, required=True, help="JSON home.event.v1 fault file")
    parser.add_argument("--spine-script", type=Path, default=DEFAULT_SPINE_SCRIPT)
    parser.add_argument("--spine-home", type=Path, default=None, help="Optional SPINE_HOME override")
    parser.add_argument("--emit-jsonl", type=Path, default=None, help="Append spine JSONL record")
    parser.add_argument(
        "--submit",
        action="store_true",
        help="Invoke spine.py add (omit for safe dry-run)",
    )
    args = parser.parse_args(argv)

    raw = json.loads(args.event_file.read_text(encoding="utf-8"))
    out = emit_fault_to_spine(
        raw,
        id_map=CanonicalIdMap.load(),
        spine_script=args.spine_script,
        spine_home=args.spine_home,
        jsonl_out=args.emit_jsonl,
        submit=args.submit,
    )
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
