"""Unit tests for Personal AIOS Plug-in 1 (recovery band bridge, context reminders, restock, Homebox zones)."""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

try:
    import yaml  # type: ignore[import-untyped]
except ImportError:  # stdlib-only CI fallback (no pip install pyyaml)
    yaml = None

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "lifeops"))

import context_reminder_gate as crg  # noqa: E402
import recovery_band_bridge as rbb  # noqa: E402


def _sample_lifeops_event(
    band: str = "RED",
    *,
    privacy_class: str = "restricted",
    stale: bool = False,
) -> dict:
    suffix = " (data stale)" if stale else ""
    return {
        "source": "manual_checkin",
        "mode": "read_only_live",
        "pulled_at": "2026-12-03T12:00:00Z",
        "records": [
            {
                "signal_id": "body-state-gym-cadence",
                "kind": "cadence",
                "title": "Gym session private detail HR 52 sleep 6.1h",
                "privacy_class": "private",
            },
            {
                "signal_id": "body-state-band",
                "kind": "task",
                "domain": "body",
                "title": f"Training band {band}: sensitive clinical note Rx dosage 50mg{suffix}",
                "privacy_class": privacy_class,
            },
        ],
    }


class TestRecoveryBandBridge(unittest.TestCase):
    def test_extracts_only_coarse_enum_with_zero_health_pii(self) -> None:
        for raw_band, expected in (
            ("GREEN", "GREEN"),
            ("YELLOW", "YELLOW"),
            ("RED", "RED"),
            ("UNKNOWN", "YELLOW"),
        ):
            out = rbb.extract_coarse_recovery_band(_sample_lifeops_event(raw_band))
            self.assertEqual(out["band"], expected)
            self.assertEqual(
                set(out.keys()), {"schema", "band", "source_stale", "policy_version"}
            )
            serialized = json.dumps(out)
            # Zero titles, health stats, or personal text may cross the boundary.
            for forbidden in ("Training band", "sensitive", "clinical", "Rx", "50mg", "HR 52", "sleep"):
                self.assertNotIn(forbidden, serialized)

    def test_unknown_or_missing_privacy_class_fails_closed(self) -> None:
        with self.assertRaises(rbb.PrivacyGateError):
            rbb.extract_coarse_recovery_band(_sample_lifeops_event("RED", privacy_class="mystery"))
        with self.assertRaises(rbb.PrivacyGateError):
            rbb.extract_coarse_recovery_band(_sample_lifeops_event("RED", privacy_class=""))

    def test_broker_host_restricts_to_loopback_or_tailnet_only(self) -> None:
        self.assertEqual(rbb._validate_private_broker_host("127.0.0.1"), "127.0.0.1")
        self.assertEqual(rbb._validate_private_broker_host("100.64.0.10"), "100.64.0.10")
        for bad in ("8.8.8.8", "192.168.1.50", "192.0.2.10", "broker.example.com"):
            with self.assertRaises(rbb.PrivacyGateError):
                rbb._validate_private_broker_host(bad)

    def test_symlink_lifeops_file_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = Path(tmp)
            real = tmpdir / "real.json"
            real.write_text(json.dumps(_sample_lifeops_event("GREEN")), encoding="utf-8")
            link = tmpdir / "link.json"
            os.symlink(real, link)
            with self.assertRaises(rbb.PrivacyGateError):
                rbb.load_lifeops_event_readonly(link)


