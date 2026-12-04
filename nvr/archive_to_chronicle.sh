#!/usr/bin/env bash
# Non-destructive Frigate export/clip archival onto /mnt/archive-drive + Chronicle helpers.
# Defaults to --dry-run (zero writes) and an idempotent incremental mirror
# (`/mnt/archive-drive/vigil-archive/frigate/current`) so daily runs never recopy the
# entire source tree. Pass --date YYYY-MM-DD only when an explicit dated bucket is wanted.
# Portable across stock macOS Bash 3.2 + /usr/bin/rsync (openrsync) and Linux GNU rsync.
set -euo pipefail
umask 077

SRC_ROOT="/mnt/hdd/frigate"
ARCHIVE_ROOT="/mnt/archive-drive/vigil-archive/frigate"
CHRONICLE_REPO="/Users/owner/Workspace/active/chronicle"
MODE="dry-run"
INCLUDE_CLIPS=0
DATE_STR=""
SKIP_MOUNT_CHECK=0
DO_CHRONICLE_SCAN=0
CASE_ID=""
CASE_OUT_DIR=""
CASE_KEY_DIR=""

usage() {
  cat <<'EOF'
Usage: archive_to_chronicle.sh [options]
  --dry-run                 Preview actions without writing (default)
  --apply                   Execute non-destructive archival / Chronicle actions
  --src-root DIR            Frigate root (default: /mnt/hdd/frigate)
  --archive-root DIR        Archive root (default: /mnt/archive-drive/vigil-archive/frigate)
  --date YYYY-MM-DD         Optional dated bucket (default: idempotent `current/` mirror)
  --include-clips           Also archive clips/ alongside exports/
  --skip-mount-check        Ignored for /mnt/archive-drive; allowed only on non-archive-drive test dirs
  --chronicle-scan          Run `chronicle catalog scan --quick-hash` (updates catalog DB)
  --case-pack ID            Build an Ed25519-signed Chronicle case pack
  --case-out-dir DIR        Output directory for --case-pack
  --case-key-dir DIR        Disjoint 0700 key directory for --case-pack
  --chronicle-repo DIR      Fallback Chronicle repo path (workstation host)
EOF
}

die() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 1
}

warn() {
  printf 'WARN: %s\n' "$*" >&2
}

strip_trailing_slashes() {
  local val="$1"
  while [ "${#val}" -gt 1 ] && [ "${val%/}" != "$val" ]; do
    val="${val%/}"
  done
  printf '%s' "$val"
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --dry-run) MODE="dry-run"; shift ;;
    --apply) MODE="apply"; shift ;;
    --src-root) [ "$#" -ge 2 ] || die "--src-root requires a value"; SRC_ROOT="$2"; shift 2 ;;
    --archive-root) [ "$#" -ge 2 ] || die "--archive-root requires a value"; ARCHIVE_ROOT="$2"; shift 2 ;;
    --date) [ "$#" -ge 2 ] || die "--date requires a value"; DATE_STR="$2"; shift 2 ;;
    --include-clips) INCLUDE_CLIPS=1; shift ;;
    --skip-mount-check) SKIP_MOUNT_CHECK=1; shift ;;
    --chronicle-scan) DO_CHRONICLE_SCAN=1; shift ;;
    --case-pack) [ "$#" -ge 2 ] || die "--case-pack requires a value"; CASE_ID="$2"; shift 2 ;;
    --case-out-dir) [ "$#" -ge 2 ] || die "--case-out-dir requires a value"; CASE_OUT_DIR="$2"; shift 2 ;;
    --case-key-dir) [ "$#" -ge 2 ] || die "--case-key-dir requires a value"; CASE_KEY_DIR="$2"; shift 2 ;;
    --chronicle-repo) [ "$#" -ge 2 ] || die "--chronicle-repo requires a value"; CHRONICLE_REPO="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) die "Unknown argument: $1" ;;
  esac
done

SRC_ROOT="$(strip_trailing_slashes "$SRC_ROOT")"
ARCHIVE_ROOT="$(strip_trailing_slashes "$ARCHIVE_ROOT")"
[ -n "$CASE_OUT_DIR" ] && CASE_OUT_DIR="$(strip_trailing_slashes "$CASE_OUT_DIR")"
[ -n "$CASE_KEY_DIR" ] && CASE_KEY_DIR="$(strip_trailing_slashes "$CASE_KEY_DIR")"

