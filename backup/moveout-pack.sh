#!/usr/bin/env bash
# Renter 30-minute move-out config bundler (non-destructive).
# Default mode is --dry-run (prints what would be packed).
# Use --apply --out <dir> to write a 0600 tar.gz archive + sha256 manifest.
#
# Never dies globally if an optional path is absent; logs each missing path cleanly.
set -euo pipefail

mode="dry-run"
out_dir=""

while [ "$#" -gt 0 ]; do
  case "$1" in
    --dry-run) mode="dry-run"; shift ;;
    --apply) mode="apply"; shift ;;
    --out)
      if [ "$#" -lt 2 ] || [ -z "${2:-}" ]; then
        echo "error: --out requires a directory argument" >&2
        exit 2
      fi
      out_dir="$2"
      shift 2
      ;;
    -h|--help)
      echo "usage: $0 [--dry-run | --apply --out <dir>]"
      exit 0
      ;;
    *)
      echo "unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ts="$(date -u +%Y%m%dT%H%M%SZ)"

# Candidate paths (local repo + standard home-hub state paths).
candidates=(
  "$here/PLAN.md"
  "$here/homeassistant/docker-compose.yml"
  "$here/homeassistant/compose.wave2.yml"
  "$here/homeassistant/packages"
  "$here/homeassistant/mcp/tool_policy.json"
  "$here/homeassistant/config"
  "$here/nvr/docker-compose.home-hub.yml"
  "$here/nvr/frigate.home-hub.yml"
  "$here/nvr/mosquitto/mosquitto.conf"
  "$here/gate/policy.json"
  "/opt/vigil/frigate/config.yml"
  "/opt/mosquitto/config/mosquitto.conf"
  "/home/owner/homeassistant/config"
  "/home/owner/homeassistant/zigbee2mqtt/coordinator_backup.json"
  "/etc/nftables.conf"
  "/etc/chrony/conf.d/local-lan.conf"
)

present=()
missing=()
for p in "${candidates[@]}"; do
  if [ -e "$p" ] && [ -r "$p" ]; then
    present+=("$p")
  else
    missing+=("$p")
  fi
done

echo "== sovereign-home moveout-pack ($mode) =="
echo "Present (${#present[@]}):"
if [ "${#present[@]}" -gt 0 ]; then
  for p in "${present[@]}"; do
    echo "  [+] $p"
  done
fi
echo "Absent/unreadable optional paths (${#missing[@]}):"
if [ "${#missing[@]}" -gt 0 ]; then
  for p in "${missing[@]}"; do
    echo "  [-] $p"
  done
fi

if [ "$mode" = "dry-run" ]; then
  echo "Dry-run complete. Re-run with --apply --out <dir> to write archive."
  exit 0
fi

if [ -z "$out_dir" ]; then
  echo "error: --apply requires --out <dir>" >&2
  exit 2
fi
if [ "${#present[@]}" -eq 0 ]; then
  echo "error: 0 readable paths found to pack" >&2
  exit 1
fi

umask 077
if [ -L "$out_dir" ]; then
  echo "error: refusing symlink output directory: $out_dir" >&2
  exit 1
fi
mkdir -p -m 700 "$out_dir"
archive="$out_dir/sovereign-home-moveout-${ts}.tar.gz"
if [ -L "$archive" ] || [ -L "${archive}.sha256" ]; then
  echo "error: refusing symlink archive target" >&2
  exit 1
fi
# SECURITY NOTE: Archive contains Home Assistant .storage/ tokens and Zigbee keys
# when run on home-hub. Keep 0600 on encrypted storage (archive-drive/restic/rustic)
# and never copy unencrypted onto untrusted media.
tar_rc=0
tar --exclude='home-assistant_v2.db-shm' \
    --exclude='home-assistant_v2.db-wal' \
    --exclude='*.tmp' \
    -czf "$archive" "${present[@]}" || tar_rc=$?
# GNU tar exits 1 when a live file changes mid-read; BSD/macOS tar uses exit 1 for fatal errors.
if tar --version 2>/dev/null | grep -qi 'GNU tar'; then
  if [ "$tar_rc" -ge 2 ]; then
    echo "error: GNU tar failed with exit $tar_rc" >&2
    exit "$tar_rc"
  fi
elif [ "$tar_rc" -ne 0 ]; then
  echo "error: tar failed with exit $tar_rc" >&2
  exit "$tar_rc"
fi
chmod 600 "$archive"

if command -v shasum >/dev/null 2>&1; then
  shasum -a 256 "$archive" > "${archive}.sha256"
elif command -v sha256sum >/dev/null 2>&1; then
  sha256sum "$archive" > "${archive}.sha256"
else
  echo "error: neither shasum nor sha256sum found to write digest" >&2
  exit 1
fi
chmod 600 "${archive}.sha256"

echo "Packed: $archive"
echo "Digest: ${archive}.sha256"
