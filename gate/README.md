# Deterministic Actuator Safety Gate (`HARDENING.md §2.1`)

**Rule:** The model proposes. Deterministic code disposes.

This zero-dependency Python 3 sidecar sits between `homeassistant-ai/ha-mcp`
(or any local agent) and Home Assistant's service API (`127.0.0.1:8123`).

## Security Properties

- **Fail-closed default deny:** Missing, corrupt, symlinked, or group/world-writable
  `policy.json` or `--state-db` denies every request.
- **Per-origin Bearer authentication:** HTTP `POST /evaluate` requires an
  authenticated `Authorization: Bearer` token from `GATE_ORIGIN_TOKENS_JSON` and
  derives `origin` server-side so vision/OCR callers cannot spoof `ha-mcp`.
- **Target-selector & key allowlists:** Hard-rejects `entity_id`, `device_id`,
  `area_id`, `floor_id`, and `label_id` inside `data`; enforces strict per-service
  key allowlists (`climate.set_temperature` accepts Fahrenheit `{"temperature"}`
  only; privileged calls require `data == {}`).
- **Vision isolation:** `ha-llmvision` and `camera_ocr` receive `0` tool
  execution privileges (even `light.turn_on` is denied).
- **Persistent replay & cooldown protection:** Live mode (`--live`) requires a
  persistent SQLite `--state-db` surviving crashes/restarts, single-use
  HMAC-SHA256 nonces bound to canonical `data`, and `>= 10s` per-entity cooldowns.
- **DoS & redirect hardening:** Loopback bind (`127.0.0.1` / `::1`) only, loopback
  `ha_base_url` validation, HTTP redirects refused (no `Authorization` leak),
  `2.0s` read timeout, `16 KiB` body cap, and `32`-request concurrency cap.

## Local Run & Test

```bash
chmod 600 gate/policy.json
python3 -m unittest discover -s tests
```
