"""Unit tests for Auto-Compact v1.10.0 visual settings panel (MCP App)."""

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
        client_loc = mock.patch.object(ac, "detect_antigravity_locale", return_value=None)
        client_loc.start()
        self.addCleanup(client_loc.stop)
        os_loc = mock.patch.object(ac, "_detect_os_locale", return_value=None)
        os_loc.start()
        self.addCleanup(os_loc.stop)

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
            {"name": "auto-compact-settings", "version": "1.10.0"},
        )
        self.assertEqual(resp["result"]["capabilities"], {"tools": {}, "resources": {}})

        default_resp = _call("initialize", {})
        self.assertEqual(default_resp["result"]["protocolVersion"], "2025-03-26")

        unknown_resp = _call("initialize", {"protocolVersion": "1999-01-01"})
        self.assertEqual(unknown_resp["result"]["protocolVersion"], "2025-03-26")
        trimmed_resp = _call("initialize", {"protocolVersion": " 2025-06-18 "})
        self.assertEqual(trimmed_resp["result"]["protocolVersion"], "2025-06-18")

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
                "reset_handoff_latch",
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

        self.assertEqual(
            by_name["get_settings"]["inputSchema"]["properties"]["includeDoctor"]["type"],
            "boolean",
        )
        self.assertEqual(
            by_name["reset_handoff_latch"]["inputSchema"]["required"],
            ["conversationId"],
        )

        for name in (
            "get_settings",
            "save_settings",
            "reset_settings",
            "test_toast",
            "manage_queue",
            "reset_handoff_latch",
        ):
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
            self.assertEqual(snap["version"], "1.10.0")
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
            self.assertEqual(snap["validLanguages"], ["auto", "client", "zh", "en"])
            self.assertIsNone(snap["detectedClientLanguage"])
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
                    "modelSwitchGuard",
                    "modelSwitchThreshold",
                    "idleColdReadMinutes",
                    "idleColdReadMode",
                    "idleColdReadThreshold",
                ],
            )
            self.assertEqual(snap["modelOverrideKeys"], snap["resolvableModelOverrideKeys"])
            self.assertEqual(len(snap["modelOverrideKeys"]), 13)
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
            {"updates": {"trigger": -1}},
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

    def test_save_and_reset_use_config_lock_and_retry_unlink(self) -> None:
        lock_events: list = []
        real_locked = ac._locked_file

        def spy_locked(path):
            lock_events.append(Path(path))
            return real_locked(path)

        with mock.patch.object(ac, "_locked_file", side_effect=spy_locked):
            _tool("save_settings", {"updates": {"enabled": False}})
            self.assertTrue(self.user_cfg.is_file())
            orig_unlink = Path.unlink
            attempts = {"n": 0}

            def flaky_unlink(self_path, *args, **kwargs):
                if self_path == self.user_cfg and attempts["n"] == 0:
                    attempts["n"] += 1
                    raise PermissionError("file in use")
                return orig_unlink(self_path, *args, **kwargs)

            with mock.patch.object(Path, "unlink", flaky_unlink), mock.patch.object(
                ac.time, "sleep"
            ):
                res = _tool("reset_settings", {})
            self.assertFalse(res.get("isError", False))
            self.assertTrue(res["structuredContent"]["removedUserConfig"])
            self.assertFalse(self.user_cfg.is_file())
            self.assertEqual(attempts["n"], 1)
            self.assertGreaterEqual(lock_events.count(self.user_cfg), 2)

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
            fallback_text = sm._load_ui_html()
            self.assertIn("ui/initialize", fallback_text)
            fallback_resp = _call("resources/read", {"uri": sm.APP_URI})
            self.assertIn("ui/initialize", fallback_resp["result"]["contents"][0]["text"])
        finally:
            os.environ.pop("PLUGIN_ROOT", None)

        with mock.patch.object(sm, "_load_ui_html", side_effect=FileNotFoundError("missing ui")):
            missing = _call("resources/read", {"uri": sm.APP_URI})
            self.assertEqual(missing["error"]["code"], -32002)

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
        self.assertEqual(responses[0]["result"]["serverInfo"]["version"], "1.10.0")
        self.assertEqual(
            [t["name"] for t in responses[1]["result"]["tools"]],
            [
                "open_settings",
                "get_settings",
                "save_settings",
                "reset_settings",
                "test_toast",
                "manage_queue",
                "reset_handoff_latch",
            ],
        )
        contents = responses[2]["result"]["contents"][0]
        self.assertEqual(contents["mimeType"], "text/html;profile=mcp-app")
        self.assertIn("ui/initialize", contents["text"])
        snap = responses[3]["result"]["structuredContent"]
        self.assertEqual(snap["version"], "1.10.0")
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
        self.assertEqual(responses[0]["result"]["serverInfo"]["version"], "1.10.0")
        self.assertEqual(len(responses[1]["result"]["tools"]), 7)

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
        self.assertIn('UI_VERSION = "1.10.0"', html)
        self.assertIn("v1.10.0", html)
        self.assertNotIn("1.5.0", html)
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
            "preview-tiers",
            "data-err-display",
            "has-right-fade",
            "historyOpen",
            "lowerLayerModelKeys",
            "accountSwitchAdvisePreviews",
            "idleColdReadAdvisePreviews",
            "handoffPreviews",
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

    def test_manage_queue_clear_uses_locked_helper_and_surfaces_errors(self) -> None:
        qpath = Path(os.environ["AUTO_COMPACT_QUEUE_PATH"])
        cid = "conv-1234567890-ccc"
        now = time.time()
        ac.enqueue_background_job(
            qpath,
            {"conversationId": cid, "expectedTitle": "Clear tab", "pct": 60.0},
            now + 1800,
            now=now,
        )
        with mock.patch.object(ac, "clear_queue", wraps=ac.clear_queue) as clear_mock:
            res = _tool("manage_queue", {"action": "clear", "includeDoctor": False})
        self.assertFalse(res.get("isError", False))
        self.assertTrue(res["structuredContent"]["ok"])
        self.assertEqual(res["structuredContent"]["removedCount"], 1)
        clear_mock.assert_called_once_with(qpath)
        self.assertEqual(ac.load_queue(qpath), {})

        ac.enqueue_background_job(
            qpath,
            {"conversationId": cid, "expectedTitle": "Clear tab", "pct": 60.0},
            now + 1800,
            now=now,
        )
        with mock.patch.object(ac, "_atomic_write_json", side_effect=OSError("disk full")):
            err_res = _tool("manage_queue", {"action": "clear", "includeDoctor": False})
        self.assertTrue(err_res.get("isError", False), err_res)
        self.assertFalse(err_res["structuredContent"]["ok"])
        self.assertIn("disk full", err_res["structuredContent"]["error"])
        self.assertEqual(list(ac.load_queue(qpath).keys()), [cid])

        bad_inc = _tool("manage_queue", {"action": "clear", "includeDoctor": "no"})
        self.assertTrue(bad_inc.get("isError", False))
        self.assertFalse(bad_inc["structuredContent"]["ok"])

    def test_load_ui_html_falls_back_when_plugin_root_missing(self) -> None:
        missing_root = self.tmp / "nonexistent-plugin-root"
        os.environ["PLUGIN_ROOT"] = str(missing_root)
        try:
            html = sm._load_ui_html()
            self.assertIn("ui/initialize", html)
            self.assertIn("Auto-Compact", html)
            resp = _call("resources/read", {"uri": sm.APP_URI})
            self.assertIn("ui/initialize", resp["result"]["contents"][0]["text"])
        finally:
            os.environ.pop("PLUGIN_ROOT", None)

    def test_save_settings_hardening_validation_contracts(self) -> None:
        before = self.user_cfg.read_text(encoding="utf-8") if self.user_cfg.is_file() else ""
        bad_cmd_cases = [
            "bad\ncmd",
            "bad\rcmd",
            "bad\x00cmd",
            "bad\x1fcmd",
            "bad\x7fcmd",
            "x" * 129,
            {"idleColdReadMode": 123},
            {"resetBelow": "150%"},
            {"minCallsSinceCompact": -1},
            {"minCallsSinceCompact": 1.5},
            {"maxAutoCompactions": -1},
            {"maxAutoCompactions": 2.5},
            {"softSkipRetrySeconds": -1},
            {"softSkipRetrySeconds": 1.5},
            {"focusPollSeconds": -1},
            {"idleSeconds": -1},
        ]
        for case in bad_cmd_cases:
            updates = {"commandText": case} if isinstance(case, str) else case
            with self.subTest(updates=updates):
                res = _tool("save_settings", {"updates": updates})
                self.assertTrue(res.get("isError", False), res)
                self.assertFalse(res["structuredContent"]["ok"])
        self.assertEqual(self.user_cfg.read_text(encoding="utf-8") if self.user_cfg.is_file() else "", before)

        accepted_cmd = "x" * 128
        res_cmd = _tool("save_settings", {"updates": {"commandText": accepted_cmd}})
        self.assertFalse(res_cmd.get("isError", False))
        self.assertEqual(res_cmd["structuredContent"]["state"]["effectiveConfig"]["commandText"], accepted_cmd)

        res_none = _tool("save_settings", {"updates": None})
        self.assertFalse(res_none.get("isError", False))
        self.assertTrue(res_none["structuredContent"]["ok"])
        self.assertEqual(res_none["structuredContent"]["updatedKeys"], [])

        res_zero = _tool(
            "save_settings",
            {
                "updates": {
                    "trigger": 0,
                    "resetBelow": 0,
                    "accountSwitchThreshold": 0,
                    "idleColdReadThreshold": 0,
                },
                "thresholdsByModel": {"claude": {"trigger": 0}},
            },
        )
        self.assertFalse(res_zero.get("isError", False))
        eff_zero = res_zero["structuredContent"]["state"]["effectiveConfig"]
        for key in ("trigger", "resetBelow", "accountSwitchThreshold", "idleColdReadThreshold"):
            self.assertEqual(eff_zero[key], "off", key)
        self.assertEqual(eff_zero["thresholdsByModel"]["claude"]["trigger"], "off")

        res_model_idle = _tool(
            "save_settings",
            {"thresholdsByModel": {"claude": {"idleColdReadMode": "guard"}}},
        )
        self.assertFalse(res_model_idle.get("isError", False))
        self.assertEqual(
            res_model_idle["structuredContent"]["state"]["effectiveConfig"]["thresholdsByModel"]["claude"]["idleColdReadMode"],
            "guard",
        )
        for bad_override in (
            {"thresholdsByModel": {"claude": {"idleColdReadMode": "nope"}}},
            {"thresholdsByModel": {"claude": {"idleColdReadMode": 123}}},
        ):
            with self.subTest(bad_override=bad_override):
                bad = _tool("save_settings", bad_override)
                self.assertTrue(bad.get("isError", False), bad)
                self.assertFalse(bad["structuredContent"]["ok"])

    def test_snapshot_previews_lower_layer_and_model_keys(self) -> None:
        ws = self.tmp / "workspace-layer"
        agents = ws / ".agents"
        agents.mkdir(parents=True)
        (agents / "auto-compact.json").write_text(
            json.dumps({"thresholdsByModel": {"WorkspaceRule": {"trigger": "50%"}}}),
            encoding="utf-8",
        )
        plugin_data = self.tmp / "plugin-data-layer"
        plugin_data.mkdir()
        (plugin_data / "config.json").write_text(
            json.dumps({"thresholdsByModel": {"DataRule": {"idleColdReadMode": "guard"}}}),
            encoding="utf-8",
        )
        os.environ["PLUGIN_DATA"] = str(plugin_data)
        try:
            _tool(
                "save_settings",
                {"thresholdsByModel": {"UserOnly": {"trigger": "45%"}}, "cwd": str(ws)},
            )
            snap = _tool("get_settings", {"cwd": str(ws)})["structuredContent"]
        finally:
            os.environ.pop("PLUGIN_DATA", None)

        self.assertEqual(snap["version"], "1.10.0")
        self.assertIn("WorkspaceRule", snap["lowerLayerModelKeys"])
        self.assertIn("DataRule", snap["lowerLayerModelKeys"])
        self.assertNotIn("UserOnly", snap["lowerLayerModelKeys"])
        self.assertEqual(len(snap["modelOverrideKeys"]), 13)
        for key in (
            "modelSwitchGuard",
            "modelSwitchThreshold",
            "idleColdReadMinutes",
            "idleColdReadMode",
            "idleColdReadThreshold",
        ):
            self.assertIn(key, snap["modelOverrideKeys"])

        for preview_key in (
            "handoffPreviews",
            "accountSwitchPreviews",
            "accountSwitchAdvisePreviews",
            "modelSwitchPreviews",
            "modelSwitchAdvisePreviews",
            "idleColdReadPreviews",
            "idleColdReadAdvisePreviews",
        ):
            previews = snap[preview_key]
            for lang in ("zh", "en"):
                for style in ("card", "compact", "detailed", "off"):
                    self.assertIn(style, previews[lang], f"{preview_key}.{lang}.{style}")
                self.assertEqual(previews[lang]["off"], "", f"{preview_key}.{lang}.off")
        self.assertNotEqual(
            snap["accountSwitchPreviews"]["en"]["card"],
            snap["accountSwitchAdvisePreviews"]["en"]["card"],
        )
        self.assertNotEqual(
            snap["idleColdReadPreviews"]["en"]["card"],
            snap["idleColdReadAdvisePreviews"]["en"]["card"],
        )
        self.assertIn("Non-Blocking", snap["idleColdReadAdvisePreviews"]["en"]["card"])
        self.assertIn("4-compaction limit", snap["handoffPreviews"]["en"]["card"])
        self.assertIn("已压 `4` 次", snap["handoffPreviews"]["zh"]["card"])

        _tool("save_settings", {"updates": {"maxAutoCompactions": 7}, "cwd": str(ws)})
        snap7 = _tool("get_settings", {"cwd": str(ws)})["structuredContent"]
        self.assertIn("7-compaction limit", snap7["handoffPreviews"]["en"]["card"])
        self.assertIn("`7` compactions", snap7["handoffPreviews"]["en"]["card"])
        self.assertIn("7-compaction limit", snap7["handoffPreviews"]["en"]["compact"])
        self.assertIn("累计 7 次", snap7["handoffPreviews"]["zh"]["detailed"])

    def test_launcher_node_check_quoted_python_and_missing_python(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node is not installed")
        launcher = ROOT / "scripts" / "mcp_launcher.mjs"
        check = subprocess.run(
            [node_bin, "--check", str(launcher)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(check.returncode, 0, check.stderr or check.stdout)

        env = dict(os.environ)
        env["AUTO_COMPACT_PYTHON"] = f'"{sys.executable}"'
        requests = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}]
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
        responses = [json.loads(ln) for ln in proc.stdout.decode("utf-8").splitlines() if ln.strip()]
        self.assertEqual(responses[0]["result"]["serverInfo"]["name"], "auto-compact-settings")
        self.assertEqual(responses[0]["result"]["serverInfo"]["version"], "1.10.0")

        src = launcher.read_text(encoding="utf-8")
        start = src.index('if (process.platform === "win32") {')
        end = src.index("function works(candidate) {")
        isolated = src[:start] + src[end:]
        iso_path = self.tmp / "mcp_launcher_missing_python.mjs"
        iso_path.write_text(isolated, encoding="utf-8")
        env_bad = dict(os.environ)
        missing_py = self.tmp / "no-such-python"
        env_bad["AUTO_COMPACT_PYTHON"] = str(missing_py)
        proc_bad = subprocess.run(
            [node_bin, str(iso_path)],
            input=b"",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env_bad,
            timeout=30,
        )
        self.assertNotEqual(proc_bad.returncode, 0)
        stderr_text = proc_bad.stderr.decode("utf-8", errors="replace")
        self.assertIn("No working Python", stderr_text)
        self.assertIn("no-such-python", stderr_text)

    def test_settings_ui_behavioral_js(self) -> None:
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
        script = scripts[0]
        boot_marker = (
            'if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);\n'
            "  else boot();"
        )
        self.assertIn(boot_marker, script)
        inject = (
            "  globalThis.__ac = {\n"
            "    I18N: I18N,\n"
            "    UI_VERSION: UI_VERSION,\n"
            "    buildDiagnosticsSummary: buildDiagnosticsSummary,\n"
            "    applyDraftToPreview: applyDraftToPreview,\n"
            "    toFileUri: toFileUri,\n"
            "    localHandoffPreview: localHandoffPreview,\n"
            "    computeInheritedModels: computeInheritedModels,\n"
            "    setState: function (s) { state = s; },\n"
            "    setDraft: function (d) { draft = d; }\n"
            "  };"
        )
        patched = script.replace(boot_marker, inject)
        unc_path = r"\\server\share\My File 100%.txt"
        win_path = r"C:\Users\a b\config 100%.json"
        preamble = """
const noop = () => {};
function makeEl() {
  return {
    addEventListener: noop,
    removeEventListener: noop,
    setAttribute: noop,
    removeAttribute: noop,
    getAttribute: () => null,
    hasAttribute: () => false,
    classList: { add: noop, remove: noop, toggle: noop, contains: () => false },
    style: {},
    focus: noop,
    select: noop,
    appendChild: noop,
    insertBefore: noop,
    querySelector: () => null,
    querySelectorAll: () => [],
    closest: () => null,
    innerHTML: "",
    textContent: ""
  };
}
const winStub = { addEventListener: noop, parent: null, scrollY: 0, scrollTo: noop, innerWidth: 420, innerHeight: 800 };
winStub.parent = winStub;
const docStub = {
  readyState: "complete",
  documentElement: makeEl(),
  body: makeEl(),
  title: "",
  getElementById: () => makeEl(),
  querySelector: () => null,
  querySelectorAll: () => [],
  createElement: () => makeEl(),
  createTextNode: () => makeEl(),
  addEventListener: noop,
  execCommand: () => false
};
Object.defineProperty(globalThis, "window", { value: winStub, configurable: true, writable: true });
Object.defineProperty(globalThis, "document", { value: docStub, configurable: true, writable: true });
Object.defineProperty(globalThis, "navigator", {
  value: { platform: "Win32", userAgent: "node-test", language: "en-US", clipboard: null },
  configurable: true,
  writable: true
});
"""
        epilogue = (
            """
const ac = globalThis.__ac;
const rawIdleEn = "> [!IMPORTANT]\\n> **Auto-Compact · Idle Cold-Read Confirmation** · `x` **39%** (`200.0k / 512k`) · idle 25m  \\n> tail";
const rawIdleZh = "> [!IMPORTANT]\\n> **Auto-Compact · 已拦下长时间闲置后的冷读确认** · `x` **39%** (`200.0k / 512k`) · 已闲置 25 分钟  \\n> tail";
ac.setDraft({ trigger: "55%", accountSwitchThreshold: "40%", idleColdReadThreshold: "35%", idleColdReadMinutes: 0, maxAutoCompactions: 4, accountSwitchGuard: "guard", idleColdReadMode: "advise", language: "en" });
const previewZeroEn = ac.applyDraftToPreview(rawIdleEn, "idle_cold_read", "en");
const previewZeroZh = ac.applyDraftToPreview(rawIdleZh, "idle_cold_read", "zh");
ac.setDraft({ trigger: "55%", accountSwitchThreshold: "40%", idleColdReadThreshold: "35%", idleColdReadMinutes: 10, maxAutoCompactions: 7, accountSwitchGuard: "guard", idleColdReadMode: "advise", language: "en" });
const previewTenEn = ac.applyDraftToPreview(rawIdleEn, "idle_cold_read", "en");
const handoffLocal = ac.localHandoffPreview("en", "card");
ac.setState({
  version: "1.10.0",
  effectiveConfig: { enabled: true, trigger: "55%", resetBelow: "25%", accountSwitchGuard: "guard", accountSwitchThreshold: "40%", idleColdReadMode: "advise", idleColdReadMinutes: 0, idleColdReadThreshold: "35%", backgroundQueue: true, dryRun: false },
  doctor: {
    recentConversations: [{ cidPrefix: "abc123def456", title: "Secret Project Title", pct: 50, ctxCap: 512000, cacheHitPct: 40, compactionCount: 2, lastOutcome: "compacted", handoffLimitReached: false }],
    liveProbe: {},
    accountSwitchStatus: {},
    idleColdReadStatus: {},
    healthWarnings: [],
    backgroundQueueStatus: {},
    historySummary: {}
  }
});
const diag = JSON.parse(ac.buildDiagnosticsSummary());
const inherited = ac.computeInheritedModels({ effectiveConfig: { thresholdsByModel: {} }, userConfig: {}, lowerLayerModelKeys: ["Claude-Opus"] });
const result = {
  enKeys: Object.keys(ac.I18N.en).sort(),
  zhKeys: Object.keys(ac.I18N.zh).sort(),
  uiVersion: ac.UI_VERSION,
  diagVersion: diag.version,
  diagRecent: diag.recentConversations[0],
  previewZeroEn: previewZeroEn,
  previewZeroZh: previewZeroZh,
  previewTenEn: previewTenEn,
  handoffLocal: handoffLocal,
  inherited: inherited,
  toFileUri: {
    unc: ac.toFileUri("""
            + json.dumps(unc_path)
            + """),
    uncNoPath: ac.toFileUri("\\\\\\\\host\\\\share"),
    win: ac.toFileUri("""
            + json.dumps(win_path)
            + """),
    tilde: ac.toFileUri("~/config.json"),
    unix: ac.toFileUri("/home/u/a b%20.json"),
    file: ac.toFileUri("file:///already/encoded")
  }
};
console.log(JSON.stringify(result));
"""
        )
        harness = preamble + "\n" + patched + "\n" + epilogue
        harness_path = self.tmp / "settings-ui-behavior.js"
        harness_path.write_text(harness, encoding="utf-8")
        proc = subprocess.run(
            [node_bin, str(harness_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        data = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(data["uiVersion"], "1.10.0")
        self.assertEqual(data["enKeys"], data["zhKeys"])
        self.assertEqual(data["diagVersion"], "1.10.0")
        self.assertNotIn("title", data["diagRecent"])
        self.assertEqual(data["diagRecent"]["cidPrefix"], "abc123def456")
        self.assertIn("idle 25m", data["previewZeroEn"])
        self.assertNotIn("idle 0m", data["previewZeroEn"])
        self.assertIn("已闲置 25 分钟", data["previewZeroZh"])
        self.assertNotIn("已闲置 0 分钟", data["previewZeroZh"])
        self.assertIn("idle 10m", data["previewTenEn"])
        self.assertIn("7-compaction", data["handoffLocal"])
        self.assertEqual(data["inherited"], {"claude-opus": "Claude-Opus"})
        self.assertEqual(data["toFileUri"]["unc"], "file://server/share/My%20File%20100%25.txt")
        self.assertEqual(data["toFileUri"]["uncNoPath"], "file://host/share")
        self.assertEqual(data["toFileUri"]["win"], "file:///C:/Users/a%20b/config%20100%25.json")
        self.assertEqual(data["toFileUri"]["tilde"], "")
        self.assertEqual(data["toFileUri"]["unix"], "file:///home/u/a%20b%2520.json")
        self.assertEqual(data["toFileUri"]["file"], "file:///already/encoded")

    def test_save_validate_reset_v170_auto_handoff_and_afk_settings(self) -> None:
        snap = _tool("get_settings", {})["structuredContent"]
        eff = snap["effectiveConfig"]
        self.assertEqual(eff["autoHandoffMode"], "off")
        self.assertEqual(eff["autoHandoffMaxPerHour"], 3)
        self.assertEqual(eff["autoHandoffMaxPerDay"], 12)
        self.assertEqual(eff["autoHandoffMinIntervalSeconds"], 600)
        self.assertEqual(eff["autoHandoffMaxChainDepth"], 3)
        self.assertFalse(eff["headlessHandoffFallback"])
        self.assertEqual(eff["headlessHandoffThreshold"], "70%")
        self.assertEqual(eff["headlessHandoffMinGenCount"], 6)
        self.assertEqual(eff["headlessHandoffStallSeconds"], 300)
        self.assertFalse(eff["afkAutoFocus"])
        self.assertEqual(eff["afkIdleSeconds"], 45)

        res = _tool(
            "save_settings",
            {
                "updates": {
                    "autoHandoffMode": "auto",
                    "autoHandoffMaxPerHour": 5,
                    "autoHandoffMaxPerDay": 20,
                    "autoHandoffMinIntervalSeconds": 900,
                    "autoHandoffMaxChainDepth": 4,
                    "headlessHandoffFallback": True,
                    "headlessHandoffThreshold": "75%",
                    "headlessHandoffMinGenCount": 8,
                    "headlessHandoffStallSeconds": 240,
                    "afkAutoFocus": True,
                    "afkIdleSeconds": 60,
                }
            },
        )
        self.assertFalse(res.get("isError", False))
        sc = res["structuredContent"]
        self.assertTrue(sc["ok"])
        for key in (
            "autoHandoffMode",
            "autoHandoffMaxPerHour",
            "autoHandoffMaxPerDay",
            "autoHandoffMinIntervalSeconds",
            "autoHandoffMaxChainDepth",
            "headlessHandoffFallback",
            "headlessHandoffThreshold",
            "headlessHandoffMinGenCount",
            "headlessHandoffStallSeconds",
            "afkAutoFocus",
            "afkIdleSeconds",
        ):
            self.assertIn(key, sc["updatedKeys"])
        state = sc["state"]
        eff_saved = state["effectiveConfig"]
        self.assertEqual(eff_saved["autoHandoffMode"], "auto")
        self.assertEqual(eff_saved["autoHandoffMaxPerHour"], 5)
        self.assertEqual(eff_saved["autoHandoffMaxPerDay"], 20)
        self.assertEqual(eff_saved["autoHandoffMinIntervalSeconds"], 900)
        self.assertEqual(eff_saved["autoHandoffMaxChainDepth"], 4)
        self.assertTrue(eff_saved["headlessHandoffFallback"])
        self.assertEqual(eff_saved["headlessHandoffThreshold"], "75%")
        self.assertEqual(eff_saved["headlessHandoffMinGenCount"], 8)
        self.assertEqual(eff_saved["headlessHandoffStallSeconds"], 240)
        self.assertTrue(eff_saved["afkAutoFocus"])
        self.assertEqual(eff_saved["afkIdleSeconds"], 60)
        self.assertEqual(state["resolvedAt512k"]["headlessHandoffThreshold"]["tokens"], 384_000)
        self.assertEqual(state["resolvedAt200k"]["headlessHandoffThreshold"]["tokens"], 150_000)
        self.assertEqual(state["resolvedAt1M"]["headlessHandoffThreshold"]["tokens"], 750_000)
        self.assertEqual(state["doctor"]["autoHandoffStatus"]["mode"], "auto")
        self.assertEqual(state["doctor"]["autoHandoffStatus"]["maxPerHour"], 5)
        self.assertEqual(state["doctor"]["autoHandoffStatus"]["maxPerDay"], 20)
        self.assertTrue(state["doctor"]["autoHandoffStatus"]["headlessFallback"])
        self.assertEqual(state["doctor"]["autoHandoffStatus"]["headlessThreshold"], "75%")
        self.assertTrue(state["doctor"]["afkAutoFocus"])
        self.assertEqual(state["doctor"]["afkIdleSeconds"], 60)
        self.assertEqual(state["autoHandoffStatus"]["mode"], "auto")
        self.assertTrue(state["afkAutoFocus"])
        self.assertEqual(state["afkIdleSeconds"], 60)
        persisted = json.loads(self.user_cfg.read_text(encoding="utf-8"))
        self.assertEqual(persisted["autoHandoffMode"], "auto")
        self.assertEqual(persisted["headlessHandoffMinGenCount"], 8)
        self.assertEqual(persisted["afkIdleSeconds"], 60)

        before_bad = self.user_cfg.read_text(encoding="utf-8")
        bad_cases = [
            {"updates": {"autoHandoffMode": "bogus"}},
            {"updates": {"autoHandoffMode": 1}},
            {"updates": {"autoHandoffMaxPerHour": -1}},
            {"updates": {"autoHandoffMaxPerHour": 101}},
            {"updates": {"autoHandoffMaxPerHour": 1.5}},
            {"updates": {"autoHandoffMaxPerHour": True}},
            {"updates": {"autoHandoffMaxPerDay": 501}},
            {"updates": {"autoHandoffMinIntervalSeconds": -1}},
            {"updates": {"autoHandoffMinIntervalSeconds": 86401}},
            {"updates": {"autoHandoffMaxChainDepth": 21}},
            {"updates": {"headlessHandoffFallback": "yes"}},
            {"updates": {"headlessHandoffThreshold": "150%"}},
            {"updates": {"headlessHandoffThreshold": "garbage"}},
            {"updates": {"headlessHandoffMinGenCount": 0}},
            {"updates": {"headlessHandoffMinGenCount": 201}},
            {"updates": {"headlessHandoffStallSeconds": -1}},
            {"updates": {"headlessHandoffStallSeconds": 86401}},
            {"updates": {"afkAutoFocus": 1}},
            {"updates": {"afkIdleSeconds": 5}},
            {"updates": {"afkIdleSeconds": 14}},
            {"updates": {"afkIdleSeconds": 3601}},
            {"updates": {"afkIdleSeconds": "45"}},
        ]
        for args in bad_cases:
            with self.subTest(args=args):
                bad = _tool("save_settings", args)
                self.assertTrue(bad.get("isError", False), bad)
                self.assertFalse(bad["structuredContent"]["ok"])
                self.assertTrue(bad["structuredContent"]["error"])
        self.assertEqual(self.user_cfg.read_text(encoding="utf-8"), before_bad)

        res_off = _tool("save_settings", {"updates": {"headlessHandoffThreshold": "0"}})
        self.assertFalse(res_off.get("isError", False))
        self.assertEqual(
            res_off["structuredContent"]["state"]["effectiveConfig"]["headlessHandoffThreshold"],
            "off",
        )
        self.assertIsNone(
            res_off["structuredContent"]["state"]["resolvedAt512k"]["headlessHandoffThreshold"]["tokens"]
        )

        remove_all = [
            "autoHandoffMode",
            "autoHandoffMaxPerHour",
            "autoHandoffMaxPerDay",
            "autoHandoffMinIntervalSeconds",
            "autoHandoffMaxChainDepth",
            "headlessHandoffFallback",
            "headlessHandoffThreshold",
            "headlessHandoffMinGenCount",
            "headlessHandoffStallSeconds",
            "afkAutoFocus",
            "afkIdleSeconds",
        ]
        res_remove = _tool("save_settings", {"removeKeys": remove_all})
        self.assertFalse(res_remove.get("isError", False))
        sc_remove = res_remove["structuredContent"]
        self.assertEqual(sorted(sc_remove["removedKeys"]), sorted(remove_all))
        persisted_after = json.loads(self.user_cfg.read_text(encoding="utf-8"))
        eff_after = sc_remove["state"]["effectiveConfig"]
        for key in remove_all:
            self.assertNotIn(key, persisted_after)
            self.assertEqual(eff_after[key], ac.DEFAULT_CONFIG[key], key)

    def test_snapshot_v170_resolved_headless_and_diagnostics(self) -> None:
        snap = _tool("get_settings", {})["structuredContent"]
        self.assertEqual(snap["validAutoHandoffModes"], ["off", "ask", "auto"])
        for resolved_key in ("resolvedAt512k", "resolvedAt200k", "resolvedAt1M"):
            self.assertIn("headlessHandoffThreshold", snap[resolved_key])
            self.assertEqual(
                set(snap[resolved_key]["headlessHandoffThreshold"].keys()),
                {"raw", "tokens", "label", "pct"},
            )
        self.assertEqual(snap["resolvedAt512k"]["headlessHandoffThreshold"]["tokens"], 358_400)
        self.assertEqual(snap["resolvedAt200k"]["headlessHandoffThreshold"]["tokens"], 140_000)
        self.assertEqual(snap["resolvedAt1M"]["headlessHandoffThreshold"]["tokens"], 700_000)
        self.assertIn("autoHandoffStatus", snap)
        self.assertIn("autoHandoffStatus", snap["doctor"])
        self.assertEqual(snap["doctor"]["autoHandoffStatus"]["mode"], "off")
        self.assertIn("afkAutoFocus", snap["doctor"])
        self.assertIn("afkIdleSeconds", snap["doctor"])
        self.assertEqual(snap["afkAutoFocus"], False)
        self.assertEqual(snap["afkIdleSeconds"], 45)

        _tool(
            "save_settings",
            {"updates": {"headlessHandoffFallback": True, "autoHandoffMode": "off"}},
        )
        warn_snap = _tool("get_settings", {})["structuredContent"]
        codes = {w.get("code") for w in warn_snap["healthWarnings"]}
        self.assertIn("headless_fallback_with_handoff_off", codes)

    def test_settings_ui_v170_markers_ac_b7_and_afk(self) -> None:
        html = (ROOT / "assets" / "settings-ui.html").read_text(encoding="utf-8")
        self.assertIn('UI_VERSION = "1.10.0"', html)
        self.assertIn('data-badge="headlessHandoffThreshold"', html)
        refresh_fn = re.search(r"function refreshLiveWidgets\(\) \{.*?\n  \}", html, re.S)
        self.assertIsNotNone(refresh_fn)
        self.assertIn("headlessHandoffThreshold", refresh_fn.group(0))
        self.assertIn('class="adv-details" id="breakersDetails"', html)
        self.assertNotIn("disclosure", html.lower())
        self.assertNotIn("data-token-badge", html)
        self.assertNotIn("headlessHandoffMinStallSeconds", html)
        self.assertNotIn("autoHandoffMinCompactions", html)
        self.assertNotIn("autoHandoffModel", html)
        for marker in (
            "autoHandoffMode",
            "autoHandoffMaxPerHour",
            "autoHandoffMaxPerDay",
            "autoHandoffMinIntervalSeconds",
            "autoHandoffMaxChainDepth",
            "headlessHandoffFallback",
            "headlessHandoffThreshold",
            "headlessHandoffMinGenCount",
            "headlessHandoffStallSeconds",
            'switchControl("afkAutoFocus"',
            "afkIdleSeconds",
            'id="breakersDetails"',
            'ev.target.id === "breakersDetails"',
            "breakersOpen",
            "Critical OS banners only",
            ".tab-panels { display: grid; grid-template-columns: minmax(0, 1fr); align-items: start; }",
            ".tab-panel[hidden] { pointer-events: none; z-index: -1; }",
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
            js_path = self.tmp / f"v170-inline-{index}.js"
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

    def test_get_settings_include_doctor_false_skips_probe(self) -> None:
        with mock.patch.object(
            ac,
            "probe_live_desktop",
            side_effect=AssertionError("live desktop probe should not run"),
        ) as probe_mock:
            fast = _tool("get_settings", {"includeDoctor": False})
            probe_mock.assert_not_called()
        self.assertFalse(fast.get("isError", False))
        snap = fast["structuredContent"]
        self.assertEqual(snap["version"], "1.10.0")
        self.assertEqual(snap["doctor"]["liveProbe"], {"skipped": True})
        self.assertEqual(snap["effectiveConfig"]["trigger"], "55%")

        with mock.patch.object(
            ac,
            "probe_live_desktop",
            return_value={"supported": False, "reason": "unit-test"},
        ) as probe_mock_full:
            full = _tool("get_settings", {})
            probe_mock_full.assert_called()
        self.assertFalse(full.get("isError", False))

        bad = _tool("get_settings", {"includeDoctor": "no"})
        self.assertTrue(bad.get("isError", False))
        self.assertFalse(bad["structuredContent"]["ok"])

    def test_queue_snapshot_exposes_last_soft_reason(self) -> None:
        qpath = Path(os.environ["AUTO_COMPACT_QUEUE_PATH"])
        now = time.time()
        cid = "conv-soft-reason-0001"
        ac.enqueue_background_job(
            qpath,
            {
                "conversationId": cid,
                "expectedTitle": "Soft tab",
                "pct": 60.0,
                "lastSoftReason": "draft_present",
            },
            now + 1800,
            now=now,
        )
        snap = _tool("get_settings", {"includeDoctor": False})["structuredContent"]
        item = snap["doctor"]["backgroundQueueStatus"]["queuedConversations"][0]
        self.assertEqual(item["conversationId"], cid)
        self.assertEqual(item["lastSoftReason"], "draft_present")

        self.assertTrue(ac.update_queue_job_soft_reason(qpath, cid, "user_active"))
        snap2 = _tool("get_settings", {"includeDoctor": False})["structuredContent"]
        item2 = snap2["doctor"]["backgroundQueueStatus"]["queuedConversations"][0]
        self.assertEqual(item2["lastSoftReason"], "user_active")

    def test_reset_handoff_latch_mcp_tool(self) -> None:
        fake_home = self.tmp / "fake_home"
        app_dir = fake_home / ".gemini" / "antigravity"
        cid = "latch-conv-0001-abcd"
        other = "other-conv-0002"
        scratch = app_dir / "brain" / cid / "scratch"
        scratch.mkdir(parents=True)
        st = scratch / ".auto_compact_state.json"
        ac.save_state(
            st,
            {
                cid: {
                    "autoHandoffTriggered": True,
                    "autoHandoffTriggeredAt": 1234.0,
                    "autoHandoffModeUsed": "auto",
                    "handoffLimitReached": True,
                    "bgStallSince": 99.0,
                    "compactionCount": 2,
                },
                other: {"autoHandoffTriggered": True},
            },
        )
        claims_dir = app_dir / ".agy_claims"
        claims_dir.mkdir(parents=True)
        prefix = ac._account_switch_claim_prefix(cid)
        claim = scratch / f".agy_handoff_{prefix}_3.claim"
        claim.write_text("{}", encoding="utf-8")

        with mock.patch.object(Path, "home", return_value=fake_home):
            res = _tool("reset_handoff_latch", {"conversationId": cid[:12]})
        self.assertFalse(res.get("isError", False))
        sc = res["structuredContent"]
        self.assertTrue(sc["ok"])
        self.assertEqual(sc["status"], "reset")
        self.assertIn(cid, sc["matched"])
        self.assertFalse(claim.exists())
        conv = ac.load_state(st)[cid]
        for key in (
            "autoHandoffTriggered",
            "autoHandoffTriggeredAt",
            "autoHandoffModeUsed",
            "handoffLimitReached",
            "bgStallSince",
        ):
            self.assertNotIn(key, conv)
        self.assertEqual(conv.get("compactionCount"), 2)
        self.assertTrue(ac.load_state(st)[other].get("autoHandoffTriggered"))

        with mock.patch.object(Path, "home", return_value=fake_home):
            nf = _tool("reset_handoff_latch", {"conversationId": "no-such-conversation"})
        self.assertFalse(nf.get("isError", False))
        self.assertEqual(nf["structuredContent"]["status"], "not_found")
        self.assertEqual(nf["structuredContent"]["matched"], [])

        missing = _tool("reset_handoff_latch", {})
        self.assertTrue(missing.get("isError", False))
        self.assertFalse(missing["structuredContent"]["ok"])

    def test_settings_ui_v172_markers_presets_and_i18n(self) -> None:
        html = (ROOT / "assets" / "settings-ui.html").read_text(encoding="utf-8")
        self.assertIn('UI_VERSION = "1.10.0"', html)
        self.assertIn("v1.10.0", html)
        for marker in (
            "includeDoctor: false",
            "includeDoctor: true",
            "doctorStale",
            "QUEUE_REFRESH_MS = 10000",
            "ensureQueueAutoRefresh",
            "clearQueueAutoRefresh",
            "passiveQueueRefresh",
            "refreshDoctorDiagnostics",
            "lastSoftReason",
            "holdReasonTitle",
            "apply-workflow-preset",
            "closed_loop",
            "conservative",
            "presetHandsFree",
            "presetConservative",
            "backgroundWaitSeconds: 14400",
            'autoHandoffMode: "auto"',
            "idleColdReadMinutes: 30",
            "defaultModelRules",
            'modelSwitchThreshold: "20%"',
            'idleColdReadMode: "guard"',
            'accountSwitchGuard: "advise"',
            "presetDraftHint",
            "eventsLastHour",
            "maxPerHour",
            "lastHandoffAt",
            "minIntervalSeconds",
            "activeChains",
            "handoffBudgetCard",
            "reset_handoff_latch",
            "reset-handoff-latch",
            "resetLatch",
            "suppressed_by_switch",
            "outcomeSupersededByUser",
            "outcomeGateError",
            "outcomeMinInterval",
            "outcomeHourlyLimit",
            "outcomeDailyLimit",
            "outcomeChainDepthLimit",
            "Reset user overrides",
            "重置用户覆盖",
            "resetLayersNote",
            "全自动闭环",
            "保守仅提醒",
            "Hands-Free Closed Loop",
            "Conservative",
        ):
            self.assertIn(marker, html, marker)

        save_fn = re.search(r"function saveSettings\(\) \{.*?\n  \}", html, re.S)
        self.assertIsNotNone(save_fn)
        self.assertIn("includeDoctor: false", save_fn.group(0))
        queue_fn = re.search(r"function runManageQueue\(payload\) \{.*?\n  \}", html, re.S)
        self.assertIsNotNone(queue_fn)
        self.assertIn("includeDoctor: false", queue_fn.group(0))
        diag_fn = re.search(r"function refreshDoctorDiagnostics\(opts\) \{.*?\n  \}", html, re.S)
        self.assertIsNotNone(diag_fn)
        self.assertIn("includeDoctor: true", diag_fn.group(0))
        passive_fn = re.search(r"function passiveQueueRefresh\(\) \{.*?\n  \}", html, re.S)
        self.assertIsNotNone(passive_fn)
        self.assertIn("includeDoctor: false", passive_fn.group(0))
        select_fn = re.search(r"function selectTab\(tabId, shouldFocus\) \{.*?\n  \}", html, re.S)
        self.assertIsNotNone(select_fn)
        self.assertIn("doctorStale", select_fn.group(0))

        ui_lines = html.splitlines()

        def i18n_keys(lang):
            marker = f"    {lang}: {{"
            start = ui_lines.index(marker)
            keys = []
            for line in ui_lines[start + 1:]:
                if line.startswith("    }"):
                    break
                m = re.match(r"^      ([A-Za-z0-9_]+):", line)
                if m:
                    keys.append(m.group(1))
            return keys

        en_keys = i18n_keys("en")
        zh_keys = i18n_keys("zh")
        self.assertTrue(en_keys)
        self.assertEqual(set(en_keys), set(zh_keys))
        for key in (
            "outcomeSupersededByUser",
            "outcomeGateError",
            "outcomeMinInterval",
            "outcomeHourlyLimit",
            "outcomeDailyLimit",
            "outcomeChainDepthLimit",
            "presetHandsFree",
            "presetConservative",
            "budgetTitle",
            "resetLatch",
            "resetLayersNote",
            "msGuardTitle",
            "previewTierModelSwitch",
            "probeModelSwitchKey",
            "msActionGuardBlocked",
            "eventModelSwitchBlocked",
        ):
            self.assertIn(key, en_keys)
            self.assertIn(key, zh_keys)

    def test_model_switch_settings_validation_and_snapshot(self) -> None:
        res = _tool(
            "save_settings",
            {
                "updates": {
                    "modelSwitchGuard": "advise",
                    "modelSwitchThreshold": "25%",
                    "thresholdsByModel": {
                        "claude": {
                            "modelSwitchGuard": "guard",
                            "modelSwitchThreshold": "20%",
                        }
                    },
                }
            },
        )
        self.assertFalse(res.get("isError", False))
        snap = res["structuredContent"]["state"]
        self.assertEqual(snap["effectiveConfig"]["modelSwitchGuard"], "advise")
        self.assertEqual(snap["effectiveConfig"]["modelSwitchThreshold"], "25%")
        self.assertEqual(snap["validModelSwitchModes"], ["guard", "advise", "off"])
        self.assertEqual(snap["modelSwitchStatus"]["mode"], "advise")
        self.assertEqual(snap["modelSwitchStatus"]["threshold"], "25%")
        self.assertEqual(snap["resolvedAt512k"]["modelSwitchThreshold"]["tokens"], 128_000)
        self.assertEqual(
            snap["effectiveConfig"]["thresholdsByModel"]["claude"]["modelSwitchGuard"],
            "guard",
        )
        self.assertEqual(
            snap["effectiveConfig"]["thresholdsByModel"]["claude"]["modelSwitchThreshold"],
            "20%",
        )
        self.assertIn("切模型", snap["modelSwitchPreviews"]["zh"]["card"])
        self.assertIn("Model-Switch", snap["modelSwitchPreviews"]["en"]["card"])

        # Reject invalid mode both globally and inside thresholdsByModel
        bad_global = _tool("save_settings", {"updates": {"modelSwitchGuard": "invalid"}})
        self.assertTrue(bad_global.get("isError", False))
        bad_model = _tool(
            "save_settings",
            {"updates": {"thresholdsByModel": {"claude": {"modelSwitchGuard": "bogus"}}}},
        )
        self.assertTrue(bad_model.get("isError", False))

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
        self.assertEqual(plugin["version"], "1.10.0")
        self.assertEqual(plugin["version"], ac.VERSION)
        self.assertEqual(plugin["version"], sm.VERSION)
        prompts = plugin.get("suggestedPrompts", [])
        self.assertEqual(len(prompts), 3)
        self.assertIn("visual settings", prompts[0].lower())
        launcher_src = (ROOT / "scripts" / "mcp_launcher.mjs").read_text(encoding="utf-8")
        self.assertIn("windowsHide: true", launcher_src)
        self.assertNotIn("windowsHide: false", launcher_src)

    # ------------------------------------------------------------------
    # v1.9.0 token-savings ROI & cache-miss attribution
    # ------------------------------------------------------------------

    def test_token_savings_snapshot_respects_include_doctor(self) -> None:
        app_home = self.tmp / "home"
        app_dir = app_home / ".gemini" / "antigravity"
        (app_dir / "conversations").mkdir(parents=True)
        cdb = app_dir / "conversations" / "conv-mcp-savings.db"

        def enc(n: int) -> bytes:
            out = bytearray()
            while True:
                out.append((n & 0x7F) | (0x80 if n >> 7 else 0))
                n >>= 7
                if not n:
                    return bytes(out)

        def varint(field: int, val: int) -> bytes:
            return enc((field << 3) | 0) + enc(val)

        def blob(field: int, payload: bytes) -> bytes:
            return enc((field << 3) | 2) + enc(len(payload)) + payload

        import sqlite3

        usage = varint(2, 50_000) + varint(5, 50_000)  # uncached=50k cached=50k
        row = blob(1, blob(4, usage))
        con = sqlite3.connect(cdb)
        con.execute("CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB)")
        con.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER)")
        con.execute("INSERT INTO gen_metadata VALUES (?, ?)", (0, row))
        con.execute("INSERT INTO steps VALUES (?, ?)", (0, ac.COMPACTION_STEP_TYPE))
        con.commit()
        con.close()

        with mock.patch.object(Path, "home", return_value=app_home):
            with mock.patch.object(
                ac,
                "compute_token_savings_and_attribution",
                side_effect=AssertionError("fast saves must not scan conversation DBs"),
            ) as scan_mock:
                fast = _tool("get_settings", {"includeDoctor": False})["structuredContent"]
            scan_mock.assert_not_called()
            self.assertIsNone(fast["tokenSavingsSummary"])
            self.assertIsNone(fast["cacheMissAttribution"])
            self.assertNotIn("token savings", sm._snapshot_summary(fast))

            full = _tool("get_settings", {})["structuredContent"]
            full_text = _tool("get_settings", {})["content"][0]["text"]

        self.assertIsInstance(full["tokenSavingsSummary"], dict)
        self.assertEqual(full["tokenSavingsSummary"]["methodology"], "dual_metric_uncached_equiv")
        self.assertEqual(full["tokenSavingsSummary"]["lifetime"]["compactions"], 1)
        self.assertEqual(full["tokenSavingsSummary"]["lifetime"]["llmCalls"], 1)
        buckets = full["cacheMissAttribution"]["buckets"]
        self.assertEqual(
            set(buckets),
            {"newContent", "compactionRebuild", "modelSwitch", "accountSwitch", "idleTtlOrCold"},
        )
        self.assertIn("tokenSavingsSummary", full["doctor"])
        self.assertIn("Lifetime token savings: 1 compactions", sm._snapshot_summary(full))
        self.assertIn("Lifetime token savings: 1 compactions", full_text)

    def test_settings_ui_v190_savings_markers_and_i18n_parity(self) -> None:
        html = (ROOT / "assets" / "settings-ui.html").read_text(encoding="utf-8")
        self.assertIn('UI_VERSION = "1.10.0"', html)
        for marker in (
            'data-action="savings-window"',
            "data-window=\"' + opt.id + '\"",
            '{ id: "last7d", labelKey: "savingsWindow7d" }',
            '{ id: "last30d", labelKey: "savingsWindow30d" }',
            '{ id: "lifetime", labelKey: "savingsWindowLifetime" }',
            'id="savingsRoiCard"',
            'id="savingsEstCostVal"',
            "function formatEstCost(usd, cny)",
            'id="attributionCard"',
            'if (action === "savings-window")',
            "function formatTokenCount(value)",
            "function buildFallbackTokenSavingsSummary()",
            "function buildFallbackCacheMissAttribution()",
            "tokenSavingsSummary: {",
            "cacheMissAttribution: attribution,",
            "savingsHtml +",
        ):
            self.assertTrue(marker in html, marker)
        copy_diag = re.search(r"function buildDiagnosticsSummary\(\) \{.*?\n  \}", html, re.S)
        self.assertIsNotNone(copy_diag)
        self.assertIn("tokenSavingsSummary", copy_diag.group(0))
        self.assertIn("cacheMissAttribution", copy_diag.group(0))
        new_keys = (
            "savingsTitle",
            "savingsSub",
            "savingsWindowAria",
            "savingsWindow7d",
            "savingsWindow30d",
            "savingsWindowLifetime",
            "savingsCompactionsLabel",
            "savingsPositiveRoiLabel",
            "savingsNetSavedLabel",
            "savingsNetSavedHint",
            "savingsGrossAvoidedLabel",
            "savingsGrossAvoidedHint",
            "savingsColdGuardedLabel",
            "savingsColdGuardedTokens",
            "savingsEstCostLabel",
            "savingsEstCostHint",
            "savingsMethodHint",
            "attributionTitle",
            "attributionSub",
            "attrNewContent",
            "attrCompactionRebuild",
            "attrModelSwitch",
            "attrAccountSwitch",
            "attrIdleTtlOrCold",
            "attrCalls",
            "attrUncachedTokens",
        )
        for key in new_keys:
            self.assertEqual(len(re.findall(r"^\s+" + key + r": ", html, re.M)), 2, key)

    def test_settings_ui_v190_token_savings_node_harness(self) -> None:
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
        script = scripts[0]
        boot_marker = (
            'if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);\n'
            "  else boot();"
        )
        self.assertIn(boot_marker, script)
        inject = (
            "  globalThis.__ac = {\n"
            "    I18N: I18N,\n"
            "    UI_VERSION: UI_VERSION,\n"
            "    formatTokenCount: formatTokenCount,\n"
            "    buildFallbackTokenSavingsSummary: buildFallbackTokenSavingsSummary,\n"
            "    buildFallbackCacheMissAttribution: buildFallbackCacheMissAttribution,\n"
            "    buildDiagnosticsSummary: buildDiagnosticsSummary,\n"
            "    setState: function (s) { state = s; },\n"
            "    setDraft: function (d) { draft = d; }\n"
            "  };"
        )
        patched = script.replace(boot_marker, inject)
        preamble = """
const noop = () => {};
function makeEl() {
  return {
    addEventListener: noop, removeEventListener: noop, setAttribute: noop, removeAttribute: noop,
    getAttribute: () => null, hasAttribute: () => false,
    classList: { add: noop, remove: noop, toggle: noop, contains: () => false },
    style: {}, focus: noop, select: noop, appendChild: noop, insertBefore: noop,
    querySelector: () => null, querySelectorAll: () => [], closest: () => null,
    innerHTML: "", textContent: ""
  };
}
const winStub = { addEventListener: noop, parent: null, scrollY: 0, scrollTo: noop, innerWidth: 420, innerHeight: 800 };
winStub.parent = winStub;
const docStub = {
  readyState: "complete", documentElement: makeEl(), body: makeEl(), title: "",
  getElementById: () => makeEl(), querySelector: () => null, querySelectorAll: () => [],
  createElement: () => makeEl(), createTextNode: () => makeEl(),
  addEventListener: noop, execCommand: () => false
};
Object.defineProperty(globalThis, "window", { value: winStub, configurable: true, writable: true });
Object.defineProperty(globalThis, "document", { value: docStub, configurable: true, writable: true });
Object.defineProperty(globalThis, "navigator", {
  value: { platform: "Win32", userAgent: "node-test", language: "en-US", clipboard: null },
  configurable: true, writable: true
});
"""
        epilogue = """
const ac = globalThis.__ac;
const fallback = ac.buildFallbackTokenSavingsSummary();
const fallbackAttr = ac.buildFallbackCacheMissAttribution();
ac.setState({
  version: "1.10.0",
  tokenSavingsSummary: {
    last7d: {}, last30d: {},
    lifetime: { compactions: 18, matchedDrops: 9, positiveRoiDrops: 7, positiveRoiPct: 77.8, grossInputAvoided: 74000000, netUncachedEquivSaved: 639600000, cacheHitPct: 82.3 },
    methodology: "dual_metric_uncached_equiv"
  },
  cacheMissAttribution: fallbackAttr,
  doctor: { recentConversations: [], liveProbe: {}, healthWarnings: [], historySummary: {} }
});
const diag = JSON.parse(ac.buildDiagnosticsSummary());
console.log(JSON.stringify({
  fmt: [
    ac.formatTokenCount(639600000), ac.formatTokenCount(12400000), ac.formatTokenCount(450000),
    ac.formatTokenCount(512), ac.formatTokenCount(-2000000), ac.formatTokenCount("x")
  ],
  windows: Object.keys(fallback).sort(),
  fallbackBuckets: Object.keys(fallbackAttr.buckets).sort(),
  guarded: fallbackAttr.guardedEvents.totalColdReadsGuarded,
  diagLifetime: diag.tokenSavingsSummary.lifetime,
  diagMethod: diag.tokenSavingsSummary.methodology,
  diagBuckets: Object.keys(diag.cacheMissAttribution.buckets).sort(),
  diagGuarded: diag.cacheMissAttribution.guardedEvents.estimatedColdReadTokensGuarded,
  zhSavings: ac.I18N.zh.savingsTitle,
  zhAttr: ac.I18N.zh.attrAccountSwitch,
  enSavings: ac.I18N.en.savingsTitle
}));
"""
        harness_path = self.tmp / "settings-ui-v190-harness.js"
        harness_path.write_text(preamble + "\n" + patched + "\n" + epilogue, encoding="utf-8")
        proc = subprocess.run(
            [node_bin, str(harness_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        data = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(data["fmt"], ["639.6M", "12.4M", "450K", "512", "-2.0M", "0"])
        self.assertEqual(
            data["windows"],
            ["last30d", "last7d", "lifetime", "methodology", "usdToCnyRate"],
        )
        self.assertEqual(
            data["fallbackBuckets"],
            ["accountSwitch", "compactionRebuild", "idleTtlOrCold", "modelSwitch", "newContent"],
        )
        self.assertEqual(data["guarded"], 11)
        self.assertEqual(data["diagLifetime"]["compactions"], 18)
        self.assertEqual(data["diagLifetime"]["netUncachedEquivSaved"], 639600000)
        self.assertEqual(data["diagMethod"], "dual_metric_uncached_equiv")
        self.assertEqual(len(data["diagBuckets"]), 5)
        self.assertEqual(data["diagGuarded"], 940000)
        self.assertIn("压缩收益", data["zhSavings"])
        self.assertIn("切号", data["zhAttr"])
        self.assertIn("Compaction ROI", data["enSavings"])

    # ------------------------------------------------------------------
    # Live session context waterline + motion polish + in-place DOM
    # ------------------------------------------------------------------

    def test_settings_ui_live_sessions_motion_markers_and_i18n(self) -> None:
        html = (ROOT / "assets" / "settings-ui.html").read_text(encoding="utf-8")
        self.assertIn("--ease-out: cubic-bezier(0.23, 1, 0.32, 1);", html)
        self.assertIn("--ease-in-out: cubic-bezier(0.77, 0, 0.175, 1);", html)
        self.assertNotIn("transition: all", html)
        for marker in (
            "anchor-name: --active-tab;",
            "position-anchor: --active-tab;",
            "calc(anchor(self-start) + 8px)",
            "calc(anchor(self-end) + 8px)",
            "@supports not (position-anchor: --active-tab)",
            "@supports (position-anchor: --active-tab)",
            "@media (prefers-reduced-motion: no-preference)",
            "@media (forced-colors: active)",
            "@media (hover: hover) and (pointer: fine)",
            "panel-enter-fwd",
            "panel-enter-bwd",
            "preview-enter",
            "@starting-style",
            ":active:not(:disabled)",
            "scale(0.97)",
            "scale(0.985)",
            '.switch[aria-checked="true"]:active:not(:disabled)::after',
            "transition: transform 140ms var(--ease-out)",
            'id="liveSessionsCard"',
            'data-action="refresh-live"',
            "renderLiveSessionsCard()",
            "function renderSessionItem(c, opts)",
            "function syncWorkflowPresetChips()",
            "updatePreview({ animate: true })",
            "refreshDoctorDiagnostics({ silent: false })",
            'data-hero="enabled"',
            'data-hero="dryRun"',
            "function syncStyleTiles()",
            "function syncPreviewTierButtons()",
            "function patchToggleKey(key, btn)",
            "function syncRulerInPlace()",
            "function syncSavingsWindowInPlace()",
            "idleMinutes",
            "adviceReason",
        ):
            self.assertIn(marker, html, marker)
        self.assertNotIn(
            "*, *::before, *::after { transition: none !important; animation: none !important; }",
            html,
        )
        new_keys = (
            "liveSessionsTitle",
            "liveSessionsDesc",
            "liveSessionsEmpty",
            "refreshLive",
            "liveSessionsDetails",
            "adviceOk",
            "adviceCompact",
            "adviceHandoff",
            "idleMins",
            "idleHours",
        )
        for key in new_keys:
            self.assertEqual(len(re.findall(r"^\s+" + key + r": ", html, re.M)), 2, key)
        for text in (
            '"Live session context"',
            '"实时会话上下文水位"',
            '"0-token local snapshot from Antigravity DBs — check context level before sending after quota resets or idle return."',
            '"0 Token 直读本机会话库 — 额度恢复或长闲置回来后，发消息前一眼看清上下文长度与操作建议。"',
            '"Safe to send"',
            '"Compact first"',
            '"Handoff advised"',
            '"可直接发送"',
            '"建议先 /compact"',
            '"建议交接新会话"',
            '"Refresh live"',
            '"刷新水位"',
            '"Details"',
            '"详情"',
            '"No recent local Antigravity conversations detected yet."',
            '"暂未检测到最近的本机 Antigravity 会话。"',
            'idleMins: "idle {m}m"',
            'idleHours: "idle {h}h"',
            'idleMins: "已闲置 {m} 分钟"',
            'idleHours: "已闲置 {h} 小时"',
        ):
            self.assertIn(text, html, text)

    def test_settings_ui_motion_in_place_dom_and_live_sessions_node_harness(self) -> None:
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
        script = scripts[0]
        boot_marker = (
            'if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);\n'
            "  else boot();"
        )
        self.assertIn(boot_marker, script)
        inject = (
            "  globalThis.__ac = {\n"
            "    I18N: I18N,\n"
            "    UI_VERSION: UI_VERSION,\n"
            "    renderLiveSessionsCard: renderLiveSessionsCard,\n"
            "    renderDiagnosticsPanel: renderDiagnosticsPanel,\n"
            "    renderSessionItem: renderSessionItem,\n"
            "    formatIdleDuration: formatIdleDuration,\n"
            "    selectTab: selectTab,\n"
            "    setState: function (s) { state = s; },\n"
            "    setDraft: function (d) { draft = d; },\n"
            "    setBaseline: function (b) { baseline = b; },\n"
            "    setUiLang: function (l) { uiLang = l; }\n"
            "  };"
        )
        patched = script.replace(boot_marker, inject)
        preamble = r"""
const noop = () => {};
const registry = [];
function matchesSelector(node, sel) {
  if (!node || !node.getAttribute) return false;
  sel = String(sel || "").trim();
  if (!sel) return false;
  if (sel.indexOf(",") !== -1) return sel.split(",").some(function (s) { return matchesSelector(node, s); });
  if (sel.charAt(0) === "#") return node.id === sel.slice(1);
  if (sel.charAt(0) === ".") return node.classList.contains(sel.slice(1));
  const m = /^\[([a-zA-Z0-9_-]+)(?:="([^"]*)")?\]$/.exec(sel);
  if (m) {
    const v = node.getAttribute(m[1]);
    if (v === null) return false;
    return m[2] === undefined ? true : v === m[2];
  }
  return false;
}
function FakeNode(tag) {
  this.tagName = String(tag || "div").toUpperCase();
  this.id = "";
  this._attrs = {};
  this._classes = new Set();
  this.style = {};
  this.children = [];
  this.parentNode = null;
  this.listeners = {};
  this._text = "";
  this.value = "";
  this.disabled = false;
  this.scrollWidth = 0;
  this.clientWidth = 100;
  this.scrollLeft = 0;
  this._innerHTML = "";
  this._innerHtmlSets = 0;
  const self = this;
  this.classList = {
    add: function () { for (let i = 0; i < arguments.length; i++) self._classes.add(String(arguments[i])); },
    remove: function () { for (let i = 0; i < arguments.length; i++) self._classes.delete(String(arguments[i])); },
    toggle: function (cls, force) {
      cls = String(cls);
      if (force === undefined) { if (self._classes.has(cls)) self._classes.delete(cls); else self._classes.add(cls); }
      else if (force) self._classes.add(cls); else self._classes.delete(cls);
      return self._classes.has(cls);
    },
    contains: function (cls) { return self._classes.has(String(cls)); }
  };
}
Object.defineProperty(FakeNode.prototype, "className", {
  get: function () { return Array.from(this._classes).join(" "); },
  set: function (v) { this._classes = new Set(String(v || "").split(/\s+/).filter(Boolean)); }
});
Object.defineProperty(FakeNode.prototype, "textContent", {
  get: function () { return this._text; },
  set: function (v) { this._text = String(v == null ? "" : v); this.children = []; }
});
Object.defineProperty(FakeNode.prototype, "innerHTML", {
  get: function () { return this._innerHTML; },
  set: function (v) { this._innerHTML = String(v == null ? "" : v); this._innerHtmlSets += 1; }
});
FakeNode.prototype.setAttribute = function (name, val) {
  val = String(val);
  if (name === "class") { this.className = val; return; }
  if (name === "id") { this.id = val; }
  this._attrs[name] = val;
};
FakeNode.prototype.getAttribute = function (name) {
  if (name === "class") return this.className;
  if (name === "id") return this.id || null;
  return Object.prototype.hasOwnProperty.call(this._attrs, name) ? this._attrs[name] : null;
};
FakeNode.prototype.hasAttribute = function (name) { return this.getAttribute(name) !== null; };
FakeNode.prototype.removeAttribute = function (name) {
  delete this._attrs[name];
  if (name === "id") this.id = "";
};
FakeNode.prototype.appendChild = function (child) {
  child.parentNode = this;
  this.children.push(child);
  return child;
};
FakeNode.prototype.removeChild = function (child) {
  const idx = this.children.indexOf(child);
  if (idx !== -1) this.children.splice(idx, 1);
  child.parentNode = null;
  return child;
};
FakeNode.prototype.insertBefore = function (child, ref) {
  child.parentNode = this;
  const idx = this.children.indexOf(ref);
  if (idx === -1) this.children.push(child); else this.children.splice(idx, 0, child);
  return child;
};
FakeNode.prototype.addEventListener = function (type, fn) {
  (this.listeners[type] = this.listeners[type] || []).push(fn);
};
FakeNode.prototype.removeEventListener = noop;
FakeNode.prototype.focus = noop;
FakeNode.prototype.select = noop;
FakeNode.prototype.scrollIntoView = noop;
FakeNode.prototype.closest = function (sel) {
  let cur = this;
  while (cur) {
    if (matchesSelector(cur, sel)) return cur;
    cur = cur.parentNode;
  }
  return null;
};
FakeNode.prototype.querySelector = function (sel) {
  for (const c of this.children) {
    if (matchesSelector(c, sel)) return c;
    const deep = c.querySelector ? c.querySelector(sel) : null;
    if (deep) return deep;
  }
  return null;
};
FakeNode.prototype.querySelectorAll = function (sel) {
  const out = [];
  for (const c of this.children) {
    if (matchesSelector(c, sel)) out.push(c);
    if (c.querySelectorAll) out.push(...c.querySelectorAll(sel));
  }
  return out;
};
const rootApp = new FakeNode("div");
rootApp.setAttribute("id", "app");
rootApp.className = "app-shell";
registry.push(rootApp);
function makeNode(tag, attrs, parent) {
  const n = new FakeNode(tag);
  if (attrs) {
    Object.keys(attrs).forEach(function (k) {
      if (k === "text") n.textContent = attrs[k];
      else if (k === "className") n.className = attrs[k];
      else n.setAttribute(k, attrs[k]);
    });
  }
  if (parent) parent.appendChild(n);
  registry.push(n);
  return n;
}
const winStub = { addEventListener: noop, parent: null, scrollY: 0, scrollTo: noop, innerWidth: 420, innerHeight: 800 };
winStub.parent = winStub;
const docStub = {
  readyState: "complete",
  documentElement: new FakeNode("html"),
  body: new FakeNode("body"),
  title: "",
  getElementById: function (id) {
    for (const n of registry) if (n.id === id) return n;
    return null;
  },
  querySelector: function (sel) {
    for (const n of registry) if (matchesSelector(n, sel)) return n;
    return null;
  },
  querySelectorAll: function (sel) {
    return registry.filter(function (n) { return matchesSelector(n, sel); });
  },
  createElement: function (tag) { return new FakeNode(tag); },
  createTextNode: function (text) { const n = new FakeNode("#text"); n.textContent = text; return n; },
  addEventListener: noop,
  execCommand: function () { return false; }
};
Object.defineProperty(globalThis, "window", { value: winStub, configurable: true, writable: true });
Object.defineProperty(globalThis, "document", { value: docStub, configurable: true, writable: true });
Object.defineProperty(globalThis, "navigator", {
  value: { platform: "Win32", userAgent: "node-test", language: "en-US", clipboard: null },
  configurable: true,
  writable: true
});
function dispatchClick(node) {
  const ev = { target: node, preventDefault: noop, stopPropagation: noop };
  let cur = node;
  while (cur) {
    const fns = (cur.listeners && cur.listeners.click) || [];
    for (const fn of fns) fn(ev);
    cur = cur.parentNode;
  }
}
"""
        epilogue = r"""
const ac = globalThis.__ac;
const app = document.getElementById("app");
const draft = {
  enabled: true,
  dryRun: false,
  noticeStyle: "card",
  desktopToast: false,
  notifyOnSkip: true,
  backgroundQueue: true,
  backgroundWaitSeconds: 1800,
  language: "en",
  trigger: "55%",
  resetBelow: "25%",
  accountSwitchThreshold: "40%",
  modelSwitchThreshold: "35%",
  idleColdReadThreshold: "35%",
  idleColdReadMinutes: 0,
  idleColdReadMode: "advise",
  accountSwitchGuard: "guard",
  modelSwitchGuard: "guard",
  autoHandoffMode: "off",
  headlessHandoffThreshold: "70%",
  headlessHandoffFallback: false,
  maxAutoCompactions: 4,
  afkAutoFocus: false,
  thresholdsByModel: {}
};
const recent = [
  { cidPrefix: "aaa111bbb222", title: "Alpha Task", modelName: "Claude Sonnet", pct: 18.4, totalInput: 94208, ctxCap: 512000, cacheHitPct: 82.5, compactionCount: 1, idleMinutes: 3, advice: "ok", adviceReason: "ready" },
  { cidPrefix: "ccc333ddd444", title: "Beta Task", modelName: "Gemini Pro", pct: 61.2, totalInput: 251392, ctxCap: 512000, cacheHitPct: 12.0, compactionCount: 3, idleMinutes: 306, advice: "compact", adviceReason: "above_trigger" },
  { cidPrefix: "eee555fff666", title: "Gamma Task", modelName: "Claude Opus", pct: 88.0, totalInput: 450560, ctxCap: 512000, cacheHitPct: 45.0, compactionCount: 4, idleMinutes: 12, advice: "handoff", adviceReason: "handoff_limit", handoffLimitReached: true }
];
ac.setDraft(draft);
ac.setBaseline(null);
ac.setState({
  version: "1.10.0",
  effectiveConfig: draft,
  doctor: {
    recentConversations: recent,
    liveProbe: {},
    accountSwitchStatus: {},
    idleColdReadStatus: {},
    healthWarnings: [],
    backgroundQueueStatus: {},
    historySummary: {}
  }
});
const liveHtml = ac.renderLiveSessionsCard();
const diagHtml = ac.renderDiagnosticsPanel();
const betaItem = ac.renderSessionItem(recent[1], {});
const liveChecks = {
  cardId: liveHtml.indexOf('id="liveSessionsCard"') !== -1,
  refreshBtn: liveHtml.indexOf('data-action="refresh-live"') !== -1,
  refreshLabel: liveHtml.indexOf("Refresh live") !== -1,
  detailsBtn: liveHtml.indexOf('data-tab="diagnostics"') !== -1 && liveHtml.indexOf(">Details<") !== -1,
  title: liveHtml.indexOf("Live session context") !== -1,
  ok: liveHtml.indexOf("Safe to send") !== -1,
  compact: liveHtml.indexOf("Compact first") !== -1,
  handoff: liveHtml.indexOf("Handoff advised") !== -1,
  tok: liveHtml.indexOf("94.2k / 512k") !== -1,
  idleM: liveHtml.indexOf("idle 3m") !== -1,
  idleH: liveHtml.indexOf("idle 5.1h") !== -1,
  titleText: liveHtml.indexOf("Alpha Task") !== -1,
  cid: liveHtml.indexOf("aaa111bbb222") !== -1,
  model: liveHtml.indexOf("Claude Sonnet") !== -1,
  pct: liveHtml.indexOf("18.4%") !== -1
};
const diagChecks = {
  ok: diagHtml.indexOf("Safe to send") !== -1,
  compact: diagHtml.indexOf("Compact first") !== -1,
  handoff: diagHtml.indexOf("Handoff advised") !== -1,
  idle: diagHtml.indexOf("idle 5.1h") !== -1 && diagHtml.indexOf("idle 3m") !== -1,
  sharedBeta: liveHtml.indexOf(betaItem) !== -1 && diagHtml.indexOf(betaItem) !== -1,
  sharedOk: liveHtml.indexOf(ac.renderSessionItem(recent[0], {})) !== -1 && diagHtml.indexOf(ac.renderSessionItem(recent[0], {})) !== -1
};
ac.setUiLang("zh");
const liveZh = ac.renderLiveSessionsCard();
const zhChecks = {
  title: liveZh.indexOf("实时会话上下文水位") !== -1,
  refresh: liveZh.indexOf("刷新水位") !== -1,
  details: liveZh.indexOf(">详情<") !== -1,
  ok: liveZh.indexOf("可直接发送") !== -1,
  compact: liveZh.indexOf("建议先 /compact") !== -1,
  handoff: liveZh.indexOf("建议交接新会话") !== -1,
  idleM: liveZh.indexOf("已闲置 3 分钟") !== -1,
  idleH: liveZh.indexOf("已闲置 5.1 小时") !== -1
};
ac.setUiLang("en");
const main = makeNode("main", { className: "tab-panels" }, app);
const statusPill = makeNode("span", { id: "statusPill", className: "pill pill-ok", text: "Active" }, app);
const heroEnabled = makeNode("div", { className: "hero-card active-ok", "data-hero": "enabled" }, app);
const toggleEnabled = makeNode("button", { className: "switch", "data-action": "toggle-key", "data-key": "enabled", "aria-checked": "true" }, heroEnabled);
const styleCard = makeNode("button", { className: "style-tile selected", "data-action": "set-style", "data-style": "card", "aria-pressed": "true" }, main);
const styleCompact = makeNode("button", { className: "style-tile", "data-action": "set-style", "data-style": "compact", "aria-pressed": "false" }, main);
const tierSkip = makeNode("button", { className: "active", "data-action": "preview-tier", "data-tier": "skip", "aria-pressed": "true" }, main);
const tierHandoff = makeNode("button", { "data-action": "preview-tier", "data-tier": "handoff", "aria-pressed": "false" }, main);
const previewCanvas = makeNode("div", { id: "previewCanvas", className: "preview-canvas" }, main);
const tablist = makeNode("div", { className: "tablist" }, app);
tablist.scrollWidth = 300;
tablist.clientWidth = 300;
const tabIds = ["overview", "queue", "safety", "diagnostics"];
const tabs = {};
const panels = {};
tabIds.forEach(function (id, idx) {
  tabs[id] = makeNode("button", { id: "tab-" + id, className: "tab-btn", "data-action": "select-tab", "data-tab": id, "aria-selected": idx === 0 ? "true" : "false" }, tablist);
  panels[id] = makeNode("div", { id: "panel-" + id, className: "tab-panel" }, main);
  if (idx !== 0) panels[id].setAttribute("hidden", "until-found");
});
const appHtmlSetsBefore = app._innerHtmlSets;
const toggleRef = toggleEnabled;
dispatchClick(toggleEnabled);
const toggleResult = {
  same: toggleEnabled === toggleRef,
  aria: toggleEnabled.getAttribute("aria-checked"),
  heroActive: heroEnabled.classList.contains("active-ok"),
  status: statusPill.textContent,
  draftEnabled: draft.enabled
};
const compactRef = styleCompact;
dispatchClick(styleCompact);
const styleResult = {
  same: styleCompact === compactRef,
  compactSel: styleCompact.classList.contains("selected"),
  cardSel: styleCard.classList.contains("selected"),
  compactPressed: styleCompact.getAttribute("aria-pressed"),
  cardPressed: styleCard.getAttribute("aria-pressed"),
  previewAnimated: previewCanvas.children.some(function (c) { return c.classList.contains("preview-enter"); })
};
const tierRef = tierHandoff;
dispatchClick(tierHandoff);
const tierResult = {
  same: tierHandoff === tierRef,
  handoffActive: tierHandoff.classList.contains("active"),
  handoffPressed: tierHandoff.getAttribute("aria-pressed"),
  skipActive: tierSkip.classList.contains("active"),
  previewAnimated: previewCanvas.children.some(function (c) { return c.classList.contains("preview-enter"); })
};
const appHtmlSetsAfter = app._innerHtmlSets;
dispatchClick(tabs.queue);
const clickTabResult = {
  fwd: panels.queue.classList.contains("panel-enter-fwd"),
  bwd: panels.queue.classList.contains("panel-enter-bwd"),
  panelHidden: panels.queue.getAttribute("hidden"),
  overviewHidden: panels.overview.getAttribute("hidden") === "until-found",
  tabSelected: tabs.queue.getAttribute("aria-selected") === "true"
};
ac.selectTab("safety", true);
const keyTabResult = {
  safetyFwd: panels.safety.classList.contains("panel-enter-fwd"),
  safetyBwd: panels.safety.classList.contains("panel-enter-bwd"),
  safetyHidden: panels.safety.getAttribute("hidden"),
  queueHidden: panels.queue.getAttribute("hidden") === "until-found"
};
dispatchClick(tabs.overview);
const bwdTabResult = {
  overviewFwd: panels.overview.classList.contains("panel-enter-fwd"),
  overviewBwd: panels.overview.classList.contains("panel-enter-bwd"),
  safetyHidden: panels.safety.getAttribute("hidden") === "until-found"
};
console.log(JSON.stringify({
  liveChecks: liveChecks,
  diagChecks: diagChecks,
  zhChecks: zhChecks,
  toggle: toggleResult,
  style: styleResult,
  tier: tierResult,
  htmlSetsUnchanged: appHtmlSetsAfter === appHtmlSetsBefore,
  mainSame: main.parentNode === app,
  clickTab: clickTabResult,
  keyTab: keyTabResult,
  bwdTab: bwdTabResult,
  i18n: {
    enOk: ac.I18N.en.adviceOk,
    zhOk: ac.I18N.zh.adviceOk,
    zhCompact: ac.I18N.zh.adviceCompact,
    zhHandoff: ac.I18N.zh.adviceHandoff,
    enTitle: ac.I18N.en.liveSessionsTitle,
    zhTitle: ac.I18N.zh.liveSessionsTitle
  }
}));
"""
        harness_path = self.tmp / "settings-ui-live-motion-harness.js"
        harness_path.write_text(preamble + "\n" + patched + "\n" + epilogue, encoding="utf-8")
        proc = subprocess.run(
            [node_bin, str(harness_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        data = json.loads(proc.stdout.strip().splitlines()[-1])
        for key, value in data["liveChecks"].items():
            self.assertTrue(value, f"liveChecks.{key}")
        for key, value in data["diagChecks"].items():
            self.assertTrue(value, f"diagChecks.{key}")
        for key, value in data["zhChecks"].items():
            self.assertTrue(value, f"zhChecks.{key}")
        self.assertTrue(data["toggle"]["same"])
        self.assertEqual(data["toggle"]["aria"], "false")
        self.assertFalse(data["toggle"]["heroActive"])
        self.assertEqual(data["toggle"]["draftEnabled"], False)
        self.assertIn("Paused", data["toggle"]["status"])
        self.assertTrue(data["style"]["same"])
        self.assertTrue(data["style"]["compactSel"])
        self.assertFalse(data["style"]["cardSel"])
        self.assertEqual(data["style"]["compactPressed"], "true")
        self.assertEqual(data["style"]["cardPressed"], "false")
        self.assertTrue(data["style"]["previewAnimated"])
        self.assertTrue(data["tier"]["same"])
        self.assertTrue(data["tier"]["handoffActive"])
        self.assertEqual(data["tier"]["handoffPressed"], "true")
        self.assertFalse(data["tier"]["skipActive"])
        self.assertTrue(data["tier"]["previewAnimated"])
        self.assertTrue(data["htmlSetsUnchanged"])
        self.assertTrue(data["mainSame"])
        self.assertTrue(data["clickTab"]["fwd"])
        self.assertFalse(data["clickTab"]["bwd"])
        self.assertIsNone(data["clickTab"]["panelHidden"])
        self.assertTrue(data["clickTab"]["overviewHidden"])
        self.assertTrue(data["clickTab"]["tabSelected"])
        self.assertFalse(data["keyTab"]["safetyFwd"])
        self.assertFalse(data["keyTab"]["safetyBwd"])
        self.assertIsNone(data["keyTab"]["safetyHidden"])
        self.assertTrue(data["keyTab"]["queueHidden"])
        self.assertFalse(data["bwdTab"]["overviewFwd"])
        self.assertTrue(data["bwdTab"]["overviewBwd"])
        self.assertTrue(data["bwdTab"]["safetyHidden"])
        self.assertEqual(data["i18n"]["enOk"], "Safe to send")
        self.assertEqual(data["i18n"]["zhOk"], "可直接发送")
        self.assertEqual(data["i18n"]["zhCompact"], "建议先 /compact")
        self.assertEqual(data["i18n"]["zhHandoff"], "建议交接新会话")
        self.assertEqual(data["i18n"]["enTitle"], "Live session context")
        self.assertEqual(data["i18n"]["zhTitle"], "实时会话上下文水位")

    def test_language_client_sync_snapshot_save_toast_and_ui_smoke(self) -> None:
        # 1) Tool schema enum + save_settings validation
        tools = {t["name"]: t for t in _call("tools/list")["result"]["tools"]}
        self.assertEqual(
            tools["test_toast"]["inputSchema"]["properties"]["language"]["enum"],
            ["auto", "client", "zh", "en"],
        )

        saved = _tool("save_settings", {"updates": {"language": "client"}, "includeDoctor": False})
        self.assertFalse(saved.get("isError", False))
        self.assertEqual(saved["structuredContent"]["state"]["effectiveConfig"]["language"], "client")
        self.assertEqual(saved["structuredContent"]["state"]["validLanguages"], ["auto", "client", "zh", "en"])

        bad = _tool("save_settings", {"updates": {"language": "fr"}, "includeDoctor": False})
        self.assertTrue(bad.get("isError", False))
        self.assertIn("auto, client, zh, en", bad["structuredContent"]["error"])

        # 2) build_state_snapshot surfaces detectedClientLanguage
        with mock.patch.object(ac, "detect_antigravity_locale", return_value="zh"):
            snap_zh = sm.build_state_snapshot(include_doctor=False)
            self.assertEqual(snap_zh["validLanguages"], ["auto", "client", "zh", "en"])
            self.assertEqual(snap_zh["detectedClientLanguage"], "zh")
        with mock.patch.object(ac, "detect_antigravity_locale", return_value="en"):
            snap_en = sm.build_state_snapshot(include_doctor=False)
            self.assertEqual(snap_en["detectedClientLanguage"], "en")

        # 3) test_toast resolves "client" via detect_antigravity_locale() -> locale -> _detect_os_locale()
        with mock.patch.object(ac, "send_desktop_toast", return_value=True):
            with mock.patch.object(ac, "detect_antigravity_locale", return_value="zh"):
                res_client_zh = _tool("test_toast", {"language": "client", "locale": "en-US"})
                self.assertEqual(res_client_zh["structuredContent"]["language"], "zh")
                self.assertIn("测试通知", res_client_zh["structuredContent"]["title"])
            with mock.patch.object(ac, "detect_antigravity_locale", return_value="en"):
                res_client_en = _tool("test_toast", {"language": "client", "locale": "zh-CN"})
                self.assertEqual(res_client_en["structuredContent"]["language"], "en")
                self.assertIn("Test Toast", res_client_en["structuredContent"]["title"])
            with mock.patch.object(ac, "detect_antigravity_locale", return_value=None):
                res_fallback_loc = _tool("test_toast", {"language": "client", "locale": "zh-CN"})
                self.assertEqual(res_fallback_loc["structuredContent"]["language"], "zh")
            with mock.patch.object(ac, "detect_antigravity_locale", return_value=None), mock.patch.object(
                ac, "_detect_os_locale", return_value="zh"
            ):
                res_fallback_os = _tool("test_toast", {"language": "client"})
                self.assertEqual(res_fallback_os["structuredContent"]["language"], "zh")

        # 4) UI JS smoke test: 4 language options, EN/ZH parity, previewLang & resolveLang for "client"
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node is not installed")
        html = (ROOT / "assets" / "settings-ui.html").read_text(encoding="utf-8")
        scripts = re.findall(r"<script(?![^>]*\bsrc\s*=)[^>]*>(.*?)</script>", html, re.S | re.I)
        self.assertTrue(scripts)
        script = scripts[0]
        boot_marker = (
            'if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);\n'
            "  else boot();"
        )
        self.assertIn(boot_marker, script)
        inject = (
            "  globalThis.__ac = {\n"
            "    I18N: I18N,\n"
            "    previewLang: previewLang,\n"
            "    resolveLang: resolveLang,\n"
            "    renderOverviewPanel: renderOverviewPanel,\n"
            "    getUiLang: function () { return uiLang; },\n"
            "    setUiLang: function (l) { uiLang = l; },\n"
            "    setUserLangChosen: function (v) { userLangChosen = !!v; },\n"
            "    setState: function (s) { state = s; },\n"
            "    setDraft: function (d) { draft = d; }\n"
            "  };"
        )
        patched = script.replace(boot_marker, inject)
        preamble = """
const noop = () => {};
function makeEl() {
  return {
    addEventListener: noop, removeEventListener: noop,
    setAttribute: noop, removeAttribute: noop,
    getAttribute: () => null, hasAttribute: () => false,
    classList: { add: noop, remove: noop, toggle: noop, contains: () => false },
    style: {}, focus: noop, select: noop, appendChild: noop, insertBefore: noop,
    querySelector: () => null, querySelectorAll: () => [], closest: () => null,
    innerHTML: "", textContent: ""
  };
}
const winStub = { addEventListener: noop, parent: null, scrollY: 0, scrollTo: noop, innerWidth: 420, innerHeight: 800 };
winStub.parent = winStub;
const docStub = {
  readyState: "complete",
  documentElement: makeEl(),
  body: makeEl(),
  title: "",
  getElementById: () => makeEl(),
  querySelector: () => null,
  querySelectorAll: () => [],
  createElement: () => makeEl(),
  createTextNode: () => makeEl(),
  addEventListener: noop,
  execCommand: () => false
};
Object.defineProperty(globalThis, "window", { value: winStub, configurable: true, writable: true });
Object.defineProperty(globalThis, "document", { value: docStub, configurable: true, writable: true });
Object.defineProperty(globalThis, "navigator", {
  value: { platform: "Win32", userAgent: "node-test", language: "en-US", clipboard: null },
  configurable: true,
  writable: true
});
"""
        epilogue = """
const ac = globalThis.__ac;
const baseDraft = {
  enabled: true, dryRun: false, noticeStyle: "card", desktopToast: false,
  notifyOnSkip: true, backgroundQueue: true, backgroundWaitSeconds: 1800,
  language: "client", trigger: "55%", resetBelow: "25%",
  accountSwitchThreshold: "40%", modelSwitchThreshold: "35%",
  idleColdReadThreshold: "35%", idleColdReadMinutes: 0, idleColdReadMode: "advise",
  accountSwitchGuard: "guard", modelSwitchGuard: "guard",
  autoHandoffMode: "off", headlessHandoffThreshold: "70%",
  headlessHandoffFallback: false, maxAutoCompactions: 4, afkAutoFocus: false,
  thresholdsByModel: {}
};
ac.setUserLangChosen(false);
ac.setDraft(Object.assign({}, baseDraft, { language: "client" }));
ac.setState({
  version: "1.10.0",
  detectedClientLanguage: "zh",
  effectiveConfig: Object.assign({}, baseDraft, { language: "client" }),
  doctor: { recentConversations: [] }
});
ac.resolveLang();
const resolvedZh = ac.getUiLang();
const previewClientZh = ac.previewLang();
const overviewZhHtml = ac.renderOverviewPanel();

ac.setState({
  version: "1.10.0",
  detectedClientLanguage: "en",
  effectiveConfig: Object.assign({}, baseDraft, { language: "client" }),
  doctor: { recentConversations: [] }
});
ac.resolveLang();
const resolvedEn = ac.getUiLang();
const previewClientEn = ac.previewLang();
const overviewEnHtml = ac.renderOverviewPanel();

ac.setState({
  version: "1.10.0",
  detectedClientLanguage: null,
  effectiveConfig: Object.assign({}, baseDraft, { language: "client" }),
  doctor: { recentConversations: [] }
});
const previewClientNull = ac.previewLang();

console.log(JSON.stringify({
  enKeys: Object.keys(ac.I18N.en).sort(),
  zhKeys: Object.keys(ac.I18N.zh).sort(),
  langClientEn: ac.I18N.en.langClient,
  langClientZh: ac.I18N.zh.langClient,
  resolvedZh: resolvedZh,
  previewClientZh: previewClientZh,
  resolvedEn: resolvedEn,
  previewClientEn: previewClientEn,
  previewClientNull: previewClientNull,
  hasAllOptsEn: ['value="auto"', 'value="client"', 'value="zh"', 'value="en"'].every(v => overviewEnHtml.includes(v)),
  hasClientLabelEn: overviewEnHtml.includes("Follow Antigravity client"),
  hasClientLabelZh: overviewZhHtml.includes("跟随 Antigravity 客户端")
}));
"""
        harness = self.tmp / "settings-ui-lang-sync.js"
        harness.write_text(preamble + "\n" + patched + "\n" + epilogue, encoding="utf-8")
        proc = subprocess.run(
            [node_bin, str(harness)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        ui = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(ui["enKeys"], ui["zhKeys"])
        self.assertEqual(ui["langClientEn"], "Follow Antigravity client")
        self.assertEqual(ui["langClientZh"], "跟随 Antigravity 客户端")
        self.assertEqual(ui["resolvedZh"], "zh")
        self.assertEqual(ui["previewClientZh"], "zh")
        self.assertEqual(ui["resolvedEn"], "en")
        self.assertEqual(ui["previewClientEn"], "en")
        self.assertEqual(ui["previewClientNull"], "en")
        self.assertTrue(ui["hasAllOptsEn"])
        self.assertTrue(ui["hasClientLabelEn"])
        self.assertTrue(ui["hasClientLabelZh"])


if __name__ == "__main__":
    unittest.main()
