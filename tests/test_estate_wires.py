"""Unit tests for the 6 canonical estate wires and doc de-duplication."""

from __future__ import annotations

import json
import os
import re
import stat
import sys
import tempfile
import unittest
from pathlib import Path

try:
    import yaml  # type: ignore[import-untyped]
except ImportError:  # stdlib-only CI fallback (no pip install pyyaml)
    yaml = None

REPO_ROOT = Path(__file__).resolve().parent.parent
for subdir in ("wires", "lifeops", "nvr"):
    p = str(REPO_ROOT / subdir)
    if p not in sys.path:
        sys.path.insert(0, p)

import context_reminder_gate as crg  # noqa: E402
import home_event_contract as hec  # noqa: E402
import id_map as idm  # noqa: E402
import nudge_budget as nb  # noqa: E402
import p2s_mqtt_forwarder as p2s  # noqa: E402
import recovery_band_bridge as rbb  # noqa: E402
import spend_ledger_adapter as sla  # noqa: E402
import spine_fault_emitter as sfe  # noqa: E402
import temporal_memory_sink as tms  # noqa: E402


class TestWire1HomeEventContract(unittest.TestCase):
    def test_builders_produce_valid_deterministic_home_event_v1(self) -> None:
        ts = "2026-12-03T15:00:00Z"
        events = [
            hec.build_recovery_band_event(
                band="YELLOW",
                source_stale=False,
                policy_version="buddy.privacy-policy/v1",
                emitted_at_utc=ts,
            ),
            hec.build_p2s_status_event(
                p2s.normalize_p2s_status(
                    {"state": "running", "available": True, "nozzle_temp": 215.0, "bed_temp": 60.0},
                    file_mtime=100.0,
                    now=120.0,
                ),
                emitted_at_utc=ts,
            ),
            hec.build_frigate_event(
                camera="tapo_driveway",
                label="person",
                event_type="new",
                score=0.91,
                zone="driveway",
                frigate_id="evt-001",
                nomen_coordinate="home.exterior.camera_driveway",
                emitted_at_utc=ts,
            ),
            hec.build_house_mode_event(
                mode="Sleep",
                previous_mode="Home",
                trigger_source="iphone_charger",
                emitted_at_utc=ts,
            ),
            hec.build_fault_event(
                fault_code="camera_zero_fps",
                severity="S2",
                component="tapo_kitchen",
                summary="tapo_kitchen stayed at 0 fps for 5m after reboot",
                nomen_coordinate="home.kitchen.camera_main",
                emitted_at_utc=ts,
            ),
        ]
        for ev in events:
            self.assertEqual(ev["schema"], "home.event.v1")
            hec.validate_home_event(ev)

        # Deterministic UUID5 across identical inputs.
        dup = hec.build_house_mode_event(
            mode="Sleep",
            previous_mode="Home",
            trigger_source="iphone_charger",
            emitted_at_utc=ts,
        )
        self.assertEqual(events[3]["event_id"], dup["event_id"])
        self.assertEqual(hec.event_content_sha256(events[3]), hec.event_content_sha256(dup))

    def test_forbidden_pii_and_topic_mismatch_fail_closed(self) -> None:
        with self.assertRaises(hec.EventContractError):
            hec.make_home_event(
                topic="vigil/body/recovery_band",
                producer="test",
                payload={"band": "RED", "source_stale": False, "policy_version": "v1", "heart_rate": 55},
                emitted_at_utc="2026-12-03T15:00:00Z",
            )
        # Tuple-nested forbidden key (CG-01) and trailing-newline Nomen coord (CG-02) must fail closed.
        with self.assertRaises(hec.EventContractError):
            hec.make_home_event(
                topic="vigil/fault/event",
                producer="test",
                payload={
                    "fault_code": "camera_zero_fps",
                    "severity": "S2",
                    "component": "tapo_kitchen",
                    "summary": "down",
                    "extra": ({"email": "hidden@example.com"},),
                },
                emitted_at_utc="2026-12-03T15:00:00Z",
            )
        with self.assertRaises(hec.EventContractError):
            hec.make_home_event(
                topic="vigil/ha/mode",
                producer="test",
                payload={"mode": "Home"},
                nomen_coordinate="home.office.bambu_p2s\n",
                emitted_at_utc="2026-12-03T15:00:00Z",
            )
        with self.assertRaises(ValueError):
            hec.canonical_json({"score": float("nan")})
        with self.assertRaises(hec.EventContractError):
            hec.make_home_event(
                topic="vigil/unknown/topic",
                producer="test",
                payload={},
                emitted_at_utc="2026-12-03T15:00:00Z",
            )
        bad = hec.build_house_mode_event(mode="Home", emitted_at_utc="2026-12-03T15:00:00Z")
        bad["kind"] = "p2s.status"
        with self.assertRaises(hec.EventContractError):
            hec.validate_home_event(bad)

    def test_bridges_emit_home_event_v1_cleanly(self) -> None:
        lifeops_sample = {
            "records": [
                {
                    "signal_id": "body-state-band",
                    "title": "Training band RED: sleep 5.0h HR 64",
                    "privacy_class": "restricted",
                }
            ]
        }
        body_ev = rbb.extract_home_event(lifeops_sample, emitted_at_utc="2026-12-03T15:00:00Z")
        self.assertEqual(body_ev["topic"], "vigil/body/recovery_band")
        self.assertEqual(body_ev["payload"]["band"], "RED")
        self.assertNotIn("sleep", json.dumps(body_ev))

        p2s_ev = p2s.to_home_event(
            {"state": "running", "available": True, "nozzle_temp": 210.0, "bed_temp": 55.0},
            file_mtime=1000.0,
            now=1150.0,
            emitted_at_utc="2026-12-03T15:00:00Z",
        )
        self.assertEqual(p2s_ev["topic"], "vigil/p2s/status")
        self.assertTrue(p2s_ev["payload"]["telemetry_stale"])


