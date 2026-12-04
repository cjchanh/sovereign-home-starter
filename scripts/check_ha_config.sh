#!/usr/bin/env bash
# Home Assistant package config validation gate (offline static + optional container check_config).
# Stages `configuration.yaml` with `packages: !include_dir_named packages`, stub `secrets.yaml`,
# and every `homeassistant/packages/*.yaml`, then runs strict offline checks and (optionally)
# `hass --script check_config` inside the pinned Home Assistant container.
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
PKG_DIR="${REPO_ROOT}/homeassistant/packages"
MODE="auto"
HA_IMAGE="${HA_IMAGE:-ghcr.io/home-assistant/home-assistant:stable}"

usage() {
  cat <<'EOF'
Usage: check_ha_config.sh [options]
  --offline                Run offline YAML/Jinja/guard checks only (zero Docker)
  --container              Require `docker run ... homeassistant --script check_config`
  --pkg-dir DIR            Override packages directory (default: homeassistant/packages)
  --image IMAGE            Override Home Assistant container image
  -h, --help               Show this help
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --offline) MODE="offline"; shift ;;
    --container) MODE="container"; shift ;;
    --pkg-dir) [ "$#" -ge 2 ] || { echo "ERROR: --pkg-dir requires value" >&2; exit 2; }; PKG_DIR="$2"; shift 2 ;;
    --image) [ "$#" -ge 2 ] || { echo "ERROR: --image requires value" >&2; exit 2; }; HA_IMAGE="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "ERROR: unknown argument: $1" >&2; exit 2 ;;
  esac
done

[ -d "$PKG_DIR" ] || { echo "ERROR: packages directory not found: $PKG_DIR" >&2; exit 1; }

STAGE_DIR="$(mktemp -d "${TMPDIR:-/tmp}/ha-check-config-XXXXXX")"
chmod 0700 "$STAGE_DIR"
trap 'rm -rf "$STAGE_DIR"' EXIT

mkdir -p "$STAGE_DIR/packages"
cp "$PKG_DIR"/*.yaml "$STAGE_DIR/packages/"

cat > "$STAGE_DIR/configuration.yaml" <<'YAML'
homeassistant:
  name: Sovereign Home Check
  packages: !include_dir_named packages

default_config:
YAML

# Seed non-secret stub values for any `!secret <key>` referenced in packages.
python3 - "$STAGE_DIR" <<'PY'
import re
import sys
from pathlib import Path

try:
    import yaml  # type: ignore[import-untyped]
except ImportError:
    yaml = None

stage = Path(sys.argv[1])
pkg_dir = stage / "packages"
pkg_files = sorted(pkg_dir.glob("*.yaml"))
if not pkg_files:
    sys.stderr.write("ERROR: zero YAML package files found\n")
    sys.exit(1)

secrets_needed = set()
seen_automation_ids = {}
errors = []

class _SecretLoader(yaml.SafeLoader if yaml is not None else object):
    pass

if yaml is not None:
    def _secret_ctor(loader, node):
        val = loader.construct_scalar(node)
        secrets_needed.add(val)
        return f"stub_{val}"
    _SecretLoader.add_constructor("!secret", _secret_ctor)

for path in pkg_files:
    raw = path.read_text(encoding="utf-8")
    if "\x00" in raw or not raw.strip():
        errors.append(f"{path.name}: empty or binary content")
        continue
    # Collect !secret tags even in stdlib-only environments.
    for m in re.finditer(r"!secret\s+([A-Za-z0-9_.-]+)", raw):
        secrets_needed.add(m.group(1))
    # Reject known Jinja/HA footgun (`states.x is defined` fails on state objects).
    if "is defined" in raw:
        errors.append(f"{path.name}: forbidden Jinja 'is defined' pattern found")
    # Balanced Jinja expression/block scan (ignores JSON closing `} }` outside tags).
    in_expr = False
    in_stmt = False
    i = 0
    while i < len(raw) - 1:
        pair = raw[i : i + 2]
        if not in_expr and not in_stmt:
            if pair == "{{":
                in_expr = True
                i += 2
                continue
            if pair == "{%":
                in_stmt = True
                i += 2
                continue
        elif in_expr and pair == "}}":
            in_expr = False
            i += 2
            continue
        elif in_stmt and pair == "%}":
            in_stmt = False
            i += 2
            continue
        i += 1
    if in_expr:
        errors.append(f"{path.name}: unclosed '{{{{' Jinja expression")
    if in_stmt:
        errors.append(f"{path.name}: unclosed '{{%' Jinja block")

    if yaml is not None:
        try:
            doc = yaml.load(raw, Loader=_SecretLoader)
        except Exception as exc:
            errors.append(f"{path.name}: YAML parse error: {exc}")
            continue
        if not isinstance(doc, dict):
            errors.append(f"{path.name}: top-level YAML document must be a mapping")
            continue
        for auto in doc.get("automation") or []:
            if not isinstance(auto, dict):
                errors.append(f"{path.name}: automation entry must be a mapping")
                continue
            aid = auto.get("id")
            if not aid or not isinstance(aid, str):
                errors.append(f"{path.name}: automation missing string id")
                continue
            if aid in seen_automation_ids:
                errors.append(f"{path.name}: duplicate automation id '{aid}' (also in {seen_automation_ids[aid]})")
            seen_automation_ids[aid] = path.name
    else:
        for aid in re.findall(r"^\s*-\s*id:\s*([A-Za-z0-9_.-]+)", raw, re.MULTILINE):
            if aid in seen_automation_ids:
                errors.append(f"{path.name}: duplicate automation id '{aid}' (also in {seen_automation_ids[aid]})")
            seen_automation_ids[aid] = path.name

if errors:
    for err in errors:
        sys.stderr.write(f"ERROR: {err}\n")
    sys.exit(2)

secrets_lines = [f'{k}: "stub-value-for-config-check"\n' for k in sorted(secrets_needed)]
(stage / "secrets.yaml").write_text("".join(secrets_lines) or "stub_unused: true\n", encoding="utf-8")
print(
    f"HA_OFFLINE_CHECK_PASS packages={len(pkg_files)} automations={len(seen_automation_ids)} "
    f"secrets_stubbed={len(secrets_needed)} pyyaml={'yes' if yaml is not None else 'no'}"
)
PY

if [ "$MODE" = "offline" ]; then
  exit 0
fi

if [ "$MODE" = "container" ]; then
  command -v docker >/dev/null 2>&1 || { echo "ERROR: docker is required for --container" >&2; exit 1; }
  docker run --rm -v "$STAGE_DIR:/config:ro" "$HA_IMAGE" \
    python -m homeassistant --script check_config -c /config
  echo "HA_CONTAINER_CHECK_PASS image=${HA_IMAGE}"
  exit 0
fi

# Auto mode: run container check only when docker daemon is reachable and image is cached locally.
if command -v docker >/dev/null 2>&1 && docker image inspect "$HA_IMAGE" >/dev/null 2>&1; then
  docker run --rm -v "$STAGE_DIR:/config:ro" "$HA_IMAGE" \
    python -m homeassistant --script check_config -c /config
  echo "HA_CONTAINER_CHECK_PASS image=${HA_IMAGE}"
else
  echo "HA_CONTAINER_CHECK_SKIPPED (image ${HA_IMAGE} not cached locally; offline checks passed)"
fi
