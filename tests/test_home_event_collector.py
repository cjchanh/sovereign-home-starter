#!/usr/bin/env python3
"""Stdlib-only unit tests for wires/home_event_collector.py and nvr/archive_to_chronicle.sh."""

from __future__ import annotations

import json
import os
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WIRES_DIR = ROOT / "wires"
if str(WIRES_DIR) not in sys.path:
    sys.path.insert(0, str(WIRES_DIR))

import home_event_collector as col  # noqa: E402
from home_event_contract import EventContractError, build_fault_event, validate_home_event  # noqa: E402
from id_map import CanonicalIdMap  # noqa: E402
from nudge_budget import NudgeBudgetLedger  # noqa: E402
from spine_fault_emitter import emit_fault_to_spine  # noqa: E402


def _build_publish_packet(topic: str, payload: bytes, *, qos: int = 0, packet_id: int | None = None) -> bytes:
    topic_b = topic.encode("utf-8")
    body = struct.pack("!H", len(topic_b)) + topic_b
    if qos > 0:
        assert packet_id is not None
        body += struct.pack("!H", packet_id)
    body += payload
    hdr = 0x30 | ((qos & 0x03) << 1)
    return bytes([hdr]) + col._encode_remaining_length(len(body)) + body


class TestHomeEventCollectorUnit(unittest.TestCase):
    def setUp(self) -> None:
        self.id_map = CanonicalIdMap.load()

    def test_validate_broker_host_allows_loopback_and_tailscale_only(self) -> None:
        self.assertEqual(col.validate_broker_host("127.0.0.1"), "127.0.0.1")
        self.assertEqual(col.validate_broker_host("::1"), "::1")
        self.assertEqual(col.validate_broker_host("100.64.0.10"), "100.64.0.10")
        for bad in ("192.0.2.10", "8.8.8.8", "mqtt.local", "::ffff:100.64.0.10", "localhost"):
            with self.assertRaises(ValueError):
                col.validate_broker_host(bad)

    def test_mqtt_packet_builders_and_publish_parser(self) -> None:
        # [MQTT-3.1.2-22] password requires username
        with self.assertRaises(ValueError):
            col.build_mqtt_connect_packet("cid", username="", password="secret")

        pkt = col.build_mqtt_connect_packet("cid", username="u", password="p", keepalive=30)
        self.assertEqual(pkt[0], 0x10)

        sub = col.build_mqtt_subscribe_packet(7, ("frigate/events", "vigil/ha/mode"))
        self.assertEqual(sub[0], 0x82)

        pub = _build_publish_packet("vigil/ha/mode", b'{"mode":"Sleep"}', qos=1, packet_id=42)
        topic, payload, pid, qos = col.parse_mqtt_publish_frame(pub[0], pub[2:])
        self.assertEqual(topic, "vigil/ha/mode")
        self.assertEqual(payload, b'{"mode":"Sleep"}')
        self.assertEqual(pid, 42)
        self.assertEqual(qos, 1)

        # Reject QoS 2, QoS 3, packet_id == 0 on QoS 1, bad UTF-8 topic, oversized payload
        with self.assertRaises(col.MqttProtocolError):
            col.parse_mqtt_publish_frame(0x34, pub[2:])
        with self.assertRaises(col.MqttProtocolError):
            col.parse_mqtt_publish_frame(0x36, pub[2:])
        zero_pid_pub = _build_publish_packet("vigil/ha/mode", b'{"mode":"Home"}', qos=1, packet_id=0)
        with self.assertRaises(col.MqttProtocolError):
            col.parse_mqtt_publish_frame(zero_pid_pub[0], zero_pid_pub[2:])
        with self.assertRaises(col.MqttProtocolError):
            col.parse_mqtt_publish_frame(0x30, struct.pack("!H", 2) + b"\xff\xfe")
        oversized_body = struct.pack("!H", 1) + b"a" + (b"x" * (col.MAX_MQTT_PAYLOAD_BYTES + 1))
        with self.assertRaises(col.MqttProtocolError):
            col.parse_mqtt_publish_frame(0x30, oversized_body)

    def test_buffered_recv_preserves_partial_frame_across_socket_timeout_and_rejects_bad_varints(self) -> None:
        pub = _build_publish_packet("vigil/ha/mode", b'{"mode":"Home"}', qos=0)

        class TimeoutMidFrameSock:
            def __init__(self, frame: bytes) -> None:
                self._parts = [frame[:2], None, frame[2:6], None, frame[6:]]

            def recv(self, n: int) -> bytes:
                if not self._parts:
                    return b""
                item = self._parts.pop(0)
                if item is None:
                    raise socket.timeout("simulated idle timeout")
                return item

        sock = TimeoutMidFrameSock(pub)
        rx_buf = bytearray()
        parsed = None
        for _ in range(5):
            try:
                parsed = col.recv_mqtt_packet_buffered(sock, rx_buf)
                break
            except socket.timeout:
                continue
        self.assertIsNotNone(parsed)
        assert parsed is not None
        topic, payload, _, _ = col.parse_mqtt_publish_frame(parsed[0], parsed[1])
        self.assertEqual(topic, "vigil/ha/mode")
        self.assertEqual(payload, b'{"mode":"Home"}')

        # Non-minimal remaining-length varint rejected
        with self.assertRaises(col.MqttProtocolError):
            col.try_pop_mqtt_packet(bytearray(b"\x30\x80\x00"))
        # 5-byte varint rejected
        with self.assertRaises(col.MqttProtocolError):
            col.try_pop_mqtt_packet(bytearray(b"\x30\x80\x80\x80\x80\x01"))
        # Oversized frame rejected before allocating body
        with self.assertRaises(col.MqttProtocolError):
            col.try_pop_mqtt_packet(bytearray(b"\x30" + col._encode_remaining_length(1024 * 1024)))

    def test_adapt_raw_frigate_p2s_ha_fault_and_recovery_events(self) -> None:
        frigate_raw = {
            "type": "new",
            "after": {
                "id": "1733270400.123-abc",
                "camera": "tapo_driveway",
                "label": "person",
                "top_score": 0.91,
                "current_zones": ["driveway"],
                "frame_time": 1764720000.0,
            },
        }
        ev_f = col.adapt_mqtt_message("frigate/events", frigate_raw, id_map=self.id_map)
        validate_home_event(ev_f)
        self.assertEqual(ev_f["topic"], "vigil/frigate/event")
        self.assertEqual(ev_f["nomen_coordinate"], "home.exterior.camera_driveway")
        self.assertEqual(ev_f["payload"]["zone"], "driveway")

        # Raw P2S status MUST normalize VIGIL "printing" -> "RUNNING", infer available=True,
        # and preserve telemetry_stale=True and stale_seconds=180
        p2s_raw = {
            "ts": "2026-12-03T12:00:00Z",
            "state": "printing",
            "nozzle_temp": 220.5,
            "bed_temp": 60.0,
            "stale_seconds": 180,
            "telemetry_stale": True,
        }
        ev_p2s = col.adapt_mqtt_message("vigil/p2s/status", p2s_raw, id_map=self.id_map)
        validate_home_event(ev_p2s)
        self.assertEqual(ev_p2s["payload"]["state"], "RUNNING")
        self.assertTrue(ev_p2s["payload"]["available"])
        self.assertTrue(ev_p2s["payload"]["telemetry_stale"])
        self.assertEqual(ev_p2s["payload"]["stale_seconds"], 180)

        # Canonical HA template fault WITHOUT event_id (matches camera_self_heal.yaml)
        ha_fault_no_id = {
            "schema": "home.event.v1",
            "topic": "vigil/fault/event",
            "kind": "home.fault",
            "producer": "homeassistant.camera_self_heal",
            "emitted_at_utc": "2026-12-03T12:05:00Z",
            "privacy_class": "internal",
            "nomen_coordinate": "home.exterior.camera_driveway",
            "payload": {
                "fault_code": "camera_zero_fps",
                "severity": "S1",
                "component": "tapo_driveway",
                "summary": "Driveway camera at 0 fps",
            },
        }
        ev_fault = col.adapt_mqtt_message("vigil/fault/event", ha_fault_no_id, id_map=self.id_map)
        validate_home_event(ev_fault)
        self.assertEqual(len(ev_fault["event_id"]), 36)

        # Mismatched kind without event_id rejected
        bad_kind = dict(ha_fault_no_id, kind="p2s.status")
        with self.assertRaises(EventContractError):
            col.adapt_mqtt_message("vigil/fault/event", bad_kind, id_map=self.id_map)

        # Topic spoofing rejected
        with self.assertRaises(EventContractError):
            col.adapt_mqtt_message("vigil/ha/mode", ha_fault_no_id, id_map=self.id_map)

        # Non-finite float rejected
        with self.assertRaises(ValueError):
            col.parse_json_object(b'{"mode":"Home","x":NaN}')
        with self.assertRaises(ValueError):
            col.adapt_mqtt_message("vigil/p2s/status", {"state": "IDLE", "nozzle_temp": float("nan")})

        # Unknown topic rejected
        with self.assertRaises(EventContractError):
            col.adapt_mqtt_message("homeassistant/status", {"state": "online"})

    def test_replay_jsonl_routes_tmg_spine_and_day_atlas_digest_with_camera_norm_and_huge_line_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            replay_file = root / "events.jsonl"
            tmg_dir = root / "tmg"
            digest_dir = root / "digest"
            spine_jsonl = root / "spine.jsonl"
            budget_db = root / "budget.sqlite"

            ledger = NudgeBudgetLedger(budget_db)
            ledger.spend(channel="digest", nudge_id="morning-brief", day_key="2026-12-03")
            ledger.close()

            # Use 12:00 UTC so local day is 2026-12-03 in both UTC and UTC (public mirror parity)
            lines = [
                json.dumps(
                    {
                        "topic": "vigil/ha/mode",
                        "emitted_at_utc": "2026-12-03T12:00:00Z",
                        "payload": {"mode": "Away", "previous_mode": "Home"},
                    }
                ),
                json.dumps(
                    {
                        "topic": "frigate/stats",
                        "payload": {
                            "cameras": {
                                "tapo_driveway": {"camera_fps": 5.2},
                                "tapo_alley": {"camera_fps": 4.8},
                            }
                        },
                    }
                ),
                json.dumps(
                    {
                        "topic": "frigate/events",
                        "emitted_at_utc": "2026-12-03T13:00:00Z",
                        "payload": {
                            "type": "new",
                            "after": {
                                "id": "ev-driveway-1",
                                "camera": "tapo_driveway",
                                "label": "person",
                                "top_score": 0.88,
                                "current_zones": ["driveway"],
                            },
                        },
                    }
                ),
                # Hyphenated camera watchdog fault normalizes to tapo_driveway (zeroes the same key!)
                json.dumps(
                    {
                        "schema": "home.event.v1",
                        "topic": "vigil/fault/event",
                        "kind": "home.fault",
                        "producer": "camera_watchdog",
                        "emitted_at_utc": "2026-12-03T13:30:00Z",
                        "privacy_class": "internal",
                        "nomen_coordinate": None,
                        "payload": {
                            "fault_code": "camera_zero_fps",
                            "severity": "S1",
                            "component": "tapo-driveway",
                            "summary": "Camera tapo-driveway offline",
                        },
                    }
                ),
                # Stale running P2S (VIGIL "printing") -> auto-emits S1 p2s_telemetry_stale fault!
                json.dumps(
                    {
                        "topic": "vigil/p2s/status",
                        "emitted_at_utc": "2026-12-03T14:00:00Z",
                        "payload": {
                            "ts": "2026-12-03T14:00:00Z",
                            "state": "printing",
                            "nozzle_temp": 215.0,
                            "bed_temp": 60.0,
                            "stale_seconds": 145,
                            "telemetry_stale": True,
                        },
                    }
                ),
                # Oversized line (> 260 KiB) must be rejected cleanly without OOM
                '{"topic":"vigil/ha/mode","payload":{"pad":"' + ("a" * (col.MAX_REPLAY_LINE_BYTES + 100)) + '"}}',
                # Invalid topic increments rejected without aborting batch
                json.dumps({"topic": "unknown/topic", "payload": {"bad": 1}}),
            ]
            replay_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

            summary = col.replay_jsonl(
                replay_file,
                id_map=self.id_map,
                tmg_dir=tmg_dir,
                digest_dir=digest_dir,
                spine_jsonl=spine_jsonl,
                budget_db=budget_db,
                submit_spine=False,
            )
            self.assertEqual(summary["processed"], 7)
            self.assertEqual(summary["valid"], 5)
            self.assertEqual(summary["rejected"], 2)
            self.assertEqual(summary["faults_emitted"], 2)

            digest_path = digest_dir / "2026-12-03.json"
            self.assertEqual(stat.S_IMODE(digest_path.stat().st_mode), 0o600)
            digest = json.loads(digest_path.read_text(encoding="utf-8"))
            self.assertEqual(digest["schema"], "day_atlas.home_health.v1")
            self.assertEqual(digest["house_mode"], "Away")
            self.assertEqual(digest["p2s_state"], "RUNNING")
            # Real FPS from frigate/stats preserved for alley, driveway zeroed by fault!
            self.assertEqual(digest["cameras_fps"], {"tapo_alley": 4.8, "tapo_driveway": 0.0})
            self.assertEqual(digest["open_fault_codes"], ["camera_zero_fps", "p2s_telemetry_stale"])
            self.assertEqual(digest["nudge_budget"]["used_today"], 1)

    def test_spine_duplicate_exit_3_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_spine = root / "spine.py"
            fake_spine.write_text(
                "import sys\n"
                "sys.stderr.write('duplicate finding for source=sovereign-home key=home:disk_pressure:hdd\\n')\n"
                "sys.exit(3)\n",
                encoding="utf-8",
            )
            fake_spine.chmod(0o700)
            ev = build_fault_event(
                fault_code="disk_pressure",
                severity="S2",
                component="disk:/mnt/hdd",
                summary="Disk pressure 88%",
                emitted_at_utc="2026-12-03T12:00:00Z",
            )
            res = emit_fault_to_spine(ev, spine_script=fake_spine, submit=True)
            self.assertFalse(res["submitted"])
            self.assertTrue(res["deduplicated"])

    def test_password_file_preserves_spaces_and_symlink_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pw = root / "mqtt.pass"
            pw.write_text("  pass with spaces  \n", encoding="utf-8")
            pw.chmod(0o600)
            self.assertEqual(col.read_password_file(pw), "  pass with spaces  ")

            link = root / "link.jsonl"
            link.symlink_to(pw)
            with self.assertRaises(PermissionError):
                col.replay_jsonl(link)

    def test_loopback_mock_broker_connect_subscribe_and_publish(self) -> None:
        try:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("127.0.0.1", 0))
            srv.listen(1)
        except PermissionError:
            self.skipTest("loopback socket bind blocked by sandbox")
            return

        port = srv.getsockname()[1]
        received_puback: list[bytes] = []

        def broker_thread() -> None:
            try:
                conn, _ = srv.accept()
                with conn:
                    conn.settimeout(3.0)
                    hdr, _ = col.recv_mqtt_packet(conn)
                    assert (hdr >> 4) == 1
                    conn.sendall(b"\x20\x02\x00\x00")
                    hdr, body = col.recv_mqtt_packet(conn)
                    assert (hdr >> 4) == 8
                    pid = struct.unpack("!H", body[:2])[0]
                    suback_body = struct.pack("!H", pid) + b"\x00" * len(col.SUBSCRIBED_TOPICS)
                    conn.sendall(b"\x90" + col._encode_remaining_length(len(suback_body)) + suback_body)
                    payload = json.dumps({"mode": "Sleep", "previous_mode": "Home"}).encode("utf-8")
                    pub = _build_publish_packet("vigil/ha/mode", payload, qos=1, packet_id=9)
                    for idx in range(0, len(pub), 3):
                        conn.sendall(pub[idx : idx + 3])
                    ack_hdr, ack_body = col.recv_mqtt_packet(conn)
                    received_puback.append(bytes([ack_hdr]) + ack_body)
            finally:
                srv.close()

        t = threading.Thread(target=broker_thread, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                digest_dir = Path(tmp) / "digest"
                summary = col.run_mqtt_collector(
                    host="127.0.0.1",
                    port=port,
                    id_map=self.id_map,
                    digest_dir=digest_dir,
                    max_events=1,
                    max_reconnects=0,
                )
                self.assertEqual(summary["processed"], 1)
                self.assertEqual(summary["valid"], 1)
                self.assertEqual(summary["digests_written"], 1)
        finally:
            t.join(timeout=3.0)

        self.assertEqual(len(received_puback), 1)
        self.assertEqual(received_puback[0], b"\x40\x00\x09")


class TestArchiveToChronicleScript(unittest.TestCase):
    SCRIPT = ROOT / "nvr" / "archive_to_chronicle.sh"

    def test_bash_syntax_clean(self) -> None:
        proc = subprocess.run(["bash", "-n", str(self.SCRIPT)], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_dry_run_and_apply_archive_with_symlink_and_stock_rsync_compat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "frigate"
            exports = src / "exports"
            clips = src / "clips"
            exports.mkdir(parents=True)
            clips.mkdir(parents=True)
            (exports / "incident1.mp4").write_bytes(b"video-bytes-1")
            (clips / "clip1.mp4").write_bytes(b"clip-bytes-1")

            outside = root / "secret.txt"
            outside.write_text("do-not-copy\n", encoding="utf-8")
            (exports / "sneaky_link.mp4").symlink_to(outside)

            archive_root = root / "archive"
            # Force /usr/bin first when present so macOS stock openrsync is exercised!
            env = os.environ.copy()
            env["PATH"] = f"/usr/bin:/bin:{env.get('PATH', '')}"

            dry = subprocess.run(
                [
                    "bash",
                    str(self.SCRIPT),
                    "--dry-run",
                    "--src-root",
                    str(src),
                    "--archive-root",
                    str(archive_root),
                    "--date",
                    "2026-12-03",
                    "--include-clips",
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(dry.returncode, 0, dry.stderr)
            self.assertFalse(archive_root.exists())

            # Default mode archives into idempotent `current/` mirror (no daily recopy!)
            applied_cur = subprocess.run(
                [
                    "bash",
                    str(self.SCRIPT),
                    "--apply",
                    "--src-root",
                    str(src),
                    "--archive-root",
                    str(archive_root),
                    "--include-clips",
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(applied_cur.returncode, 0, applied_cur.stderr)
            self.assertTrue((archive_root / "current" / "exports" / "incident1.mp4").is_file())

            # Explicit --date archives to YYYY/MM/DD/{exports,clips}/
            applied = subprocess.run(
                [
                    "bash",
                    str(self.SCRIPT),
                    "--apply",
                    "--src-root",
                    str(src),
                    "--archive-root",
                    str(archive_root),
                    "--date",
                    "2026-12-03",
                    "--include-clips",
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(applied.returncode, 0, applied.stderr)
            dest = archive_root / "2026" / "12" / "03"
            archived_exp = dest / "exports" / "incident1.mp4"
            archived_clip = dest / "clips" / "clip1.mp4"
            self.assertTrue(archived_exp.is_file())
            self.assertTrue(archived_clip.is_file())
            self.assertFalse((dest / "exports" / "sneaky_link.mp4").exists())
            self.assertFalse((dest / "exports" / "sneaky_link.mp4").is_symlink())
            self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(archived_exp.stat().st_mode), 0o600)

            # Non-destructive --ignore-existing preserves original bytes
            (exports / "incident1.mp4").write_bytes(b"mutated-bytes")
            reapply = subprocess.run(
                [
                    "bash",
                    str(self.SCRIPT),
                    "--apply",
                    "--src-root",
                    str(src),
                    "--archive-root",
                    str(archive_root),
                    "--date",
                    "2026-12-03",
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(reapply.returncode, 0, reapply.stderr)
            self.assertEqual(archived_exp.read_bytes(), b"video-bytes-1")

    def test_refuses_bad_case_id_disjoint_bypass_and_trailing_slash_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "frigate"
            src.mkdir()
            arch = root / "archive"

            # Trailing-slash symlinked src-root must be refused
            src_link = root / "src_link"
            src_link.symlink_to(src)
            bad_src = subprocess.run(
                [
                    "bash",
                    str(self.SCRIPT),
                    "--src-root",
                    f"{src_link}/",
                    "--archive-root",
                    str(arch),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(bad_src.returncode, 0)

            # Bad case ID traversal
            bad_id = subprocess.run(
                [
                    "bash",
                    str(self.SCRIPT),
                    "--src-root",
                    str(src),
                    "--archive-root",
                    str(arch),
                    "--case-pack",
                    "../escape",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(bad_id.returncode, 0)

            # Disjointness bypass via ../ must be refused
            overlap_dotdot = subprocess.run(
                [
                    "bash",
                    str(self.SCRIPT),
                    "--src-root",
                    str(src),
                    "--archive-root",
                    str(arch),
                    "--case-pack",
                    "case-2026-12-03",
                    "--case-out-dir",
                    str(root / "same"),
                    "--case-key-dir",
                    f"{root / 'other'}/../same/keys",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(overlap_dotdot.returncode, 0)

            # Normalized /mnt/archive-drive traversal and --skip-mount-check bypass must both fail
            norm_bypass = subprocess.run(
                [
                    "bash",
                    str(self.SCRIPT),
                    "--dry-run",
                    "--src-root",
                    str(src),
                    "--archive-root",
                    "/tmp/../mnt/archive-drive/vigil-archive/frigate",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(norm_bypass.returncode, 0)

            skip_bypass = subprocess.run(
                [
                    "bash",
                    str(self.SCRIPT),
                    "--dry-run",
                    "--skip-mount-check",
                    "--src-root",
                    str(src),
                    "--archive-root",
                    "/mnt/archive-drive/vigil-archive/frigate",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(skip_bypass.returncode, 0)

    def test_frigate_stats_only_flushes_day_atlas_digest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl = root / "stats.jsonl"
            digest_dir = root / "digests"
            jsonl.write_text(
                json.dumps(
                    {
                        "topic": "frigate/stats",
                        "emitted_at_utc": "2026-12-03T18:00:00Z",
                        "payload": {
                            "cameras": {
                                "tapo_driveway": {"camera_fps": 4.75},
                                "tapo_alley": {"camera_fps": 0.0},
                            }
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            summary = col.replay_jsonl(jsonl, digest_dir=digest_dir)
            self.assertEqual(summary["valid"], 1)
            self.assertEqual(summary["digests_written"], 1)
            digest = json.loads((digest_dir / "2026-12-03.json").read_text(encoding="utf-8"))
            self.assertEqual(digest["cameras_fps"]["tapo_driveway"], 4.75)
            self.assertEqual(digest["cameras_fps"]["tapo_alley"], 0.0)


if __name__ == "__main__":
    unittest.main()
