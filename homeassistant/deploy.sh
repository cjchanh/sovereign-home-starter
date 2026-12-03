#!/usr/bin/env bash
# Deploy and verify Home Assistant on the Pi.
#
# Run this ON the Pi, from this directory:
#     cd ~/homeassistant && ./deploy.sh
#
# Idempotent. Safe to re-run: it pulls, starts, verifies, and waits. It never
# deletes a config directory and never overwrites configuration.yaml.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$here"

pass() { printf '  [ok]   %s\n' "$1"; }
warn() { printf '  [--]   %s\n' "$1"; }
fail() { printf '  [FAIL] %s\n' "$1"; exit 1; }

echo "== homeassistant deploy =="

# --- prerequisites ---------------------------------------------------------

command -v docker >/dev/null 2>&1 || fail "docker not found on PATH"
docker info >/dev/null 2>&1 || fail "docker daemon not reachable"
docker compose version >/dev/null 2>&1 || fail "docker compose not available"
pass "docker and compose present"

if command -v ss >/dev/null 2>&1; then
  ss -lnt 2>/dev/null | grep -q ':8123 ' && fail "port 8123 is already in use"
  pass "port 8123 is free"
else
  warn "ss not found - skipping the port check"
fi

# --- config must be complete BEFORE first start ----------------------------
#
# This matters. Home Assistant generates its own default configuration.yaml
# when one is missing, and that default has no `trusted_proxies`. Behind Caddy
# it then logs every request as 127.0.0.1 and IP banning bans the proxy.
# A silently misconfigured reverse-proxy setup is worse than a failed deploy,
# so this refuses rather than warns.

[ -d config ] || fail "config/ is missing - rsync this directory, do not copy files by hand"
[ -f config/configuration.yaml ] || fail "config/configuration.yaml is missing. Home Assistant would generate a default without trusted_proxies. Restore it from the repo."
pass "config/configuration.yaml present"

if [ -f config/.storage/core.config ]; then
  warn "existing Home Assistant data found - resuming, not re-onboarding"
fi

# The single most important hardening check: the runtime state that Home
# Assistant writes must be ignored by git.
if [ -f .gitignore ]; then
  if grep -q 'config/\.storage/' .gitignore; then
    pass ".gitignore covers config/.storage/"
  else
    warn ".gitignore exists but does not cover config/.storage/ - add it before committing"
  fi
  grep -q 'config/\*\.db' .gitignore || warn ".gitignore does not cover the recorder database"
else
  warn "no .gitignore - config/.storage/ holds auth tokens and must never be committed"
fi

if [ ! -f config/secrets.yaml ]; then
  warn "config/secrets.yaml missing - create it before referencing any !secret value"
fi

# --- start -----------------------------------------------------------------

echo
echo "== pulling image =="
docker compose pull

echo
echo "== starting =="
docker compose up -d

echo
echo "== waiting for the API (up to 180s) =="
for _ in $(seq 1 60); do
  if curl -fsS -m 3 http://127.0.0.1:8123/manifest.json >/dev/null 2>&1; then
    pass "Home Assistant is answering on 127.0.0.1:8123"
    echo
    echo "== verify =="
    printf '  container:  '
    docker inspect --format '{{.State.Status}} (health: {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}})' homeassistant 2>/dev/null || echo "not found"
    printf '  cpus cap:   '
    docker inspect --format '{{.HostConfig.NanoCpus}}' homeassistant 2>/dev/null | awk '{printf "%.1f CPU\n", $1/1000000000}'
    printf '  memory cap: '
    _mem="$(docker inspect --format '{{.HostConfig.Memory}}' homeassistant 2>/dev/null || echo 0)"
    if [ "${_mem:-0}" = "0" ]; then
      echo "NOT ENFORCED - this kernel cannot limit memory (see HARDENING.md 1.4)"
    else
      awk "BEGIN{printf \"%.1f GB\n\", ${_mem}/1024/1024/1024}"
    fi
    printf '  log driver: '
    docker inspect --format '{{.HostConfig.LogConfig.Type}} max-size={{index .HostConfig.LogConfig.Config "max-size"}}' homeassistant 2>/dev/null || echo unknown
    echo
    echo "next steps:"
    echo "  1. DNS    add '127.0.0.1 ha.home.arpa' to /etc/hosts on the Pi"
    echo "            add '192.0.2.10 ha.home.arpa' to /etc/hosts on each client"
    echo "  2. CADDY  append caddy/homeassistant.caddy to"
    echo "            ~/vigil/infra/auth/Caddyfile, then reload Caddy"
    echo "  3. OPEN   https://ha.home.arpa and finish onboarding"
    echo "  4. AUTH   enable two-factor on the owner account"
    echo "  5. MCP    Settings > System > AI > enable the MCP server"
    echo "  6. BACKUP add /home/owner/homeassistant/config to BACKUP_PATHS in"
    echo "            /etc/home-hub/backup.env - AFTER this directory exists"
    exit 0
  fi
  sleep 3
done

echo
fail "no answer after 180s - inspect with: docker logs --tail 50 homeassistant"
