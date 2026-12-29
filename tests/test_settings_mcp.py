"""Unit tests for Auto-Compact v1.5.0 visual settings panel (MCP App)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import auto_compact as ac  # noqa: E402
import settings_mcp as sm  # noqa: E402


def _call(method: str, params=None, req_id=1):
    msg = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        msg["params"] = params
    return sm.handle_request(msg)


def _tool(name: str, args=None, req_id=1):
    resp = _call("tools/call", {"name": name, "arguments": args or {}}, req_id=req_id)
    assert "result" in resp, resp
    return resp["result"]


class SettingsMcpTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self._old_env = dict(os.environ)
        for key in list(os.environ.keys()):
            if key.startswith("AUTO_COMPACT_") or key in ("PLUGIN_ROOT", "PLUGIN_DATA"):
                del os.environ[key]
        self.user_cfg = self.tmp / "user-config.json"
        self.queue_file = self.tmp / "queue.json"
        os.environ["AUTO_COMPACT_CONFIG"] = str(self.user_cfg)
        os.environ["AUTO_COMPACT_QUEUE_PATH"] = str(self.queue_file)
        probe = mock.patch.object(
            ac,
            "probe_live_desktop",
            return_value={"supported": False, "reason": "unit-test"},
        )
        probe.start()
        self.addCleanup(probe.stop)

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._old_env)
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # Protocol basics
    # ------------------------------------------------------------------

    def test_initialize_ping_and_notifications(self) -> None:
        resp = _call("initialize", {"protocolVersion": "2025-06-18"})
        self.assertEqual(resp["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(
            resp["result"]["serverInfo"],
            {"name": "auto-compact-settings", "version": "1.6.0"},
        )
        self.assertEqual(resp["result"]["capabilities"], {"tools": {}, "resources": {}})

        default_resp = _call("initialize", {})
        self.assertEqual(default_resp["result"]["protocolVersion"], "2025-03-26")

        self.assertEqual(_call("ping")["result"], {})

        self.assertIsNone(sm.handle_request({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertIsNone(sm.handle_request({"jsonrpc": "2.0", "method": "notifications/anything"}))
        self.assertEqual(_call("unknown/method")["error"]["code"], -32601)

    def test_tools_list_metadata(self) -> None:
        tools = _call("tools/list")["result"]["tools"]
        by_name = {t["name"]: t for t in tools}
        self.assertEqual(
            list(by_name.keys()),
            [
                "open_settings",
                "get_settings",
                "save_settings",
                "reset_settings",
                "test_toast",
                "manage_queue",
            ],
        )
        open_tool = by_name["open_settings"]
        self.assertEqual(open_tool["title"], "Auto-Compact Settings")
        self.assertEqual(
            open_tool["inputSchema"],
            {
                "type": "object",
                "properties": {
                    "cwd": {
                        "type": "string",
                        "description": "Optional workspace directory path for reading workspace-level overrides.",
                    }
                },
                "additionalProperties": False,
            },
        )
        meta = open_tool["_meta"]
        self.assertEqual(meta["ui"]["resourceUri"], sm.APP_URI)
        entrypoints = meta["com.google.antigravity/ui"]["entrypoints"]
        self.assertEqual([e["type"] for e in entrypoints], ["aux_pane", "global"])
        self.assertEqual(entrypoints[0]["tabKey"], "resourceUri")
        self.assertEqual(entrypoints[0]["title"], "Auto-Compact Settings")
        self.assertTrue(entrypoints[0]["hideFloatingComposer"])
        self.assertEqual(entrypoints[1]["title"], "Auto-Compact Settings")

        for name in ("get_settings", "save_settings", "reset_settings", "test_toast", "manage_queue"):
            self.assertEqual(by_name[name]["_meta"], {"ui": {"visibility": ["app"]}}, name)

        unknown = _call("tools/call", {"name": "not_a_tool", "arguments": {}})
        self.assertEqual(unknown["error"]["code"], -32602)

    def test_resources_list_templates_and_read(self) -> None:
        resources = _call("resources/list")["result"]["resources"]
        self.assertEqual(len(resources), 1)
        res_def = resources[0]
        self.assertEqual(res_def["uri"], sm.APP_URI)
        self.assertEqual(res_def["mimeType"], "text/html;profile=mcp-app")
        self.assertEqual(res_def["_meta"], {"ui": {"prefersBorder": False}})

        templates = _call("resources/templates/list")["result"]
        self.assertEqual(templates, {"resourceTemplates": []})

        read_resp = _call("resources/read", {"uri": sm.APP_URI})["result"]
        contents = read_resp["contents"]
        self.assertEqual(len(contents), 1)
        self.assertEqual(contents[0]["uri"], sm.APP_URI)
        self.assertEqual(contents[0]["mimeType"], "text/html;profile=mcp-app")
        self.assertEqual(contents[0]["_meta"], {"ui": {"prefersBorder": False}})
        self.assertIn("ui/initialize", contents[0]["text"])

        unknown = _call("resources/read", {"uri": "ui://auto-compact/missing.html"})
        self.assertEqual(unknown["error"]["code"], -32002)

        custom_html = self.tmp / "custom-ui.html"
        custom_html.write_text("<!doctype html><p>custom-ui-sentinel</p>", encoding="utf-8")
        os.environ["AUTO_COMPACT_UI_HTML"] = str(custom_html)
        try:
            custom = _call("resources/read", {"uri": sm.APP_URI})["result"]["contents"][0]["text"]
            self.assertIn("custom-ui-sentinel", custom)
        finally:
            os.environ.pop("AUTO_COMPACT_UI_HTML", None)

    # ------------------------------------------------------------------
    # Snapshot + persistent config tools
    # ------------------------------------------------------------------

    def test_open_and_get_settings_snapshot(self) -> None:
        for tool_name in ("open_settings", "get_settings"):
            res = _tool(tool_name, {})
            self.assertFalse(res.get("isError", False))
            self.assertEqual(res["content"][0]["type"], "text")
            self.assertTrue(res["content"][0]["text"].strip())
            snap = res["structuredContent"]
            self.assertEqual(snap["version"], "1.6.0")
            self.assertEqual(snap["effectiveConfig"]["trigger"], "55%")
            self.assertEqual(snap["defaults"]["trigger"], "55%")
            self.assertEqual(snap["defaults"]["noticeStyle"], "card")
            self.assertEqual(snap["userConfig"], {})
            self.assertEqual(snap["userConfigPath"], str(self.user_cfg))
            self.assertEqual(snap["envOverrides"], [])
            self.assertEqual(snap["sources"]["envOverrides"], [])
            self.assertEqual(snap["resolvedAt512k"]["trigger"]["tokens"], 281_600)
            self.assertEqual(snap["resolvedAt512k"]["resetBelow"]["tokens"], 128_000)
            self.assertEqual(snap["resolvedAt512k"]["accountSwitchThreshold"]["tokens"], 204_800)
            self.assertEqual(snap["effectiveConfig"]["accountSwitchGuard"], "guard")
            self.assertEqual(snap["validAccountSwitchModes"], ["guard", "advise", "off"])
            self.assertIn("accountSwitchStatus", snap["doctor"])
            self.assertIn("55%", snap["resolvedAt512k"]["trigger"]["label"])
            self.assertEqual(snap["validNoticeStyles"], ["card", "compact", "detailed", "off"])
            self.assertEqual(
                snap["modelOverrideKeys"],
                [
                    "trigger",
                    "resetBelow",
                    "accountSwitchThreshold",
                    "cooldownSeconds",
                    "minCallsSinceCompact",
                    "maxAutoCompactions",
                    "waitForFocusSeconds",
                    "backgroundWaitSeconds",
                ],
            )
            doctor = snap["doctor"]
            for key in (
                "backgroundQueueStatus",
                "siblingCompactGuardDetected",
                "recentConversations",
                "liveProbe",
                "configSources",
            ):
                self.assertIn(key, doctor)
            self.assertIn("watcherActive", doctor["backgroundQueueStatus"])
            self.assertIn("queuedConversations", doctor["backgroundQueueStatus"])
            previews = snap["noticePreviews"]
            for lang in ("zh", "en"):
                for style in ("card", "compact", "detailed", "off"):
                    self.assertIn(style, previews[lang])
            self.assertEqual(previews["en"]["off"], "")
            self.assertEqual(previews["zh"]["off"], "")
            self.assertIn("[!NOTE]", previews["en"]["card"])
            self.assertIn("安全闸门", previews["zh"]["card"])
            self.assertIn("Safety Gate Held", previews["en"]["card"])
            self.assertTrue(previews["en"]["detailed"].startswith("**[Auto-Compact]"))
            self.assertTrue(previews["zh"]["compact"].startswith("> "))

    def test_snapshot_respects_workspace_override_and_env_overrides(self) -> None:
        ws = self.tmp / "workspace"
        agents = ws / ".agents"
        agents.mkdir(parents=True)
        (agents / "auto-compact.json").write_text(
            json.dumps({"trigger": "60%", "noticeStyle": "compact"}), encoding="utf-8"
        )
        snap = _tool("get_settings", {"cwd": str(ws)})["structuredContent"]
        self.assertEqual(snap["effectiveConfig"]["trigger"], "60%")
        self.assertEqual(snap["effectiveConfig"]["noticeStyle"], "compact")
        self.assertEqual(snap["resolvedAt512k"]["trigger"]["tokens"], 307_200)
        self.assertTrue(snap["sources"]["workspace"]["loaded"])
        self.assertEqual(snap["sources"]["workspace"]["path"], str(agents / "auto-compact.json"))

        os.environ["AUTO_COMPACT_TRIGGER"] = "50%"
        try:
            env_snap = _tool("get_settings", {"cwd": str(ws)})["structuredContent"]
            self.assertEqual(env_snap["effectiveConfig"]["trigger"], "50%")
            self.assertIn("AUTO_COMPACT_TRIGGER", env_snap["envOverrides"])
            self.assertIn("AUTO_COMPACT_TRIGGER", env_snap["sources"]["envOverrides"])
        finally:
            os.environ.pop("AUTO_COMPACT_TRIGGER", None)

    def test_save_settings_atomic_persistence_and_thresholds_by_model(self) -> None:
        res = _tool(
            "save_settings",
            {
                "updates": {
                    "enabled": False,
                    "dryRun": True,
                    "noticeStyle": "detailed",
                    "desktopToast": True,
                    "accountSwitchGuard": "advise",
                    "accountSwitchThreshold": "35%",
                    "language": "zh",
                    "trigger": "50%",
                    "resetBelow": "off",
                    "cooldownSeconds": 600,
                    "settleDelaySeconds": 2.0,
                    "commandText": "/compact now ",
                },
                "thresholdsByModel": {
                    "claude": {
                        "trigger": "50%",
                        "resetBelow": "20%",
                        "cooldownSeconds": 600,
                        "minCallsSinceCompact": 8,
                        "maxAutoCompactions": 3,
                        "waitForFocusSeconds": 120,
                        "backgroundWaitSeconds": 900,
                    }
                },
            },
        )
        self.assertFalse(res.get("isError", False))
        sc = res["structuredContent"]
        self.assertTrue(sc["ok"])
        self.assertIn("trigger", sc["updatedKeys"])
        self.assertIn("thresholdsByModel", sc["updatedKeys"])
        snap = sc["state"]
        self.assertFalse(snap["effectiveConfig"]["enabled"])
        self.assertTrue(snap["effectiveConfig"]["dryRun"])
        self.assertEqual(snap["effectiveConfig"]["noticeStyle"], "detailed")
        self.assertTrue(snap["effectiveConfig"]["desktopToast"])
        self.assertEqual(snap["effectiveConfig"]["language"], "zh")
        self.assertEqual(snap["effectiveConfig"]["trigger"], "50%")
        self.assertEqual(snap["effectiveConfig"]["resetBelow"], "off")
        self.assertEqual(snap["effectiveConfig"]["cooldownSeconds"], 600)
        self.assertEqual(snap["effectiveConfig"]["settleDelaySeconds"], 2.0)
        self.assertEqual(snap["effectiveConfig"]["commandText"], "/compact now ")
        self.assertEqual(snap["effectiveConfig"]["thresholdsByModel"]["claude"]["trigger"], "50%")
        self.assertEqual(snap["resolvedAt512k"]["trigger"]["tokens"], 256_000)
        self.assertIsNone(snap["resolvedAt512k"]["resetBelow"]["tokens"])

        self.assertTrue(self.user_cfg.is_file())
        persisted = json.loads(self.user_cfg.read_text(encoding="utf-8"))
        self.assertEqual(persisted["trigger"], "50%")
        self.assertEqual(persisted["desktopToast"], True)
        self.assertEqual(persisted["thresholdsByModel"]["claude"]["backgroundWaitSeconds"], 900)
        self.assertEqual(list(self.tmp.glob("*.tmp")), [])

        # removeKeys clears individual keys from the user override file
        res_remove = _tool("save_settings", {"removeKeys": ["desktopToast", "dryRun"]})
        self.assertFalse(res_remove.get("isError", False))
        sc_remove = res_remove["structuredContent"]
        self.assertTrue(sc_remove["ok"])
        self.assertEqual(sorted(sc_remove["removedKeys"]), ["desktopToast", "dryRun"])
        self.assertFalse(sc_remove["state"]["effectiveConfig"]["desktopToast"])
        self.assertFalse(sc_remove["state"]["effectiveConfig"]["dryRun"])
        persisted_after = json.loads(self.user_cfg.read_text(encoding="utf-8"))
        self.assertNotIn("desktopToast", persisted_after)
        self.assertNotIn("dryRun", persisted_after)

        # Explicit thresholdsByModel parameter replaces the whole map
        res_tbm = _tool(
            "save_settings",
            {
                "thresholdsByModel": {
                    "gemini-4-neon": {"trigger": "62%", "backgroundWaitSeconds": 600}
                }
            },
        )
        sc_tbm = res_tbm["structuredContent"]
        self.assertTrue(sc_tbm["ok"])
        self.assertEqual(
            sc_tbm["state"]["effectiveConfig"]["thresholdsByModel"],
            {"gemini-4-neon": {"trigger": "62%", "backgroundWaitSeconds": 600}},
        )
        persisted_tbm = json.loads(self.user_cfg.read_text(encoding="utf-8"))
        self.assertNotIn("claude", persisted_tbm["thresholdsByModel"])
        self.assertIn("gemini-4-neon", persisted_tbm["thresholdsByModel"])

        # "0" string normalizes to "off" (parity with auto_compact.parse_threshold)
        res_zero = _tool("save_settings", {"updates": {"resetBelow": "0"}})
        self.assertFalse(res_zero.get("isError", False))
        self.assertEqual(res_zero["structuredContent"]["state"]["effectiveConfig"]["resetBelow"], "off")

        # removeKeys can drop thresholdsByModel entirely
        res_drop = _tool("save_settings", {"removeKeys": ["thresholdsByModel"]})
        self.assertTrue(res_drop["structuredContent"]["ok"])
        self.assertEqual(res_drop["structuredContent"]["state"]["effectiveConfig"]["thresholdsByModel"], {})

    def test_save_settings_strips_legacy_aliases(self) -> None:
        self.user_cfg.write_text(
            json.dumps(
                {
                    "trigger": "60%",
                    "triggerPct": "70%",
                    "resetBelow": "25%",
                    "resetBelowPct": "30%",
                }
            ),
            encoding="utf-8",
        )
        res = _tool("save_settings", {"updates": {"trigger": "50%"}})
        self.assertFalse(res.get("isError", False))
        persisted = json.loads(self.user_cfg.read_text(encoding="utf-8"))
        self.assertNotIn("triggerPct", persisted)
        self.assertEqual(persisted["trigger"], "50%")
        self.assertIn("resetBelowPct", persisted)
        self.assertEqual(res["structuredContent"]["state"]["effectiveConfig"]["trigger"], "50%")

        res_legacy = _tool("save_settings", {"updates": {"triggerPct": "52%"}})
        self.assertFalse(res_legacy.get("isError", False))
        persisted_legacy = json.loads(self.user_cfg.read_text(encoding="utf-8"))
        self.assertNotIn("triggerPct", persisted_legacy)
        self.assertEqual(persisted_legacy["trigger"], "52%")

        res_remove = _tool("save_settings", {"removeKeys": ["resetBelow"]})
        self.assertFalse(res_remove.get("isError", False))
        persisted_remove = json.loads(self.user_cfg.read_text(encoding="utf-8"))
        self.assertNotIn("resetBelowPct", persisted_remove)
        self.assertNotIn("resetBelow", persisted_remove)
        self.assertEqual(
            res_remove["structuredContent"]["state"]["effectiveConfig"]["resetBelow"],
            ac.DEFAULT_CONFIG["resetBelow"],
        )

    def test_save_settings_model_override_tombstone_suppresses_inherited(self) -> None:
        ws = self.tmp / "workspace"
        agents = ws / ".agents"
        agents.mkdir(parents=True)
        pattern = "Claude-Opus"
        (agents / "auto-compact.json").write_text(
            json.dumps({"thresholdsByModel": {pattern: {"trigger": "50%"}}}),
            encoding="utf-8",
        )
        before = _tool("get_settings", {"cwd": str(ws)})["structuredContent"]
        self.assertIn(pattern, before["effectiveConfig"]["thresholdsByModel"])

        res = _tool(
            "save_settings",
            {"thresholdsByModel": {pattern: None}, "cwd": str(ws)},
        )
        self.assertFalse(res.get("isError", False))
        sc = res["structuredContent"]
        self.assertTrue(sc["ok"])
        self.assertNotIn(pattern, sc["state"]["effectiveConfig"]["thresholdsByModel"])
        self.assertIsNone(sc["state"]["userConfig"]["thresholdsByModel"][pattern])

        persisted = json.loads(self.user_cfg.read_text(encoding="utf-8"))
        self.assertIsNone(persisted["thresholdsByModel"][pattern])

        reloaded = _tool("get_settings", {"cwd": str(ws)})["structuredContent"]
        self.assertNotIn(pattern, reloaded["effectiveConfig"]["thresholdsByModel"])

    def test_ui_rows_to_map_emits_original_case_tombstone(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node is not installed")
        html = (ROOT / "assets" / "settings-ui.html").read_text(encoding="utf-8")
        is_off = re.search(r"function isOffToken\(.*?\n  \}", html, re.S)
        rows_to_map = re.search(r"function rowsToMap\(.*?\n  \}", html, re.S)
        self.assertIsNotNone(is_off)
        self.assertIsNotNone(rows_to_map)
        harness = (
            "var MODEL_KEYS = " + json.dumps(list(sm.ac._MODEL_OVERRIDE_KEYS)) + ";\n"
            "var inheritedModels = { 'claude-opus': 'Claude-Opus' };\n"
            "var tombstonedModels = {};\n"
            + is_off.group(0)
            + "\n"
            + rows_to_map.group(0)
            + "\nconsole.log(JSON.stringify(rowsToMap([])));\n"
        )
        harness_path = self.tmp / "rows-to-map.js"
        harness_path.write_text(harness, encoding="utf-8")
        proc = subprocess.run(
            [node_bin, str(harness_path)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        mapped = json.loads(proc.stdout.strip())
        self.assertIn("Claude-Opus", mapped)
        self.assertIsNone(mapped["Claude-Opus"])
        self.assertNotIn("claude-opus", mapped)

    def test_dispatch_tool_wraps_non_value_errors(self) -> None:
        for err in (OSError("disk full"), PermissionError("access denied")):
            with self.subTest(err=type(err).__name__):
                with mock.patch.object(sm, "build_state_snapshot", side_effect=err):
                    resp = _call(
                        "tools/call",
                        {"name": "get_settings", "arguments": {}},
                    )
                self.assertNotIn("error", resp)
                result = resp["result"]
                self.assertTrue(result.get("isError"))
                self.assertFalse(result["structuredContent"]["ok"])
                self.assertIn(str(err), result["structuredContent"]["error"])
                self.assertEqual(result["content"][0]["type"], "text")

    def test_save_settings_validation_rejects_bad_values(self) -> None:
        _tool("save_settings", {"updates": {"cooldownSeconds": 300}})
        before = self.user_cfg.read_text(encoding="utf-8")
        bad_cases = [
            {"updates": {"noticeStyle": "fancy"}},
            {"updates": {"accountSwitchGuard": "auto"}},
            {"updates": {"accountSwitchThreshold": "150%"}},
            {"updates": {"language": "fr"}},
            {"updates": {"bogusKey": 1}},
            {"updates": {"trigger": "abc"}},
            {"updates": {"trigger": "150%"}},
            {"updates": {"trigger": "-5%"}},
            {"updates": {"trigger": 0}},
            {"updates": {"trigger": True}},
            {"updates": {"commandText": ""}},
            {"updates": {"commandText": "   "}},
            {"updates": {"commandText": 123}},
            {"updates": {"cooldownSeconds": -1}},
            {"updates": {"waitForFocusSeconds": -10}},
            {"updates": {"backgroundWaitSeconds": -5}},
            {"updates": {"backgroundWaitSeconds": 90000}},
            {"updates": {"settleDelaySeconds": -0.5}},
            {"updates": {"enabled": "yes"}},
            {"updates": {"desktopToast": 1}},
            {"updates": {"thresholdsByModel": {"claude": {"bogus": 1}}}},
            {"updates": {"thresholdsByModel": {"": {"trigger": "50%"}}}},
            {"updates": {"thresholdsByModel": {"claude": {"trigger": "50%"}, "Claude": {"trigger": "45%"}}}},
            {"updates": {"thresholdsByModel": []}},
            {"updates": {"thresholdsByModel": {"claude": {"trigger": "nope"}}}},
            {"updates": "not-a-dict"},
            {"thresholdsByModel": {"claude": "not-a-dict"}},
            {"removeKeys": ["notAKey"]},
            {"removeKeys": "notalist"},
        ]
        for args in bad_cases:
            with self.subTest(args=args):
                res = _tool("save_settings", args)
                self.assertTrue(res.get("isError", False), res)
                self.assertFalse(res["structuredContent"]["ok"])
                self.assertTrue(res["structuredContent"]["error"])
        self.assertEqual(self.user_cfg.read_text(encoding="utf-8"), before)

        # Corrupted user config must raise an error instead of being silently overwritten
        self.user_cfg.write_text("{bad-json", encoding="utf-8")
        res_corrupt = _tool("save_settings", {"updates": {"dryRun": True}})
        self.assertTrue(res_corrupt.get("isError", False))
        self.assertEqual(self.user_cfg.read_text(encoding="utf-8"), "{bad-json")

    def test_reset_settings_removes_user_config(self) -> None:
        _tool("save_settings", {"updates": {"enabled": False, "trigger": "60%"}})
        self.assertTrue(self.user_cfg.is_file())
        res = _tool("reset_settings", {})
        self.assertFalse(res.get("isError", False))
        sc = res["structuredContent"]
        self.assertTrue(sc["ok"])
        self.assertTrue(sc["removedUserConfig"])
        self.assertFalse(self.user_cfg.is_file())
        self.assertEqual(sc["state"]["userConfig"], {})
        self.assertTrue(sc["state"]["effectiveConfig"]["enabled"])
        self.assertEqual(sc["state"]["effectiveConfig"]["trigger"], "55%")

        res_again = _tool("reset_settings", {})
        self.assertFalse(res_again["structuredContent"]["removedUserConfig"])

    # ------------------------------------------------------------------
    # Toast + queue management
    # ------------------------------------------------------------------

    def test_test_toast_respects_language_and_mocks_os_toast(self) -> None:
        with mock.patch.object(ac, "send_desktop_toast", return_value=True) as sender:
            res_zh = _tool("test_toast", {"language": "zh"})
            sc_zh = res_zh["structuredContent"]
            self.assertTrue(sc_zh["ok"])
            self.assertTrue(sc_zh["sent"])
            self.assertEqual(sc_zh["language"], "zh")
            self.assertIn("测试通知", sc_zh["title"])
            self.assertIn("触发阈值", sc_zh["body"])
            sender.assert_called_once_with(sc_zh["title"], sc_zh["body"])

            res_en = _tool("test_toast", {"language": "en"})
            sc_en = res_en["structuredContent"]
            self.assertEqual(sc_en["language"], "en")
            self.assertIn("Test Toast", sc_en["title"])
            self.assertIn("Desktop notifications", sc_en["body"])

            # No explicit language: falls back to saved config language
            _tool("save_settings", {"updates": {"language": "zh"}})
            res_saved = _tool("test_toast", {})
            self.assertEqual(res_saved["structuredContent"]["language"], "zh")

            # Invalid language rejected
            bad = _tool("test_toast", {"language": "xx"})
            self.assertTrue(bad.get("isError", False))

            # Invalid persisted language falls back cleanly when args omit language
            self.user_cfg.write_text(json.dumps({"language": "invalid-lang"}), encoding="utf-8")
            res_fb = _tool("test_toast", {})
            self.assertFalse(res_fb.get("isError", False))
            self.assertIn(res_fb["structuredContent"]["language"], ("zh", "en"))

        with mock.patch.object(ac, "send_desktop_toast", return_value=False):
            res_fail = _tool("test_toast", {"language": "en"})
            sc_fail = res_fail["structuredContent"]
            self.assertTrue(sc_fail["ok"])
            self.assertFalse(sc_fail["sent"])

    def test_test_toast_locale_and_missing_ui_resource(self) -> None:
        with mock.patch.object(ac, "send_desktop_toast", return_value=True) as sender:
            res_zh = _tool("test_toast", {"locale": "zh-CN"})
            sc_zh = res_zh["structuredContent"]
            self.assertEqual(sc_zh["language"], "zh")
            self.assertIn("测试通知", sc_zh["title"])
            sender.assert_called_once_with(sc_zh["title"], sc_zh["body"], locale="zh-CN")

            sender.reset_mock()
            res_en = _tool("test_toast", {"locale": "en-US"})
            self.assertEqual(res_en["structuredContent"]["language"], "en")
            self.assertIn("Test Toast", res_en["structuredContent"]["title"])
            sender.assert_called_once_with(
                res_en["structuredContent"]["title"],
                res_en["structuredContent"]["body"],
                locale="en-US",
            )

            sender.reset_mock()
            res_explicit = _tool("test_toast", {"language": "en", "locale": "zh-CN"})
            self.assertEqual(res_explicit["structuredContent"]["language"], "en")

        plugin_root = self.tmp / "plugin-root"
        assets = plugin_root / "assets"
        assets.mkdir(parents=True)
        (assets / "settings-ui.html").write_text(
            "<!doctype html><p>plugin-root-sentinel</p>", encoding="utf-8"
        )
        os.environ["PLUGIN_ROOT"] = str(plugin_root)
        try:
            text = _call("resources/read", {"uri": sm.APP_URI})["result"]["contents"][0]["text"]
            self.assertIn("plugin-root-sentinel", text)
        finally:
            os.environ.pop("PLUGIN_ROOT", None)

        empty_root = self.tmp / "empty-plugin-root"
        empty_root.mkdir(parents=True)
        os.environ["PLUGIN_ROOT"] = str(empty_root)
        try:
            with self.assertRaises(FileNotFoundError):
                sm._load_ui_html()
            missing = _call("resources/read", {"uri": sm.APP_URI})
            self.assertEqual(missing["error"]["code"], -32002)
        finally:
            os.environ.pop("PLUGIN_ROOT", None)

    def test_manage_queue_remove_and_clear(self) -> None:
        qpath = Path(os.environ["AUTO_COMPACT_QUEUE_PATH"])
        now = time.time()
        cid_a = "conv-1234567890-aaa"
        cid_b = "conv-1234567890-bbb"
        ac.enqueue_background_job(
            qpath,
            {"conversationId": cid_a, "expectedTitle": "First tab", "pct": 58.2},
            now + 1800,
            now=now,
        )
        ac.enqueue_background_job(
            qpath,
            {"conversationId": cid_b, "expectedTitle": "Second tab", "pct": 61.0},
            now + 1200,
            now=now,
        )

        snap = _tool("get_settings", {})["structuredContent"]
        bg = snap["doctor"]["backgroundQueueStatus"]
        self.assertEqual(bg["queuedCount"], 2)
        queued = {item["conversationId"]: item for item in bg["queuedConversations"]}
        self.assertIn(cid_a, queued)
        self.assertIn(cid_b, queued)
        self.assertEqual(queued[cid_a]["title"], "First tab")

        res_remove = _tool("manage_queue", {"action": "remove", "conversationId": cid_a})
        self.assertFalse(res_remove.get("isError", False))
        sc_remove = res_remove["structuredContent"]
        self.assertTrue(sc_remove["ok"])
        self.assertEqual(sc_remove["removedCount"], 1)
        remaining = sc_remove["state"]["doctor"]["backgroundQueueStatus"]["queuedConversations"]
        self.assertEqual([item["conversationId"] for item in remaining], [cid_b])
        self.assertEqual(list(ac.load_queue(qpath).keys()), [cid_b])

        res_missing = _tool("manage_queue", {"action": "remove", "conversationId": cid_a})
        self.assertEqual(res_missing["structuredContent"]["removedCount"], 0)

        res_no_cid = _tool("manage_queue", {"action": "remove"})
        self.assertTrue(res_no_cid.get("isError", False))

        res_bad_action = _tool("manage_queue", {"action": "explode"})
        self.assertTrue(res_bad_action.get("isError", False))

        res_clear = _tool("manage_queue", {"action": "clear"})
        sc_clear = res_clear["structuredContent"]
        self.assertTrue(sc_clear["ok"])
        self.assertEqual(sc_clear["removedCount"], 1)
        self.assertEqual(sc_clear["state"]["doctor"]["backgroundQueueStatus"]["queuedConversations"], [])
        self.assertEqual(ac.load_queue(qpath), {})

        res_clear_empty = _tool("manage_queue", {"action": "clear"})
        self.assertEqual(res_clear_empty["structuredContent"]["removedCount"], 0)

    # ------------------------------------------------------------------
    # End-to-end stdio JSON-RPC piping
    # ------------------------------------------------------------------

    def test_stdio_subprocess_jsonrpc(self) -> None:
        script = ROOT / "scripts" / "settings_mcp.py"
        requests = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26", "clientInfo": {"name": "test", "version": "1"}},
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": sm.APP_URI}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "get_settings", "arguments": {}}},
        ]
        payload = ("\n".join(json.dumps(r) for r in requests) + "\n").encode("utf-8")
        proc = subprocess.run(
            [sys.executable, "-u", str(script)],
            input=payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=dict(os.environ),
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        lines = [ln for ln in proc.stdout.decode("utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(lines), 4)
        responses = [json.loads(ln) for ln in lines]
        self.assertEqual([r["id"] for r in responses], [1, 2, 3, 4])
        self.assertEqual(responses[0]["result"]["serverInfo"]["version"], "1.6.0")
        self.assertEqual(
            [t["name"] for t in responses[1]["result"]["tools"]],
            ["open_settings", "get_settings", "save_settings", "reset_settings", "test_toast", "manage_queue"],
        )
        contents = responses[2]["result"]["contents"][0]
        self.assertEqual(contents["mimeType"], "text/html;profile=mcp-app")
        self.assertIn("ui/initialize", contents["text"])
        snap = responses[3]["result"]["structuredContent"]
        self.assertEqual(snap["version"], "1.6.0")
        self.assertEqual(snap["effectiveConfig"]["trigger"], "55%")

    def test_node_launcher_stdio_when_node_available(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node is not installed")
        launcher = ROOT / "scripts" / "mcp_launcher.mjs"
        env = dict(os.environ)
        env["AUTO_COMPACT_PYTHON"] = sys.executable
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        ]
        payload = ("\n".join(json.dumps(r) for r in requests) + "\n").encode("utf-8")
        proc = subprocess.run(
            [node_bin, str(launcher)],
            input=payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        lines = [ln for ln in proc.stdout.decode("utf-8").splitlines() if ln.strip()]
        responses = [json.loads(ln) for ln in lines]
        self.assertEqual(len(responses), 2)
        self.assertEqual(responses[0]["result"]["serverInfo"]["name"], "auto-compact-settings")
        self.assertEqual(responses[0]["result"]["serverInfo"]["version"], "1.6.0")
        self.assertEqual(len(responses[1]["result"]["tools"]), 6)

    # ------------------------------------------------------------------
    # Assets + manifest sanity
    # ------------------------------------------------------------------

    def test_html_sanity(self) -> None:
        html = (ROOT / "assets" / "settings-ui.html").read_text(encoding="utf-8")
        self.assertIsNone(re.search(r'(?:src|href)\s*=\s*["\']https?://', html))
        self.assertNotIn("<script src", html.lower())
        self.assertNotIn("<link", html.lower())
        self.assertNotIn("shields.io", html)
        self.assertNotIn("window.confirm", html)
        for marker in (
            "ui/initialize",
            "ui/notifications/initialized",
            "ui/notifications/host-context-changed",
            "ui/notifications/tool-result",
            "ui/notifications/size-changed",
            "tools/call",
            "ui://auto-compact/settings.html",
            "2026-01-26",
            "appCapabilities",
            "hostContext",
            "acTop",
            "session-title",
            "session-sub",
            "accountSwitchGuard",
            "accountSwitchThreshold",
            "set-sw-mode",
            "probeAccountSwitch",
        ):
            self.assertIn(marker, html)
        for url in re.findall(r"https?://[^\"'\s<>]+", html):
            self.assertEqual(url, "http://www.w3.org/2000/svg")

    def test_settings_ui_inline_script_syntax(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node is not installed")
        html = (ROOT / "assets" / "settings-ui.html").read_text(encoding="utf-8")
        scripts = re.findall(
            r"<script(?![^>]*\bsrc\s*=)[^>]*>(.*?)</script>",
            html,
            re.S | re.I,
        )
        self.assertTrue(scripts)
        for index, source in enumerate(scripts):
            js_path = self.tmp / f"inline-{index}.js"
            js_path.write_text(source, encoding="utf-8")
            proc = subprocess.run(
                [node_bin, "--check", str(js_path)],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"inline script {index} failed node --check:\n{proc.stderr or proc.stdout}",
            )

    def test_settings_ui_v150_polish_markers(self) -> None:
        html = (ROOT / "assets" / "settings-ui.html").read_text(encoding="utf-8")
        self.assertIn('UI_VERSION = "1.5.0"', html)
        self.assertIn("v1.5.0", html)
        self.assertNotIn("1.4.0", html)
        self.assertRegex(
            html,
            r'MODEL_KEYS\s*=\s*\[[^\]]*"accountSwitchThreshold"',
        )
        self.assertIn('aria-controls="panel-', html)
        self.assertIn("accountSwitchPreviews", html)
        self.assertIn("cacheHitPct", html)
        self.assertIn("第 {n} 次登录", html)
        self.assertNotIn("第 #{n} 次登录", html)

    def test_snapshot_recent_conversations_include_titles(self) -> None:
        import sqlite3

        fake_home = self.tmp / "fake_home"
        app_dir = fake_home / ".gemini" / "antigravity"
        cid = "e0087ba7-8490-4444-8888-aaaaaaaaaaaa"
        scratch = app_dir / "brain" / cid / "scratch"
        scratch.mkdir(parents=True, exist_ok=True)
        ac.save_state(
            scratch / ".auto_compact_state.json",
            {cid: {"lastPct": None, "compactionCount": 0, "lastOutcome": "", "lastOutcomeAt": 5000}},
        )
        scon = sqlite3.connect(app_dir / "conversation_summaries.db")
        scon.execute(
            "CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT, nesting_depth INTEGER)"
        )
        scon.execute("INSERT INTO conversation_summaries VALUES (?, ?, 0)", (cid, "FigureAtlas Upgrade"))
        scon.commit()
        scon.close()

        with mock.patch.object(Path, "home", return_value=fake_home):
            snap = _tool("get_settings", {})["structuredContent"]
        recent = snap["doctor"]["recentConversations"]
        self.assertEqual(len(recent), 1)
        self.assertEqual(recent[0]["cidPrefix"], cid[:12])
        self.assertEqual(recent[0]["title"], "FigureAtlas Upgrade")

    def test_snapshot_resolved_200k_and_account_switch_previews(self) -> None:
        snap = _tool("get_settings", {})["structuredContent"]
        for resolved_key in ("resolvedAt512k", "resolvedAt200k"):
            for key in ("trigger", "resetBelow", "accountSwitchThreshold"):
                self.assertEqual(
                    set(snap[resolved_key][key].keys()),
                    {"raw", "tokens", "label", "pct"},
                    f"{resolved_key}.{key}",
                )
        r200 = snap["resolvedAt200k"]
        self.assertEqual(r200["trigger"]["raw"], "55%")
        self.assertEqual(r200["trigger"]["tokens"], 110_000)
        self.assertEqual(r200["trigger"]["pct"], 55)
        self.assertIn("55%", r200["trigger"]["label"])
        self.assertEqual(r200["resetBelow"]["tokens"], 50_000)
        self.assertEqual(r200["resetBelow"]["pct"], 25)
        self.assertEqual(r200["accountSwitchThreshold"]["tokens"], 80_000)
        self.assertEqual(r200["accountSwitchThreshold"]["pct"], 40)

        previews = snap["accountSwitchPreviews"]
        for lang in ("zh", "en"):
            for style in ("card", "compact", "detailed", "off"):
                self.assertIn(style, previews[lang])
        self.assertEqual(previews["zh"]["off"], "")
        self.assertEqual(previews["en"]["off"], "")
        self.assertIn("[!IMPORTANT]", previews["en"]["card"])
        self.assertIn("已拦下切号冷读确认", previews["zh"]["card"])
        self.assertIn("blocked post-switch cold read", previews["en"]["compact"])
        self.assertIn("已拦下切号后的首轮冷读确认", previews["zh"]["detailed"])
        self.assertIn("Safety Gate Held", snap["noticePreviews"]["en"]["card"])
        self.assertNotEqual(snap["noticePreviews"]["en"]["card"], previews["en"]["card"])

    def test_snapshot_queue_lookup_matches_expected_title(self) -> None:
        cid_wrong = "abcdef12-3456-7890-aaaa-aaaaaaaaaaaa"
        cid_right = "abcdef12-3456-7890-bbbb-bbbbbbbbbbbb"
        ac.save_queue(
            self.queue_file,
            {
                cid_wrong: {
                    "expectedTitle": "Other",
                    "title": "Expected",
                    "enqueuedAt": 100,
                    "pct": 60,
                },
                cid_right: {"expectedTitle": "Expected", "enqueuedAt": 100, "pct": 61},
            },
        )
        fake_doctor = {
            "backgroundQueueStatus": {
                "queuedConversations": [
                    {
                        "cidPrefix": cid_wrong[:12],
                        "title": "Expected",
                        "enqueuedAt": 100,
                        "pct": 61,
                    }
                ]
            }
        }
        with mock.patch.object(ac, "run_doctor", return_value=fake_doctor):
            snap = sm.build_state_snapshot()
        item = snap["doctor"]["backgroundQueueStatus"]["queuedConversations"][0]
        self.assertEqual(item["conversationId"], cid_right)

    def test_save_settings_model_override_account_switch_threshold(self) -> None:
        res = _tool(
            "save_settings",
            {"thresholdsByModel": {"claude": {"accountSwitchThreshold": "30%"}}},
        )
        self.assertFalse(res.get("isError", False))
        snap = res["structuredContent"]["state"]
        self.assertEqual(
            snap["effectiveConfig"]["thresholdsByModel"]["claude"]["accountSwitchThreshold"],
            "30%",
        )
        self.assertIn("accountSwitchThreshold", snap["modelOverrideKeys"])
        before = self.user_cfg.read_text(encoding="utf-8")
        bad = _tool(
            "save_settings",
            {"thresholdsByModel": {"claude": {"accountSwitchThreshold": "250%"}}},
        )
        self.assertTrue(bad.get("isError", False))
        self.assertEqual(self.user_cfg.read_text(encoding="utf-8"), before)

    def test_save_validate_and_remove_idle_cold_read_settings(self) -> None:
        res_off = _tool(
            "save_settings",
            {"updates": {"idleColdReadMinutes": "off", "idleColdReadMode": "guard", "idleColdReadThreshold": "180K"}},
        )
        self.assertFalse(res_off.get("isError", False))
        snap = res_off["structuredContent"]["state"]
        self.assertEqual(snap["effectiveConfig"]["idleColdReadMinutes"], 0)
        self.assertEqual(snap["effectiveConfig"]["idleColdReadMode"], "guard")
        self.assertEqual(snap["effectiveConfig"]["idleColdReadThreshold"], "180K")
        self.assertEqual(snap["resolvedAt512k"]["idleColdReadThreshold"]["tokens"], 180_000)
        self.assertEqual(snap["resolvedAt200k"]["idleColdReadThreshold"]["tokens"], 180_000)
        self.assertEqual(snap["resolvedAt1M"]["idleColdReadThreshold"]["tokens"], 180_000)
        persisted_off = json.loads(self.user_cfg.read_text(encoding="utf-8"))
        self.assertEqual(persisted_off["idleColdReadMinutes"], 0)

        res_save = _tool(
            "save_settings",
            {
                "updates": {
                    "idleColdReadMinutes": 45,
                    "idleColdReadMode": "guard",
                    "idleColdReadThreshold": "40%",
                },
                "thresholdsByModel": {
                    "claude": {
                        "idleColdReadMinutes": 15,
                        "idleColdReadThreshold": "30%",
                    }
                },
            },
        )
        self.assertFalse(res_save.get("isError", False))
        sc = res_save["structuredContent"]
        self.assertTrue(sc["ok"])
        eff = sc["state"]["effectiveConfig"]
        self.assertEqual(eff["idleColdReadMinutes"], 45)
        self.assertEqual(eff["idleColdReadMode"], "guard")
        self.assertEqual(eff["idleColdReadThreshold"], "40%")
        self.assertEqual(eff["thresholdsByModel"]["claude"]["idleColdReadMinutes"], 15)
        self.assertEqual(eff["thresholdsByModel"]["claude"]["idleColdReadThreshold"], "30%")
        self.assertEqual(sc["state"]["resolvedAt512k"]["idleColdReadThreshold"]["tokens"], 204_800)
        self.assertEqual(sc["state"]["resolvedAt200k"]["idleColdReadThreshold"]["tokens"], 80_000)
        persisted = json.loads(self.user_cfg.read_text(encoding="utf-8"))
        self.assertEqual(persisted["idleColdReadMinutes"], 45)
        self.assertEqual(persisted["thresholdsByModel"]["claude"]["idleColdReadThreshold"], "30%")

        before_bad = self.user_cfg.read_text(encoding="utf-8")
        bad_cases = [
            {"updates": {"idleColdReadMinutes": -1}},
            {"updates": {"idleColdReadMinutes": 1441}},
            {"updates": {"idleColdReadMinutes": 9999}},
            {"updates": {"idleColdReadMinutes": 1.5}},
            {"updates": {"idleColdReadMinutes": True}},
            {"updates": {"idleColdReadMode": "block"}},
            {"updates": {"idleColdReadMode": "guardian"}},
            {"updates": {"idleColdReadThreshold": "150%"}},
            {"updates": {"idleColdReadThreshold": "garbage"}},
            {"updates": {"thresholdsByModel": {"claude": {"idleColdReadMinutes": -1}}}},
            {"updates": {"thresholdsByModel": {"claude": {"idleColdReadMinutes": 2000}}}},
            {"updates": {"thresholdsByModel": {"claude": {"idleColdReadThreshold": "nope"}}}},
            {"updates": {"idleColdReadMode": "guard"}, "includeDoctor": "no"},
        ]
        for args in bad_cases:
            with self.subTest(args=args):
                bad = _tool("save_settings", args)
                self.assertTrue(bad.get("isError", False), bad)
                self.assertFalse(bad["structuredContent"]["ok"])
                self.assertTrue(bad["structuredContent"]["error"])
        self.assertEqual(self.user_cfg.read_text(encoding="utf-8"), before_bad)

        res_remove = _tool(
            "save_settings",
            {"removeKeys": ["idleColdReadMinutes", "idleColdReadMode", "idleColdReadThreshold"]},
        )
        self.assertFalse(res_remove.get("isError", False))
        sc_remove = res_remove["structuredContent"]
        self.assertEqual(
            sorted(sc_remove["removedKeys"]),
            ["idleColdReadMinutes", "idleColdReadMode", "idleColdReadThreshold"],
        )
        persisted_after = json.loads(self.user_cfg.read_text(encoding="utf-8"))
        for key in ("idleColdReadMinutes", "idleColdReadMode", "idleColdReadThreshold"):
            self.assertNotIn(key, persisted_after)
        eff_after = sc_remove["state"]["effectiveConfig"]
        self.assertEqual(eff_after["idleColdReadMinutes"], ac.DEFAULT_CONFIG["idleColdReadMinutes"])
        self.assertEqual(eff_after["idleColdReadMode"], ac.DEFAULT_CONFIG["idleColdReadMode"])
        self.assertEqual(eff_after["idleColdReadThreshold"], ac.DEFAULT_CONFIG["idleColdReadThreshold"])

    def test_snapshot_idle_cold_read_history_warnings_and_fast_save(self) -> None:
        snap = _tool("get_settings", {})["structuredContent"]
        self.assertEqual(snap["validIdleColdReadModes"], ["advise", "guard", "off"])
        for resolved_key in ("resolvedAt512k", "resolvedAt200k", "resolvedAt1M"):
            self.assertIn("idleColdReadThreshold", snap[resolved_key])
            self.assertEqual(
                set(snap[resolved_key]["idleColdReadThreshold"].keys()),
                {"raw", "tokens", "label", "pct"},
            )
        self.assertEqual(snap["resolvedAt512k"]["idleColdReadThreshold"]["tokens"], 179_200)
        self.assertEqual(snap["resolvedAt200k"]["idleColdReadThreshold"]["tokens"], 70_000)
        self.assertEqual(snap["resolvedAt1M"]["idleColdReadThreshold"]["tokens"], 350_000)
        self.assertIn("idleColdReadStatus", snap)
        self.assertEqual(snap["idleColdReadStatus"]["mode"], "advise")
        self.assertEqual(snap["idleColdReadStatus"]["minutes"], 0)
        self.assertEqual(snap["idleColdReadStatus"]["threshold"], "35%")
        self.assertIn("idleColdReadStatus", snap["doctor"])
        self.assertIn("recentHistory", snap)
        self.assertIn("recentHistory", snap["doctor"])
        self.assertIn("historySummary", snap)
        for key in ("totalEvents", "autoCompacts", "queued", "coldReadsGuarded", "handoffs"):
            self.assertIn(key, snap["historySummary"])
            self.assertIn(key, snap["doctor"]["historySummary"])
        self.assertIn("healthWarnings", snap)
        self.assertIn("healthWarnings", snap["doctor"])

        previews = snap["noticePreviews"]
        self.assertIn("idle_cold_read", previews)
        self.assertIn("idle_cold_read", previews["en"])
        self.assertIn("idle_cold_read", previews["zh"])
        idle_en = previews["idle_cold_read"]["en"]
        idle_zh = previews["idle_cold_read"]["zh"]
        self.assertEqual(idle_en["off"], "")
        self.assertEqual(idle_zh["off"], "")
        self.assertIn("idle 25m", idle_en["card"])
        self.assertIn("39%", idle_en["card"])
        self.assertIn("0%", idle_en["card"])
        self.assertIn("已闲置 25 分钟", idle_zh["card"])
        self.assertIn("en", snap["idleColdReadPreviews"])
        self.assertIn("card", snap["idleColdReadPreviews"]["en"])
        self.assertIn("idle 25m", snap["idleColdReadPreviews"]["en"]["card"])

        # Misconfiguration surfaces in healthWarnings (top-level and doctor).
        _tool(
            "save_settings",
            {"updates": {"idleColdReadMinutes": 10, "idleColdReadMode": "off"}},
        )
        warn_snap = _tool("get_settings", {})["structuredContent"]
        codes = {w.get("code") for w in warn_snap["healthWarnings"]}
        self.assertIn("idle_mode_off_with_minutes", codes)
        self.assertIn("idle_mode_off_with_minutes", {w.get("code") for w in warn_snap["doctor"]["healthWarnings"]})

        # includeDoctor=False must skip the slow live desktop probe.
        with mock.patch.object(
            ac,
            "probe_live_desktop",
            side_effect=AssertionError("live desktop probe should not run"),
        ) as probe_mock:
            fast = _tool(
                "save_settings",
                {"updates": {"idleColdReadMinutes": 25}, "includeDoctor": False},
            )
            probe_mock.assert_not_called()
        self.assertFalse(fast.get("isError", False))
        fast_state = fast["structuredContent"]["state"]
        self.assertEqual(fast_state["effectiveConfig"]["idleColdReadMinutes"], 25)
        self.assertEqual(fast_state["userConfig"]["idleColdReadMinutes"], 25)
        self.assertIn("trigger", fast_state["resolvedAt512k"])
        self.assertIn("trigger", fast_state["resolvedAt200k"])
        self.assertIn("en", fast_state["noticePreviews"])
        self.assertIn("healthWarnings", fast_state)
        self.assertIsInstance(fast_state["recentHistory"], list)
        self.assertIsInstance(fast_state["historySummary"], dict)
        self.assertEqual(fast_state["doctor"]["liveProbe"], {"skipped": True})

        with mock.patch.object(
            ac,
            "probe_live_desktop",
            return_value={"supported": False, "reason": "unit-test"},
        ) as probe_mock_full:
            full = _tool("save_settings", {"updates": {"idleColdReadMinutes": 30}})
            probe_mock_full.assert_called()
        self.assertFalse(full.get("isError", False))

    def test_settings_ui_v160_markers_and_inline_script(self) -> None:
        html = (ROOT / "assets" / "settings-ui.html").read_text(encoding="utf-8")
        for marker in (
            "200K",
            "512K",
            "1M",
            "set-ruler-cap",
            "RULER_SCALE_OPTIONS",
            "idleColdReadMinutes",
            "idleColdReadMode",
            "idleColdReadThreshold",
            "idle_cold_read",
            "idleGuardTitle",
            "swGuardStrip",
            "sw-flow",
            "healthWarnings",
            "historySummary",
            "recentHistory",
            "Copy Diagnostics",
            "copy-diagnostics",
            "toggle-aux-pane",
            "data-dirty-tab",
            "tab-dirty-dot",
            "updateDirtyTabDots",
        ):
            self.assertIn(marker, html, marker)

        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node is not installed")
        scripts = re.findall(
            r"<script(?![^>]*\bsrc\s*=)[^>]*>(.*?)</script>",
            html,
            re.S | re.I,
        )
        self.assertTrue(scripts)
        for index, source in enumerate(scripts):
            js_path = self.tmp / f"v160-inline-{index}.js"
            js_path.write_text(source, encoding="utf-8")
            proc = subprocess.run(
                [node_bin, "--check", str(js_path)],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"inline script {index} failed node --check:\n{proc.stderr or proc.stdout}",
            )

    def test_manifest_and_mcp_config(self) -> None:
        mcp_cfg = json.loads((ROOT / "mcp_config.json").read_text(encoding="utf-8"))
        self.assertEqual(
            mcp_cfg,
            {
                "mcpServers": {
                    "settings": {
                        "command": "node",
                        "args": ["${PLUGIN_ROOT}/scripts/mcp_launcher.mjs"],
                    }
                }
            },
        )
        plugin = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(plugin["version"], "1.6.0")
        prompts = plugin.get("suggestedPrompts", [])
        self.assertEqual(len(prompts), 3)
        self.assertIn("visual settings", prompts[0].lower())
        launcher_src = (ROOT / "scripts" / "mcp_launcher.mjs").read_text(encoding="utf-8")
        self.assertIn("windowsHide: true", launcher_src)
        self.assertNotIn("windowsHide: false", launcher_src)


if __name__ == "__main__":
    unittest.main()