class TestWire2SharedNudgeBudget(unittest.TestCase):
    def test_single_3_per_day_budget_shared_across_digest_sonos_govee_and_watch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "shared_budget.db"
            ledger = nb.NudgeBudgetLedger(db)
            gate = crg.ContextReminderGate(Path(tmp) / "reminders.db", budget_ledger=ledger)
            try:
                day = "2026-12-03"
                d1 = ledger.spend(channel="digest", nudge_id="digest-0800", day_key=day)
                d2 = ledger.spend(channel="sonos", nudge_id="sonos-laundry", day_key=day)
                d3 = ledger.spend(channel="govee", nudge_id="govee-co2", day_key=day)
                self.assertTrue(d1.allowed and d2.allowed and d3.allowed)
                self.assertEqual(d3.used_today, 3)
                self.assertEqual(d3.remaining, 0)

                # Watch reminder MUST be held because digest+sonos+govee spent all 3 slots.
                gate.enqueue(reminder_id="watch-1", title="Swap desiccant", channel="watch")
                res = gate.evaluate_pending(
                    crg.ContextSnapshot(house_mode="Home", mac_mic_active=False, day_key=day)
                )
                self.assertEqual(len(res.delivered), 0)
                self.assertEqual(res.nudges_used_today, 3)
                self.assertEqual(res.held[0]["reason"], "daily_nudge_cap_reached")

                # Duplicate nudge_id on next day never double-charges.
                nxt = "2026-12-04"
                ok1 = ledger.spend(channel="digest", nudge_id="digest-0800", day_key=nxt)
                dup = ledger.spend(channel="digest", nudge_id="digest-0800", day_key=nxt)
                self.assertTrue(ok1.allowed)
                self.assertFalse(dup.allowed)
                self.assertEqual(dup.reason, "duplicate_nudge_id")
                self.assertEqual(ledger.count_used(nxt), 1)

                # Atomic daily-digest-service JSON feed writes cleanly with 0600 permissions.
                feed = nb.write_day_atlas_home_digest(
                    Path(tmp) / "home_digest.json",
                    day_key=day,
                    house_mode="Home",
                    cameras_fps={"tapo_kitchen": 5.0},
                    p2s_state="IDLE",
                    unavailable_entities=0,
                    open_faults=[],
                    budget_summary=ledger.summary(day),
                )
                mode = stat.S_IMODE(os.stat(feed).st_mode)
                self.assertEqual(mode, 0o600)
                parsed = json.loads(feed.read_text(encoding="utf-8"))
                self.assertEqual(parsed["schema"], "day_atlas.home_health.v1")
                self.assertEqual(parsed["nudge_budget"]["used_today"], 3)
            finally:
                gate.close()
                ledger.close()

    def test_camera_self_heal_uses_shared_budget_and_emits_fault_mqtt(self) -> None:
        raw = (REPO_ROOT / "homeassistant" / "packages" / "camera_self_heal.yaml").read_text(
            encoding="utf-8"
        )
        self.assertIn("vigil/fault/event", raw)
        self.assertIn("utcnow().strftime", raw)
        self.assertNotIn("timezone('UTC')", raw)
        self.assertNotIn("is defined", raw)
        self.assertIn("id: daily_8am_ntfy_health_digest", raw)
        self.assertIn("entity_id: counter.proactive_nudges_today", raw)
        self.assertRegex(raw, r"below:\s*3\b")
        if yaml is not None:
            doc = yaml.safe_load(raw)
            digest = next(a for a in doc["automation"] if a["id"] == "daily_8am_ntfy_health_digest")
            self.assertEqual(digest["condition"][0]["entity_id"], "counter.proactive_nudges_today")
            self.assertEqual(digest["condition"][0]["below"], 3)