class TestContextReminderGate(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "reminders.db"
        self.gate = crg.ContextReminderGate(self.db_path, max_daily_nudges=3)

    def tearDown(self) -> None:
        self.gate.close()
        self.tmp.cleanup()

    def test_holds_when_away_sleep_guest_or_mic_active(self) -> None:
        self.gate.enqueue(reminder_id="r1", title="Swap P2S spool", privacy_class="internal")

        for mode in ("Away", "Sleep", "Guest", "Vacation"):
            res = self.gate.evaluate_pending(
                crg.ContextSnapshot(house_mode=mode, mac_mic_active=False, day_key="2026-12-03")
            )
            self.assertEqual(len(res.delivered), 0)
            self.assertEqual(res.nudges_used_today, 0)

        mic_busy = self.gate.evaluate_pending(
            crg.ContextSnapshot(house_mode="Home", mac_mic_active=True, day_key="2026-12-03")
        )
        self.assertEqual(len(mic_busy.delivered), 0)
        self.assertEqual(mic_busy.held[0]["reason"], "mac_mic_active")

    def test_hard_cap_of_3_proactive_nudges_per_day_persists_across_restart(self) -> None:
        for i in range(1, 5):
            self.gate.enqueue(
                reminder_id=f"r{i}",
                title=f"Quick reminder {i}",
                privacy_class="internal",
            )

        ctx = crg.ContextSnapshot(house_mode="Home", mac_mic_active=False, day_key="2026-12-03")
        res = self.gate.evaluate_pending(ctx)
        self.assertEqual(len(res.delivered), 3)
        self.assertEqual(res.nudges_used_today, 3)
        self.assertEqual(len(res.held), 1)
        self.assertEqual(res.held[0]["reason"], "daily_nudge_cap_reached")

        # Restart gate on same DB: 4th item stays held today, releases tomorrow.
        self.gate.close()
        self.gate = crg.ContextReminderGate(self.db_path, max_daily_nudges=3)
        same_day = self.gate.evaluate_pending(ctx)
        self.assertEqual(len(same_day.delivered), 0)
        self.assertEqual(same_day.held[0]["reason"], "daily_nudge_cap_reached")

        next_day = self.gate.evaluate_pending(
            crg.ContextSnapshot(house_mode="Home", mac_mic_active=False, day_key="2026-12-04")
        )
        self.assertEqual(len(next_day.delivered), 1)
        self.assertEqual(next_day.delivered[0]["reminder_id"], "r4")
        self.assertEqual(next_day.nudges_used_today, 1)

    def test_restricted_title_stripped_from_outward_projection(self) -> None:
        self.gate.enqueue(
            reminder_id="med1",
            title="Private sensitive health reminder",
            label="health_check",
            privacy_class="restricted",
        )
        res = self.gate.evaluate_pending(
            crg.ContextSnapshot(house_mode="Home", mac_mic_active=False, day_key="2026-12-03")
        )
        self.assertEqual(len(res.delivered), 1)
        self.assertNotIn("title", res.delivered[0])
        self.assertEqual(res.delivered[0]["label"], "health_check")

    def test_unknown_privacy_class_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.gate.enqueue(reminder_id="bad", title="x", privacy_class="unclassified")


class TestPlugin1YamlAndZones(unittest.TestCase):
    def test_recovery_mode_package_enforces_2200_wind_down_and_020_sonos_cap(self) -> None:
        raw = (REPO_ROOT / "homeassistant" / "packages" / "recovery_mode.yaml").read_text(
            encoding="utf-8"
        )
        self.assertIn('at: "22:00:00"', raw)
        self.assertIn("0.20", raw)
        self.assertIn("vigil/body/recovery_band", raw)
        self.assertNotIn("is defined", raw)
        if yaml is not None:
            doc = yaml.safe_load(raw)
            self.assertEqual(doc["automation"][0]["trigger"][0]["at"], "22:00:00")

    def test_quick_reminders_package_enforces_3_per_day_and_idle_mic(self) -> None:
        raw = (REPO_ROOT / "homeassistant" / "packages" / "quick_reminders.yaml").read_text(
            encoding="utf-8"
        )
        self.assertRegex(raw, r"maximum:\s*3\b")
        self.assertIn("entity_id: input_boolean.mac_mic_active", raw)
        self.assertRegex(raw, r"below:\s*3\b")
        if yaml is not None:
            doc = yaml.safe_load(raw)
            self.assertEqual(doc["counter"]["proactive_nudges_today"]["maximum"], 3)
            seq = doc["script"]["deliver_context_nudge"]["sequence"]
            self.assertTrue(any(s.get("entity_id") == "input_boolean.mac_mic_active" for s in seq))
            self.assertTrue(any(s.get("below") == 3 for s in seq))

    def test_quick_restock_uses_native_todo_with_no_grocy(self) -> None:
        raw = (REPO_ROOT / "homeassistant" / "packages" / "quick_restock.yaml").read_text(
            encoding="utf-8"
        )
        self.assertIn("todo.grocery_reup", raw)
        self.assertIn("id: restock_nfc_tag_scanned", raw)
        self.assertIn("default('', true)", raw)
        non_comment = "\n".join(
            ln for ln in raw.splitlines() if not ln.lstrip().startswith("#")
        ).lower()
        self.assertNotIn("grocy", non_comment)
        if yaml is not None:
            doc = yaml.safe_load(raw)
            self.assertNotIn("grocy", json.dumps(doc).lower())
            self.assertIn("restock_nfc_tag_scanned", {a["id"] for a in doc["automation"]})

    def test_homebox_zones_use_nomen_format_and_zero_xyz_coordinates(self) -> None:
        doc = json.loads((REPO_ROOT / "lifeops" / "homebox_zones.json").read_text(encoding="utf-8"))
        pat = re.compile(doc["zone_pattern"])
        self.assertGreaterEqual(len(doc["zones"]), 5)
        for z in doc["zones"]:
            self.assertRegex(z["zone_id"], pat)
            for forbidden_coord in ("x", "y", "z", "coords", "coordinates", "xyz"):
                self.assertNotIn(forbidden_coord, z)


if __name__ == "__main__":
    unittest.main()
