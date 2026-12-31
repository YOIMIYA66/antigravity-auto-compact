"""Behavioral tests for scripts/check_release_title.py."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = ROOT / "scripts" / "check_release_title.py"
EM_DASH = "\u2014"


def _load_script():
    spec = importlib.util.spec_from_file_location(
        "check_release_title", SCRIPT_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


crt = _load_script()


class CheckReleaseTitleTests(unittest.TestCase):
    def test_valid_titles(self):
        for title in (
            f"Auto-Compact v1.7.3 {EM_DASH} Example Theme & Hardening",
            f"Auto-Compact v0.0.1 {EM_DASH} Fix",
            f"Auto-Compact v10.20.30 {EM_DASH} Multi word theme 2",
        ):
            self.assertIsNone(crt.validate_title(title), title)

    def test_wrong_plugin_name(self):
        for title in (
            f"Compact-Auto v1.7.3 {EM_DASH} Example Theme",
            f"Auto Compact v1.7.3 {EM_DASH} Example Theme",
            f"auto-compact v1.7.3 {EM_DASH} Example Theme",
        ):
            self.assertIsNotNone(crt.validate_title(title), title)

    def test_hyphen_instead_of_em_dash(self):
        self.assertIsNotNone(
            crt.validate_title("Auto-Compact v1.7.3 - Example Theme")
        )
        self.assertIsNotNone(
            crt.validate_title("Auto-Compact v1.7.3 \u2013 Example Theme")
        )

    def test_missing_theme(self):
        for title in (
            f"Auto-Compact v1.7.3 {EM_DASH}",
            f"Auto-Compact v1.7.3 {EM_DASH} ",
            "Auto-Compact v1.7.3",
        ):
            self.assertIsNotNone(crt.validate_title(title), repr(title))

    def test_trailing_period(self):
        self.assertIsNotNone(
            crt.validate_title(f"Auto-Compact v1.7.3 {EM_DASH} Example Theme.")
        )

    def test_tag_mismatch_and_match(self):
        title = f"Auto-Compact v1.7.3 {EM_DASH} Example Theme"
        error = crt.validate_title(title, tag="v1.7.2")
        self.assertIsNotNone(error)
        self.assertIn("tag", error)
        self.assertIsNone(crt.validate_title(title, tag="v1.7.3"))
        self.assertIsNone(crt.validate_title(title, tag="1.7.3"))

    def test_plugin_json_mismatch_and_match(self):
        title = f"Auto-Compact v1.7.3 {EM_DASH} Example Theme"
        with tempfile.TemporaryDirectory() as tmpdir:
            plugin_path = Path(tmpdir) / "plugin.json"
            plugin_path.write_text(
                json.dumps({"version": "1.7.2"}), encoding="utf-8"
            )
            error = crt.validate_title(title, plugin_json=str(plugin_path))
            self.assertIsNotNone(error)
            self.assertIn("plugin.json", error)
            plugin_path.write_text(
                json.dumps({"version": "1.7.3"}), encoding="utf-8"
            )
            self.assertIsNone(
                crt.validate_title(title, plugin_json=str(plugin_path))
            )

    def test_cli_valid_and_invalid(self):
        plugin_version = json.loads(
            (ROOT / "plugin.json").read_text(encoding="utf-8")
        )["version"]
        valid = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--title",
                f"Auto-Compact v{plugin_version} {EM_DASH} Example Theme & Hardening",
                "--tag",
                f"v{plugin_version}",
                "--plugin-json",
                str(ROOT / "plugin.json"),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(valid.returncode, 0, valid.stderr)

        invalid = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--title",
                "Auto-Compact v1.7.3 - Example Theme.",
                "--tag",
                "v1.7.3",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(invalid.returncode, 1)
        lines = [line for line in invalid.stderr.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1, invalid.stderr)


if __name__ == "__main__":
    unittest.main()
