"""Canonical estate wires for sovereign-home-starter.

Six thin adapters linking Home Assistant / home-hub to owned CDS estate repos
with zero duplicated tools:
1. home_event_contract.py  — single `home.event.v1` Pi <-> Mac MQTT contract
2. nudge_budget.py         — single 3/day nudge budget across digest/sonos/govee/watch
3. id_map.py               — single Nomen <-> HA <-> Quartermaster <-> floorplan ID map
4. spine_fault_emitter.py  — home fault emitter to the shared CDS spine queue
5. temporal_memory_sink.py — TemporalFact v1.0 emitter for temporal-memory-graph
6. spend_ledger_adapter.py — optional BOM tracker for spend-ledger-service / finance
"""