if [ -n "$DATE_STR" ]; then
  if ! printf '%s\n' "$DATE_STR" | grep -Eq '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'; then
    die "Invalid --date (expected YYYY-MM-DD): $DATE_STR"
  fi
  YEAR_PART="$(printf '%s' "$DATE_STR" | cut -d- -f1)"
  MONTH_PART="$(printf '%s' "$DATE_STR" | cut -d- -f2)"
  DAY_PART="$(printf '%s' "$DATE_STR" | cut -d- -f3)"
  DEST_DIR="${ARCHIVE_ROOT}/${YEAR_PART}/${MONTH_PART}/${DAY_PART}"
else
  DEST_DIR="${ARCHIVE_ROOT}/current"
fi

if [ -n "$CASE_ID" ]; then
  if ! printf '%s\n' "$CASE_ID" | grep -Eq '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'; then
    die "Invalid --case-pack ID: $CASE_ID"
  fi
fi

command -v python3 >/dev/null 2>&1 || die "python3 is required for fail-closed path validation"
command -v rsync >/dev/null 2>&1 || die "rsync is required"

# Normalize archive path before enforcing /mnt/archive-drive mountpoint (never fill root SSD).
ARCHIVE_NORM="$(python3 - "$ARCHIVE_ROOT" <<'PY'
import os, sys
print(os.path.realpath(os.path.abspath(sys.argv[1])))
PY
)"
case "$ARCHIVE_NORM" in
  /mnt/archive-drive|/mnt/archive-drive/*)
    if [ "$SKIP_MOUNT_CHECK" -eq 1 ]; then
      die "--skip-mount-check is refused for /mnt/archive-drive paths: $ARCHIVE_NORM"
    fi
    if command -v mountpoint >/dev/null 2>&1; then
      mountpoint -q /mnt/archive-drive || die "/mnt/archive-drive is not mounted; refusing to write to root filesystem"
    else
      python3 -c 'import os, sys; sys.exit(0 if os.path.ismount("/mnt/archive-drive") else 1)' \
        || die "/mnt/archive-drive is not mounted; refusing to write to root filesystem"
    fi
    ;;
esac

# Fail-closed ancestor & target symlink validation (macOS uid-0 /var & /tmp safe).
assert_safe_path_chain() {
  local target
  target="$(strip_trailing_slashes "$1")"
  local label="$2"
  case "$target" in
    /*) ;;
    *) die "$label must be an absolute path: $target" ;;
  esac
  if [ -L "$target" ]; then
    die "$label must not be a symlink: $target"
  fi
  python3 - "$target" "$label" <<'PY'
import os, stat, sys
from pathlib import Path

raw = sys.argv[1]
label = sys.argv[2]
norm_abs = Path(os.path.abspath(raw))
cur = Path(norm_abs.anchor)
for part in norm_abs.parts[1:]:
    cur = cur / part
    try:
        st = os.lstat(os.fspath(cur))
    except FileNotFoundError:
        break
    if stat.S_ISLNK(st.st_mode) and st.st_uid != 0:
        sys.stderr.write(f"ERROR: symlink refused in {label} chain: {cur}\n")
        sys.exit(1)
PY
}

assert_safe_path_chain "$SRC_ROOT" "src-root"
assert_safe_path_chain "$ARCHIVE_ROOT" "archive-root"

[ -d "$SRC_ROOT" ] || die "Source Frigate root does not exist: $SRC_ROOT"
[ ! -L "$SRC_ROOT" ] || die "Source Frigate root must not be a symlink: $SRC_ROOT"

assert_safe_path_chain "$DEST_DIR" "dest-dir"

if [ "$MODE" = "apply" ]; then
  if [ -n "$DATE_STR" ]; then
    mkdir -p -m 700 "${ARCHIVE_ROOT}/${YEAR_PART}" "${ARCHIVE_ROOT}/${YEAR_PART}/${MONTH_PART}" "$DEST_DIR"
    chmod 0700 "${ARCHIVE_ROOT}/${YEAR_PART}" "${ARCHIVE_ROOT}/${YEAR_PART}/${MONTH_PART}" "$DEST_DIR"
  else
    mkdir -p -m 700 "$DEST_DIR"
    chmod 0700 "$DEST_DIR"
  fi
else
  printf '[DRY-RUN] mkdir -p -m 700 %s\n' "$DEST_DIR"
fi

copy_subdir() {
  local sub_name="$1"
  local src_sub="${SRC_ROOT}/${sub_name}"
  local dst_sub="${DEST_DIR}/${sub_name}"

  if [ -L "$src_sub" ]; then
    warn "Skipping symlinked source subdirectory: $src_sub"
    return 0
  fi
  if [ ! -d "$src_sub" ]; then
    printf '[SKIP] Source directory absent: %s\n' "$src_sub"
    return 0
  fi

  local sym_count
  sym_count="$(find -P "$src_sub" -type l 2>/dev/null | wc -l | tr -d ' ')"
  if [ "${sym_count:-0}" -gt 0 ]; then
    warn "Detected ${sym_count} symlink(s) under ${src_sub}; rsync -rt will skip them"
  fi

  if [ "$MODE" = "apply" ]; then
    mkdir -p -m 700 "$dst_sub"
    chmod 0700 "$dst_sub"
    rsync -rt --ignore-existing "${src_sub}/" "${dst_sub}/"
    find -P "$dst_sub" -type d -exec chmod 0700 {} +
    find -P "$dst_sub" -type f -exec chmod 0600 {} +
    printf '[APPLIED] Archived %s -> %s\n' "$src_sub" "$dst_sub"
  else
    printf '[DRY-RUN] rsync -rt --ignore-existing %s/ %s/\n' "$src_sub" "$dst_sub"
  fi
}

copy_subdir "exports"
if [ "$INCLUDE_CLIPS" -eq 1 ]; then
  copy_subdir "clips"
fi

run_chronicle() {
  if command -v chronicle >/dev/null 2>&1; then
    chronicle "$@"
  elif [ -d "${CHRONICLE_REPO}/src/chronicle" ]; then
    PYTHONPATH="${CHRONICLE_REPO}/src${PYTHONPATH:+:$PYTHONPATH}" python3 -m chronicle.cli "$@"
  else
    die "chronicle CLI not found on PATH or at ${CHRONICLE_REPO}/src/chronicle (run catalog scan from workstation host)"
  fi
}

if [ "$DO_CHRONICLE_SCAN" -eq 1 ]; then
  if [ "$MODE" = "apply" ]; then
    run_chronicle catalog scan "$DEST_DIR" --quick-hash
  else
    printf '[DRY-RUN] chronicle catalog scan %s --quick-hash\n' "$DEST_DIR"
  fi
fi

if [ -n "$CASE_ID" ]; then
  OUT_DIR="${CASE_OUT_DIR:-${ARCHIVE_ROOT}/cases/${CASE_ID}/bundle}"
  KEY_DIR="${CASE_KEY_DIR:-${ARCHIVE_ROOT}/cases/${CASE_ID}/keys}"
  assert_safe_path_chain "$OUT_DIR" "case-out-dir"
  assert_safe_path_chain "$KEY_DIR" "case-key-dir"

  python3 - "$OUT_DIR" "$KEY_DIR" <<'PY'
import os, sys
from pathlib import Path

out_real = Path(os.path.realpath(os.path.abspath(sys.argv[1])))
key_real = Path(os.path.realpath(os.path.abspath(sys.argv[2])))
if out_real == key_real:
    sys.stderr.write("ERROR: case-key-dir and case-out-dir must be disjoint\n")
    sys.exit(1)
try:
    out_real.relative_to(key_real)
    sys.stderr.write("ERROR: case-out-dir must not live inside case-key-dir\n")
    sys.exit(1)
except ValueError:
    pass
try:
    key_real.relative_to(out_real)
    sys.stderr.write("ERROR: case-key-dir must not live inside case-out-dir\n")
    sys.exit(1)
except ValueError:
    pass
PY

  if [ "$MODE" = "apply" ]; then
    mkdir -p -m 700 "$OUT_DIR" "$KEY_DIR"
    chmod 0700 "$OUT_DIR" "$KEY_DIR"
    run_chronicle case-pack \
      --media-dir "$DEST_DIR" \
      --out-dir "$OUT_DIR" \
      --key-dir "$KEY_DIR" \
      --case-id "$CASE_ID"
  else
    printf '[DRY-RUN] chronicle case-pack --media-dir %s --out-dir %s --key-dir %s --case-id %s\n' \
      "$DEST_DIR" "$OUT_DIR" "$KEY_DIR" "$CASE_ID"
  fi
fi
