# Canonical Estate Wires (`wires/`)

Six thin adapters connect `sovereign-home-starter` to Owner's existing CDS estate
repositories with **zero duplicated tools** and **zero competing stores**.

| Wire | File | Estate Consumer / Owner | Replaces / Prevents |
|---|---|---|---|
| **1. Event Contract** | `home_event_contract.py` + `home_event_v1.schema.json` | Sole Pi <-> Mac MQTT seam (`vigil/body/recovery_band`, `vigil/p2s/status`, `vigil/frigate/event`, `vigil/ha/mode`, `vigil/fault/event`) | Ad-hoc untyped MQTT JSON |
| **2. Single Nudge Budget** | `nudge_budget.py` | `lifeops-policy-service` + `daily-digest-service` (single `3/day` cap across `digest`, `sonos`, `govee`, `watch`) | Separate nudge stores + duplicate `08:00` morning brief |
| **3. Canonical ID Map** | `canonical_id_map.json` + `id_map.py` | `inventory-service` + `homeassistant/tools/inventory.py` + `nomen` (`Nomen <-> HA <-> Quartermaster <-> floorplan`, `0` XYZ coords) | Homebox + competing inventory lists |
| **4. Spine Findings Path** | `spine_fault_emitter.py` | `~/.agents/spine/spine.py` (`add` / `ingest --source file`; never copies spine or touches its DB directly) | Faults buried only in `ntfy` text |
| **5. Temporal Memory Sink** | `temporal_memory_sink.py` | `temporal-memory-graph` (`TemporalFact` v1.0 + `EvidenceRef`, F-01..F-08 enforced) | New `SQLite-vec` home memory store |
| **6. Spend Ledger Path** | `spend_ledger_adapter.py` | `spend-ledger-service` (`ledger.jsonl`) + `inventory-service` (`pal/1` `intent_seen` / `order_placed`) | Unlinked BOM spreadsheets; planned items emit `note`, never fake `charge` |
| **7. Live MQTT Collector** | `home_event_collector.py` | Loopback/Tailscale Mosquitto subscriber (`frigate/events`, `vigil/*`) feeding Wires 2, 4, and 5 + `--replay-jsonl` offline replay | Unwired MQTT topics and dropped Pi sentinel faults |

## Estate Ownership Boundaries (Zero Duplication)

- **Pre-print 3D physics gate:** `gcode-physics-gate` (`.gcode`/`.3mf` 2.5D simulation) + `mount-kit`.
- **Live print video defect monitoring:** `print-quality-gates` + M4 Max `ha-llmvision` (`Gemma 3`).
- **Governance proxy & enum linting:** Installed `nomen` + `nomen-lint` binaries (`nomen/` here holds config, lockfile, and thin stdio bridge only).
- **Physical inventory & 2D floorplan:** `inventory-service` + `homeassistant/tools/inventory.py` (no Homebox, no Grocy).
- **Vision / OCR plate capture:** `vision-ocr-service` (no separate vision pipeline).
- **3D display / TV cockpit:** `spatial-graph-viewer` + `tv-dashboard` (port `8099` reserved).
