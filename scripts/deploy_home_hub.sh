#!/usr/bin/env bash
# Idempotent config deployment & drift check for home-hub (defaults to --dry-run).
# Validates local repo files (syntax, YAML/JSON sanity, SHA-256 manifest) before
# touching SSH, never overwrites live .env / backup.env / passwd files, and stages
# configs cleanly onto the target host.
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
MODE="dry-run"
TARGET_HOST="${PI_STACK_HOST:-home-hub}"
REMOTE_STAGE="/tmp/sovereign-home-stage"
MANIFEST_ONLY=0
RECEIPT_OUT=""

usage() {
  cat <<'EOF'
Usage: deploy_home_hub.sh [options]
  --dry-run                Preview local manifest and remote rsync diff (default)
  --apply                  Sync validated configs into REMOTE_STAGE on TARGET_HOST
  --manifest-only          Validate local files and emit SHA-256 manifest without SSH
  --host HOST              SSH target host (default: $PI_STACK_HOST or home-hub)
  --remote-stage DIR       Remote staging directory (default: /tmp/sovereign-home-stage)
  --receipt-out FILE       Write atomic 0600 JSON receipt to FILE
  -h, --help               Show this help
EOF
}

die() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 1
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --dry-run) MODE="dry-run"; shift ;;
    --apply) MODE="apply"; shift ;;
    --manifest-only) MANIFEST_ONLY=1; shift ;;
    --host) [ "$#" -ge 2 ] || die "--host requires a value"; TARGET_HOST="$2"; shift 2 ;;
    --remote-stage) [ "$#" -ge 2 ] || die "--remote-stage requires a value"; REMOTE_STAGE="$2"; shift 2 ;;
    --receipt-out) [ "$#" -ge 2 ] || die "--receipt-out requires a value"; RECEIPT_OUT="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) die "Unknown argument: $1" ;;
  esac
done

case "$REMOTE_STAGE" in
  /*) ;;
  *) die "--remote-stage must be an absolute path: $REMOTE_STAGE" ;;
esac

command -v python3 >/dev/null 2>&1 || die "python3 is required"

# Managed config and runtime files (never includes live .env, passwd, or backup.env).
MANAGED_FILES=(
  "nvr/frigate.home-hub.yml"
  "nvr/docker-compose.home-hub.yml"
  "nvr/mosquitto/mosquitto.conf"
  "nvr/caddy/frigate.caddy"
  "nvr/p2s_mqtt_forwarder.py"
  "nvr/archive_to_chronicle.sh"
  "homeassistant/docker-compose.yml"
  "homeassistant/compose.wave2.yml"
  "homeassistant/dashboards/cameras_card.yaml"
  "wires/home_event_collector.py"
  "wires/home_event_contract.py"
  "wires/id_map.py"
  "wires/nudge_budget.py"
  "wires/spine_fault_emitter.py"
  "wires/temporal_memory_sink.py"
  "wires/canonical_id_map.json"
)

for pkg in "$REPO_ROOT"/homeassistant/packages/*.yaml; do
  [ -f "$pkg" ] || continue
  MANAGED_FILES+=("${pkg#"${REPO_ROOT}/"}")
done

# 1. Local pre-flight validation + deterministic SHA-256 manifest.
MANIFEST_JSON="$(python3 - "$REPO_ROOT" "${MANAGED_FILES[@]}" <<'PY'
import hashlib
import json
import py_compile
import subprocess
import sys
from pathlib import Path

repo = Path(sys.argv[1])
rels = sys.argv[2:]
manifest = {}
errors = []

for rel in sorted(rels):
    path = repo / rel
    if not path.is_file() or path.is_symlink():
        errors.append(f"missing_or_symlink:{rel}")
        continue
    data = path.read_bytes()
    if b"\x00" in data or not data.strip():
        errors.append(f"empty_or_binary:{rel}")
        continue
    if rel.endswith(".sh"):
        proc = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            errors.append(f"bash_syntax:{rel}:{proc.stderr.strip()}")
            continue
    elif rel.endswith(".py"):
        try:
            py_compile.compile(str(path), doraise=True)
        except py_compile.PyCompileError as exc:
            errors.append(f"py_compile:{rel}:{exc.msg}")
            continue
    elif rel.endswith(".json"):
        try:
            json.loads(data.decode("utf-8"))
        except Exception as exc:
            errors.append(f"json_parse:{rel}:{exc}")
            continue
    manifest[rel] = {
        "sha256": hashlib.sha256(data).hexdigest(),
        "bytes": len(data),
    }

if errors:
    for err in errors:
        sys.stderr.write(f"ERROR: {err}\n")
    sys.exit(2)

print(json.dumps(manifest, sort_keys=True))
PY
)"

STAGE_DIR="$(mktemp -d "${TMPDIR:-/tmp}/sovereign-home-deploy-XXXXXX")"
chmod 0700 "$STAGE_DIR"
trap 'rm -rf "$STAGE_DIR"' EXIT

for rel in "${MANAGED_FILES[@]}"; do
  mkdir -p "$STAGE_DIR/$(dirname "$rel")"
  cp "$REPO_ROOT/$rel" "$STAGE_DIR/$rel"
done

RSYNC_STATUS="skipped_manifest_only"
if [ "$MANIFEST_ONLY" -eq 0 ]; then
  command -v rsync >/dev/null 2>&1 || die "rsync is required for remote deploy/dry-run"
  RSYNC_FLAGS=(-rt --checksum --itemize-changes --exclude='.env' --exclude='passwd' --exclude='backup.env')
  if [ "$MODE" = "dry-run" ]; then
    RSYNC_FLAGS+=(--dry-run)
    RSYNC_STATUS="dry_run_ok"
  else
    RSYNC_STATUS="applied"
  fi
  rsync "${RSYNC_FLAGS[@]}" "$STAGE_DIR/" "${TARGET_HOST}:${REMOTE_STAGE}/"
fi

python3 - "$MODE" "$TARGET_HOST" "$REMOTE_STAGE" "$RSYNC_STATUS" "$MANIFEST_JSON" "$RECEIPT_OUT" <<'PY'
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

mode, host, remote_stage, rsync_status, manifest_raw, receipt_out = sys.argv[1:7]
manifest = json.loads(manifest_raw)
receipt = {
    "schema": "sovereign_home_deploy_v1",
    "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "mode": mode,
    "target_host": host,
    "remote_stage": remote_stage,
    "rsync_status": rsync_status,
    "file_count": len(manifest),
    "files": manifest,
}

if receipt_out:
    out_path = Path(receipt_out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.is_symlink():
        raise SystemExit("ERROR: refusing symlink receipt path")
    tmp_path = out_path.with_name(f".{out_path.name}.tmp.{os.getpid()}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(os.fspath(tmp_path), flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd = -1
            json.dump(receipt, fh, indent=2, sort_keys=True)
            fh.write("\n")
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

print(json.dumps({"mode": mode, "rsync_status": rsync_status, "file_count": len(manifest)}, sort_keys=True))
PY
