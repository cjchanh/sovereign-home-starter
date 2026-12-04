"""Unit tests for self-healing cameras, zero-touch House Mode, Bambu P2S, and Nomen wiring."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
import threading
import unittest
from pathlib import Path

try:
    import yaml  # type: ignore[import-untyped]
except ImportError:  # stdlib-only CI fallback (no pip install pyyaml)
    yaml = None

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "nvr"))
sys.path.insert(0, str(REPO_ROOT / "nomen"))
sys.path.insert(0, str(REPO_ROOT / "gate"))

import actuator_gate as gate  # noqa: E402
import gate_mcp_bridge as bridge  # noqa: E402
import p2s_mqtt_forwarder as p2s  # noqa: E402


class TestPackagesAndDashboards(unittest.TestCase):
    def test_camera_self_heal_has_0fps_watchdog_4am_reboot_and_8am_digest(self) -> None:
        raw = (REPO_ROOT / "homeassistant" / "packages" / "camera_self_heal.yaml").read_text(
            encoding="utf-8"
        )
        for aid in ("camera_self_heal_zero_fps", "camera_rolling_4am_reboot", "daily_8am_ntfy_health_digest"):
            self.assertIn(f"id: {aid}", raw)
        self.assertIn("127.0.0.1:2586", raw)
        if yaml is not None:
            doc = yaml.safe_load(raw)
            ids = {a["id"] for a in doc["automation"]}
            self.assertIn("camera_self_heal_zero_fps", ids)
            self.assertIn("camera_rolling_4am_reboot", ids)
            self.assertIn("daily_8am_ntfy_health_digest", ids)
            self.assertIn("127.0.0.1:2586", doc["rest_command"]["ntfy_vigil_digest"]["url"])

    def test_house_mode_has_zero_touch_presence_and_sleep_guards(self) -> None:
        raw = (REPO_ROOT / "homeassistant" / "packages" / "house_mode.yaml").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("is defined", raw)
        for aid in (
            "house_mode_auto_away",
            "house_mode_auto_home",
            "house_mode_auto_sleep",
            "house_mode_auto_wake",
            "house_mode_enter_sleep",
        ):
            self.assertIn(f"id: {aid}", raw)
        if yaml is not None:
            doc = yaml.safe_load(raw)
            ids = {a["id"] for a in doc["automation"]}
            self.assertTrue(
                {
                    "house_mode_auto_away",
                    "house_mode_auto_home",
                    "house_mode_auto_sleep",
                    "house_mode_auto_wake",
                    "house_mode_enter_sleep",
                }.issubset(ids)
            )
            # Ensure Guest and Vacation are never overwritten by automatic sleep.
            auto_sleep = next(a for a in doc["automation"] if a["id"] == "house_mode_auto_sleep")
            mode_cond = next(
                c for c in auto_sleep["condition"] if c.get("entity_id") == "input_select.house_mode"
            )
            self.assertEqual(mode_cond["state"], "Home")

    def test_bambu_p2s_has_heat_creep_50c_guard_and_smoke_cutoff(self) -> None:
        raw = (REPO_ROOT / "homeassistant" / "packages" / "bambu_p2s.yaml").read_text(
            encoding="utf-8"
        )
        for aid in (
            "bambu_p2s_emergency_thermal_smoke_cutoff",
            "bambu_p2s_frozen_telemetry_alert",
            "bambu_p2s_safe_cooldown_auto_off",
            "bambu_p2s_voc_purifier_scrub",
        ):
            self.assertIn(f"id: {aid}", raw)
        self.assertIn("<= 50.0", raw)
        self.assertIn("> 5.0", raw)
        self.assertIn("cooldown_safe", raw)
        self.assertIn("nozzle_temp_measured", raw)
        self.assertIn("print_completed", raw)
        self.assertIn("activated-carbon", raw)
        self.assertNotIn("sensor.bambu_p2s_enclosure_temp", raw)
        self.assertNotIn("is defined", raw)
        if yaml is not None:
            doc = yaml.safe_load(raw)
            ids = {a["id"] for a in doc["automation"]}
            self.assertIn("bambu_p2s_emergency_thermal_smoke_cutoff", ids)

    def test_cameras_card_includes_p2s_and_uses_zero_direct_camera_ips(self) -> None:
        raw = (REPO_ROOT / "homeassistant" / "dashboards" / "cameras_card.yaml").read_text(
            encoding="utf-8"
        )
        entities = re.findall(r"camera_entity:\s*(\S+)", raw)
        self.assertIn("camera.bambu_p2s", entities)
        self.assertEqual(len(entities), 5)
        self.assertIn("live_provider: webrtc-card", raw)
        self.assertIn("https://home.arpa/stream/whep/p2s/whep", raw)
        self.assertNotIn("/webrtc/p2s", raw)
        # Must never open direct RTSP sockets to the 4 Tapo camera IPs.
        for ip in ("192.0.2.11", "192.0.2.12", "192.0.2.13", "192.0.2.14"):
            self.assertNotIn(f"rtsp://{ip}", raw)

    def test_frigate_pi5_config_has_persistent_db_yolo_generic_and_no_pi4_hwaccel(self) -> None:
        raw = (REPO_ROOT / "nvr" / "frigate.home-hub.yml").read_text(encoding="utf-8")
        self.assertIn('version: "0.18-0"', raw)
        self.assertIn("path: /config/db/frigate.db", raw)
        self.assertIn("model_type: yolo-generic", raw)
        self.assertIn("input_dtype: float", raw)
        self.assertIn("path: /config/db/models/yolov9-s-320.onnx", raw)
        self.assertIn("labelmap_path: /labelmap/coco-80.txt", raw)
        self.assertIn("genai: {}", raw)
        self.assertIn('listen: "127.0.0.1:1984"', raw)
        self.assertIn("rtsp://127.0.0.1:8554/tapo-kitchen_sub", raw)
        self.assertIn("threshold: 35", raw)
        self.assertNotIn("preset-rpi-64-h264", raw)
        self.assertNotIn("_main", raw)
        self.assertNotIn("- package", raw)
        compose = (REPO_ROOT / "nvr" / "docker-compose.home-hub.yml").read_text(encoding="utf-8")
        self.assertIn("0.18.3-standard-arm64", compose)
        self.assertIn("eclipse-mosquitto:2.0.22", compose)
        self.assertIn("mem_limit: 2048m", compose)
        caddy = (REPO_ROOT / "nvr" / "caddy" / "frigate.caddy").read_text(encoding="utf-8")
        self.assertIn("uri /auth/api/authz/forward-auth", caddy)


class TestP2SMqttForwarder(unittest.TestCase):
    def test_normalize_and_mqtt_packet_framing_and_loopback_enforcement(self) -> None:
        norm = p2s.normalize_p2s_status(
            {"state": "running", "progress": 42, "nozzle_temp": 215.5, "available": True},
            file_mtime=1000.0,
            now=1030.0,
            stale_after_seconds=90.0,
        )
        self.assertEqual(norm["state"], "RUNNING")
        self.assertEqual(norm["progress"], 42)
        self.assertAlmostEqual(norm["nozzle_temp"], 215.5)
        self.assertFalse(norm["telemetry_stale"])

        stale = p2s.normalize_p2s_status(
            {"state": "printing", "progress": 42, "nozzle_temp": 215.5},
            file_mtime=1000.0,
            now=1120.0,
            stale_after_seconds=90.0,
        )
        self.assertEqual(stale["state"], "RUNNING")
        self.assertTrue(stale["available"])
        self.assertTrue(stale["telemetry_stale"])
        self.assertEqual(stale["stale_seconds"], 120)

        idle_old = p2s.normalize_p2s_status(
            {"state": "idle", "progress": 0, "nozzle_temp": 25.0, "available": True},
            file_mtime=1000.0,
            now=1500.0,
            stale_after_seconds=90.0,
        )
        self.assertFalse(idle_old["telemetry_stale"])
        self.assertFalse(idle_old["cooldown_safe"])

        # Partial 0C IDLE report must never be cooldown_safe
        partial_zero = p2s.normalize_p2s_status(
            {"state": "idle", "nozzle_temp": 0.0, "available": True},
            file_mtime=1000.0,
            now=1005.0,
            stale_after_seconds=90.0,
        )
        self.assertFalse(partial_zero["nozzle_temp_measured"])
        self.assertFalse(partial_zero["cooldown_safe"])

        # Stale FINISH report (>90s) must never be cooldown_safe
        stale_finish = p2s.normalize_p2s_status(
            {"state": "finished", "nozzle_temp": 38.0, "nozzle_temp_measured": True, "available": True},
            file_mtime=1000.0,
            now=1181.0,
            stale_after_seconds=90.0,
        )
        self.assertTrue(stale_finish["print_completed"])
        self.assertFalse(stale_finish["cooldown_safe"])

        # Fresh confirmed FINISH with measured nozzle in (5, 50] IS cooldown_safe
        safe_finish = p2s.normalize_p2s_status(
            {"state": "finished", "nozzle_temp": 38.0, "nozzle_temp_measured": True, "available": True},
            file_mtime=1000.0,
            now=1020.0,
            stale_after_seconds=90.0,
        )
        self.assertTrue(safe_finish["print_completed"])
        self.assertTrue(safe_finish["nozzle_temp_measured"])
        self.assertTrue(safe_finish["cooldown_safe"])

        conn = p2s.build_mqtt_connect_packet("cid", username="frigate", password="secret")
        self.assertEqual(conn[0], 0x10)
        with self.assertRaises(ValueError):
            p2s.build_mqtt_connect_packet("cid", username="", password="secret")
        pub = p2s.build_mqtt_publish_packet("vigil/p2s/status", b"{}", retain=True)
        self.assertEqual(pub[0], 0x31)
        with self.assertRaises(ValueError):
            p2s.build_mqtt_publish_packet("vigil/+/status", b"{}")

        with self.assertRaises(ValueError):
            p2s.publish_loopback_mqtt(
                host="192.0.2.10",
                port=1883,
                topic="vigil/p2s/status",
                payload=b"{}",
                username="u",
                password="p",
            )


class TestNomenLockAndBridge(unittest.TestCase):
    def test_lock_file_hashes_match_live_bridge_binary_and_tool_definitions(self) -> None:
        lock = json.loads((REPO_ROOT / "nomen" / "home-tools.lock.json").read_text(encoding="utf-8"))
        self.assertEqual(lock["schema_version"], 1)
        expected_bin_hash = (
            "sha256:"
            + hashlib.sha256(
                (REPO_ROOT / "nomen" / "gate_mcp_bridge.py").read_bytes()
            ).hexdigest()
        )
        by_tool = {t["name"]: bridge.tool_definition_sha256(t) for t in bridge.TOOL_DEFINITIONS}
        self.assertEqual(len(lock["rows"]), len(by_tool))
        for row in lock["rows"]:
            tname = row["upstream"]["tool_name"]
            self.assertIn(tname, by_tool)
            self.assertEqual(row["definition_hash"], by_tool[tname])
            self.assertEqual(row["server_identity"]["detail"]["binary_hash"], expected_bin_hash)
            # Zero physical security or switch coordinates in locked home tools.
            self.assertNotIn("lock", row["coordinate"])
            self.assertNotIn("switch", row["coordinate"])

    def test_gate_mcp_bridge_reads_p2s_status_and_forwards_to_actuator_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = Path(tmp)
            p2s_file = tmpdir / "p2s-status.json"
            p2s_file.write_text(json.dumps({"state": "IDLE", "nozzle_temp": 34.0}), encoding="utf-8")
            res = bridge.execute_tool("home_printer_get", {}, p2s_status_path=p2s_file)
            self.assertEqual(res["state"], "IDLE")

            pol = tmpdir / "policy.json"
            pol.write_text(
                (REPO_ROOT / "gate" / "policy.json").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            os.chmod(pol, 0o600)
            tok = "T" * 32
            eng = gate.GateEngine(pol, state_db=tmpdir / "s.db", hmac_secret="S" * 40)
            try:
                srv = gate.create_server(
                    "127.0.0.1", 0, eng, origin_tokens={"ha-mcp": tok}, dry_run=True
                )
            except PermissionError:
                # Socket-restricted sandboxes (e.g. cds-pre-verify) block loopback bind;
                # verify the identical GateEngine policy path in-process.
                try:
                    ok_dec, ok_code = eng.dispatch_to_ha(
                        {
                            "origin": "ha-mcp",
                            "domain": "input_select",
                            "service": "select_option",
                            "entity_id": "input_select.house_mode",
                            "data": {"option": "Sleep"},
                        },
                        dry_run=True,
                    )
                    self.assertTrue(ok_dec.allowed)
                    self.assertEqual(ok_code, 200)
                    deny_dec, deny_code = eng.dispatch_to_ha(
                        {
                            "origin": "ha-mcp",
                            "domain": "climate",
                            "service": "set_temperature",
                            "entity_id": "climate.bedroom",
                            "data": {"temperature": 95.0},
                        },
                        dry_run=True,
                    )
                    self.assertFalse(deny_dec.allowed)
                    self.assertEqual(deny_code, 403)
                finally:
                    eng.close()
                return
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                gate_url = f"http://127.0.0.1:{port}/evaluate"
                ok = bridge.execute_tool(
                    "home_mode_set", {"option": "Sleep"}, gate_url=gate_url, bearer_token=tok
                )
                self.assertTrue(ok["allowed"])
                denied = bridge.execute_tool(
                    "home_climate_set",
                    {"entity_id": "climate.bedroom", "temperature": 95.0},
                    gate_url=gate_url,
                    bearer_token=tok,
                )
                self.assertFalse(denied["allowed"])
            finally:
                srv.shutdown()
                srv.server_close()
                eng.close()

    def test_bridge_refuses_non_loopback_gate_url_and_bad_rpc(self) -> None:
        with self.assertRaises(ValueError):
            bridge.call_gate({}, gate_url="http://192.0.2.10:8124/evaluate", bearer_token="T" * 32)
        with self.assertRaises(ValueError):
            bridge.call_gate({}, gate_url="http://user:pass@127.0.0.1:8124/evaluate", bearer_token="T" * 32)
        bad_params = bridge.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "home_mode_set", "arguments": "not-a-dict"}})
        self.assertIsNotNone(bad_params)
        assert bad_params is not None
        self.assertEqual(bad_params["error"]["code"], -32602)
        bad_frame = bridge.handle_rpc(["not-a-dict"])
        self.assertIsNotNone(bad_frame)
        assert bad_frame is not None
        self.assertEqual(bad_frame["error"]["code"], -32600)


if __name__ == "__main__":
    unittest.main()
