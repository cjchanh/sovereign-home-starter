# Sovereign Home Starter — Renter-Safe Architecture Plan

**Portfolio Frame:** **Sovereign Home OS — a live operating exhibit** for local-first
smart-home safety gates (`gate/actuator_gate.py`), deterministic tool governance (`nomen/`),
and clean event contracts (`wires/`).
**Hard Rules:** `100%` renter-safe (`0` wall wiring, `0` drywall holes, packs into `1` box
in `30` minutes) · Local-first · Tailnet-only · `$0` subscriptions · Manual fallback always works.

## 1. Architecture Overview

- **Host ceiling:** Pin container memory limits (`sum(mem_limit) <= 5.2 GiB` on an `8 GB` SBC).
- **Single-producer RTSP rule:** Only `mediamtx` connects to camera IPs (`192.0.2.11..14:554`).
  Frigate and dashboards read strictly from loopback `127.0.0.1:18554` or WebRTC `:8889`.
- **Fail-closed safety gate:** `gate/actuator_gate.py` holds the Home Assistant token on
  loopback `127.0.0.1:8124`, enforces Bearer auth and `gate/policy.json`, and hard-denies
  locks, alarms, covers, switches, and control-plane services from LLM/MCP/voice origins.
- **Zero-touch ergonomics:** `homeassistant/packages/` ships `house_mode.yaml`,
  `adaptive_lighting.yaml`, `camera_self_heal.yaml`, `bambu_p2s.yaml`, `recovery_mode.yaml`,
  `quick_reminders.yaml`, and `quick_restock.yaml`.

## 2. Six Canonical Wires (`wires/`)

| Wire | File | Role |
|---|---|---|
| **1. Event contract** | `wires/home_event_contract.py` | Single `home.event.v1` MQTT schema across `5` topics with fail-closed PII blocking. |
| **2. Single nudge budget** | `wires/nudge_budget.py` | One `3/day` cap shared across `digest`, `sonos`, `govee`, and `watch`, plus `daily-digest-service` JSON export. |
| **3. Canonical ID map** | `wires/canonical_id_map.json` | Maps Nomen coordinates, HA entities, `inventory-service` bins, and 2D floorplan zones (`0` XYZ coords). |
| **4. Fault queue path** | `wires/spine_fault_emitter.py` | Emits home faults to the shared `spine` findings CLI (`add` / JSONL ingest). |
| **5. Temporal memory sink** | `wires/temporal_memory_sink.py` | Emits `TemporalFact` v1.0 + `EvidenceRef` JSONL for `temporal-memory-graph` (no duplicate vector DB). |
| **6. Spend ledger path** | `wires/spend_ledger_adapter.py` | Exports planned BOM as `spend-ledger-service` notes and `inventory-service` `pal/1` intents (`gcode-physics-gate` handles pre-print gating). |
