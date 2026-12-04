"""Stdlib-only unit tests for deploy_home_hub.sh, check_ha_config.sh, and render_secrets.py."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import render_secrets as rs  # noqa: E402


class TestDeployScript(unittest.TestCase):
    SCRIPT = REPO_ROOT / "scripts" / "deploy_home_hub.sh"

    def test_bash_syntax_and_manifest_only_receipt(self) -> None:
        syn = subprocess.run(["bash", "-n", str(self.SCRIPT)], capture_output=True, text=True, check=False)
        self.assertEqual(syn.returncode, 0, syn.stderr)

        with tempfile.TemporaryDirectory() as tmp:
            receipt = Path(tmp) / "deploy-receipt.json"
            proc = subprocess.run(
                [
                    "bash",
                    str(self.SCRIPT),
                    "--dry-run",
                    "--manifest-only",
                    "--receipt-out",
                    str(receipt),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            summary = json.loads(proc.stdout.strip())
            self.assertEqual(summary["mode"], "dry-run")
            self.assertEqual(summary["rsync_status"], "skipped_manifest_only")
            self.assertGreaterEqual(summary["file_count"], 20)
            self.assertEqual(stat.S_IMODE(receipt.stat().st_mode), 0o600)
            data = json.loads(receipt.read_text(encoding="utf-8"))
            self.assertEqual(data["schema"], "sovereign_home_deploy_v1")
            self.assertIn("nvr/mosquitto/mosquitto.conf", data["files"])
            self.assertIn("homeassistant/packages/bambu_p2s.yaml", data["files"])


class TestHaConfigGate(unittest.TestCase):
    SCRIPT = REPO_ROOT / "scripts" / "check_ha_config.sh"

    def test_offline_gate_passes_repo_packages_and_rejects_bad_package(self) -> None:
        syn = subprocess.run(["bash", "-n", str(self.SCRIPT)], capture_output=True, text=True, check=False)
        self.assertEqual(syn.returncode, 0, syn.stderr)

        ok = subprocess.run(
            ["bash", str(self.SCRIPT), "--offline"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("HA_OFFLINE_CHECK_PASS", ok.stdout)

        with tempfile.TemporaryDirectory() as tmp:
            bad_pkg_dir = Path(tmp) / "packages"
            bad_pkg_dir.mkdir()
            (bad_pkg_dir / "broken.yaml").write_text(
                "automation:\n  - id: bad_dup\n    alias: '{{ unclosed'\n  - id: bad_dup\n    alias: 'x is defined'\n",
                encoding="utf-8",
            )
            bad = subprocess.run(
                ["bash", str(self.SCRIPT), "--offline", "--pkg-dir", str(bad_pkg_dir)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("is defined", bad.stderr)


class TestRenderSecrets(unittest.TestCase):
    def test_dry_run_and_apply_never_print_secret_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tmpl = root / "config.env.tmpl"
            tmpl.write_text(
                "TAPO_RTSP_PASS={{SECRET:TAPO_RTSP_PASS}}\n"
                "FRIGATE_MQTT_PASSWORD={{SECRET:FRIGATE_MQTT_PASSWORD}}\n"
                "HA_TOKEN={{SECRET:HA_TOKEN}}\n",
                encoding="utf-8",
            )
            env_file = root / "vault.env"
            secret_rtsp = "CleanTapoPass2026"
            secret_mqtt = "MqttSuperSecretValue99"
            secret_ha = "HaTokenSecretValue88"
            env_file.write_text(
                f"TAPO_RTSP_PASS={secret_rtsp}\n"
                f"FRIGATE_MQTT_PASSWORD={secret_mqtt}\n"
                f"HA_TOKEN={secret_ha}\n",
                encoding="utf-8",
            )
            os.chmod(env_file, 0o600)

            out_file = root / "rendered.env"
            dry = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "scripts" / "render_secrets.py"),
                    "--template",
                    str(tmpl),
                    "--env-file",
                    str(env_file),
                    "--dry-run",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(dry.returncode, 0, dry.stderr)
            for s in (secret_rtsp, secret_mqtt, secret_ha):
                self.assertNotIn(s, dry.stdout)
                self.assertNotIn(s, dry.stderr)
            dry_json = json.loads(dry.stdout.strip())
            self.assertTrue(dry_json["ok"])
            self.assertEqual(dry_json["keys"]["TAPO_RTSP_PASS"], "PRESENT")

            applied = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "scripts" / "render_secrets.py"),
                    "--template",
                    str(tmpl),
                    "--env-file",
                    str(env_file),
                    "--out",
                    str(out_file),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(applied.returncode, 0, applied.stderr)
            for s in (secret_rtsp, secret_mqtt, secret_ha):
                self.assertNotIn(s, applied.stdout)
                self.assertNotIn(s, applied.stderr)
            self.assertEqual(stat.S_IMODE(out_file.stat().st_mode), 0o600)
            rendered = out_file.read_text(encoding="utf-8")
            self.assertIn(f"TAPO_RTSP_PASS={secret_rtsp}", rendered)
            self.assertIn(f"HA_TOKEN={secret_ha}", rendered)

    def test_rejects_bad_rtsp_chars_permissive_env_and_symlink_output(self) -> None:
        _, rep = rs.render_template("P={{SECRET:TAPO_RTSP_PASS}}", {"TAPO_RTSP_PASS": "bad@pass/1"})
        self.assertFalse(rep["ok"])
        self.assertEqual(rep["keys"]["TAPO_RTSP_PASS"], "INVALID")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_file = root / "loose.env"
            env_file.write_text("HA_TOKEN=abc\n", encoding="utf-8")
            os.chmod(env_file, 0o644)
            with self.assertRaises(PermissionError):
                rs.load_env_file(env_file)

            target = root / "real.env"
            target.write_text("orig", encoding="utf-8")
            link = root / "link.env"
            link.symlink_to(target)
            with self.assertRaises(ValueError):
                rs.write_secret_file_atomic(link, "new")


if __name__ == "__main__":
    unittest.main()