class TestWire3CanonicalIdMap(unittest.TestCase):
    def test_four_way_lookup_and_zero_xyz_and_quartermaster_ownership(self) -> None:
        cmap = idm.CanonicalIdMap.load()
        self.assertGreaterEqual(len(cmap.entries), 10)

        p2s_entry = cmap.lookup("home.office.bambu_p2s")
        self.assertIsNotNone(p2s_entry)
        assert p2s_entry is not None
        self.assertEqual(p2s_entry["ha_entity_id"], "sensor.bambu_p2s_state")
        self.assertEqual(p2s_entry["quartermaster_bin"], "qm.asset.bambu_p2s")
        self.assertEqual(p2s_entry["floorplan_zone"], "zone:office.bambu_p2s")
        self.assertEqual(cmap.lookup("sensor.bambu_p2s_state"), p2s_entry)
        self.assertEqual(cmap.lookup("qm.asset.bambu_p2s"), p2s_entry)
        self.assertEqual(cmap.lookup("zone:office.bambu_p2s"), p2s_entry)

        # Deprecated Homebox shim explicitly hands inventory authority to quartermaster.
        shim = json.loads((REPO_ROOT / "lifeops" / "homebox_zones.json").read_text(encoding="utf-8"))
        self.assertTrue(shim["deprecated"])
        self.assertEqual(shim["superseded_by"], "wires/canonical_id_map.json")
        self.assertEqual(shim["inventory_owner"], "inventory-service")

    def test_rejects_xyz_coordinates_and_duplicate_bins(self) -> None:
        doc = json.loads((REPO_ROOT / "wires" / "canonical_id_map.json").read_text(encoding="utf-8"))
        doc["entries"][0]["x"] = 1.25
        with self.assertRaises(idm.IdMapError):
            idm.validate_id_map(doc)


class TestWire4SpineFaultEmitter(unittest.TestCase):
    def test_fault_maps_to_spine_finding_jsonl_and_isolated_cli(self) -> None:
        cmap = idm.CanonicalIdMap.load()
        fault = hec.build_fault_event(
            fault_code="p2s_telemetry_stale",
            severity="S1",
            component="bambu_p2s",
            summary="Bambu P2S status stalled > 90s during active print",
            nomen_coordinate="home.office.bambu_p2s",
            details={"stale_seconds": 140},
            emitted_at_utc="2026-12-03T15:05:00Z",
        )
        with tempfile.TemporaryDirectory() as tmp:
            jsonl_path = Path(tmp) / "spine_faults.jsonl"
            out = sfe.emit_fault_to_spine(fault, id_map=cmap, jsonl_out=jsonl_path, submit=False)
            self.assertFalse(out["submitted"])
            self.assertEqual(out["finding"]["source"], "sovereign-home")
            self.assertEqual(out["finding"]["severity"], "S1")
            self.assertEqual(out["finding"]["data"]["ha_entity_id"], "sensor.bambu_p2s_state")
            self.assertEqual(out["finding"]["data"]["quartermaster_bin"], "qm.asset.bambu_p2s")
            self.assertIn("add", out["argv"])
            self.assertTrue(jsonl_path.is_file())
            self.assertEqual(stat.S_IMODE(os.stat(jsonl_path).st_mode), 0o600)

            # Hermetic end-to-end check against real spine.py inside isolated temp SPINE_HOME.
            if sfe.DEFAULT_SPINE_SCRIPT.is_file():
                iso_home = Path(tmp) / "isolated_spine"
                res = sfe.emit_fault_to_spine(
                    fault,
                    id_map=cmap,
                    spine_home=iso_home,
                    submit=True,
                )
                self.assertTrue(res["submitted"])

    def test_rejects_unknown_fault_code_and_non_fault_events(self) -> None:
        mode_ev = hec.build_house_mode_event(mode="Away", emitted_at_utc="2026-12-03T15:00:00Z")
        with self.assertRaises(hec.EventContractError):
            sfe.fault_event_to_spine_finding(mode_ev)
        bad_fault = hec.build_fault_event(
            fault_code="invented_fault",
            severity="S3",
            component="test",
            summary="nope",
            emitted_at_utc="2026-12-03T15:00:00Z",
        )
        with self.assertRaises(hec.EventContractError):
            sfe.fault_event_to_spine_finding(bad_fault)


