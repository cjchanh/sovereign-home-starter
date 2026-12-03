# Personal AIOS — Plug-in 1 (Signal Check + Buddy OS + Binary Restock + Quartermaster Zones)

Strictly scoped, renter-portable Personal AIOS layer with **zero Grocy**,
**zero Homebox**, and **zero per-bin `(X, Y, Z)` coordinates**. All cross-repo
seams route through [`wires/`](../wires/README.md).

## Components

1. **`recovery_band_bridge.py` (`Signal Check -> Buddy Privacy Policy -> home.event.v1`):**
   - Reads `body_state_lifeops.json` read-only (refuses symlinks).
   - Validates all records fail-closed through `buddy_os/privacy_policy.py`.
   - Publishes ONLY `{"schema", "band": "GREEN|YELLOW|RED", "source_stale", "policy_version"}`
     (or a `home.event.v1` envelope via `extract_home_event()`) to
     `vigil/body/recovery_band` over loopback or Tailscale (`0` raw health PII,
     `0` titles, `0` cloud egress).
2. **`homeassistant/packages/recovery_mode.yaml`:**
   - Shifts `Adaptive Lighting` evening wind-down `30` min earlier (`22:00`) on `RED` days.
   - Caps morning Sonos brief volume at `<= 0.20` with a gentle tone on `RED` days.
3. **`context_reminder_gate.py` + `wires/nudge_budget.py` + `homeassistant/packages/quick_reminders.yaml`:**
   - Holds non-urgent Watch/iOS quick captures until `house_mode == Home` and
     `input_boolean.mac_mic_active == off`.
   - Delegates daily counting to ONE shared `NudgeBudgetLedger` (`MAX_DAILY_NUDGES = 3`)
     spent across `digest`, `sonos`, `govee`, and `watch`.
   - Minimizes `restricted` / `clinical_phi` titles outward per Buddy OS privacy policy.
4. **`homeassistant/packages/quick_restock.yaml` + `wires/canonical_id_map.json`:**
   - Binary NFC (`tag_id: restock_<item>`) and voice restock straight into
     `todo.grocery_reup` (no Grocy container, no barcode/expiry churn).
   - Physical bins and 2D floorplan zones live in `inventory-service` via
     `wires/canonical_id_map.json` (`homebox_zones.json` is retained only as a
     deprecated compatibility shim).
