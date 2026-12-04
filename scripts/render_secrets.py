#!/usr/bin/env python3
"""Render config templates from a single vault/env secret source without printing secrets.

Designed to be invoked under a secret runner such as:
  <secret-runner> -- python3 scripts/render_secrets.py --template in.tmpl --out out.env

Security invariants (fail-closed):
- Replaces `{{SECRET:KEY_NAME}}` placeholders strictly from process env (or `--env-file`).
- NEVER prints secret values to stdout or stderr (even on errors or `--dry-run`).
- Rejects URL-breaking characters (`@ : / # ? % &` or whitespace) in RTSP/Tapo password keys.
- Writes output atomically via `O_CREAT | O_EXCL | O_NOFOLLOW` with mode `0600`.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
from pathlib import Path
from typing import Any

PLACEHOLDER_RE = re.compile(r"\{\{SECRET:([A-Z][A-Z0-9_]{0,63})\}\}")
RTSP_FORBIDDEN_CHARS = frozenset("@:/#?%& \t\r\n")


def find_required_keys(template_text: str) -> list[str]:
    return sorted(set(PLACEHOLDER_RE.findall(template_text)))


def is_rtsp_password_key(key: str) -> bool:
    upper = key.upper()
    return ("RTSP" in upper or "TAPO" in upper) and ("PASS" in upper or "PWD" in upper)


def validate_secret_value(key: str, value: str) -> None:
    if not value:
        raise ValueError(f"secret_empty:{key}")
    if "\n" in value or "\r" in value or "\x00" in value:
        raise ValueError(f"secret_control_char:{key}")
    if is_rtsp_password_key(key):
        if any(ch in RTSP_FORBIDDEN_CHARS for ch in value):
            raise ValueError(f"rtsp_password_forbidden_char:{key}")


def load_env_file(path: Path) -> dict[str, str]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(os.fspath(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"env_file_not_regular:{path}")
        if stat.S_IMODE(st.st_mode) & 0o077:
            raise PermissionError(f"env_file_too_permissive:{path}:require_0600")
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            text = fh.read()
    finally:
        if fd >= 0:
            os.close(fd)
    parsed: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        if k:
            parsed[k] = v
    return parsed


def render_template(
    template_text: str,
    secrets: dict[str, str],
) -> tuple[str, dict[str, Any]]:
    keys = find_required_keys(template_text)
    key_status: dict[str, str] = {}
    missing: list[str] = []
    invalid: list[str] = []

    for key in keys:
        val = secrets.get(key, "")
        if not val:
            key_status[key] = "MISSING"
            missing.append(key)
            continue
        try:
            validate_secret_value(key, val)
        except ValueError as exc:
            key_status[key] = "INVALID"
            invalid.append(str(exc))
            continue
        key_status[key] = "PRESENT"

    report: dict[str, Any] = {
        "required_count": len(keys),
        "keys": key_status,
        "missing": missing,
        "invalid": invalid,
        "ok": not missing and not invalid,
    }
    if not report["ok"]:
        return "", report

    def _sub(match: re.Match[str]) -> str:
        return secrets[match.group(1)]

    rendered = PLACEHOLDER_RE.sub(_sub, template_text)
    return rendered, report


def write_secret_file_atomic(out_path: Path, content: str) -> Path:
    if out_path.is_symlink():
        raise ValueError(f"refusing_symlink_output:{out_path}")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_name(f".{out_path.name}.tmp.{os.getpid()}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(os.fspath(tmp_path), flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd = -1
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, out_path)
    finally:
        if fd >= 0:
            os.close(fd)
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    return out_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Render {{SECRET:KEY}} templates from env/vault without printing secret values"
    )
    parser.add_argument("--template", type=Path, required=True, help="Template file path")
    parser.add_argument("--out", type=Path, default=None, help="Output file path (mode 0600)")
    parser.add_argument("--env-file", type=Path, default=None, help="Optional 0600 env file fallback")
    parser.add_argument("--dry-run", action="store_true", help="Report key presence only (never writes)")
    args = parser.parse_args(argv)

    if not args.dry_run and args.out is None:
        print(json.dumps({"ok": False, "error": "missing_--out_for_write"}), file=sys.stderr)
        return 2

    tmpl_text = args.template.read_text(encoding="utf-8")
    secrets: dict[str, str] = {}
    if args.env_file is not None:
        secrets.update(load_env_file(args.env_file))
    secrets.update(os.environ)

    rendered, report = render_template(tmpl_text, secrets)
    if args.dry_run:
        print(json.dumps({"mode": "dry-run", **report}, sort_keys=True))
        return 0 if report["ok"] else 1

    if not report["ok"]:
        print(json.dumps({"mode": "apply", **report}, sort_keys=True), file=sys.stderr)
        return 1

    assert args.out is not None
    write_secret_file_atomic(args.out, rendered)
    print(json.dumps({"mode": "apply", "out": os.fspath(args.out), **report}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