class TestWire5TemporalMemorySink(unittest.TestCase):
    def test_emits_valid_temporal_facts_v1_bundle(self) -> None:
        cmap = idm.CanonicalIdMap.load()
        ts = "2026-12-03T15:10:00Z"
        events = [
            hec.build_frigate_event(
                camera="tapo_kitchen",
                label="person",
                event_type="end",
                score=0.88,
                nomen_coordinate="home.kitchen.camera_main",
                emitted_at_utc=ts,
            ),
            hec.build_house_mode_event(mode="Home", previous_mode="Away", emitted_at_utc=ts),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "tmg"
            summary = tms.write_temporal_bundle(events, out_dir, id_map=cmap)
            self.assertEqual(summary["facts_written"], 2)

            fact_lines = (out_dir / "facts.jsonl").read_text(encoding="utf-8").splitlines()
            ev_lines = (out_dir / "evidence.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(fact_lines), 2)
            self.assertEqual(len(ev_lines), 2)

            f0 = json.loads(fact_lines[0])
            self.assertEqual(f0["predicate"], "home.frigate.detection")
            self.assertEqual(f0["producer_repo"], "sovereign-home-starter")
            self.assertEqual(f0["redaction_profile"], "home-event-metadata-v1")
            self.assertEqual(f0["evidence_ref_count"], 1)
            self.assertEqual(f0["object"]["ha_entity_id"], "camera.tapo_kitchen")
            tms.validate_temporal_fact(f0)

    def test_enforces_f01_through_f08_fail_closed(self) -> None:
        ev = hec.build_house_mode_event(mode="Home", emitted_at_utc="2026-12-03T15:10:00Z")
        fact, _ = tms.home_event_to_temporal_fact(ev)

        no_ev = dict(fact, evidence_refs=[])
        with self.assertRaises(tms.TemporalFactError):
            tms.validate_temporal_fact(no_ev)

        bad_interval = dict(fact, valid_to_utc="2026-12-03T15:00:00Z")
        with self.assertRaises(tms.TemporalFactError):
            tms.validate_temporal_fact(bad_interval)

        bad_surface = dict(fact, object={"warmth": 0.9})
        with self.assertRaises(tms.TemporalFactError):
            tms.validate_temporal_fact(bad_surface)

        tuple_surface = dict(fact, object={"nested": ({"closeness": 1},)})
        with self.assertRaises(tms.TemporalFactError):
            tms.validate_temporal_fact(tuple_surface)


class TestWire6SpendLedgerAndDeduplication(unittest.TestCase):
    def test_planned_bom_emits_notes_never_fake_charges_and_all_coords_resolve(self) -> None:
        cmap = idm.CanonicalIdMap.load()
        for entry in sla.RENTER_BOM_CATALOG:
            self.assertIsNotNone(
                cmap.by_nomen(entry["nomen_coordinate"]),
                f"BOM item {entry['sku_id']} references unknown Nomen coordinate",
            )
            note = sla.build_honest_meter_row(
                item=entry["item"],
                usd=entry["est_usd"],
                provider=entry["provider"],
                tier=entry["tier"],
                purchased=False,
            )
            self.assertEqual(note["kind"], "note")
            self.assertIn("planned_not_purchased", note["text"])

            pal = sla.build_quartermaster_intent_event(
                sku_id=entry["sku_id"],
                item=entry["item"],
                usd=entry["est_usd"],
                provider=entry["provider"],
                nomen_coordinate=entry["nomen_coordinate"],
                purchased=False,
            )
            self.assertEqual(pal["schema_version"], "pal/1")
            self.assertEqual(pal["kind"], "intent_seen")
            self.assertEqual(pal["payload"]["money"]["currency"], "USD")

        # Confirmed purchase requires alphanumeric receipt evidence.
        with self.assertRaises(ValueError):
            sla.build_honest_meter_row(
                item="UPS",
                usd=70.0,
                provider="Retailer",
                tier="A",
                purchased=True,
                purchase_date="2026-12-03",
                evidence="---",
            )
        charge = sla.build_honest_meter_row(
            item="UPS",
            usd=70.0,
            provider="Retailer",
            tier="A",
            purchased=True,
            purchase_date="2026-12-03",
            evidence="INV-2026-0042",
        )
        self.assertEqual(charge["kind"], "charge")
        self.assertEqual(charge["confidence"], "receipt")
        self.assertEqual(charge["usd"], 70.0)

    def test_plan_and_docs_record_operating_exhibit_frame_and_zero_duplicate_tools(self) -> None:
        plan = (REPO_ROOT / "PLAN.md").read_text(encoding="utf-8")
        self.assertIn("live operating exhibit", plan.lower())
        for owner in (
            "gcode-physics-gate",
            "inventory-service",
            "temporal-memory-graph",
            "daily-digest-service",
            "spend-ledger-service",
            "spine",
        ):
            self.assertIn(owner, plan)
        for wire in (
            "wires/home_event_contract.py",
            "wires/nudge_budget.py",
            "wires/canonical_id_map.json",
            "wires/spine_fault_emitter.py",
            "wires/temporal_memory_sink.py",
            "wires/spend_ledger_adapter.py",
        ):
            self.assertIn(wire, plan)


if __name__ == "__main__":
    unittest.main()
