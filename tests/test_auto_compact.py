"""Unit tests for Antigravity Auto-Compact v1.5.0 5-gate plugin."""

from __future__ import annotations

import json
import os
import sqlite3
import datetime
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
import trigger_worker as tw  # noqa: E402


def _encode_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _pb_varint(field_num: int, val: int) -> bytes:
    return _encode_varint((field_num << 3) | 0) + _encode_varint(val)


def _pb_bytes(field_num: int, payload: bytes) -> bytes:
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(payload)) + payload


def build_fake_gen_metadata(
    uncached: int,
    cached: int,
    ctx_cap: int = 512_000,
    model_name: str = "",
) -> bytes:
    f4 = _pb_varint(2, uncached) + _pb_varint(5, cached)
    f10 = _pb_varint(4, ctx_cap)
    f9 = _pb_bytes(10, f10)
    f1 = _pb_bytes(4, f4) + _pb_bytes(9, f9)
    if model_name:
        f1 += _pb_bytes(21, model_name.encode("utf-8"))
    return _pb_bytes(1, f1)


def create_mock_env(
    tmpdir: Path,
    cid: str,
    uncached: int,
    cached: int,
    compactions: int = 0,
    title: str = "Refactor auth middleware",
    nesting_depth: int = 0,
    gen_idx: int = 0,
    extra_history: list[tuple[int, int]] | None = None,
    ctx_cap: int = 512_000,
    model_name: str = "",
) -> tuple[Path, Path]:
    app_dir = tmpdir / "antigravity"
    conv_dir = app_dir / "conversations"
    art_dir = app_dir / "brain" / cid
    conv_dir.mkdir(parents=True, exist_ok=True)
    art_dir.mkdir(parents=True, exist_ok=True)

    sdb = app_dir / "conversation_summaries.db"
    scon = sqlite3.connect(sdb)
    scon.execute(
        "CREATE TABLE IF NOT EXISTS conversation_summaries "
        "(conversation_id TEXT PRIMARY KEY, title TEXT, nesting_depth INTEGER)"
    )
    scon.execute(
        "INSERT OR REPLACE INTO conversation_summaries VALUES (?, ?, ?)",
        (cid, title, nesting_depth),
    )
    scon.commit()
    scon.close()

    cdb = conv_dir / f"{cid}.db"
    con = sqlite3.connect(cdb)
    con.execute("CREATE TABLE IF NOT EXISTS gen_metadata (idx INTEGER PRIMARY KEY, data BLOB)")
    con.execute("CREATE TABLE IF NOT EXISTS steps (idx INTEGER PRIMARY KEY, step_type INTEGER)")
    con.execute("DELETE FROM gen_metadata")
    con.execute("DELETE FROM steps")

    if extra_history:
        for i, (u, c) in enumerate(extra_history):
            con.execute(
                "INSERT INTO gen_metadata VALUES (?, ?)",
                (i, build_fake_gen_metadata(u, c, ctx_cap=ctx_cap, model_name=model_name)),
            )
        con.execute(
            "INSERT INTO gen_metadata VALUES (?, ?)",
            (
                max(gen_idx, len(extra_history)),
                build_fake_gen_metadata(uncached, cached, ctx_cap=ctx_cap, model_name=model_name),
            ),
        )
    else:
        con.execute(
            "INSERT INTO gen_metadata VALUES (?, ?)",
            (gen_idx, build_fake_gen_metadata(uncached, cached, ctx_cap=ctx_cap, model_name=model_name)),
        )

    for i in range(compactions):
        con.execute("INSERT INTO steps VALUES (?, ?)", (i, ac.COMPACTION_STEP_TYPE))
    con.commit()
    con.close()
    return app_dir, art_dir


def create_switch_env(
    tmpdir: Path,
    cid: str,
    total_in: int,
    last_llm_sec: int,
    compactions: int = 0,
    nesting_depth: int = 0,
    model_name: str = "",
) -> tuple[Path, Path]:
    app_dir, art_dir = create_mock_env(
        tmpdir,
        cid,
        uncached=total_in,
        cached=0,
        compactions=0,
        nesting_depth=nesting_depth,
        model_name=model_name,
    )
    cdb = app_dir / "conversations" / f"{cid}.db"
    con = sqlite3.connect(cdb)
    con.execute("DROP TABLE steps")
    con.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, metadata BLOB)")
    ts_blob = _pb_varint(1, last_llm_sec) + _pb_varint(2, 0)
    meta = (
        _pb_bytes(1, ts_blob)
        + _pb_bytes(7, ts_blob)
        + _pb_bytes(9, _pb_varint(2, 2000) + _pb_varint(5, 0))
    )
    idx = 0
    for _ in range(compactions):
        con.execute("INSERT INTO steps VALUES (?, ?, ?)", (idx, ac.COMPACTION_STEP_TYPE, None))
        idx += 1
    con.execute("INSERT INTO steps VALUES (?, ?, ?)", (idx, 15, meta))
    con.commit()
    con.close()
    return app_dir, art_dir


def write_switch_log(tmpdir: Path, sw_dt) -> Path:
    log_path = tmpdir / "language_server.log"
    stamp = sw_dt.strftime("%m%d %H:%M:%S.%f")
    log_path.write_text(
        f"I{stamp} 3810559 login_session.go:431] [auth-login] attempt=26 done\n",
        encoding="utf-8",
    )
    return log_path


class _LocaleIsolatedTestCase(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        p_client = mock.patch.object(ac, "detect_antigravity_locale", return_value=None)
        p_os = mock.patch.object(ac, "_detect_os_locale", return_value=None)
        p_client.start()
        p_os.start()
        self.addCleanup(p_client.stop)
        self.addCleanup(p_os.stop)


class AutoCompactTests(_LocaleIsolatedTestCase):
    def test_flexible_threshold_parser(self) -> None:
        self.assertEqual(ac.parse_threshold("55%", 512_000), 281_600)
        self.assertEqual(ac.parse_threshold(55, 512_000), 281_600)
        self.assertEqual(ac.parse_threshold("280K", 512_000), 280_000)
        self.assertEqual(ac.parse_threshold("0.3M", 512_000), 300_000)
        self.assertEqual(ac.parse_threshold(310_000, 512_000), 310_000)
        self.assertIsNone(ac.parse_threshold("off", 512_000))

    def test_title_matching_handles_truncation_and_mismatch(self) -> None:
        self.assertTrue(tw.titles_match("Colab R1 Train - GridJev ...", "Colab R1 Train - GridJev Full Benchmark"))
        self.assertTrue(tw.titles_match("Refactor auth middleware - Antigravity", "Refactor auth middleware"))
        self.assertFalse(tw.titles_match("Colab R1 Train - GridJev ...", "Build Auto-Compact Plugin"))
        self.assertTrue(tw.titles_match("Antigravity", ""))
        self.assertFalse(tw.titles_match("Some Other Chat", ""))

    def test_stop_hook_pareto_default_cooldown_and_cycle_reset(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
            cfg = dict(ac.DEFAULT_CONFIG, minCallsSinceCompact=0)
            launched: list[dict] = []

            # Below 55% (~281.6k) -> does NOT launch (e.g. 260k = 50.8%)
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 250_000)
            stop_payload = {
                "conversationId": cid,
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
                "continuationActive": False,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续优化",
            }
            res = ac.evaluate_stop_hook(stop_payload, cfg=cfg, app_data_dir=app_dir, now=1000.0, launcher=launched.append)
            self.assertEqual(res, {"decision": "allow"})
            self.assertEqual(len(launched), 0)

            # Cross 55% (290k / 512k = 56.6%) -> launches worker once with waitForFocusSeconds
            create_mock_env(tmp, cid, 10_000, 280_000, gen_idx=5)
            ac.evaluate_stop_hook(stop_payload, cfg=cfg, app_data_dir=app_dir, now=2000.0, launcher=launched.append)
            self.assertEqual(len(launched), 1)
            self.assertEqual(launched[0]["cfg"]["waitForFocusSeconds"], 180)
            self.assertEqual(launched[0]["cfg"]["focusPollSeconds"], 2.0)

            # Second Stop within 900s cooldown -> blocked (watcher considered alive)
            with mock.patch.object(ac, "is_lock_file_active", return_value=True):
                ac.evaluate_stop_hook(stop_payload, cfg=cfg, app_data_dir=app_dir, now=2500.0, launcher=launched.append)
                self.assertEqual(len(launched), 1)

                # Successful trigger locks entire cycle even past cooldown
                tw.record_outcome(launched[0], True, "triggered")
                ac.evaluate_stop_hook(stop_payload, cfg=cfg, app_data_dir=app_dir, now=5000.0, launcher=launched.append)
                self.assertEqual(len(launched), 1)

                # After /compact drops context to 40k (compactions=1) -> resets cycle lock
                create_mock_env(tmp, cid, 5_000, 35_000, compactions=1, gen_idx=6)
                ac.evaluate_stop_hook(stop_payload, cfg=cfg, app_data_dir=app_dir, now=5100.0, launcher=launched.append)
                self.assertEqual(len(launched), 1)

            # Next cycle crosses 55% -> launches cleanly
            create_mock_env(tmp, cid, 10_000, 280_000, compactions=1, gen_idx=20)
            ac.evaluate_stop_hook(stop_payload, cfg=cfg, app_data_dir=app_dir, now=6000.0, launcher=launched.append)
            self.assertEqual(len(launched), 2)

    def test_anti_bounce_min_calls_since_compact(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "ffffffff-ffff-ffff-ffff-ffffffffffff"
            cfg = dict(ac.DEFAULT_CONFIG, minCallsSinceCompact=5)
            launched: list[dict] = []
            hist = [(10_000, 280_000), (5_000, 35_000)]
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 285_000, compactions=1, extra_history=hist)
            stop_payload = {
                "conversationId": cid,
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
                "continuationActive": False,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "Check huge file",
            }
            ac.evaluate_stop_hook(stop_payload, cfg=cfg, app_data_dir=app_dir, now=1000.0, launcher=launched.append)
            self.assertEqual(len(launched), 0)

            hist2 = [
                (10_000, 280_000),
                (5_000, 35_000),
                (5_000, 80_000),
                (5_000, 120_000),
                (5_000, 180_000),
                (5_000, 240_000),
            ]
            create_mock_env(tmp, cid, 10_000, 285_000, compactions=1, extra_history=hist2)
            ac.evaluate_stop_hook(stop_payload, cfg=cfg, app_data_dir=app_dir, now=2000.0, launcher=launched.append)
            self.assertEqual(len(launched), 1)

    def test_custom_token_trigger_and_cli_config_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ufile = Path(td) / "auto-compact.json"
            rc = ac.run_cli_config(
                [
                    "--set",
                    "trigger=310K",
                    "--set",
                    "cooldownSeconds=1200",
                    "--set",
                    "maxAutoCompactions=0",
                    "--set",
                    "waitForFocusSeconds=240",
                    "--set",
                    "backgroundQueue=false",
                    "--set",
                    "backgroundWaitSeconds=3600",
                    "--set",
                    "focusPollSeconds=1.5",
                    "--set",
                    "noticeStyle=compact",
                    "--set",
                    "desktopToast=true",
                    "--set",
                    'thresholdsByModel={"claude":{"trigger":"45%","waitForFocusSeconds":90,"backgroundWaitSeconds":2400}}',
                ],
                user_cfg_file=ufile,
            )
            self.assertEqual(rc, 0)
            loaded = ac.load_config(plugin_root=ROOT, user_cfg_file=ufile)
            self.assertEqual(loaded["trigger"], "310K")
            self.assertEqual(loaded["cooldownSeconds"], 1200)
            self.assertEqual(loaded["maxAutoCompactions"], 0)
            self.assertEqual(loaded["waitForFocusSeconds"], 240)
            self.assertFalse(loaded["backgroundQueue"])
            self.assertEqual(loaded["backgroundWaitSeconds"], 3600)
            self.assertEqual(loaded["focusPollSeconds"], 1.5)
            self.assertEqual(loaded["noticeStyle"], "compact")
            self.assertTrue(loaded["desktopToast"])
            self.assertEqual(
                loaded["thresholdsByModel"],
                {"claude": {"trigger": "45%", "waitForFocusSeconds": 90, "backgroundWaitSeconds": 2400}},
            )

            # Invalid JSON for thresholdsByModel or invalid noticeStyle fails cleanly with exit code 2
            rc_bad = ac.run_cli_config(["--set", "thresholdsByModel=not-json"], user_cfg_file=ufile)
            self.assertEqual(rc_bad, 2)
            rc_bad_style = ac.run_cli_config(["--set", "noticeStyle=banner"], user_cfg_file=ufile)
            self.assertEqual(rc_bad_style, 2)

            # Legacy key compatibility
            ufile.write_text(json.dumps({"triggerPct": 58}), encoding="utf-8")
            self.assertEqual(ac.load_config(plugin_root=ROOT, user_cfg_file=ufile)["trigger"], 58)

            # Reset removes user override file
            self.assertEqual(ac.run_cli_config(["--reset"], user_cfg_file=ufile), 0)
            self.assertFalse(ufile.exists())

    def test_skip_notice_is_zero_injection_and_one_shot(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 280_000, compactions=1)
            st_path = art_dir / "scratch" / ".auto_compact_state.json"
            job = {
                "conversationId": cid,
                "statePath": str(st_path),
                "totalInput": 290_000,
                "ctxCap": 512_000,
                "pct": 56.6,
                "expectedCompactions": 1,
            }
            tw.record_outcome(job, False, "different_tab")

            pre_payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "帮我看下这个报错",
            }
            res = ac.evaluate_pre_hook(pre_payload, cfg=dict(ac.DEFAULT_CONFIG), app_data_dir=app_dir)
            sm = res["injectSteps"][0]["systemMessage"]
            self.assertEqual(sm["systemMessage"], "")
            self.assertIn("另一个对话标签页", sm["metadata"]["user_markdown"])
            self.assertEqual(ac.evaluate_pre_hook(pre_payload, cfg=dict(ac.DEFAULT_CONFIG), app_data_dir=app_dir), {})

    def test_stale_skip_notice_cleared_on_compact_and_refreshed_from_live_db(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "dddddddd-dddd-dddd-dddd-dddddddddddd"
            cfg = dict(ac.DEFAULT_CONFIG)

            # 1) Pre-compaction stale notice (338.9k, compactionCount=1) discarded after compactionCount->2
            app_dir, art_dir = create_mock_env(tmp, cid, 7_000, 240_000, compactions=2)
            st_path = art_dir / "scratch" / ".auto_compact_state.json"
            tw.record_outcome(
                {
                    "conversationId": cid,
                    "statePath": str(st_path),
                    "totalInput": 338_898,
                    "ctxCap": 512_000,
                    "pct": 66.2,
                    "expectedCompactions": 1,
                },
                False,
                "not_foreground",
            )
            pre_payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续",
            }
            self.assertEqual(ac.evaluate_pre_hook(pre_payload, cfg=cfg, app_data_dir=app_dir), {})
            self.assertIsNone(ac.load_state(st_path)[cid]["pendingSkipNotice"])

            # 2) Manual /compact user input clears pendingSkipNotice immediately
            create_mock_env(tmp, cid, 10_000, 290_000, compactions=2)
            tw.record_outcome(
                {
                    "conversationId": cid,
                    "statePath": str(st_path),
                    "totalInput": 300_000,
                    "ctxCap": 512_000,
                    "pct": 58.6,
                    "expectedCompactions": 2,
                },
                False,
                "not_foreground",
            )
            self.assertEqual(
                ac.evaluate_pre_hook(dict(pre_payload, lastUserInput="/compact next"), cfg=cfg, app_data_dir=app_dir),
                {},
            )
            self.assertIsNone(ac.load_state(st_path)[cid]["pendingSkipNotice"])

            # 3) Same-cycle notice refreshes displayed token count from live SQLite (312.5k, not stale 290k)
            create_mock_env(tmp, cid, 12_500, 300_000, compactions=2)
            tw.record_outcome(
                {
                    "conversationId": cid,
                    "statePath": str(st_path),
                    "totalInput": 290_000,
                    "ctxCap": 512_000,
                    "pct": 56.6,
                    "expectedCompactions": 2,
                },
                False,
                "not_foreground",
            )
            res = ac.evaluate_pre_hook(pre_payload, cfg=cfg, app_data_dir=app_dir)
            md = res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("312.5k / 512k", md)
            self.assertIn("61%", md)

            # 4) db_changed outcome does not queue a noisy skip notice
            tw.record_outcome(
                {
                    "conversationId": cid,
                    "statePath": str(st_path),
                    "totalInput": 312_500,
                    "ctxCap": 512_000,
                    "pct": 61.0,
                    "expectedCompactions": 2,
                },
                False,
                "db_changed",
            )
            self.assertIsNone(ac.load_state(st_path)[cid]["pendingSkipNotice"])

    def test_windows_cp936_subprocess_utf8_and_ascii_safe_hook_output(self) -> None:
        """Regression test for Windows CJK cp936 / Go protojson invalid UTF-8 crash."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "12345678-1234-1234-1234-1234567890ab"
            _app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 280_000, compactions=1)
            st_path = art_dir / "scratch" / ".auto_compact_state.json"
            tw.record_outcome(
                {
                    "conversationId": cid,
                    "statePath": str(st_path),
                    "totalInput": 290_000,
                    "ctxCap": 512_000,
                    "pct": 56.6,
                    "expectedCompactions": 1,
                },
                False,
                "different_tab",
            )

            pre_payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "帮我看下这个中文报错，谢谢！",
            }
            env = dict(os.environ)
            env["PYTHONIOENCODING"] = "cp936"
            env["AUTO_COMPACT_CONFIG"] = str(tmp / "missing-user-config.json")
            env["APPDATA"] = str(tmp / "isolated-appdata")
            env["XDG_CONFIG_HOME"] = str(tmp / "isolated-xdg")

            # 1) Default "card" style (native GFM [!NOTE] + Unicode progress bar + CJK)
            proc = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "auto_compact.py"), "pre"],
                input=json.dumps(pre_payload, ensure_ascii=False).encode("utf-8"),
                capture_output=True,
                env=env,
                timeout=10,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr.decode("utf-8", errors="replace"))
            # Must be strictly valid ASCII AND UTF-8 (so Go protojson never fails on cp936 GBK bytes)
            ascii_text = proc.stdout.decode("ascii")
            utf8_text = proc.stdout.decode("utf-8")
            self.assertEqual(ascii_text, utf8_text)
            parsed = json.loads(utf8_text)
            md = parsed["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("> [!NOTE]", md)
            self.assertIn("▰", md)
            self.assertIn("另一个对话标签页", md)
            self.assertIn("`0` Token 注入", md)

            # 2) "compact" style (emoji ⚡ + Unicode bar + CJK) under cp936
            tw.record_outcome(
                {
                    "conversationId": cid,
                    "statePath": str(st_path),
                    "totalInput": 290_000,
                    "ctxCap": 512_000,
                    "pct": 56.6,
                    "expectedCompactions": 1,
                },
                False,
                "different_tab",
            )
            env_compact = dict(env, AUTO_COMPACT_NOTICE_STYLE="compact")
            proc2 = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "auto_compact.py"), "pre"],
                input=json.dumps(pre_payload, ensure_ascii=False).encode("utf-8"),
                capture_output=True,
                env=env_compact,
                timeout=10,
                check=False,
            )
            self.assertEqual(proc2.returncode, 0, msg=proc2.stderr.decode("utf-8", errors="replace"))
            ascii_text2 = proc2.stdout.decode("ascii")
            self.assertEqual(ascii_text2, proc2.stdout.decode("utf-8"))
            md2 = json.loads(ascii_text2)["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("⚡", md2)
            self.assertIn("▰", md2)
            self.assertIn("其他对话标签页", md2)

    def test_handoff_limit_pauses_auto_compact_and_notifies_once(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "cccccccc-cccc-cccc-cccc-cccccccccccc"
            launched: list[dict] = []
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 290_000, compactions=4)
            stop_payload = {
                "conversationId": cid,
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
                "continuationActive": False,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "Continue work",
            }
            ac.evaluate_stop_hook(stop_payload, cfg=dict(ac.DEFAULT_CONFIG), app_data_dir=app_dir, now=1000.0, launcher=launched.append)
            self.assertEqual(len(launched), 0)

            pre_payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "Continue work",
            }
            res = ac.evaluate_pre_hook(pre_payload, cfg=dict(ac.DEFAULT_CONFIG), app_data_dir=app_dir)
            sm = res["injectSteps"][0]["systemMessage"]
            self.assertEqual(sm["systemMessage"], "")
            self.assertIn("4-compaction limit", sm["metadata"]["user_markdown"])
            self.assertEqual(ac.evaluate_pre_hook(pre_payload, cfg=dict(ac.DEFAULT_CONFIG), app_data_dir=app_dir), {})

    def test_dual_plugin_deduplication_with_compact_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "dddddddd-dddd-dddd-dddd-dddddddddddd"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 290_000, compactions=4)
            scratch = art_dir / "scratch"
            scratch.mkdir(parents=True, exist_ok=True)
            st_path = scratch / ".auto_compact_state.json"
            cg_path = scratch / ".compact_guard_state.json"

            # 1) Handoff deduplication: Compact Guard already notified "handoff"
            ac.save_state(
                st_path,
                {cid: {"handoffLimitReached": True, "handoffNotified": False, "compactionCount": 4}},
            )
            ac.save_state(cg_path, {cid: {"notified": ["handoff"], "lastNotifiedAt": 5000}})
            pre_payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "Continue",
            }
            res = ac.evaluate_pre_hook(pre_payload, cfg=dict(ac.DEFAULT_CONFIG), app_data_dir=app_dir, now=5020.0)
            self.assertEqual(res, {})
            self.assertTrue(ac.load_state(st_path)[cid]["handoffNotified"])

            # 2) Same-turn skip notice suppression (within 5s of Compact Guard lastNotifiedAt)
            tw.record_outcome(
                {
                    "conversationId": cid,
                    "statePath": str(st_path),
                    "totalInput": 290_000,
                    "ctxCap": 512_000,
                    "pct": 56.6,
                    "expectedCompactions": 4,
                },
                False,
                "not_foreground",
            )
            ac.save_state(cg_path, {cid: {"notified": ["warn"], "lastNotifiedAt": 6000.0}})
            res2 = ac.evaluate_pre_hook(pre_payload, cfg=dict(ac.DEFAULT_CONFIG), app_data_dir=app_dir, now=6003.0)
            self.assertEqual(res2, {})
            self.assertIsNone(ac.load_state(st_path)[cid]["pendingSkipNotice"])

            # 3) Outside 5s window -> skip notice IS emitted normally
            tw.record_outcome(
                {
                    "conversationId": cid,
                    "statePath": str(st_path),
                    "totalInput": 290_000,
                    "ctxCap": 512_000,
                    "pct": 56.6,
                    "expectedCompactions": 4,
                },
                False,
                "not_foreground",
            )
            res3 = ac.evaluate_pre_hook(pre_payload, cfg=dict(ac.DEFAULT_CONFIG), app_data_dir=app_dir, now=6020.0)
            self.assertIn("injectSteps", res3)

    def test_worker_aborts_if_db_changed_before_settle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 290_000, gen_idx=9)
            job = {
                "conversationId": cid,
                "appDataDir": str(app_dir),
                "statePath": str(art_dir / "scratch" / ".auto_compact_state.json"),
                "expectedTitle": "Refactor auth middleware",
                "expectedGenIdx": 8,
                "expectedCompactions": 0,
                "cfg": {"settleDelaySeconds": 0.0, "waitForFocusSeconds": 0, "dryRun": True},
            }
            ok, reason = tw.run_job(job)
            self.assertFalse(ok)
            self.assertEqual(reason, "db_changed")

    def test_wait_for_focus_succeeds_on_poll_3(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "11111111-2222-3333-4444-555555555555"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 290_000, gen_idx=5)
            st_path = art_dir / "scratch" / ".auto_compact_state.json"

            now = [0.0]
            sleeps: list[float] = []
            outcomes = iter([
                (False, "not_foreground"),
                (False, "different_tab"),
                (True, "triggered"),
            ])

            def fake_clock() -> float:
                return now[0]

            def fake_sleep(dt: float) -> None:
                sleeps.append(dt)
                now[0] += dt

            job = {
                "conversationId": cid,
                "appDataDir": str(app_dir),
                "statePath": str(st_path),
                "expectedTitle": "Refactor auth middleware",
                "expectedGenIdx": 5,
                "expectedCompactions": 0,
                "cfg": {
                    "settleDelaySeconds": 1.5,
                    "waitForFocusSeconds": 30,
                    "focusPollSeconds": 2.0,
                },
            }
            ok, reason = tw.run_job(
                job,
                clock=fake_clock,
                sleeper=fake_sleep,
                gate_runner=lambda _j: next(outcomes),
                lock_enabled=True,
            )
            self.assertTrue(ok)
            self.assertEqual(reason, "triggered")
            self.assertEqual(sleeps, [1.5, 2.0, 2.0])
            # Lockfile must be cleaned up in finally:
            self.assertFalse(ac.worker_lock_path(st_path, cid).exists())

    def test_wait_for_focus_aborts_immediately_on_db_change_poll_2(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "22222222-3333-4444-5555-666666666666"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 290_000, gen_idx=5)
            st_path = art_dir / "scratch" / ".auto_compact_state.json"

            now = [0.0]
            gate_calls = [0]

            def fake_sleep(dt: float) -> None:
                now[0] += dt
                # Advance DB right before poll #2
                if gate_calls[0] == 1:
                    create_mock_env(tmp, cid, 10_000, 295_000, gen_idx=6)

            def fake_gate(_j: dict) -> tuple[bool, str]:
                gate_calls[0] += 1
                return False, "not_foreground"

            job = {
                "conversationId": cid,
                "appDataDir": str(app_dir),
                "statePath": str(st_path),
                "expectedTitle": "Refactor auth middleware",
                "expectedGenIdx": 5,
                "expectedCompactions": 0,
                "cfg": {
                    "settleDelaySeconds": 0.0,
                    "waitForFocusSeconds": 60,
                    "focusPollSeconds": 2.0,
                },
            }
            ok, reason = tw.run_job(
                job,
                clock=lambda: now[0],
                sleeper=fake_sleep,
                gate_runner=fake_gate,
                lock_enabled=True,
            )
            self.assertFalse(ok)
            self.assertEqual(reason, "db_changed")
            self.assertEqual(gate_calls[0], 1)
            self.assertFalse(ac.worker_lock_path(st_path, cid).exists())

    def test_wait_for_focus_timeout_and_lockfile_dedup_and_reclaim(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "33333333-4444-5555-6666-777777777777"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 290_000, gen_idx=5)
            st_path = art_dir / "scratch" / ".auto_compact_state.json"
            lock_path = ac.worker_lock_path(st_path, cid)

            # 1) Timeout returns last soft reason cleanly
            now = [0.0]

            def fake_sleep(dt: float) -> None:
                now[0] += dt

            job = {
                "conversationId": cid,
                "appDataDir": str(app_dir),
                "statePath": str(st_path),
                "expectedTitle": "Refactor auth middleware",
                "expectedGenIdx": 5,
                "expectedCompactions": 0,
                "cfg": {
                    "settleDelaySeconds": 0.0,
                    "waitForFocusSeconds": 5,
                    "focusPollSeconds": 2.0,
                },
            }
            ok, reason = tw.run_job(
                job,
                clock=lambda: now[0],
                sleeper=fake_sleep,
                gate_runner=lambda _j: (False, "user_active"),
                lock_enabled=True,
            )
            self.assertFalse(ok)
            self.assertEqual(reason, "user_active")
            self.assertGreaterEqual(now[0], 5.0)
            self.assertFalse(lock_path.exists())

            # 2) Active fresh lock rejects duplicate worker without overwriting state
            ac.save_state(st_path, {cid: {"lastOutcome": "prior_state"}})
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            lock_path.write_text(json.dumps({"pid": os.getpid(), "startedAt": 1000.0}), encoding="utf-8")

            ok2, reason2 = tw.run_job(
                job,
                clock=lambda: 0.0,
                sleeper=lambda _dt: None,
                gate_runner=lambda _j: (True, "triggered"),
                lock_enabled=True,
                now_wall=lambda: 1010.0,
                pid_checker=lambda _pid: True,
            )
            self.assertFalse(ok2)
            self.assertEqual(reason2, "already_waiting")
            tw.record_outcome(job, ok2, reason2)
            self.assertEqual(ac.load_state(st_path)[cid]["lastOutcome"], "prior_state")
            # Active lock must NOT be deleted by rejected duplicate worker
            self.assertTrue(lock_path.exists())

            # Also evaluate_stop_hook must not launch a duplicate worker while lock is fresh & alive
            launched: list[dict] = []
            stop_payload = {
                "conversationId": cid,
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
                "continuationActive": False,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "Continue",
            }
            with mock.patch.object(ac, "is_pid_alive", return_value=True):
                ac.evaluate_stop_hook(
                    stop_payload,
                    cfg=dict(
                        ac.DEFAULT_CONFIG,
                        backgroundQueue=False,
                        cooldownSeconds=0,
                        minCallsSinceCompact=0,
                        waitForFocusSeconds=180,
                    ),
                    app_data_dir=app_dir,
                    now=1010.0,
                    launcher=launched.append,
                )
            self.assertEqual(len(launched), 0)

            # 3) Stale lock (dead PID or expired age) is reclaimed cleanly
            ok3, reason3 = tw.run_job(
                job,
                clock=lambda: 0.0,
                sleeper=lambda _dt: None,
                gate_runner=lambda _j: (True, "triggered"),
                lock_enabled=True,
                now_wall=lambda: 1010.0,
                pid_checker=lambda _pid: False,
            )
            self.assertTrue(ok3)
            self.assertEqual(reason3, "triggered")
            self.assertFalse(lock_path.exists())

    def test_workspace_config_precedence_and_per_model_thresholds(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ws_dir = tmp / "my-repo"
            (ws_dir / ".agents").mkdir(parents=True, exist_ok=True)
            ws_cfg = ws_dir / ".agents" / "auto-compact.json"
            ws_cfg.write_text(
                json.dumps(
                    {
                        "trigger": "48%",
                        "waitForFocusSeconds": 120,
                        "thresholdsByModel": {
                            "claude": {"trigger": "42%", "waitForFocusSeconds": 60},
                            "claude-opus": {"trigger": "38%", "cooldownSeconds": 600, "waitForFocusSeconds": 45},
                        },
                    }
                ),
                encoding="utf-8",
            )
            ufile = tmp / "user-auto-compact.json"

            # 1) Workspace overrides bundled defaults
            cfg1 = ac.load_config(plugin_root=ROOT, workspace_dir=ws_dir, user_cfg_file=ufile)
            self.assertEqual(cfg1["trigger"], "48%")
            self.assertEqual(cfg1["waitForFocusSeconds"], 120)

            # 2) User config overrides workspace config
            ufile.write_text(json.dumps({"trigger": "52%"}), encoding="utf-8")
            cfg2 = ac.load_config(plugin_root=ROOT, workspace_dir=ws_dir, user_cfg_file=ufile)
            self.assertEqual(cfg2["trigger"], "52%")
            self.assertEqual(cfg2["waitForFocusSeconds"], 120)  # inherited from workspace

            # 3) Env vars override user config
            with mock.patch.dict(
                os.environ,
                {
                    "AUTO_COMPACT_TRIGGER": "60%",
                    "AUTO_COMPACT_WAIT_FOR_FOCUS_SEC": "75",
                    "AUTO_COMPACT_FOCUS_POLL_SEC": "1.25",
                },
            ):
                cfg3 = ac.load_config(plugin_root=ROOT, workspace_dir=ws_dir, user_cfg_file=ufile)
                self.assertEqual(cfg3["trigger"], "60%")
                self.assertEqual(cfg3["waitForFocusSeconds"], 75)
                self.assertEqual(cfg3["focusPollSeconds"], 1.25)

            # 4) Protobuf field 21 modelName extraction & longest substring matching
            blob = build_fake_gen_metadata(20_000, 190_000, ctx_cap=512_000, model_name="Claude-Opus-4-6")
            parsed = ac.parse_gen_metadata(blob)
            self.assertIsNotNone(parsed)
            self.assertEqual(parsed["modelName"], "Claude-Opus-4-6")

            resolved_opus = ac.resolve_effective_config_for_model(cfg1, "Claude-Opus-4-6")
            self.assertEqual(resolved_opus["trigger"], "38%")
            self.assertEqual(resolved_opus["cooldownSeconds"], 600)
            self.assertEqual(resolved_opus["waitForFocusSeconds"], 45)

            resolved_sonnet = ac.resolve_effective_config_for_model(cfg1, "claude-sonnet-4-5")
            self.assertEqual(resolved_sonnet["trigger"], "42%")
            self.assertEqual(resolved_sonnet["waitForFocusSeconds"], 60)

            # 5) End-to-end stop hook resolves workspace via payload["workspacePaths"] + per-model trigger
            # 200k / 512k = 39.1% -> below 55% default, below 48% workspace, ABOVE 38% claude-opus override!
            cid = "44444444-5555-6666-7777-888888888888"
            app_dir, art_dir = create_mock_env(
                tmp,
                cid,
                10_000,
                190_000,
                gen_idx=3,
                model_name="claude-opus-4-6",
            )
            launched: list[dict] = []
            stop_payload = {
                "conversationId": cid,
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
                "continuationActive": False,
                "artifactDirectoryPath": str(art_dir),
                "workspacePaths": [str(ws_dir)],
                "lastUserInput": "Done",
            }
            with mock.patch.object(ac, "user_config_path", return_value=tmp / "nonexistent-user.json"):
                ac.evaluate_stop_hook(stop_payload, app_data_dir=app_dir, now=2000.0, launcher=launched.append)
            self.assertEqual(len(launched), 1)
            self.assertEqual(launched[0]["cfg"]["waitForFocusSeconds"], 45)

    def test_macos_pure_helpers_and_gates(self) -> None:
        ioreg_sample = """
+-o IOHIDSystem  <class IOHIDSystem, id 0x1000003a1, registered, matched, active, busy 0 (0 ms), retain 15>
    {
      "IOClass" = "IOHIDSystem"
      "HIDIdleTime" = 4123456789
    }
"""
        parsed_idle = tw.parse_ioreg_idle_seconds(ioreg_sample)
        self.assertIsNotNone(parsed_idle)
        self.assertAlmostEqual(parsed_idle, 4.123456789, places=6)
        self.assertIsNone(tw.parse_ioreg_idle_seconds("no idle time here"))
        self.assertIsNone(tw.parse_ioreg_idle_seconds(""))

        # Clipboard info classification
        self.assertEqual(tw.classify_mac_clipboard_info(""), "empty")
        self.assertEqual(tw.classify_mac_clipboard_info("   \n"), "empty")
        self.assertEqual(
            tw.classify_mac_clipboard_info("«class utf8», 12, «class ut16», 26, string, 12, Unicode text, 24"),
            "text",
        )
        self.assertEqual(tw.classify_mac_clipboard_info("«class PNGf», 10240, TIFF picture, 40960"), "non_text")
        self.assertEqual(tw.classify_mac_clipboard_info("JPEG picture, 54321"), "non_text")
        self.assertEqual(tw.classify_mac_clipboard_info("«class furl», 64, «class utf8», 14, string, 14"), "non_text")
        self.assertEqual(tw.classify_mac_clipboard_info("«class PDF », 8192"), "non_text")
        self.assertEqual(tw.classify_mac_clipboard_info("«class RTF », 512"), "non_text")

        # macOS Gate 3 (idle) and Gate 5 (strictDraftCheck) wiring
        job = {
            "expectedTitle": "Refactor auth middleware",
            "cfg": {
                "requireForeground": True,
                "requireTitleMatch": True,
                "idleSeconds": 2.5,
                "strictDraftCheck": True,
                "dryRun": False,
                "commandText": "/compact ",
            },
        }
        with mock.patch.object(
            tw,
            "_mac_run_osascript",
            side_effect=[(0, "Antigravity"), (0, "Refactor auth middleware - Antigravity")],
        ), mock.patch.object(tw, "_mac_idle_seconds", return_value=0.5), mock.patch.object(
            tw, "detect_antigravity_send_shortcut", return_value="enter"
        ):
            self.assertEqual(tw.execute_macos_gates(job), (False, "user_active"))

        with mock.patch.object(
            tw,
            "_mac_run_osascript",
            side_effect=[(0, "Antigravity"), (0, "Refactor auth middleware - Antigravity")],
        ), mock.patch.object(tw, "_mac_idle_seconds", return_value=5.0), mock.patch.object(
            tw, "_mac_check_composer_empty", return_value=(False, "clipboard_non_text")
        ), mock.patch.object(
            tw, "detect_antigravity_send_shortcut", return_value="enter"
        ):
            self.assertEqual(tw.execute_macos_gates(job), (False, "clipboard_non_text"))

    def test_doctor_report_and_cli_exit_zero(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ws_dir = tmp / "proj"
            (ws_dir / ".agents").mkdir(parents=True, exist_ok=True)
            (ws_dir / ".agents" / "auto-compact.json").write_text(
                json.dumps({"trigger": "50%"}), encoding="utf-8"
            )
            app_dir = tmp / "antigravity"
            c1_scratch = app_dir / "brain" / "conv-11111111-aaaa" / "scratch"
            c1_scratch.mkdir(parents=True, exist_ok=True)
            ac.save_state(
                c1_scratch / ".auto_compact_state.json",
                {
                    "conv-11111111-aaaa": {
                        "lastPct": 58.2,
                        "compactionCount": 1,
                        "lastOutcome": "triggered",
                        "lastOutcomeAt": 2000,
                        "triggeredInCycle": True,
                        "handoffLimitReached": False,
                    }
                },
            )
            ac.save_state(c1_scratch / ".compact_guard_state.json", {"conv-11111111-aaaa": {"notified": ["warn"]}})

            qpath = ac.queue_file_path(app_dir)
            ac.enqueue_background_job(
                qpath,
                {
                    "conversationId": "conv-99999999-zzzz",
                    "expectedTitle": "Pending refactor",
                    "pct": 61.5,
                },
                expires_at=time.time() + 600.0,
            )

            with mock.patch.object(Path, "home", return_value=tmp / "empty-home"):
                report = ac.run_doctor(
                    workspace_dir=ws_dir,
                    plugin_root=tmp / "plugin",
                    user_cfg_file=tmp / "missing-user.json",
                    app_data_dir=app_dir,
                    live_probe=False,
                )
            self.assertEqual(report["version"], ac.VERSION)
            self.assertEqual(report["noticeStyle"], "card")
            self.assertFalse(report["desktopToast"])
            self.assertTrue(report["backgroundQueue"])
            self.assertEqual(report["backgroundWaitSeconds"], 1800)
            self.assertFalse(report["backgroundQueueStatus"]["watcherActive"])
            self.assertEqual(report["backgroundQueueStatus"]["queuedCount"], 1)
            self.assertEqual(
                report["backgroundQueueStatus"]["queuedConversations"][0]["cidPrefix"],
                "conv-9999999",
            )
            self.assertTrue(report["configSources"]["workspace"]["loaded"])
            self.assertEqual(report["effectiveConfig"]["trigger"], "50%")
            self.assertIn("trigger", report["resolvedOn512k"])
            self.assertIn("trigger", report["resolvedOn200k"])
            self.assertFalse(report["siblingCompactGuardDetected"])
            self.assertEqual(len(report["recentConversations"]), 1)
            self.assertEqual(report["recentConversations"][0]["cidPrefix"], "conv-1111111")
            self.assertEqual(report["recentConversations"][0]["lastOutcome"], "triggered")

            # Subprocess smoke test with --doctor --cwd under cp936
            env = dict(os.environ)
            env["PYTHONIOENCODING"] = "cp936"
            env["APPDATA"] = str(tmp / "isolated-appdata")
            env["XDG_CONFIG_HOME"] = str(tmp / "isolated-xdg")
            proc = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "auto_compact.py"), "--doctor", "--cwd", str(ws_dir)],
                capture_output=True,
                env=env,
                timeout=10,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr.decode("utf-8", errors="replace"))
            cli_report = json.loads(proc.stdout.decode("utf-8"))
            for key in (
                "version",
                "pythonVersion",
                "stdoutEncoding",
                "platform",
                "supportedDesktopTrigger",
                "noticeStyle",
                "desktopToast",
                "backgroundQueue",
                "backgroundWaitSeconds",
                "backgroundQueueStatus",
                "configSources",
                "effectiveConfig",
                "resolvedOn512k",
                "resolvedOn200k",
                "siblingCompactGuardDetected",
                "liveDesktopProbe",
                "recentConversations",
            ):
                self.assertIn(key, cli_report)
            self.assertEqual(cli_report["version"], "1.10.0")

    def test_multi_conversation_background_queue_end_to_end(self) -> None:
        """Conversations A & B share one singleton watcher; switching B -> A compacts both and exits."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid_a = "aaaa1111-1111-1111-1111-111111111111"
            cid_b = "bbbb2222-2222-2222-2222-222222222222"
            app_dir, art_a = create_mock_env(
                tmp, cid_a, 10_000, 290_000, title="Tab Alpha Refactor", gen_idx=4
            )
            _, art_b = create_mock_env(
                tmp, cid_b, 12_000, 300_000, title="Tab Beta Benchmark", gen_idx=7
            )
            cfg = dict(
                ac.DEFAULT_CONFIG,
                minCallsSinceCompact=0,
                backgroundQueue=True,
                backgroundWaitSeconds=1800,
                settleDelaySeconds=1.5,
                focusPollSeconds=2.0,
                desktopToast=True,
            )
            launched: list[dict] = []
            qpath = ac.queue_file_path(app_dir)
            bg_lock = ac.bg_watcher_lock_path(qpath)

            payload_a = {
                "conversationId": cid_a,
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
                "continuationActive": False,
                "artifactDirectoryPath": str(art_a),
                "lastUserInput": "Continue Alpha",
            }
            payload_b = {
                "conversationId": cid_b,
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
                "continuationActive": False,
                "artifactDirectoryPath": str(art_b),
                "lastUserInput": "Continue Beta",
            }

            # 1) Stop A enqueues A and spawns the singleton background watcher ONCE
            ac.evaluate_stop_hook(payload_a, cfg=cfg, app_data_dir=app_dir, now=1000.0, launcher=launched.append)
            self.assertEqual(len(launched), 1)
            self.assertEqual(launched[0]["mode"], "watch_queue")
            self.assertEqual(launched[0]["queuePath"], str(qpath))
            self.assertEqual(launched[0]["lockPath"], str(bg_lock))
            st_a = ac.load_state(art_a / "scratch" / ".auto_compact_state.json")[cid_a]
            self.assertEqual(st_a["queuedAt"], 1000.0)
            self.assertEqual(st_a["lastTriggerAttemptAt"], 1000.0)

            # Simulate watcher now holding active singleton lock
            bg_lock.write_text(json.dumps({"pid": os.getpid(), "startedAt": 1000.0}), encoding="utf-8")

            # 2) Stop B enqueues B into the same queue without spawning a duplicate watcher
            with mock.patch.object(ac, "is_pid_alive", return_value=True):
                ac.evaluate_stop_hook(payload_b, cfg=cfg, app_data_dir=app_dir, now=1005.0, launcher=launched.append)
            self.assertEqual(len(launched), 1)
            queued = ac.load_queue(qpath)
            self.assertEqual(set(queued.keys()), {cid_a, cid_b})

            # Remove simulated lock so run_queue_watcher acquires it cleanly
            bg_lock.unlink()

            # 3) Run shared watcher across ticks:
            #    t=1010: Chrome foreground -> neither matches
            #    t=1012: Tab Beta foreground, user_active soft gate -> B stays queued
            #    t=1035: Tab Beta foreground -> triggers B (and refreshes lock heartbeat >20s!), A remains queued
            #    t=1037: Tab Alpha foreground -> triggers A, queue becomes empty, watcher exits cleanly!
            wall = [1010.0]
            sleeps: list[float] = []
            probes = iter([
                ("chrome.exe", "GitHub Pull Requests"),
                ("antigravity.exe", "Tab Beta Benchmark - Antigravity"),
                ("antigravity.exe", "Tab Beta Benchmark - Antigravity"),
                ("antigravity.exe", "Tab Alpha Refactor - Antigravity"),
            ])
            gate_calls: list[str] = []
            gate_results = iter([
                (False, "user_active"),
                (True, "triggered"),
                (True, "triggered"),
            ])
            toasts: list[tuple[str, str]] = []

            def fake_sleep(dt: float) -> None:
                sleeps.append(dt)
                # Jump >20s on second sleep to verify heartbeat refresh
                wall[0] += 23.0 if len(sleeps) == 2 else dt

            def fake_gate(job: dict) -> tuple[bool, str]:
                gate_calls.append(job["conversationId"])
                return next(gate_results)

            outcomes = tw.run_queue_watcher(
                qpath,
                bg_lock,
                clock=lambda: wall[0],
                now_wall=lambda: wall[0],
                sleeper=fake_sleep,
                foreground_probe=lambda: next(probes),
                gate_runner=fake_gate,
                toast_sender=lambda t, b: toasts.append((t, b)) or True,
                lock_enabled=True,
                pid_checker=lambda _pid: True,
            )

            self.assertEqual(outcomes, {cid_b: "triggered", cid_a: "triggered"})
            self.assertEqual(gate_calls, [cid_b, cid_b, cid_a])
            self.assertEqual(ac.load_queue(qpath), {})
            self.assertFalse(bg_lock.exists())
            # Routine /compact triggers must not spam OS desktop toasts
            self.assertEqual(toasts, [])

            st_a_final = ac.load_state(art_a / "scratch" / ".auto_compact_state.json")[cid_a]
            st_b_final = ac.load_state(art_b / "scratch" / ".auto_compact_state.json")[cid_b]
            self.assertTrue(st_a_final["triggeredInCycle"])
            self.assertEqual(st_a_final["lastOutcome"], "triggered")
            self.assertTrue(st_b_final["triggeredInCycle"])
            self.assertEqual(st_b_final["lastOutcome"], "triggered")

    def test_background_queue_pruning_on_db_change_manual_compact_and_expiry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid_db = "1111aaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
            cid_pre = "2222bbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
            cid_exp = "3333cccc-cccc-cccc-cccc-cccccccccccc"

            app_dir, art_db = create_mock_env(tmp, cid_db, 10_000, 290_000, title="DB Changed Tab", gen_idx=5)
            _, art_pre = create_mock_env(tmp, cid_pre, 10_000, 290_000, title="Manual Compact Tab", gen_idx=5)
            _, art_exp = create_mock_env(tmp, cid_exp, 10_000, 290_000, title="Expiring Tab", gen_idx=5)

            qpath = ac.queue_file_path(app_dir)
            bg_lock = ac.bg_watcher_lock_path(qpath)

            for cid, art, title, exp in (
                (cid_db, art_db, "DB Changed Tab", 2000.0),
                (cid_pre, art_pre, "Manual Compact Tab", 2000.0),
                (cid_exp, art_exp, "Expiring Tab", 1005.0),
            ):
                ac.enqueue_background_job(
                    qpath,
                    {
                        "conversationId": cid,
                        "appDataDir": str(app_dir),
                        "statePath": str(art / "scratch" / ".auto_compact_state.json"),
                        "expectedTitle": title,
                        "expectedGenIdx": 5,
                        "expectedCompactions": 0,
                        "totalInput": 300_000,
                        "ctxCap": 512_000,
                        "pct": 58.6,
                        "cfg": {"settleDelaySeconds": 0.0, "focusPollSeconds": 2.0},
                    },
                    expires_at=exp,
                    now=1000.0,
                )

            # 1) PreInvocation (/compact or new prompt) immediately removes cid_pre from queue
            ac.evaluate_pre_hook(
                {
                    "conversationId": cid_pre,
                    "invocationNum": 0,
                    "artifactDirectoryPath": str(art_pre),
                    "lastUserInput": "/compact next step",
                },
                cfg=dict(ac.DEFAULT_CONFIG),
                app_data_dir=app_dir,
            )
            self.assertNotIn(cid_pre, ac.load_queue(qpath))

            # Also verify a normal new user message removes a queued conversation even with no prior state
            ac.enqueue_background_job(
                qpath,
                {"conversationId": cid_pre, "expectedTitle": "Manual Compact Tab"},
                expires_at=2000.0,
                now=1000.0,
            )
            ac.evaluate_pre_hook(
                {
                    "conversationId": cid_pre,
                    "invocationNum": 0,
                    "artifactDirectoryPath": str(art_pre),
                    "lastUserInput": "Please run tests instead",
                },
                cfg=dict(ac.DEFAULT_CONFIG),
                app_data_dir=app_dir,
            )
            self.assertNotIn(cid_pre, ac.load_queue(qpath))

            # 2) Live SQLite DB advances for cid_db -> watcher silently prunes without false skip notice
            create_mock_env(tmp, cid_db, 5_000, 40_000, compactions=1, title="DB Changed Tab", gen_idx=6)

            # 3) Watcher runs: prunes cid_db (db_changed), sees different_tab for cid_exp, then expires cid_exp
            wall = [1002.0]

            def fake_sleep(dt: float) -> None:
                wall[0] += 4.0  # advances past expiresAt=1005.0

            outcomes = tw.run_queue_watcher(
                qpath,
                bg_lock,
                clock=lambda: wall[0],
                now_wall=lambda: wall[0],
                sleeper=fake_sleep,
                foreground_probe=lambda: ("antigravity.exe", "Some Other Tab - Antigravity"),
                gate_runner=lambda _j: (True, "triggered"),
                lock_enabled=True,
                pid_checker=lambda _pid: True,
            )

            self.assertEqual(outcomes, {cid_db: "db_changed", cid_exp: "different_tab"})
            st_db = ac.load_state(art_db / "scratch" / ".auto_compact_state.json")[cid_db]
            self.assertIsNone(st_db["pendingSkipNotice"])
            st_exp = ac.load_state(art_exp / "scratch" / ".auto_compact_state.json")[cid_exp]
            self.assertEqual(st_exp["pendingSkipNotice"]["skipReason"], "different_tab")
            self.assertEqual(ac.load_queue(qpath), {})
            self.assertFalse(bg_lock.exists())

    def test_background_queue_disabled_falls_back_to_v12_single_job_mode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "5555eeee-eeee-eeee-eeee-eeeeeeeeeeee"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 290_000, gen_idx=3)
            cfg = dict(ac.DEFAULT_CONFIG, backgroundQueue=False, minCallsSinceCompact=0)
            launched: list[dict] = []
            stop_payload = {
                "conversationId": cid,
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
                "continuationActive": False,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "Done",
            }
            ac.evaluate_stop_hook(stop_payload, cfg=cfg, app_data_dir=app_dir, now=1000.0, launcher=launched.append)
            self.assertEqual(len(launched), 1)
            self.assertNotIn("mode", launched[0])
            self.assertEqual(launched[0]["conversationId"], cid)
            self.assertFalse(ac.queue_file_path(app_dir).exists())

    def test_notice_styles_all_four_modes_and_desktop_toast(self) -> None:
        self.assertEqual(ac.render_progress_bar(0.0), "▱▱▱▱▱▱▱▱▱▱")
        self.assertEqual(ac.render_progress_bar(50.0), "▰▰▰▰▰▱▱▱▱▱")
        self.assertEqual(ac.render_progress_bar(57.0), "▰▰▰▰▰▰▱▱▱▱")
        self.assertEqual(ac.render_progress_bar(100.0), "▰▰▰▰▰▰▰▰▰▰")

        skip_info = {
            "skipReason": "different_tab",
            "totalInput": 290_000,
            "ctxCap": 512_000,
            "pct": 56.6,
            "compactionCount": 1,
        }
        handoff_info = {
            "totalInput": 300_000,
            "ctxCap": 512_000,
            "pct": 58.6,
            "compactionCount": 4,
        }

        # 1) card style (native GFM alert callout + hard line break + 10-segment bar)
        card_skip_zh = ac._build_pre_notice("skip", skip_info, "zh", style="card")
        self.assertTrue(card_skip_zh.startswith("> [!NOTE]\n> **Auto-Compact · 安全闸门已拦截**"))
        self.assertIn("`▰▰▰▰▰▰▱▱▱▱` **57%** (`290.0k / 512k`)", card_skip_zh)
        self.assertIn("  \n> 如需压缩请直接输入 `/compact <下一步>`", card_skip_zh)

        card_skip_en = ac._build_pre_notice("skip", skip_info, "en", style="card")
        self.assertTrue(card_skip_en.startswith("> [!NOTE]\n> **Auto-Compact · Safety Gate Held**"))
        self.assertIn("  \n> Run `/compact <next-step>` manually", card_skip_en)

        card_handoff_zh = ac._build_pre_notice("handoff_limit", handoff_info, "zh", style="card")
        self.assertTrue(card_handoff_zh.startswith("> [!IMPORTANT]\n> **Auto-Compact · 已暂停自动压缩**"))
        self.assertIn("已压 `4` 次  \n> 已达 `4` 次自动压缩上限", card_handoff_zh)

        card_handoff_en = ac._build_pre_notice("handoff_limit", handoff_info, "en", style="card")
        self.assertTrue(card_handoff_en.startswith("> [!IMPORTANT]\n> **Auto-Compact · Auto-Compact Paused**"))
        self.assertIn("4-compaction limit", card_handoff_en)

        # 2) compact style (1-line blockquote pill)
        for notice_type, info in (("skip", skip_info), ("handoff_limit", handoff_info)):
            for lang in ("zh", "en"):
                pill = ac._build_pre_notice(notice_type, info, lang, style="compact")
                self.assertNotIn("\n", pill)
                self.assertTrue(pill.startswith("> "))
                self.assertIn("▰", pill)

        # 3) detailed style (classic multi-line format)
        det_skip_zh = ac._build_pre_notice("skip", skip_info, "zh", style="detailed")
        self.assertIn("**[Auto-Compact] 上轮未自动压缩", det_skip_zh)
        det_handoff_en = ac._build_pre_notice("handoff_limit", handoff_info, "en", style="detailed")
        self.assertIn("**[Auto-Compact] Auto-compact paused at your 4-compaction limit**", det_handoff_en)

        # 4) off style returns empty string & evaluate_pre_hook returns {} while STILL firing desktopToast
        self.assertEqual(ac._build_pre_notice("skip", skip_info, "zh", style="off"), "")
        self.assertEqual(ac._build_pre_notice("handoff_limit", handoff_info, "en", style="off"), "")

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "6666ffff-ffff-ffff-ffff-ffffffffffff"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 290_000, compactions=1)
            st_path = art_dir / "scratch" / ".auto_compact_state.json"
            tw.record_outcome(
                {
                    "conversationId": cid,
                    "statePath": str(st_path),
                    "totalInput": 300_000,
                    "ctxCap": 512_000,
                    "pct": 58.6,
                    "expectedCompactions": 1,
                },
                False,
                "not_foreground",
            )
            pre_payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "Check status",
            }
            toasts: list[tuple[str, str]] = []
            res_off = ac.evaluate_pre_hook(
                pre_payload,
                cfg=dict(ac.DEFAULT_CONFIG, noticeStyle="off", desktopToast=True),
                app_data_dir=app_dir,
                toast_sender=lambda t, b: toasts.append((t, b)) or True,
            )
            self.assertEqual(res_off, {})
            # Routine safety-gate skip stays quiet on OS desktop toasts
            self.assertEqual(toasts, [])

            # Critical handoff_limit with noticeStyle="off" + desktopToast=True DOES fire OS toast
            ac.save_state(
                st_path,
                {cid: {"handoffLimitReached": True, "handoffNotified": False, "compactionCount": 4}},
            )
            res_handoff_off = ac.evaluate_pre_hook(
                dict(pre_payload, lastUserInput="继续工作"),
                cfg=dict(ac.DEFAULT_CONFIG, noticeStyle="off", desktopToast=True),
                app_data_dir=app_dir,
                toast_sender=lambda t, b: toasts.append((t, b)) or True,
            )
            self.assertEqual(res_handoff_off, {})
            self.assertEqual(len(toasts), 1)
            self.assertIn("已暂停自动压缩", toasts[0][0])

    def test_v13_env_vars_and_queue_path_override(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            custom_q = Path(td) / "custom_queue.json"
            with mock.patch.dict(
                os.environ,
                {
                    "AUTO_COMPACT_BACKGROUND_QUEUE": "false",
                    "AUTO_COMPACT_BACKGROUND_WAIT_SEC": "999999",
                    "AUTO_COMPACT_NOTICE_STYLE": "detailed",
                    "AUTO_COMPACT_DESKTOP_TOAST": "true",
                    "AUTO_COMPACT_QUEUE_PATH": str(custom_q),
                },
            ):
                cfg = ac.load_config(plugin_root=ROOT, user_cfg_file=Path(td) / "none.json")
                self.assertFalse(cfg["backgroundQueue"])
                self.assertEqual(cfg["backgroundWaitSeconds"], 86400)
                self.assertEqual(cfg["noticeStyle"], "detailed")
                self.assertTrue(cfg["desktopToast"])
                self.assertEqual(ac.queue_file_path(Path(td) / "unused"), custom_q)

    def test_recent_conversations_titles_live_metrics_and_queue_title_backfill(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid_live = "5910489e-3ece-4a14-8eb7-07e04787f75a"
            cid_state_only = "2618f30e-1640-4444-8888-111111111111"
            cid_queued = "7a8e0ece-8bb0-4444-8888-222222222222"

            app_dir, art_live = create_mock_env(
                tmp,
                cid_live,
                uncached=10_000,
                cached=85_200,
                compactions=2,
                title="Antigravity MCP Settings UI Handoff",
                model_name="Gemini Neon (High)",
            )
            # Also register queued conversation title in conversation_summaries.db
            scon = sqlite3.connect(app_dir / "conversation_summaries.db")
            scon.execute(
                "INSERT OR REPLACE INTO conversation_summaries VALUES (?, ?, ?)",
                (cid_queued, "GridJev 交接文档处理与归档", 0),
            )
            scon.commit()
            scon.close()

            # Write state for cid_live (stale lastPct=60.0 should be superseded by live pct=18.6)
            live_scratch = art_live / "scratch"
            live_scratch.mkdir(parents=True, exist_ok=True)
            ac.save_state(
                live_scratch / ".auto_compact_state.json",
                {
                    cid_live: {
                        "lastPct": 60.0,
                        "compactionCount": 1,
                        "lastOutcome": "triggered",
                        "lastOutcomeAt": 3000,
                        "triggeredInCycle": True,
                        "handoffLimitReached": True,
                    }
                },
            )
            # Duplicate older entry in another scratch dir to verify deduplication keeps newest
            dup_scratch = app_dir / "brain" / "dup-dir" / "scratch"
            dup_scratch.mkdir(parents=True, exist_ok=True)
            ac.save_state(
                dup_scratch / ".auto_compact_state.json",
                {
                    cid_live: {
                        "lastPct": 10.0,
                        "compactionCount": 0,
                        "lastOutcome": "older",
                        "lastOutcomeAt": 1000,
                    },
                    cid_state_only: {
                        "lastPct": 56.0,
                        "compactionCount": 4,
                        "lastOutcome": "skipped:user_active",
                        "lastOutcomeAt": 2000,
                        "handoffLimitReached": False,
                    },
                },
            )
            os.utime(dup_scratch / ".auto_compact_state.json", (1000, 1000))

            # Enqueue cid_queued with blank expectedTitle so doctor backfills from conversation_summaries.db
            qpath = ac.queue_file_path(app_dir)
            ac.enqueue_background_job(
                qpath,
                {"conversationId": cid_queued, "expectedTitle": "", "pct": 58.5},
                expires_at=time.time() + 600.0,
            )

            report = ac.run_doctor(
                workspace_dir=tmp,
                plugin_root=ROOT,
                user_cfg_file=tmp / "missing-user.json",
                app_data_dir=app_dir,
                live_probe=False,
            )
            recent = report["recentConversations"]
            self.assertEqual(len(recent), 2)
            by_prefix = {item["cidPrefix"]: item for item in recent}

            rec_live = by_prefix[cid_live[:12]]
            self.assertEqual(rec_live["title"], "Antigravity MCP Settings UI Handoff")
            self.assertAlmostEqual(rec_live["pct"], 18.6, places=1)
            self.assertEqual(rec_live["lastPct"], 60.0)
            self.assertEqual(rec_live["totalInput"], 95_200)
            self.assertEqual(rec_live["ctxCap"], 512_000)
            self.assertEqual(rec_live["modelName"], "Gemini Neon (High)")
            self.assertEqual(rec_live["compactionCount"], 2)
            self.assertEqual(rec_live["lastOutcome"], "triggered")
            self.assertTrue(rec_live["handoffLimitReached"])

            rec_state = by_prefix[cid_state_only[:12]]
            self.assertEqual(rec_state["title"], "")
            self.assertEqual(rec_state["pct"], 56.0)
            self.assertEqual(rec_state["lastPct"], 56.0)
            self.assertIsNone(rec_state["totalInput"])
            self.assertIsNone(rec_state["ctxCap"])
            self.assertEqual(rec_state["modelName"], "")
            self.assertEqual(rec_state["compactionCount"], 4)

            queued_list = report["backgroundQueueStatus"]["queuedConversations"]
            self.assertEqual(len(queued_list), 1)
            self.assertEqual(queued_list[0]["title"], "GridJev 交接文档处理与归档")

    def test_account_switch_detection_and_year_rollover(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            log_path = Path(td) / "language_server.log"
            # Missing log -> None
            self.assertIsNone(ac.detect_latest_account_switch(log_path=log_path))

            # Log with > 64KB filler before a Dec 31 switch, read on Jan 1 next year
            import datetime

            filler = ("I1230 10:00:00.000000 100 server.go:1] noise line\n" * 1600)
            entry_old = "I1231 23:55:10.123456 200 login_session.go:431] [auth-login] attempt=5 done account_kind=consumer\n"
            entry_new = "I1231 23:59:30.500000 201 login_session.go:431] [auth-login] attempt=6 done account_kind=consumer\n"
            log_path.write_text(entry_old + filler + entry_new, encoding="utf-8")
            jan1_ts = datetime.datetime(2027, 1, 1, 0, 2, 0).timestamp()
            os.utime(log_path, (jan1_ts, jan1_ts))

            sw = ac.detect_latest_account_switch(log_path=log_path, now=jan1_ts)
            self.assertIsNotNone(sw)
            self.assertEqual(sw["attempt"], 6)
            expected_ts = datetime.datetime(2026, 12, 31, 23, 59, 30, 500000).timestamp()
            self.assertAlmostEqual(sw["timestamp"], expected_ts, places=2)

    def test_account_switch_cold_read_tiered_guard_and_one_shot_bypass(self) -> None:
        import datetime

        def _pb_step_meta(epoch_sec: int, with_usage: bool = True) -> bytes:
            ts_blob = _pb_varint(1, epoch_sec) + _pb_varint(2, 0)
            out = _pb_bytes(1, ts_blob) + _pb_bytes(7, ts_blob)
            if with_usage:
                u_blob = _pb_varint(2, 2000) + _pb_varint(5, 80000)
                out += _pb_bytes(9, u_blob)
            return out

        def _setup_conv(
            tmp: Path,
            cid: str,
            total_in: int,
            last_llm_sec: int,
            compactions: int = 0,
            nesting_depth: int = 0,
            newer_user_step_sec: int | None = None,
        ) -> tuple[Path, Path]:
            app_dir, art_dir = create_mock_env(
                tmp,
                cid,
                uncached=total_in,
                cached=0,
                compactions=0,
                nesting_depth=nesting_depth,
            )
            cdb = app_dir / "conversations" / f"{cid}.db"
            con = sqlite3.connect(cdb)
            con.execute("DROP TABLE steps")
            con.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, metadata BLOB)")
            idx = 0
            for _ in range(compactions):
                con.execute("INSERT INTO steps VALUES (?, ?, ?)", (idx, ac.COMPACTION_STEP_TYPE, None))
                idx += 1
            con.execute("INSERT INTO steps VALUES (?, ?, ?)", (idx, 15, _pb_step_meta(last_llm_sec, with_usage=True)))
            idx += 1
            if newer_user_step_sec is not None:
                # Simulates Antigravity inserting the brand-new user message step right before PreInvocation
                con.execute(
                    "INSERT INTO steps VALUES (?, ?, ?)",
                    (idx, 1, _pb_step_meta(newer_user_step_sec, with_usage=False)),
                )
            con.commit()
            con.close()
            return app_dir, art_dir

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            log_path = tmp / "language_server.log"
            sw_dt = datetime.datetime(2026, 12, 29, 13, 58, 59, 500000)
            sw_ts = sw_dt.timestamp()
            log_path.write_text(
                "I1229 13:58:59.500000 3810559 login_session.go:431] [auth-login] attempt=26 done account_kind=consumer\n",
                encoding="utf-8",
            )
            now_ts = sw_ts + 25.0
            before_sw = int(sw_ts - 60)
            after_sw_user_step = int(sw_ts + 20)

            # 1. Low context (94k < 40%) in default 'guard' mode -> allow + 0-token advisory card, even with NO prior state
            app_dir, art_low = _setup_conv(
                tmp, "cid-low", 94_000, before_sw, newer_user_step_sec=after_sw_user_step
            )
            toasts: list[tuple[str, str]] = []
            cfg_guard = dict(ac.DEFAULT_CONFIG, desktopToast=True, accountSwitchGuard="guard", accountSwitchThreshold="40%")
            payload_low = {
                "invocationNum": 0,
                "conversationId": "cid-low",
                "artifactDirectoryPath": str(art_low),
                "lastUserInput": "继续",
            }
            res_low = ac.evaluate_pre_hook(
                payload_low,
                cfg=cfg_guard,
                app_data_dir=app_dir,
                now=now_ts,
                toast_sender=lambda t, b: (toasts.append((t, b)) or True),
                ls_log_path=log_path,
            )
            self.assertNotIn("terminationBehavior", res_low)
            self.assertEqual(len(res_low.get("injectSteps", [])), 1)
            sm_low = res_low["injectSteps"][0]["systemMessage"]
            self.assertEqual(sm_low["systemMessage"], "")
            self.assertIn("已直接放行", sm_low["metadata"]["user_markdown"])
            # Account-switch advisory stays inline in chat and does not spam OS desktop toasts
            self.assertEqual(toasts, [])
            # Second call for same switch does not re-notify
            self.assertEqual(
                ac.evaluate_pre_hook(payload_low, cfg=cfg_guard, app_data_dir=app_dir, now=now_ts + 5, ls_log_path=log_path),
                {},
            )

            # 2. High context (220k >= 40%) in 'guard' mode -> soft-blocks ONCE, second send passes through
            _, art_high = _setup_conv(
                tmp, "cid-high", 220_000, before_sw, newer_user_step_sec=after_sw_user_step
            )
            payload_high = {
                "invocationNum": 0,
                "conversationId": "cid-high",
                "artifactDirectoryPath": str(art_high),
                "lastUserInput": "继续",
            }
            noop_toast = lambda t, b: True
            res_block = ac.evaluate_pre_hook(
                payload_high, cfg=cfg_guard, app_data_dir=app_dir, now=now_ts, toast_sender=noop_toast, ls_log_path=log_path, launcher=lambda _job: True
            )
            self.assertEqual(res_block.get("terminationBehavior"), "terminate")
            self.assertIn("已拦下切号冷读确认", res_block["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"])
            # One-shot bypass: resending immediately proceeds without block
            res_retry = ac.evaluate_pre_hook(
                payload_high, cfg=cfg_guard, app_data_dir=app_dir, now=now_ts + 3, toast_sender=noop_toast, ls_log_path=log_path
            )
            self.assertEqual(res_retry, {})

            # 3. Handoff limit at low context (90k < 40% guard) -> non-blocking low-tier advice
            _, art_ho = _setup_conv(tmp, "cid-handoff", 90_000, before_sw, compactions=4)
            res_ho = ac.evaluate_pre_hook(
                {
                    "invocationNum": 0,
                    "conversationId": "cid-handoff",
                    "artifactDirectoryPath": str(art_ho),
                    "lastUserInput": "continue please",
                },
                cfg=cfg_guard,
                app_data_dir=app_dir,
                now=now_ts,
                toast_sender=noop_toast,
                ls_log_path=log_path,
            )
            self.assertNotIn("terminationBehavior", res_ho)
            self.assertIn("Proceeding", res_ho["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"])

            # 3b. Handoff limit at high context (>= guard) -> soft-blocks with handoff warning
            _, art_ho_hi = _setup_conv(tmp, "cid-handoff-hi", 250_000, before_sw, compactions=4)
            res_ho_hi = ac.evaluate_pre_hook(
                {
                    "invocationNum": 0,
                    "conversationId": "cid-handoff-hi",
                    "artifactDirectoryPath": str(art_ho_hi),
                    "lastUserInput": "continue please",
                },
                cfg=cfg_guard,
                app_data_dir=app_dir,
                now=now_ts,
                toast_sender=noop_toast,
                ls_log_path=log_path,
            )
            self.assertEqual(res_ho_hi.get("terminationBehavior"), "terminate")
            self.assertIn(
                "Blocked High-Cost Cold Read",
                res_ho_hi["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"],
            )

            # 4. noticeStyle == 'off' still emits errorMessage when blocking (never silent terminate)
            _, art_silent = _setup_conv(tmp, "cid-silent", 250_000, before_sw)
            cfg_silent = dict(cfg_guard, noticeStyle="off")
            res_silent = ac.evaluate_pre_hook(
                {
                    "invocationNum": 0,
                    "conversationId": "cid-silent",
                    "artifactDirectoryPath": str(art_silent),
                    "lastUserInput": "继续",
                },
                cfg=cfg_silent,
                app_data_dir=app_dir,
                now=now_ts,
                toast_sender=noop_toast,
                ls_log_path=log_path,
                launcher=lambda _job: True,
            )
            self.assertEqual(res_silent.get("terminationBehavior"), "terminate")
            self.assertIn("errorMessage", res_silent["injectSteps"][0])

            # 5. 'advise' mode on high context -> never blocks, emits advisory card
            _, art_adv = _setup_conv(tmp, "cid-adv", 310_000, before_sw)
            cfg_adv = dict(cfg_guard, accountSwitchGuard="advise")
            res_adv = ac.evaluate_pre_hook(
                {
                    "invocationNum": 0,
                    "conversationId": "cid-adv",
                    "artifactDirectoryPath": str(art_adv),
                    "lastUserInput": "继续",
                },
                cfg=cfg_adv,
                app_data_dir=app_dir,
                now=now_ts,
                toast_sender=noop_toast,
                ls_log_path=log_path,
            )
            self.assertNotIn("terminationBehavior", res_adv)
            self.assertIn("高成本冷读", res_adv["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"])

            # 6. Manual /compact is NEVER blocked and marks switch handled
            _, art_mc = _setup_conv(tmp, "cid-mc", 300_000, before_sw)
            self.assertEqual(
                ac.evaluate_pre_hook(
                    {
                        "invocationNum": 0,
                        "conversationId": "cid-mc",
                        "artifactDirectoryPath": str(art_mc),
                        "lastUserInput": "/compact next step",
                    },
                    cfg=cfg_guard,
                    app_data_dir=app_dir,
                    now=now_ts,
                    ls_log_path=log_path,
                ),
                {},
            )
            self.assertEqual(
                ac.evaluate_pre_hook(
                    {
                        "invocationNum": 0,
                        "conversationId": "cid-mc",
                        "artifactDirectoryPath": str(art_mc),
                        "lastUserInput": "继续",
                    },
                    cfg=cfg_guard,
                    app_data_dir=app_dir,
                    now=now_ts + 5,
                    ls_log_path=log_path,
                ),
                {},
            )

            # 7. Subagent, 'off' mode, and already-warm conversation (last_llm >= sw_ts) -> no-op
            _, art_sub = _setup_conv(tmp, "cid-sub", 300_000, before_sw, nesting_depth=1)
            self.assertEqual(
                ac.evaluate_pre_hook(
                    {"invocationNum": 0, "conversationId": "cid-sub", "artifactDirectoryPath": str(art_sub), "lastUserInput": "go"},
                    cfg=cfg_guard,
                    app_data_dir=app_dir,
                    now=now_ts,
                    ls_log_path=log_path,
                ),
                {},
            )
            _, art_off = _setup_conv(tmp, "cid-off", 300_000, before_sw)
            self.assertEqual(
                ac.evaluate_pre_hook(
                    {"invocationNum": 0, "conversationId": "cid-off", "artifactDirectoryPath": str(art_off), "lastUserInput": "go"},
                    cfg=dict(cfg_guard, accountSwitchGuard="off"),
                    app_data_dir=app_dir,
                    now=now_ts,
                    ls_log_path=log_path,
                ),
                {},
            )
            _, art_warm = _setup_conv(tmp, "cid-warm", 300_000, int(sw_ts + 10))
            self.assertEqual(
                ac.evaluate_pre_hook(
                    {"invocationNum": 0, "conversationId": "cid-warm", "artifactDirectoryPath": str(art_warm), "lastUserInput": "go"},
                    cfg=cfg_guard,
                    app_data_dir=app_dir,
                    now=now_ts,
                    ls_log_path=log_path,
                ),
                {},
            )

            # 8. CLI --set / --doctor roundtrip for accountSwitchGuard & accountSwitchThreshold
            ufile = tmp / "user-sw.json"
            self.assertEqual(
                ac.run_cli_config(
                    ["--set", "accountSwitchGuard=advise", "--set", "accountSwitchThreshold=35%"],
                    user_cfg_file=ufile,
                ),
                0,
            )
            self.assertEqual(
                ac.run_cli_config(["--set", "accountSwitchGuard=invalid"], user_cfg_file=ufile),
                2,
            )
            with mock.patch.dict(os.environ, {"AUTO_COMPACT_LS_LOG_PATH": str(log_path)}):
                doc = ac.run_doctor(
                    workspace_dir=tmp,
                    plugin_root=ROOT,
                    user_cfg_file=ufile,
                    app_data_dir=app_dir,
                    live_probe=False,
                )
            sw_stat = doc["accountSwitchStatus"]
            self.assertEqual(sw_stat["guardMode"], "advise")
            self.assertEqual(sw_stat["threshold"], "35%")
            self.assertTrue(sw_stat["logFound"])
            self.assertEqual(sw_stat["lastSwitchAttempt"], 26)

    def test_title_matching_short_titles_and_truncated_antigravity_suffix(self) -> None:
        self.assertEqual(tw._norm_title("Trainer - GridJev - Antig..."), "trainer - gridjev")
        self.assertEqual(tw._norm_title("Refactor auth middleware - Antigravity"), "refactor auth middleware")
        self.assertEqual(tw._norm_title("  My   Chat — Antig  "), "my chat")
        self.assertTrue(tw.titles_match("Trainer - GridJev - Antig...", "Trainer"))
        self.assertTrue(tw.titles_match("测试 - GridJev - Antig...", "测试"))
        self.assertTrue(tw.titles_match("Bug修复 - GridJev - Ant...", "Bug修复"))
        self.assertTrue(tw.titles_match("Short - Workspace - Antigravity", "Short"))
        self.assertTrue(tw.titles_match("Short — Workspace", "Short"))
        self.assertTrue(tw.titles_match("Short | Workspace", "Short"))
        self.assertFalse(tw.titles_match("Trainer - GridJev - Antig...", "Train"))
        self.assertFalse(tw.titles_match("Trainer - GridJev - Antig...", "Trainer GridJev"))

    def test_account_switch_threshold_model_override_resolution(self) -> None:
        cfg = dict(ac.DEFAULT_CONFIG, thresholdsByModel={"gemini": {"accountSwitchThreshold": "30%"}})
        eff = ac.resolve_effective_config_for_model(cfg, "Gemini 3 Neon (High)")
        self.assertEqual(eff["accountSwitchThreshold"], "30%")
        self.assertEqual(eff["trigger"], "55%")
        self.assertEqual(
            ac.resolve_effective_config_for_model(cfg, "Claude Sonnet")["accountSwitchThreshold"],
            "40%",
        )

    def test_account_switch_tail_window_restart_cache_and_isolation(self) -> None:
        import datetime

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            log_path = tmp / "language_server.log"
            sw_dt = datetime.datetime(2026, 12, 29, 12, 0, 0, 500000)
            sw_ts = sw_dt.timestamp()
            entry = "I1229 12:00:00.500000 100 login_session.go:431] [auth-login] attempt=9 done\n"
            filler_line = "I1229 12:00:01.000000 101 server.go:1] noise " + ("x" * 220) + "\n"
            log_path.write_text(entry + filler_line * 1500, encoding="utf-8")
            self.assertGreater(log_path.stat().st_size, 262_144)
            now_ts = sw_ts + 10.0
            sw = ac.detect_latest_account_switch(log_path=log_path, now=now_ts)
            self.assertIsNotNone(sw)
            self.assertEqual(sw["attempt"], 9)
            self.assertAlmostEqual(sw["timestamp"], sw_ts, places=2)

            cache = tmp / "cache.json"
            sw_write = ac.detect_latest_account_switch(log_path=log_path, now=now_ts, cache_path=cache)
            self.assertEqual(sw_write["attempt"], 9)
            self.assertTrue(cache.is_file())
            cached_payload = json.loads(cache.read_text(encoding="utf-8"))
            self.assertEqual(cached_payload["attempt"], 9)
            self.assertEqual(cached_payload["logPath"], str(log_path))
            self.assertAlmostEqual(cached_payload["timestamp"], sw_ts, places=2)
            self.assertEqual(cached_payload["recordedAt"], now_ts)

            missing = tmp / "missing.log"
            empty = tmp / "empty.log"
            empty.write_text("", encoding="utf-8")
            rotated = tmp / "rotated.log"
            rotated.write_text("I1229 12:00:02.000000 1 server.go:1] rotated\n", encoding="utf-8")
            for target, label in ((missing, "missing"), (empty, "empty"), (rotated, "no-match")):
                with self.subTest(target=label):
                    cached = ac.detect_latest_account_switch(
                        log_path=target, now=now_ts + 60.0, cache_path=cache
                    )
                    self.assertIsNotNone(cached)
                    self.assertTrue(cached["fromCache"])
                    self.assertEqual(cached["attempt"], 9)
                    self.assertAlmostEqual(cached["timestamp"], sw_ts, places=2)

            self.assertIsNone(
                ac.detect_latest_account_switch(
                    log_path=rotated, now=sw_ts + 259_201.0, cache_path=cache
                )
            )
            skew_ok = ac.detect_latest_account_switch(
                log_path=rotated, now=sw_ts - 3600.0, cache_path=cache
            )
            self.assertIsNotNone(skew_ok)
            self.assertTrue(skew_ok["fromCache"])
            self.assertIsNone(
                ac.detect_latest_account_switch(
                    log_path=rotated, now=sw_ts - 90_000.0, cache_path=cache
                )
            )

            fake_home = tmp / "home"
            fake_home.mkdir()
            with mock.patch.object(Path, "home", return_value=fake_home):
                got = ac.detect_latest_account_switch(log_path=log_path, now=now_ts)
                self.assertEqual(got["attempt"], 9)
                self.assertFalse(
                    (fake_home / ".gemini" / "antigravity" / ".agy_last_account_switch.json").exists()
                )

            default_cache = fake_home / ".gemini" / "antigravity" / ".agy_last_account_switch.json"
            default_cache.parent.mkdir(parents=True)
            default_cache.write_text(
                json.dumps(
                    {"timestamp": sw_ts, "attempt": 12, "logPath": str(missing), "recordedAt": now_ts}
                ),
                encoding="utf-8",
            )
            with mock.patch.object(Path, "home", return_value=fake_home), mock.patch.object(
                ac, "language_server_log_path", return_value=missing
            ):
                fallback = ac.detect_latest_account_switch(now=now_ts)
            self.assertIsNotNone(fallback)
            self.assertTrue(fallback["fromCache"])
            self.assertEqual(fallback["attempt"], 12)

            app_dir = tmp / "diag_app"
            (app_dir / "brain").mkdir(parents=True)
            with mock.patch.dict(os.environ, {"AUTO_COMPACT_LS_LOG_PATH": ""}), mock.patch.object(
                ac, "language_server_log_path", return_value=log_path
            ):
                report = ac.run_doctor(
                    workspace_dir=tmp,
                    plugin_root=ROOT,
                    user_cfg_file=tmp / "missing-user.json",
                    app_data_dir=app_dir,
                    live_probe=False,
                )
            self.assertEqual(report["accountSwitchStatus"]["lastSwitchAttempt"], 9)
            self.assertFalse((app_dir / ".agy_last_account_switch.json").exists())

    def test_cli_set_validation_threshold_off_and_atomic_write(self) -> None:
        for key in ("trigger", "resetBelow", "accountSwitchThreshold"):
            for raw in ("null", "none", "off", "false", "0", "OFF"):
                with self.subTest(key=key, raw=raw):
                    self.assertEqual(ac._coerce_cli_value(key, raw), "off")
            for raw in ("garbage", "250%", "0%", "-5%"):
                with self.subTest(key=key, raw=raw):
                    with self.assertRaises(ValueError):
                        ac._coerce_cli_value(key, raw)
        self.assertEqual(ac._coerce_cli_value("trigger", "55%"), "55%")
        self.assertEqual(ac._coerce_cli_value("resetBelow", "280k"), "280k")
        self.assertEqual(ac._coerce_cli_value("accountSwitchThreshold", "512000"), "512000")

        for lang in ("auto", "client", "zh", "en"):
            self.assertEqual(ac._coerce_cli_value("language", lang.upper()), lang)
        with self.assertRaises(ValueError):
            ac._coerce_cli_value("language", "fr")

        with self.assertRaises(ValueError):
            ac._coerce_cli_value("commandText", "   ")
        self.assertEqual(ac._coerce_cli_value("commandText", "/compact "), "/compact ")

        for key in ("settleDelaySeconds", "focusPollSeconds", "idleSeconds"):
            self.assertEqual(ac._coerce_cli_value(key, "0"), 0.0)
            self.assertEqual(ac._coerce_cli_value(key, "2.5"), 2.5)
            for raw in ("-0.1", "inf", "-inf", "nan"):
                with self.subTest(key=key, raw=raw):
                    with self.assertRaises(ValueError):
                        ac._coerce_cli_value(key, raw)

        with tempfile.TemporaryDirectory() as td:
            ufile = Path(td) / "user.json"
            self.assertEqual(ac.run_cli_config(["--set"], user_cfg_file=ufile), 2)
            self.assertFalse(ufile.exists())
            self.assertEqual(ac.run_cli_config(["--set", "trigger=50%"], user_cfg_file=ufile), 0)
            before = ufile.read_text(encoding="utf-8")
            self.assertEqual(
                ac.run_cli_config(["--set", "trigger=60%", "--set"], user_cfg_file=ufile), 2
            )
            self.assertEqual(ufile.read_text(encoding="utf-8"), before)

            for argv in (
                ["--set", "trigger=garbage"],
                ["--set", "trigger=250%"],
                ["--set", "accountSwitchThreshold=0%"],
                ["--set", "language=fr"],
                ["--set", "commandText=   "],
                ["--set", "idleSeconds=-1"],
                ["--set", "settleDelaySeconds=nan"],
                ["--set", "focusPollSeconds=inf"],
            ):
                with self.subTest(argv=argv):
                    self.assertEqual(ac.run_cli_config(argv, user_cfg_file=ufile), 2)
            self.assertEqual(ufile.read_text(encoding="utf-8"), before)

            self.assertEqual(
                ac.run_cli_config(
                    [
                        "--set",
                        "trigger=null",
                        "--set",
                        "resetBelow=off",
                        "--set",
                        "accountSwitchThreshold=0",
                    ],
                    user_cfg_file=ufile,
                ),
                0,
            )
            persisted = json.loads(ufile.read_text(encoding="utf-8"))
            self.assertEqual(persisted["trigger"], "off")
            self.assertEqual(persisted["resetBelow"], "off")
            self.assertEqual(persisted["accountSwitchThreshold"], "off")
            self.assertEqual(list(Path(td).glob("*.tmp")), [])

            with mock.patch.object(ac, "_atomic_write_json", wraps=ac._atomic_write_json) as atomic_mock:
                rc = ac.run_cli_config(["--set", "trigger=55%"], user_cfg_file=ufile)
            self.assertEqual(rc, 0)
            self.assertEqual(atomic_mock.call_count, 1)
            self.assertEqual(json.loads(ufile.read_text(encoding="utf-8"))["trigger"], "55%")

    def test_account_switch_claim_protocol_and_pre_hook_dedup(self) -> None:
        import datetime

        def _setup_conv(
            tmp: Path,
            cid: str,
            total_in: int,
            last_llm_sec: int,
            model_name: str = "",
        ) -> tuple[Path, Path]:
            app_dir, art_dir = create_mock_env(
                tmp, cid, uncached=total_in, cached=0, compactions=0, model_name=model_name
            )
            cdb = app_dir / "conversations" / f"{cid}.db"
            con = sqlite3.connect(cdb)
            con.execute("DROP TABLE steps")
            con.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, metadata BLOB)")
            ts_blob = _pb_varint(1, last_llm_sec) + _pb_varint(2, 0)
            meta = (
                _pb_bytes(1, ts_blob)
                + _pb_bytes(7, ts_blob)
                + _pb_bytes(9, _pb_varint(2, 2000) + _pb_varint(5, 0))
            )
            con.execute("INSERT INTO steps VALUES (?, ?, ?)", (0, 15, meta))
            con.commit()
            con.close()
            return app_dir, art_dir

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            log_path = tmp / "language_server.log"
            sw_dt = datetime.datetime(2026, 12, 29, 13, 58, 59, 500000)
            sw_ts = sw_dt.timestamp()
            log_path.write_text(
                "I1229 13:58:59.500000 3810559 login_session.go:431] [auth-login] attempt=26 done\n",
                encoding="utf-8",
            )
            now_ts = sw_ts + 25.0
            before_sw = int(sw_ts - 60)

            app_dir, art_dir = _setup_conv(tmp, "cid-claim-helper", 220_000, before_sw)
            st_path = art_dir / "scratch" / ".auto_compact_state.json"
            claim_path = ac._account_switch_claim_path(st_path, "cid-claim-helper", 1234.9)
            self.assertEqual(
                claim_path.name,
                f".agy_account_switch_{ac._account_switch_claim_prefix('cid-claim-helper')}_1234.claim",
            )
            self.assertTrue(
                ac._try_claim_account_switch(
                    st_path,
                    "cid-claim-helper",
                    1000.0,
                    "auto-compact",
                    {"tier": "high", "blocked": True},
                    5000.0,
                )
            )
            claim_file = ac._account_switch_claim_path(st_path, "cid-claim-helper", 1000.0)
            payload = json.loads(claim_file.read_text(encoding="utf-8"))
            self.assertEqual(payload["owner"], "auto-compact")
            self.assertEqual(payload["switchTs"], 1000.0)
            self.assertEqual(payload["claimedAt"], 5000.0)
            self.assertEqual(payload["tier"], "high")
            self.assertTrue(payload["blocked"])
            self.assertFalse(
                ac._try_claim_account_switch(
                    st_path, "cid-claim-helper", 1000.0, "compact-guard", {}, 5001.0
                )
            )
            old_claim = st_path.parent / ".agy_account_switch_old_500.claim"
            old_claim.write_text("{}", encoding="utf-8")
            old_mtime = 5000.0 - 86401.0
            os.utime(old_claim, (old_mtime, old_mtime))
            fresh_claim = st_path.parent / ".agy_account_switch_fresh_700.claim"
            fresh_claim.write_text("{}", encoding="utf-8")
            fresh_mtime = 5000.0 - 100.0
            os.utime(fresh_claim, (fresh_mtime, fresh_mtime))
            self.assertTrue(
                ac._try_claim_account_switch(st_path, "cid-new", 900.0, "auto-compact", {}, 5000.0)
            )
            self.assertFalse(old_claim.exists())
            self.assertTrue(fresh_claim.exists())

            base_cfg = dict(ac.DEFAULT_CONFIG)

            # 1) Sibling state already handled this switch -> silent dedup, no claim created
            _, art_dedup = _setup_conv(tmp, "cid-dedup", 220_000, before_sw)
            scratch_dedup = art_dedup / "scratch"
            st_dedup = scratch_dedup / ".auto_compact_state.json"
            ac.save_state(
                scratch_dedup / ".compact_guard_state.json",
                {"cid-dedup": {"accountSwitchHandledTs": sw_ts}},
            )
            res = ac.evaluate_pre_hook(
                {
                    "invocationNum": 0,
                    "conversationId": "cid-dedup",
                    "artifactDirectoryPath": str(art_dedup),
                    "lastUserInput": "继续",
                },
                cfg=base_cfg,
                app_data_dir=app_dir,
                now=now_ts,
                ls_log_path=log_path,
            )
            self.assertEqual(res, {})
            st = ac.load_state(st_dedup)["cid-dedup"]
            self.assertEqual(st["accountSwitchHandledTs"], sw_ts)
            self.assertEqual(st["accountSwitchLastAction"], "deduped_by_sibling")
            self.assertFalse(ac._account_switch_claim_path(st_dedup, "cid-dedup", sw_ts).exists())

            # 2) Sibling won the atomic claim race on the same turn -> silent dedup
            _, art_race = _setup_conv(tmp, "cid-race", 220_000, before_sw)
            st_race = art_race / "scratch" / ".auto_compact_state.json"
            self.assertTrue(
                ac._try_claim_account_switch(
                    st_race,
                    "cid-race",
                    sw_ts,
                    "compact-guard",
                    {"tier": "high", "blocked": True},
                    now_ts,
                )
            )
            toasts: list[tuple[str, str]] = []
            res_race = ac.evaluate_pre_hook(
                {
                    "invocationNum": 0,
                    "conversationId": "cid-race",
                    "artifactDirectoryPath": str(art_race),
                    "lastUserInput": "继续",
                },
                cfg=dict(base_cfg, desktopToast=True),
                app_data_dir=app_dir,
                now=now_ts,
                toast_sender=lambda t, b: (toasts.append((t, b)) or True),
                ls_log_path=log_path,
            )
            self.assertEqual(res_race, {})
            self.assertEqual(toasts, [])
            st_r = ac.load_state(st_race)["cid-race"]
            self.assertEqual(st_r["accountSwitchLastAction"], "deduped_by_sibling")
            self.assertEqual(st_r["accountSwitchHandledTs"], sw_ts)

            # 3) Normal turn claims and emits guard notice; claim records auto-compact ownership
            _, art_own = _setup_conv(tmp, "cid-own", 220_000, before_sw)
            st_own = art_own / "scratch" / ".auto_compact_state.json"
            res_own = ac.evaluate_pre_hook(
                {
                    "invocationNum": 0,
                    "conversationId": "cid-own",
                    "artifactDirectoryPath": str(art_own),
                    "lastUserInput": "继续",
                },
                cfg=base_cfg,
                app_data_dir=app_dir,
                now=now_ts,
                ls_log_path=log_path,
                launcher=lambda _job: True,
            )
            self.assertEqual(res_own.get("terminationBehavior"), "terminate")
            own_claim = ac._account_switch_claim_path(st_own, "cid-own", sw_ts)
            self.assertTrue(own_claim.is_file())
            own_payload = json.loads(own_claim.read_text(encoding="utf-8"))
            self.assertEqual(own_payload["owner"], "auto-compact")
            self.assertEqual(own_payload["tier"], "high")
            self.assertTrue(own_payload["blocked"])
            st_o = ac.load_state(st_own)["cid-own"]
            self.assertEqual(st_o["accountSwitchLastAction"], "guard_blocked")
            self.assertEqual(st_o["accountSwitchLastTier"], "high")

            # 4) Manual /compact creates claim so a concurrent sibling stays silent
            _, art_manual = _setup_conv(tmp, "cid-manual", 220_000, before_sw)
            st_manual = art_manual / "scratch" / ".auto_compact_state.json"
            res_manual = ac.evaluate_pre_hook(
                {
                    "invocationNum": 0,
                    "conversationId": "cid-manual",
                    "artifactDirectoryPath": str(art_manual),
                    "lastUserInput": "/compact next",
                },
                cfg=base_cfg,
                app_data_dir=app_dir,
                now=now_ts,
                ls_log_path=log_path,
            )
            self.assertEqual(res_manual, {})
            st_m = ac.load_state(st_manual)["cid-manual"]
            self.assertEqual(st_m["accountSwitchLastAction"], "manual_compact")
            manual_claim = ac._account_switch_claim_path(st_manual, "cid-manual", sw_ts)
            self.assertTrue(manual_claim.is_file())
            self.assertEqual(
                json.loads(manual_claim.read_text(encoding="utf-8"))["action"], "manual_compact"
            )
            st_manual.unlink()
            res_after_manual = ac.evaluate_pre_hook(
                {
                    "invocationNum": 0,
                    "conversationId": "cid-manual",
                    "artifactDirectoryPath": str(art_manual),
                    "lastUserInput": "继续",
                },
                cfg=base_cfg,
                app_data_dir=app_dir,
                now=now_ts + 2.0,
                ls_log_path=log_path,
            )
            self.assertEqual(res_after_manual, {})
            st_m2 = ac.load_state(st_manual)["cid-manual"]
            self.assertEqual(st_m2["accountSwitchLastAction"], "deduped_by_sibling")

            # 5) Per-model accountSwitchThreshold override changes guard tier/block decision
            _, art_model_plain = _setup_conv(
                tmp, "cid-model-plain", 164_000, before_sw, model_name="Gemini Neon"
            )
            res_plain = ac.evaluate_pre_hook(
                {
                    "invocationNum": 0,
                    "conversationId": "cid-model-plain",
                    "artifactDirectoryPath": str(art_model_plain),
                    "lastUserInput": "继续",
                },
                cfg=base_cfg,
                app_data_dir=app_dir,
                now=now_ts,
                ls_log_path=log_path,
            )
            self.assertNotIn("terminationBehavior", res_plain)
            cfg_override = dict(
                base_cfg, thresholdsByModel={"gemini": {"accountSwitchThreshold": "30%"}}
            )
            _, art_model_ov = _setup_conv(
                tmp, "cid-model-ov", 164_000, before_sw, model_name="Gemini Neon"
            )
            res_ov = ac.evaluate_pre_hook(
                {
                    "invocationNum": 0,
                    "conversationId": "cid-model-ov",
                    "artifactDirectoryPath": str(art_model_ov),
                    "lastUserInput": "继续",
                },
                cfg=cfg_override,
                app_data_dir=app_dir,
                now=now_ts,
                ls_log_path=log_path,
                launcher=lambda _job: True,
            )
            self.assertEqual(res_ov.get("terminationBehavior"), "terminate")

            # 6) Custom ls_log_path stays cache-free; ls_log_path None uses app_data_dir cache
            self.assertFalse((app_dir / ".agy_last_account_switch.json").exists())
            _, art_cache = _setup_conv(tmp, "cid-cache-eval", 220_000, before_sw)
            with mock.patch.object(ac, "language_server_log_path", return_value=log_path):
                res_cache = ac.evaluate_pre_hook(
                    {
                        "invocationNum": 0,
                        "conversationId": "cid-cache-eval",
                        "artifactDirectoryPath": str(art_cache),
                        "lastUserInput": "继续",
                    },
                    cfg=base_cfg,
                    app_data_dir=app_dir,
                    now=now_ts,
                    launcher=lambda _job: True,
                )
            self.assertEqual(res_cache.get("terminationBehavior"), "terminate")
            self.assertTrue((app_dir / ".agy_last_account_switch.json").is_file())

    def test_recent_conversations_live_handoff_cache_hit_and_switch_telemetry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "1234abcd-0000-0000-0000-000000000001"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 30_000, compactions=4)
            st_path = art_dir / "scratch" / ".auto_compact_state.json"
            ac.save_state(
                st_path,
                {
                    cid: {
                        "lastPct": 7.8,
                        "compactionCount": 1,
                        "lastOutcome": "triggered",
                        "handoffLimitReached": False,
                        "accountSwitchLastAction": "guard_blocked",
                        "accountSwitchLastTier": "high",
                    }
                },
            )
            rows = ac._collect_recent_conversations(app_dir, max_auto_compactions=4)
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertEqual(row["cacheHitPct"], 75.0)
            self.assertTrue(row["handoffLimitReached"])
            self.assertEqual(row["accountSwitchLastAction"], "guard_blocked")
            self.assertEqual(row["accountSwitchLastTier"], "high")
            rows_higher = ac._collect_recent_conversations(app_dir, max_auto_compactions=5)
            self.assertFalse(rows_higher[0]["handoffLimitReached"])

            cid_state = "9999abcd-0000-0000-0000-000000000002"
            state_only = app_dir / "brain" / cid_state / "scratch"
            ac.save_state(
                state_only / ".auto_compact_state.json",
                {cid_state: {"lastPct": 50.0, "compactionCount": 2}},
            )
            rows2 = ac._collect_recent_conversations(app_dir, limit=8, max_auto_compactions=4)
            by_prefix = {r["cidPrefix"]: r for r in rows2}
            self.assertIsNone(by_prefix[cid_state[:12]]["cacheHitPct"])

            ws = tmp / "ws"
            (ws / ".agents").mkdir(parents=True)
            (ws / ".agents" / "auto-compact.json").write_text(
                json.dumps({"maxAutoCompactions": 2}), encoding="utf-8"
            )
            with mock.patch.dict(os.environ, {"AUTO_COMPACT_LS_LOG_PATH": str(tmp / "missing.log")}):
                report = ac.run_doctor(
                    workspace_dir=ws,
                    plugin_root=ROOT,
                    user_cfg_file=tmp / "missing-user.json",
                    app_data_dir=app_dir,
                    live_probe=False,
                )
            live_row = {r["cidPrefix"]: r for r in report["recentConversations"]}[cid[:12]]
            self.assertTrue(live_row["handoffLimitReached"])
            self.assertEqual(live_row["cacheHitPct"], 75.0)

    def test_sibling_compact_guard_respects_config_disable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            fake_home = tmp / "home"
            config_dir = fake_home / ".gemini" / "config"
            plugins_dir = config_dir / "plugins"
            cg_dir = plugins_dir / "compact-guard"
            cg_dir.mkdir(parents=True)
            (cg_dir / "plugin.json").write_text("{}", encoding="utf-8")
            cfg_file = config_dir / "config.json"
            plugin_root = tmp / "repo" / "auto-compact"
            plugin_root.mkdir(parents=True)
            app_dir = tmp / "app"
            scratch = app_dir / "brain" / "cid-1" / "scratch"
            scratch.mkdir(parents=True)
            (scratch / ".compact_guard_state.json").write_text("{}", encoding="utf-8")
            with mock.patch.object(Path, "home", return_value=fake_home):
                self.assertTrue(ac._detect_sibling_compact_guard(plugin_root, app_dir))
                cfg_file.write_text(
                    json.dumps({"plugins": {"compact-guard": {"enabled": False}}}),
                    encoding="utf-8",
                )
                self.assertFalse(ac._detect_sibling_compact_guard(plugin_root, app_dir))
                cfg_file.write_text(
                    json.dumps({"plugins": {"compact-guard": {"enabled": True}}}),
                    encoding="utf-8",
                )
                self.assertTrue(ac._detect_sibling_compact_guard(plugin_root, app_dir))
                (cg_dir / "plugin.json").unlink()
                cfg_file.write_text(
                    json.dumps({"plugins": {"compact-guard": {"enabled": False}}}),
                    encoding="utf-8",
                )
                self.assertFalse(ac._detect_sibling_compact_guard(plugin_root, app_dir))
                cfg_file.unlink()
                # Historical scratch state alone must not count as an installed sibling
                self.assertFalse(ac._detect_sibling_compact_guard(plugin_root, app_dir))

                ag_dir = plugins_dir / "antigravity-compact-guard"
                ag_dir.mkdir()
                (ag_dir / "plugin.json").write_text("{}", encoding="utf-8")
                cfg_file.write_text(
                    json.dumps({"plugins": {"antigravity-compact-guard": {"enabled": False}}}),
                    encoding="utf-8",
                )
                self.assertFalse(ac._detect_sibling_compact_guard(plugin_root, app_dir))

    def test_account_switch_low_context_handoff_limit_no_hard_block(self) -> None:
        import datetime

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sw_dt = datetime.datetime(2026, 12, 29, 13, 0, 0, 500000)
            sw_ts = sw_dt.timestamp()
            log_path = write_switch_log(tmp, sw_dt)
            app_dir, art_dir = create_switch_env(
                tmp, "cid-low-handoff", 57_000, int(sw_ts - 30), compactions=4
            )
            cfg = dict(ac.DEFAULT_CONFIG, maxAutoCompactions=4, accountSwitchThreshold="40%")
            res = ac.evaluate_pre_hook(
                {
                    "invocationNum": 0,
                    "conversationId": "cid-low-handoff",
                    "artifactDirectoryPath": str(art_dir),
                    "lastUserInput": "continue",
                },
                cfg=cfg,
                app_data_dir=app_dir,
                now=sw_ts + 10.0,
                ls_log_path=log_path,
            )
            self.assertNotIn("terminationBehavior", res)
            md = res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("Proceeding", md)
            st = ac.load_state(art_dir / "scratch" / ".auto_compact_state.json")["cid-low-handoff"]
            self.assertEqual(st["accountSwitchLastTier"], "low")
            self.assertEqual(st["accountSwitchLastAction"], "advised")
            self.assertAlmostEqual(st["accountSwitchLastPct"], 11.1, places=1)

    def test_account_switch_threshold_off_and_above_trigger_tiers(self) -> None:
        import datetime

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sw_dt = datetime.datetime(2026, 12, 29, 13, 5, 0, 500000)
            sw_ts = sw_dt.timestamp()
            log_path = write_switch_log(tmp, sw_dt)
            before = int(sw_ts - 30)
            now_ts = sw_ts + 10.0

            # threshold off, below trigger -> low tier, no broken "below off" wording
            app_dir, art_dir = create_switch_env(tmp, "cid-aw-off", 220_000, before)
            res = ac.evaluate_pre_hook(
                {
                    "invocationNum": 0,
                    "conversationId": "cid-aw-off",
                    "artifactDirectoryPath": str(art_dir),
                    "lastUserInput": "continue",
                },
                cfg=dict(ac.DEFAULT_CONFIG, accountSwitchThreshold="off"),
                app_data_dir=app_dir,
                now=now_ts,
                ls_log_path=log_path,
            )
            self.assertNotIn("terminationBehavior", res)
            md = res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertNotIn("below off", md.lower())
            self.assertNotIn("低于 off", md)
            st = ac.load_state(art_dir / "scratch" / ".auto_compact_state.json")["cid-aw-off"]
            self.assertEqual(st["accountSwitchLastTier"], "low")
            self.assertEqual(st["accountSwitchLastAction"], "advised")

            # threshold off, above trigger -> handoff tier and blocks in guard mode
            _, art_off_hi = create_switch_env(tmp, "cid-aw-off-hi", 300_000, before)
            launched_hi: list = []
            res_hi = ac.evaluate_pre_hook(
                {
                    "invocationNum": 0,
                    "conversationId": "cid-aw-off-hi",
                    "artifactDirectoryPath": str(art_off_hi),
                    "lastUserInput": "continue",
                },
                cfg=dict(ac.DEFAULT_CONFIG, accountSwitchThreshold="off"),
                app_data_dir=app_dir,
                now=now_ts,
                ls_log_path=log_path,
                launcher=launched_hi.append,
            )
            self.assertEqual(res_hi.get("terminationBehavior"), "terminate")
            self.assertEqual(len(launched_hi), 1)
            self.assertIn(
                "Blocked High-Cost Cold Read",
                res_hi["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"],
            )

            # accountSwitchThreshold above trigger: 60% context stays below 80% guard -> low, non-blocking
            _, art_above = create_switch_env(tmp, "cid-aw-above", 307_200, before)
            res_above = ac.evaluate_pre_hook(
                {
                    "invocationNum": 0,
                    "conversationId": "cid-aw-above",
                    "artifactDirectoryPath": str(art_above),
                    "lastUserInput": "continue",
                },
                cfg=dict(ac.DEFAULT_CONFIG, accountSwitchThreshold="80%"),
                app_data_dir=app_dir,
                now=now_ts,
                ls_log_path=log_path,
            )
            self.assertNotIn("terminationBehavior", res_above)
            st_above = ac.load_state(art_above / "scratch" / ".auto_compact_state.json")[
                "cid-aw-above"
            ]
            self.assertEqual(st_above["accountSwitchLastTier"], "low")

    def test_manual_compact_clears_stale_account_switch_tier(self) -> None:
        import datetime

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            app_dir, art_dir = create_mock_env(tmp, "cid-mc-stale", 10_000, 300_000, compactions=1)
            st_path = art_dir / "scratch" / ".auto_compact_state.json"
            ac.save_state(
                st_path,
                {
                    "cid-mc-stale": {
                        "compactionCount": 1,
                        "accountSwitchLastTier": "high",
                        "accountSwitchLastAction": "guard_blocked",
                    }
                },
            )
            res = ac.evaluate_pre_hook(
                {
                    "invocationNum": 0,
                    "conversationId": "cid-mc-stale",
                    "artifactDirectoryPath": str(art_dir),
                    "lastUserInput": "/compact next",
                },
                cfg=dict(ac.DEFAULT_CONFIG),
                app_data_dir=app_dir,
                now=1000.0,
                ls_log_path=tmp / "missing.log",
            )
            self.assertEqual(res, {})
            st = ac.load_state(st_path)["cid-mc-stale"]
            self.assertEqual(st["accountSwitchLastTier"], "")
            self.assertEqual(st["accountSwitchLastAction"], "manual_compact")

            sw_dt = datetime.datetime(2026, 12, 29, 13, 10, 0, 500000)
            sw_ts = sw_dt.timestamp()
            log_path = write_switch_log(tmp, sw_dt)
            _, art_live = create_switch_env(tmp, "cid-mc-live", 300_000, int(sw_ts - 30))
            self.assertEqual(
                ac.evaluate_pre_hook(
                    {
                        "invocationNum": 0,
                        "conversationId": "cid-mc-live",
                        "artifactDirectoryPath": str(art_live),
                        "lastUserInput": "/compact next",
                    },
                    cfg=dict(ac.DEFAULT_CONFIG),
                    app_data_dir=app_dir,
                    now=sw_ts + 10.0,
                    ls_log_path=log_path,
                ),
                {},
            )
            st_live = ac.load_state(art_live / "scratch" / ".auto_compact_state.json")["cid-mc-live"]
            self.assertEqual(st_live["accountSwitchHandledTs"], sw_ts)
            self.assertEqual(st_live["accountSwitchLastAction"], "manual_compact")
            self.assertEqual(st_live["accountSwitchLastTier"], "")
            self.assertAlmostEqual(st_live["accountSwitchLastPct"], 58.6, places=1)

    def test_titles_match_rejects_shared_16_char_prefix(self) -> None:
        self.assertFalse(
            tw.titles_match("Antigravity MCP Settings UI Handoff", "Antigravity MCP Server Refactor")
        )
        self.assertFalse(
            tw.titles_match("Antigravity MCP Server Refactor", "Antigravity MCP Settings UI Handoff")
        )
        self.assertTrue(
            tw.titles_match(
                "Antigravity MCP Settings UI Handoff...", "Antigravity MCP Settings UI Handoff"
            )
        )
        self.assertTrue(
            tw.titles_match("Colab R1 Train - GridJev ...", "Colab R1 Train - GridJev Full Benchmark")
        )
        self.assertTrue(tw.titles_match("Long truncated title…", "Long truncated title continued"))

    @unittest.skipUnless(sys.platform == "win32", "Windows-only clipboard test")
    def test_windows_clipboard_snapshot_non_text_and_open_retry(self) -> None:
        fake_user = mock.MagicMock()
        fake_kernel = mock.MagicMock()
        with mock.patch.object(tw, "user32", fake_user), mock.patch.object(tw, "kernel32", fake_kernel):
            # CF_HDROP (15) coexists with CF_UNICODETEXT (13)
            fake_user.OpenClipboard.return_value = 1
            fake_user.EnumClipboardFormats.side_effect = [13, 15, 0]
            self.assertEqual(tw._win_clipboard_snapshot(), ("non_text", None))

            # CF_DIB (8) coexists with CF_UNICODETEXT (13)
            fake_user.EnumClipboardFormats.reset_mock()
            fake_user.EnumClipboardFormats.side_effect = [13, 8, 0]
            self.assertEqual(tw._win_clipboard_snapshot(), ("non_text", None))

            # transient OpenClipboard failure retries cleanly
            fake_user.OpenClipboard.reset_mock()
            fake_user.OpenClipboard.side_effect = [0, 0, 1]
            fake_user.EnumClipboardFormats.reset_mock()
            fake_user.EnumClipboardFormats.side_effect = [13, 15, 0]
            with mock.patch.object(tw.time, "sleep") as sleep_mock:
                self.assertEqual(tw._win_clipboard_snapshot(), ("non_text", None))
                self.assertEqual(fake_user.OpenClipboard.call_count, 3)
                self.assertEqual(sleep_mock.call_count, 2)

            # persistent failure -> busy after 5 attempts
            fake_user.OpenClipboard.reset_mock()
            fake_user.OpenClipboard.side_effect = [0, 0, 0, 0, 0]
            with mock.patch.object(tw.time, "sleep"):
                self.assertEqual(tw._win_clipboard_snapshot(), ("busy", None))
                self.assertEqual(fake_user.OpenClipboard.call_count, 5)

            # GlobalFree called when GlobalLock fails
            fake_user.OpenClipboard.side_effect = None
            fake_user.OpenClipboard.return_value = 1
            fake_kernel.GlobalAlloc.return_value = 123
            fake_kernel.GlobalLock.return_value = 0
            self.assertFalse(tw._win_clipboard_set_text("x"))
            fake_kernel.GlobalFree.assert_called_once_with(123)

    def test_parse_threshold_and_progress_bar_numeric_safety(self) -> None:
        self.assertIsNone(ac.parse_threshold(True, 512_000))
        self.assertIsNone(ac.parse_threshold(False, 512_000))
        self.assertIsNone(ac.parse_threshold(float("nan"), 512_000))
        self.assertIsNone(ac.parse_threshold(float("inf"), 512_000))
        self.assertIsNone(ac.parse_threshold(float("-inf"), 512_000))
        self.assertIsNone(ac.parse_threshold("nan", 512_000))
        self.assertIsNone(ac.parse_threshold("inf", 512_000))
        for bad in (float("nan"), float("inf"), float("-inf")):
            bar = ac.render_progress_bar(bad)
            self.assertEqual(len(bar), 10)
            self.assertTrue(set(bar) <= {"▰", "▱"})
        self.assertEqual(ac.render_progress_bar(float("nan")), "▱" * 10)
        self.assertEqual(ac.render_progress_bar(float("inf")), "▰" * 10)

    def test_calls_since_compact_step_index_counting(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            app_dir, _art = create_mock_env(
                tmp, "cid-200k", uncached=10_000, cached=20_000, ctx_cap=200_000
            )
            cdb = app_dir / "conversations" / "cid-200k.db"
            con = sqlite3.connect(cdb)
            con.execute("DELETE FROM gen_metadata")
            con.execute("DELETE FROM steps")
            for idx, (u, c) in enumerate(
                [
                    (10_000, 80_000),
                    (5_000, 85_000),
                    (2_000, 88_000),
                    (10_000, 30_000),
                    (10_000, 20_000),
                ]
            ):
                con.execute(
                    "INSERT INTO gen_metadata VALUES (?, ?)",
                    (idx, build_fake_gen_metadata(u, c, ctx_cap=200_000)),
                )
            con.execute("INSERT INTO steps VALUES (?, ?)", (2, ac.COMPACTION_STEP_TYPE))
            con.commit()
            con.close()
            m = ac.read_conversation_metrics(app_dir, "cid-200k")
            self.assertIsNotNone(m)
            self.assertEqual(m["callsSinceCompact"], 2)
            self.assertEqual(m["ctxCap"], 200_000)

            _app_dir2, _ = create_mock_env(
                tmp, "cid-300k", uncached=10_000, cached=20_000, ctx_cap=512_000
            )
            cdb2 = _app_dir2 / "conversations" / "cid-300k.db"
            con = sqlite3.connect(cdb2)
            con.execute("DELETE FROM gen_metadata")
            con.execute("DELETE FROM steps")
            for idx, (u, c) in [
                (498, (50_000, 250_000)),
                (499, (50_000, 250_000)),
                (501, (25_000, 100_000)),
                (502, (25_000, 100_000)),
                (503, (100_000, 25_000)),
            ]:
                con.execute(
                    "INSERT INTO gen_metadata VALUES (?, ?)",
                    (idx, build_fake_gen_metadata(u, c, ctx_cap=512_000)),
                )
            con.execute("INSERT INTO steps VALUES (?, ?)", (10, ac.COMPACTION_STEP_TYPE))
            con.execute("INSERT INTO steps VALUES (?, ?)", (500, ac.COMPACTION_STEP_TYPE))
            con.commit()
            con.close()
            m2 = ac.read_conversation_metrics(_app_dir2, "cid-300k")
            self.assertIsNotNone(m2)
            self.assertEqual(m2["callsSinceCompact"], 3)
            self.assertEqual(m2["totalInput"], 125_000)

    def test_doctor_read_only_and_account_switch_read_fallback(self) -> None:
        import datetime

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            now_dt = datetime.datetime.now()
            sw_dt = now_dt - datetime.timedelta(seconds=60)
            log_path = write_switch_log(tmp, sw_dt)
            now_ts = now_dt.timestamp()
            app_dir = tmp / "diag_app"
            (app_dir / "brain").mkdir(parents=True)
            with mock.patch.dict(os.environ, {"AUTO_COMPACT_LS_LOG_PATH": ""}), mock.patch.object(
                ac, "language_server_log_path", return_value=log_path
            ), mock.patch.object(Path, "home", return_value=tmp / "empty-home"):
                report = ac.run_doctor(
                    workspace_dir=tmp,
                    plugin_root=ROOT,
                    user_cfg_file=tmp / "missing-user.json",
                    app_data_dir=app_dir,
                    live_probe=False,
                )
            self.assertEqual(report["accountSwitchStatus"]["lastSwitchAttempt"], 26)
            self.assertFalse((app_dir / ".agy_last_account_switch.json").exists())

            # Read error falls back to existing cache
            cache = tmp / "cache.json"
            cache.write_text(
                json.dumps(
                    {
                        "timestamp": sw_dt.timestamp(),
                        "attempt": 11,
                        "logPath": str(log_path),
                        "recordedAt": now_ts,
                    }
                ),
                encoding="utf-8",
            )
            orig_open = Path.open

            def flaky_open(self, *args, **kwargs):
                if self == log_path:
                    raise OSError("read failure")
                return orig_open(self, *args, **kwargs)

            with mock.patch.object(Path, "open", flaky_open):
                got = ac.detect_latest_account_switch(
                    log_path=log_path, now=now_ts + 5.0, cache_path=cache
                )
            self.assertIsNotNone(got)
            self.assertTrue(got.get("fromCache"))
            self.assertEqual(got["attempt"], 11)

            # Unparseable timestamp (dt is None) also falls back to cache
            bad_log = tmp / "bad.log"
            bad_log.write_text(
                "I9999 99:99:99.000000 1 login_session.go:431] [auth-login] attempt=3 done\n",
                encoding="utf-8",
            )
            got_dt_none = ac.detect_latest_account_switch(
                log_path=bad_log, now=now_ts + 5.0, cache_path=cache
            )
            self.assertIsNotNone(got_dt_none)
            self.assertTrue(got_dt_none.get("fromCache"))
            self.assertEqual(got_dt_none["attempt"], 11)

            # write_cache skips redundant write when timestamp+attempt already match
            cache2 = tmp / "cache2.json"
            first = ac.detect_latest_account_switch(
                log_path=log_path, now=now_ts, cache_path=cache2
            )
            self.assertEqual(first["attempt"], 26)
            raw = json.loads(cache2.read_text(encoding="utf-8"))
            raw["recordedAt"] = 111.0
            cache2.write_text(json.dumps(raw), encoding="utf-8")
            second = ac.detect_latest_account_switch(
                log_path=log_path, now=now_ts + 30.0, cache_path=cache2
            )
            self.assertEqual(second["attempt"], 26)
            raw_after = json.loads(cache2.read_text(encoding="utf-8"))
            self.assertEqual(raw_after["recordedAt"], 111.0)

    def test_account_switch_state_failure_fails_open_and_claim_oserror_fails_open(self) -> None:
        import datetime

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sw_dt = datetime.datetime(2026, 12, 29, 13, 20, 0, 500000)
            sw_ts = sw_dt.timestamp()
            log_path = write_switch_log(tmp, sw_dt)
            app_dir, art_dir = create_switch_env(tmp, "cid-failopen", 300_000, int(sw_ts - 30))
            with mock.patch.object(ac, "save_state", side_effect=OSError("disk full")):
                res = ac.evaluate_pre_hook(
                    {
                        "invocationNum": 0,
                        "conversationId": "cid-failopen",
                        "artifactDirectoryPath": str(art_dir),
                        "lastUserInput": "continue",
                    },
                    cfg=dict(ac.DEFAULT_CONFIG),
                    app_data_dir=app_dir,
                    now=sw_ts + 10.0,
                    ls_log_path=log_path,
                    launcher=lambda _job: True,
                )
            self.assertEqual(res, {})
            self.assertNotIn("terminationBehavior", res)

            st_path = art_dir / "scratch" / ".auto_compact_state.json"
            with mock.patch.object(ac.os, "open", side_effect=PermissionError("denied")):
                self.assertTrue(
                    ac._try_claim_account_switch(
                        st_path, "cid-failopen", sw_ts, "auto-compact", {}, sw_ts + 10.0
                    )
                )

            # Advise mode with noticeStyle off + no toast emits nothing -> must not claim sibling lock
            _, art_silent = create_switch_env(tmp, "cid-adv-silent", 300_000, int(sw_ts - 30))
            res_silent = ac.evaluate_pre_hook(
                {
                    "invocationNum": 0,
                    "conversationId": "cid-adv-silent",
                    "artifactDirectoryPath": str(art_silent),
                    "lastUserInput": "continue",
                },
                cfg=dict(
                    ac.DEFAULT_CONFIG,
                    accountSwitchGuard="advise",
                    noticeStyle="off",
                    desktopToast=False,
                ),
                app_data_dir=app_dir,
                now=sw_ts + 10.0,
                ls_log_path=log_path,
            )
            self.assertEqual(res_silent, {})
            st_silent = art_silent / "scratch" / ".auto_compact_state.json"
            self.assertFalse(ac._account_switch_claim_path(st_silent, "cid-adv-silent", sw_ts).exists())

    def test_thresholds_by_model_deep_merge_tombstones_and_env_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            plugin_root = tmp / "plugin"
            plugin_root.mkdir()
            (plugin_root / "config.json").write_text(
                json.dumps(
                    {
                        "thresholdsByModel": {
                            "gemini": {"trigger": "30%", "cooldownSeconds": 300},
                            "claude": {"trigger": "40%", "cooldownSeconds": 600},
                        }
                    }
                ),
                encoding="utf-8",
            )
            ws = tmp / "ws"
            (ws / ".agents").mkdir(parents=True)
            (ws / ".agents" / "auto-compact.json").write_text(
                json.dumps({"thresholdsByModel": {"claude": {"trigger": "45%"}, "gemini": None}}),
                encoding="utf-8",
            )
            ufile = tmp / "user.json"
            ufile.write_text(
                json.dumps({"thresholdsByModel": {"claude": {"waitForFocusSeconds": 60}}}),
                encoding="utf-8",
            )
            cfg, _sources = ac._load_config_with_sources(
                plugin_root=plugin_root, workspace_dir=ws, user_cfg_file=ufile
            )
            tbm = cfg["thresholdsByModel"]
            self.assertNotIn("gemini", tbm)
            self.assertEqual(tbm["claude"]["trigger"], "45%")
            self.assertEqual(tbm["claude"]["cooldownSeconds"], 600)
            self.assertEqual(tbm["claude"]["waitForFocusSeconds"], 60)

            with mock.patch.dict(
                os.environ,
                {
                    "AUTO_COMPACT_TRIGGER_PCT": "33%",
                    "AUTO_COMPACT_TRIGGER": "66%",
                    "AUTO_COMPACT_RESET_BELOW_PCT": "11%",
                    "AUTO_COMPACT_RESET_BELOW": "22%",
                    "AUTO_COMPACT_COOLDOWN_SEC": "   ",
                },
            ):
                env_cfg = ac.load_config(
                    plugin_root=plugin_root, workspace_dir=ws, user_cfg_file=ufile
                )
            self.assertEqual(env_cfg["trigger"], "66%")
            self.assertEqual(env_cfg["resetBelow"], "22%")
            self.assertEqual(env_cfg["cooldownSeconds"], 900)

    def test_stop_hook_handoff_limit_clears_and_early_return_persists_reset(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "7777aaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 280_000, compactions=4, gen_idx=5)
            st_path = art_dir / "scratch" / ".auto_compact_state.json"
            stop_payload = {
                "conversationId": cid,
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
                "continuationActive": False,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "Continue work",
            }
            launched: list[dict] = []
            ac.save_state(
                st_path,
                {cid: {"compactionCount": 4, "handoffLimitReached": True, "handoffNotified": True}},
            )
            ac.evaluate_stop_hook(
                stop_payload,
                cfg=dict(ac.DEFAULT_CONFIG, maxAutoCompactions=5, minCallsSinceCompact=0),
                app_data_dir=app_dir,
                now=1000.0,
                launcher=launched.append,
            )
            st = ac.load_state(st_path)[cid]
            self.assertFalse(st["handoffLimitReached"])
            self.assertFalse(st.get("handoffNotified", False))

            ac.save_state(
                st_path,
                {cid: {"compactionCount": 4, "handoffLimitReached": True, "handoffNotified": True}},
            )
            ac.evaluate_stop_hook(
                stop_payload,
                cfg=dict(ac.DEFAULT_CONFIG, maxAutoCompactions=0, minCallsSinceCompact=0),
                app_data_dir=app_dir,
                now=1100.0,
                launcher=launched.append,
            )
            st0 = ac.load_state(st_path)[cid]
            self.assertFalse(st0["handoffLimitReached"])

            cid2 = "8888aaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
            app_dir2, art_dir2 = create_mock_env(tmp, cid2, 10_000, 280_000, compactions=1)
            st2 = art_dir2 / "scratch" / ".auto_compact_state.json"
            ac.save_state(
                st2,
                {
                    cid2: {
                        "compactionCount": 0,
                        "triggeredInCycle": True,
                        "pendingSkipNotice": {"skipReason": "different_tab", "recordedAt": 900},
                        "lastOutcome": "different_tab",
                        "lastOutcomeAt": 950,
                        "queuedAt": 900,
                    }
                },
            )
            payload2 = {
                "conversationId": cid2,
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
                "continuationActive": False,
                "artifactDirectoryPath": str(art_dir2),
                "lastUserInput": "Continue work",
            }
            cfg2 = dict(ac.DEFAULT_CONFIG, minCallsSinceCompact=10, cooldownSeconds=0)
            ac.evaluate_stop_hook(
                payload2,
                cfg=cfg2,
                app_data_dir=app_dir2,
                now=5000.0,
                launcher=launched.append,
            )
            st_after = ac.load_state(st2)[cid2]
            self.assertEqual(st_after["compactionCount"], 1)
            self.assertFalse(st_after["triggeredInCycle"])
            self.assertIsNone(st_after["pendingSkipNotice"])
            self.assertEqual(st_after["lastOutcome"], "")
            self.assertEqual(st_after["queuedAt"], 0)

            with mock.patch.object(ac, "save_state", wraps=ac.save_state) as save_mock:
                ac.evaluate_stop_hook(
                    payload2,
                    cfg=dict(cfg2, trigger="90%"),
                    app_data_dir=app_dir2,
                    now=6000.0,
                    launcher=launched.append,
                )
            self.assertEqual(save_mock.call_count, 0)

    def test_queue_watcher_rechecks_queue_after_release_race(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid_a = "aaaa3333-3333-3333-3333-333333333333"
            cid_b = "bbbb4444-4444-4444-4444-444444444444"
            app_dir, art_a = create_mock_env(
                tmp, cid_a, 10_000, 290_000, title="Tab A", gen_idx=5
            )
            _, art_b = create_mock_env(
                tmp, cid_b, 10_000, 290_000, title="Tab A", gen_idx=5
            )
            qpath = ac.queue_file_path(app_dir)
            bg_lock = ac.bg_watcher_lock_path(qpath)
            job_a = {
                "conversationId": cid_a,
                "appDataDir": str(app_dir),
                "statePath": str(art_a / "scratch" / ".auto_compact_state.json"),
                "expectedTitle": "Tab A",
                "expectedGenIdx": 5,
                "expectedCompactions": 0,
                "cfg": {"settleDelaySeconds": 0.0, "focusPollSeconds": 2.0},
            }
            job_b = dict(
                job_a,
                conversationId=cid_b,
                statePath=str(art_b / "scratch" / ".auto_compact_state.json"),
            )
            ac.enqueue_background_job(qpath, job_a, expires_at=1e12, now=0.0)
            orig_release = tw.release_worker_lock
            released_once = [False]

            def release_then_enqueue(lock_path: Path) -> None:
                orig_release(lock_path)
                if not released_once[0]:
                    released_once[0] = True
                    ac.enqueue_background_job(qpath, job_b, expires_at=1e12, now=0.0)

            with mock.patch.object(tw, "release_worker_lock", release_then_enqueue):
                outcomes = tw.run_queue_watcher(
                    qpath,
                    bg_lock,
                    clock=lambda: 100.0,
                    now_wall=lambda: 100.0,
                    sleeper=lambda _dt: None,
                    foreground_probe=lambda: ("antigravity.exe", "Tab A - Antigravity"),
                    gate_runner=lambda _j: (True, "triggered"),
                    lock_enabled=True,
                    pid_checker=lambda _pid: True,
                )
            self.assertEqual(outcomes, {cid_a: "triggered", cid_b: "triggered"})
            self.assertEqual(ac.load_queue(qpath), {})
            self.assertFalse(bg_lock.exists())

    def test_rmw_lock_stale_cleanup_and_queue_update(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            qpath = tmp / ".auto_compact_queue.json"
            lock_path = qpath.with_name(qpath.name + ".lock")
            lock_path.write_text(
                json.dumps({"pid": 999999, "startedAt": time.time() - 20.0}),
                encoding="utf-8",
            )
            ac.enqueue_background_job(
                qpath,
                {"conversationId": "cid-lock", "expectedTitle": "Lock test"},
                expires_at=time.time() + 600.0,
                now=1000.0,
            )
            self.assertFalse(lock_path.exists())
            self.assertIn("cid-lock", ac.load_queue(qpath))
            self.assertTrue(ac.remove_from_queue(qpath, "cid-lock"))
            self.assertNotIn("cid-lock", ac.load_queue(qpath))
            self.assertFalse(lock_path.exists())

    def test_macos_probe_single_call_and_paste_injection(self) -> None:
        with mock.patch.object(tw.sys, "platform", "darwin"), mock.patch.object(
            tw,
            "_mac_run_osascript",
            return_value=(0, "Antigravity\nMy Chat - Antigravity"),
        ) as osa:
            self.assertEqual(tw._probe_foreground(), ("antigravity", "My Chat - Antigravity"))
            self.assertEqual(osa.call_count, 1)
            script = osa.call_args.args[0]
            self.assertIn("frontmost", script)
            self.assertIn("front window", script)

        scripts: list[str] = []

        def fake_osa(script: str):
            scripts.append(script)
            if script == "clipboard info":
                return 0, "«class utf8», 12, Unicode text, 24"
            return 0, ""

        copied: list[str] = []
        with mock.patch.object(tw, "_mac_run_osascript", side_effect=fake_osa), mock.patch.object(
            tw, "_mac_pbpaste", return_value=(0, "old clipboard")
        ), mock.patch.object(
            tw,
            "_mac_pbcopy",
            side_effect=lambda text: copied.append(text) or True,
        ), mock.patch.object(
            tw, "detect_antigravity_send_shortcut", return_value="enter"
        ):
            ok, reason = tw._mac_inject_command_text("/compact ", focus_composer=False)
        self.assertTrue(ok)
        self.assertEqual(reason, "triggered")
        self.assertEqual(copied, ["/compact", "old clipboard"])
        paste_scripts = [s for s in scripts if "keystroke" in s]
        self.assertEqual(len(paste_scripts), 1)
        self.assertIn('keystroke "v" using command down', paste_scripts[0])
        self.assertNotIn("/compact", paste_scripts[0])
        key36_scripts = [s for s in scripts if "key code 36" in s]
        self.assertEqual(len(key36_scripts), 2)
        self.assertIn("delay 0.35", paste_scripts[0])
        self.assertIn("key code 36", paste_scripts[0])

    def test_macos_slash_command_chip_accept_and_trailing_args(self) -> None:
        scripts: list[str] = []

        def fake_osa(script: str):
            scripts.append(script)
            if script == "clipboard info":
                return 0, "«class utf8», 12, Unicode text, 24"
            return 0, ""

        copied: list[str] = []
        with mock.patch.object(tw, "_mac_run_osascript", side_effect=fake_osa), mock.patch.object(
            tw, "_mac_pbpaste", return_value=(0, "old clipboard")
        ), mock.patch.object(
            tw,
            "_mac_pbcopy",
            side_effect=lambda text: copied.append(text) or True,
        ), mock.patch.object(
            tw, "detect_antigravity_send_shortcut", return_value="enter"
        ):
            ok, reason = tw._mac_inject_command_text("/compact next", focus_composer=False)
        self.assertEqual((ok, reason), (True, "triggered"))
        self.assertEqual(copied, ["/compact", "next", "old clipboard"])
        key36_scripts = [s for s in scripts if "key code 36" in s]
        self.assertEqual(len(key36_scripts), 2)
        paste_scripts = [s for s in scripts if 'keystroke "v" using command down' in s]
        self.assertEqual(len(paste_scripts), 2)
        self.assertIn("delay 0.35", paste_scripts[0])
        self.assertIn("key code 36", paste_scripts[0])
        self.assertIn("delay 0.16", paste_scripts[1])
        self.assertNotIn("key code 36", paste_scripts[1])
        self.assertTrue(key36_scripts[-1].strip().endswith("key code 36"))

    def test_antigravity_app_storage_path_all_platforms(self) -> None:
        home = Path("/fake/home")
        tail = Path("Antigravity") / "app_storage.json"
        self.assertEqual(
            tw.antigravity_app_storage_path("win32", {"APPDATA": "/fake/roaming"}, home),
            Path("/fake/roaming") / tail,
        )
        self.assertEqual(
            tw.antigravity_app_storage_path("win32", {}, home),
            home / "AppData" / "Roaming" / tail,
        )
        self.assertEqual(
            tw.antigravity_app_storage_path("win32", {"APPDATA": ""}, home),
            home / "AppData" / "Roaming" / tail,
        )
        self.assertEqual(
            tw.antigravity_app_storage_path("darwin", {}, home),
            home / "Library" / "Application Support" / tail,
        )
        self.assertEqual(
            tw.antigravity_app_storage_path("linux", {"XDG_CONFIG_HOME": "/fake/xdg"}, home),
            Path("/fake/xdg") / tail,
        )
        self.assertEqual(
            tw.antigravity_app_storage_path("linux", {}, home),
            home / ".config" / tail,
        )
        self.assertEqual(
            tw.antigravity_app_storage_path("linux", {"XDG_CONFIG_HOME": ""}, home),
            home / ".config" / tail,
        )

    def test_normalize_send_shortcut_aliases_and_fallbacks(self) -> None:
        self.assertEqual(tw.normalize_send_shortcut("modEnter"), "modEnter")
        self.assertEqual(tw.normalize_send_shortcut("enter"), "enter")
        self.assertEqual(tw.normalize_send_shortcut('"modEnter"'), "modEnter")
        self.assertEqual(tw.normalize_send_shortcut("'modEnter'"), "modEnter")
        self.assertEqual(tw.normalize_send_shortcut(" Ctrl+Enter "), "modEnter")
        self.assertEqual(tw.normalize_send_shortcut("cmdEnter"), "modEnter")
        self.assertEqual(tw.normalize_send_shortcut("Mod+Enter"), "modEnter")
        self.assertEqual(tw.normalize_send_shortcut("Cmd+Enter"), "modEnter")
        self.assertEqual(tw.normalize_send_shortcut("METAENTER"), "modEnter")
        self.assertEqual(tw.normalize_send_shortcut(None), "enter")
        self.assertEqual(tw.normalize_send_shortcut(123), "enter")
        self.assertEqual(tw.normalize_send_shortcut(["modEnter"]), "enter")
        self.assertEqual(tw.normalize_send_shortcut({"mode": "modEnter"}), "enter")
        self.assertEqual(tw.normalize_send_shortcut("unknown"), "enter")
        self.assertEqual(tw.normalize_send_shortcut(""), "enter")
        self.assertEqual(tw.normalize_send_shortcut("   "), "enter")
        self.assertEqual(tw.normalize_send_shortcut('"enter"'), "enter")

    def test_detect_antigravity_send_shortcut_fail_safe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            self.assertEqual(
                tw.detect_antigravity_send_shortcut(tmp / "missing.json"), "enter"
            )
            mod = tmp / "mod.json"
            mod.write_text(json.dumps({"sendMessageShortcut": "modEnter"}), encoding="utf-8")
            self.assertEqual(tw.detect_antigravity_send_shortcut(mod), "modEnter")
            ent = tmp / "enter.json"
            ent.write_text(json.dumps({"sendMessageShortcut": "enter"}), encoding="utf-8")
            self.assertEqual(tw.detect_antigravity_send_shortcut(ent), "enter")
            nonstr = tmp / "nonstr.json"
            nonstr.write_text(json.dumps({"sendMessageShortcut": 123}), encoding="utf-8")
            self.assertEqual(tw.detect_antigravity_send_shortcut(nonstr), "enter")
            malformed = tmp / "bad.json"
            malformed.write_text("{not valid json", encoding="utf-8")
            self.assertEqual(tw.detect_antigravity_send_shortcut(malformed), "enter")
            nondict = tmp / "list.json"
            nondict.write_text(json.dumps(["modEnter"]), encoding="utf-8")
            self.assertEqual(tw.detect_antigravity_send_shortcut(nondict), "enter")
            big = tmp / "big.json"
            with big.open("wb") as fh:
                fh.truncate(2 * 1024 * 1024 + 1)
            self.assertEqual(tw.detect_antigravity_send_shortcut(big), "enter")

    def test_mac_submit_key_expr_helper(self) -> None:
        self.assertEqual(tw._mac_submit_key_expr("modEnter"), "key code 36 using command down")
        self.assertEqual(tw._mac_submit_key_expr("Mod+Enter"), "key code 36 using command down")
        self.assertEqual(tw._mac_submit_key_expr("enter"), "key code 36")
        self.assertEqual(tw._mac_submit_key_expr("weird"), "key code 36")

    def test_macos_inject_command_text_modenter_chip_and_submit(self) -> None:
        def _run(cmd_text: str, *, explicit=None, detected: str = "modEnter"):
            scripts: list[str] = []
            copied: list[str] = []

            def fake_osa(script: str):
                scripts.append(script)
                if script == "clipboard info":
                    return 0, "«class utf8», 12, Unicode text, 24"
                return 0, ""

            patchers = [
                mock.patch.object(tw, "_mac_run_osascript", side_effect=fake_osa),
                mock.patch.object(tw, "_mac_pbpaste", return_value=(0, "old clipboard")),
                mock.patch.object(
                    tw, "_mac_pbcopy", side_effect=lambda text: copied.append(text) or True
                ),
                mock.patch.object(
                    tw, "detect_antigravity_send_shortcut", return_value=detected
                ),
            ]
            for patcher in patchers:
                patcher.start()
                self.addCleanup(patcher.stop)
            if explicit is None:
                ok, reason = tw._mac_inject_command_text(cmd_text, focus_composer=False)
            else:
                ok, reason = tw._mac_inject_command_text(
                    cmd_text, focus_composer=False, send_shortcut=explicit
                )
            return ok, reason, scripts, copied

        ok, reason, scripts, copied = _run("/compact ")
        self.assertEqual((ok, reason), (True, "triggered"))
        self.assertEqual(copied, ["/compact", "old clipboard"])
        chip_scripts = [s for s in scripts if 'keystroke "v" using command down' in s]
        self.assertEqual(len(chip_scripts), 1)
        self.assertIn("  key code 36\n", chip_scripts[0])
        self.assertNotIn("key code 36 using command down", chip_scripts[0])
        self.assertEqual(
            scripts[-1],
            'tell application "System Events" to key code 36 using command down',
        )

        ok, reason, scripts, copied = _run("/compact next")
        self.assertEqual((ok, reason), (True, "triggered"))
        self.assertEqual(copied, ["/compact", "next", "old clipboard"])
        paste_scripts = [s for s in scripts if 'keystroke "v" using command down' in s]
        self.assertEqual(len(paste_scripts), 2)
        self.assertIn("  key code 36\n", paste_scripts[0])
        self.assertNotIn("key code 36 using command down", paste_scripts[0])
        self.assertEqual(
            scripts[-1],
            'tell application "System Events" to key code 36 using command down',
        )

        ok, reason, scripts, copied = _run("hello world")
        self.assertEqual((ok, reason), (True, "triggered"))
        self.assertEqual(copied, ["hello world", "old clipboard"])
        paste_scripts = [s for s in scripts if 'keystroke "v" using command down' in s]
        self.assertEqual(len(paste_scripts), 1)
        self.assertIn("  key code 36 using command down\n", paste_scripts[0])

        # Explicit send_shortcut overrides hardware detection
        ok, reason, scripts, _ = _run("/compact ", explicit="modEnter", detected="enter")
        self.assertEqual((ok, reason), (True, "triggered"))
        self.assertEqual(
            scripts[-1],
            'tell application "System Events" to key code 36 using command down',
        )
        ok, reason, scripts, _ = _run("hello world", explicit="enter", detected="modEnter")
        self.assertEqual((ok, reason), (True, "triggered"))
        self.assertIn("  key code 36\nend tell", scripts[-1])
        self.assertNotIn("using command down\nend tell", scripts[-1])

    def test_split_slash_command_helper(self) -> None:
        self.assertEqual(tw.split_slash_command("/compact"), ("/compact", ""))
        self.assertEqual(tw.split_slash_command("/compact "), ("/compact", ""))
        self.assertEqual(tw.split_slash_command("/compact 继续"), ("/compact", "继续"))
        self.assertEqual(tw.split_slash_command("  /compact  next step "), ("/compact", "next step"))
        self.assertEqual(tw.split_slash_command("/compact   next step  "), ("/compact", "next step"))
        self.assertEqual(tw.split_slash_command("hello world"), (None, "hello world"))
        self.assertEqual(
            tw.split_slash_command("please /compact now"), (None, "please /compact now")
        )

    def test_idle_cold_read_config_defaults_env_cli_and_model_overrides(self) -> None:
        self.assertEqual(ac.DEFAULT_CONFIG["idleColdReadMinutes"], 0)
        self.assertEqual(ac.DEFAULT_CONFIG["idleColdReadMode"], "advise")
        self.assertEqual(ac.DEFAULT_CONFIG["idleColdReadThreshold"], "35%")
        self.assertEqual(ac.VALID_IDLE_COLD_READ_MODES, ("advise", "guard", "off"))
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            missing_user = tmp / "missing-user.json"
            base_cfg = ac.load_config(plugin_root=ROOT, user_cfg_file=missing_user)
            self.assertEqual(base_cfg["idleColdReadMinutes"], 0)
            self.assertEqual(base_cfg["idleColdReadMode"], "advise")
            self.assertEqual(base_cfg["idleColdReadThreshold"], "35%")

            with mock.patch.dict(
                os.environ,
                {
                    "AUTO_COMPACT_IDLE_COLD_READ_MINUTES": "off",
                    "AUTO_COMPACT_IDLE_COLD_READ_MODE": "guard",
                    "AUTO_COMPACT_IDLE_COLD_READ_THRESHOLD": "180K",
                },
            ):
                off_cfg = ac.load_config(plugin_root=ROOT, user_cfg_file=missing_user)
            self.assertEqual(off_cfg["idleColdReadMinutes"], 0)
            self.assertEqual(off_cfg["idleColdReadMode"], "guard")
            self.assertEqual(off_cfg["idleColdReadThreshold"], "180K")

            with mock.patch.dict(
                os.environ,
                {
                    "AUTO_COMPACT_IDLE_COLD_READ_MINUTES": "15",
                    "AUTO_COMPACT_IDLE_COLD_READ_MODE": "advise",
                    "AUTO_COMPACT_IDLE_COLD_READ_THRESHOLD": "30%",
                },
            ):
                on_cfg = ac.load_config(plugin_root=ROOT, user_cfg_file=missing_user)
            self.assertEqual(on_cfg["idleColdReadMinutes"], 15)
            self.assertEqual(on_cfg["idleColdReadMode"], "advise")
            self.assertEqual(on_cfg["idleColdReadThreshold"], "30%")

            with mock.patch.dict(os.environ, {"AUTO_COMPACT_IDLE_COLD_READ_MINUTES": "0"}):
                zero_cfg = ac.load_config(plugin_root=ROOT, user_cfg_file=missing_user)
            self.assertEqual(zero_cfg["idleColdReadMinutes"], 0)

            with mock.patch.dict(os.environ, {"AUTO_COMPACT_IDLE_COLD_READ_MODE": "bogus"}):
                bad_mode_cfg = ac.load_config(plugin_root=ROOT, user_cfg_file=missing_user)
            self.assertEqual(bad_mode_cfg["idleColdReadMode"], "advise")

            ufile = tmp / "user-idle.json"
            self.assertEqual(ac._coerce_cli_value("idleColdReadMinutes", "off"), 0)
            self.assertEqual(ac._coerce_cli_value("idleColdReadMinutes", "0"), 0)
            self.assertEqual(ac._coerce_cli_value("idleColdReadMinutes", "25"), 25)
            for raw in ("-1", "1441", "1.5", "garbage", "nan", "inf"):
                with self.subTest(raw=raw):
                    with self.assertRaises(ValueError):
                        ac._coerce_cli_value("idleColdReadMinutes", raw)
            self.assertEqual(ac._coerce_cli_value("idleColdReadMode", "GUARD"), "guard")
            with self.assertRaises(ValueError):
                ac._coerce_cli_value("idleColdReadMode", "block")
            self.assertEqual(ac._coerce_cli_value("idleColdReadThreshold", "off"), "off")
            self.assertEqual(ac._coerce_cli_value("idleColdReadThreshold", "180K"), "180K")
            with self.assertRaises(ValueError):
                ac._coerce_cli_value("idleColdReadThreshold", "garbage")

            self.assertEqual(
                ac.run_cli_config(["--set", "idleColdReadMinutes=off"], user_cfg_file=ufile), 0
            )
            persisted_off = json.loads(ufile.read_text(encoding="utf-8"))
            self.assertEqual(persisted_off["idleColdReadMinutes"], 0)
            self.assertEqual(
                ac.run_cli_config(
                    [
                        "--set",
                        "idleColdReadMinutes=25",
                        "--set",
                        "idleColdReadMode=guard",
                        "--set",
                        "idleColdReadThreshold=180K",
                    ],
                    user_cfg_file=ufile,
                ),
                0,
            )
            persisted = json.loads(ufile.read_text(encoding="utf-8"))
            self.assertEqual(persisted["idleColdReadMinutes"], 25)
            self.assertEqual(persisted["idleColdReadMode"], "guard")
            self.assertEqual(persisted["idleColdReadThreshold"], "180K")
            before = ufile.read_text(encoding="utf-8")
            for argv in (
                ["--set", "idleColdReadMinutes=-5"],
                ["--set", "idleColdReadMinutes=1441"],
                ["--set", "idleColdReadMode=bad"],
                ["--set", "idleColdReadThreshold=garbage"],
            ):
                with self.subTest(argv=argv):
                    self.assertEqual(ac.run_cli_config(argv, user_cfg_file=ufile), 2)
            self.assertEqual(ufile.read_text(encoding="utf-8"), before)

            cfg = dict(
                ac.DEFAULT_CONFIG,
                thresholdsByModel={
                    "claude": {"idleColdReadMinutes": 5, "idleColdReadThreshold": "30%"}
                },
            )
            eff = ac.resolve_effective_config_for_model(cfg, "Claude Sonnet")
            self.assertEqual(eff["idleColdReadMinutes"], 5)
            self.assertEqual(eff["idleColdReadThreshold"], "30%")
            other = ac.resolve_effective_config_for_model(cfg, "Gemini Neon")
            self.assertEqual(other["idleColdReadMinutes"], 0)
            self.assertEqual(other["idleColdReadThreshold"], "35%")

    def test_idle_cold_read_guard_modes_threshold_compact_priority_and_failopen(self) -> None:
        import datetime

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            missing_log = tmp / "missing.log"
            base_ts = int(time.time()) - 3600
            cfg_advise = dict(
                ac.DEFAULT_CONFIG,
                language="zh",
                idleColdReadMinutes=10,
                idleColdReadMode="advise",
                idleColdReadThreshold="35%",
                accountSwitchGuard="off",
            )

            # Advise mode: non-blocking card, minutes/bar//compact wording, state + claim persisted
            case = tmp / "advise"
            app_dir, art_dir = create_switch_env(case, "cid-idle-adv", 220_000, base_ts)
            toasts: list[tuple[str, str]] = []
            payload = {
                "invocationNum": 0,
                "conversationId": "cid-idle-adv",
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续",
            }
            res = ac.evaluate_pre_hook(
                payload,
                cfg=dict(cfg_advise, desktopToast=True),
                app_data_dir=app_dir,
                now=base_ts + 25 * 60.0,
                toast_sender=lambda t, b: (toasts.append((t, b)) or True),
                ls_log_path=missing_log,
            )
            self.assertNotIn("terminationBehavior", res)
            md = res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("已闲置 25 分钟", md)
            self.assertIn("/compact", md)
            self.assertIn("不拦截", md)
            # Idle cold-read advisory stays inline in chat and does not spam OS desktop toasts
            self.assertEqual(toasts, [])
            st_path = art_dir / "scratch" / ".auto_compact_state.json"
            st = ac.load_state(st_path)["cid-idle-adv"]
            self.assertEqual(st["idleColdReadHandledLastCallTs"], base_ts)
            self.assertEqual(st["idleColdReadLastAction"], "advised")
            self.assertEqual(st["idleColdReadLastMinutes"], 25.0)
            claim = ac._idle_cold_claim_path(st_path, "cid-idle-adv", base_ts)
            self.assertTrue(claim.is_file())
            claim_payload = json.loads(claim.read_text(encoding="utf-8"))
            self.assertEqual(claim_payload["owner"], "auto-compact")
            self.assertEqual(claim_payload["ts"], float(base_ts))
            self.assertEqual(claim_payload["tier"], "high")
            self.assertFalse(claim_payload["blocked"])
            # Second invocation for the same last_llm_call_ts is deduped
            self.assertEqual(
                ac.evaluate_pre_hook(
                    payload,
                    cfg=cfg_advise,
                    app_data_dir=app_dir,
                    now=base_ts + 26 * 60.0,
                    ls_log_path=missing_log,
                ),
                {},
            )

            # Threshold respected: 150k < 35% (~179.2k) does not fire
            case_thr = tmp / "threshold"
            app_dir_t, art_t = create_switch_env(case_thr, "cid-idle-low", 150_000, base_ts)
            self.assertEqual(
                ac.evaluate_pre_hook(
                    {
                        "invocationNum": 0,
                        "conversationId": "cid-idle-low",
                        "artifactDirectoryPath": str(art_t),
                        "lastUserInput": "继续",
                    },
                    cfg=cfg_advise,
                    app_data_dir=app_dir_t,
                    now=base_ts + 25 * 60.0,
                    ls_log_path=missing_log,
                ),
                {},
            )
            # Per-model threshold/minutes override can lower the firing floor
            app_dir_ov, art_ov = create_switch_env(
                case_thr, "cid-idle-ov", 150_000, base_ts, model_name="Claude Sonnet"
            )
            res_ov = ac.evaluate_pre_hook(
                {
                    "invocationNum": 0,
                    "conversationId": "cid-idle-ov",
                    "artifactDirectoryPath": str(art_ov),
                    "lastUserInput": "继续",
                },
                cfg=dict(
                    cfg_advise,
                    thresholdsByModel={
                        "claude": {"idleColdReadMinutes": 5, "idleColdReadThreshold": "25%"}
                    },
                ),
                app_data_dir=app_dir_ov,
                now=base_ts + 6 * 60.0,
                ls_log_path=missing_log,
            )
            self.assertEqual(len(res_ov.get("injectSteps", [])), 1)
            self.assertIn("已闲置 6 分钟", res_ov["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"])

            # Short idle (< idleColdReadMinutes) does not fire
            case_short = tmp / "short"
            app_dir_s, art_s = create_switch_env(case_short, "cid-idle-short", 220_000, base_ts)
            self.assertEqual(
                ac.evaluate_pre_hook(
                    {
                        "invocationNum": 0,
                        "conversationId": "cid-idle-short",
                        "artifactDirectoryPath": str(art_s),
                        "lastUserInput": "继续",
                    },
                    cfg=cfg_advise,
                    app_data_dir=app_dir_s,
                    now=base_ts + 9 * 60.0,
                    ls_log_path=missing_log,
                ),
                {},
            )

            # Guard mode: one-shot soft-block with terminate; resend proceeds
            case_guard = tmp / "guard"
            app_dir_g, art_g = create_switch_env(case_guard, "cid-idle-guard", 220_000, base_ts)
            cfg_guard = dict(cfg_advise, idleColdReadMode="guard")
            payload_g = {
                "invocationNum": 0,
                "conversationId": "cid-idle-guard",
                "artifactDirectoryPath": str(art_g),
                "lastUserInput": "继续",
            }
            res_g = ac.evaluate_pre_hook(
                payload_g,
                cfg=cfg_guard,
                app_data_dir=app_dir_g,
                now=base_ts + 10 * 60.0 + 1.0,
                ls_log_path=missing_log,
                launcher=lambda _job: True,
            )
            self.assertEqual(res_g.get("terminationBehavior"), "terminate")
            md_g = res_g["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("已拦下", md_g)
            self.assertIn("再发一次", md_g)
            st_g_path = art_g / "scratch" / ".auto_compact_state.json"
            st_g = ac.load_state(st_g_path)["cid-idle-guard"]
            self.assertEqual(st_g["idleColdReadLastAction"], "guard_blocked")
            self.assertEqual(st_g["idleColdReadLastTier"], "high")
            self.assertEqual(
                ac.evaluate_pre_hook(
                    payload_g,
                    cfg=cfg_guard,
                    app_data_dir=app_dir_g,
                    now=base_ts + 10 * 60.0 + 5.0,
                    ls_log_path=missing_log,
                ),
                {},
            )

            # Handoff tier when at maxAutoCompactions
            case_ho = tmp / "handoff"
            app_dir_h, art_h = create_switch_env(
                case_ho, "cid-idle-ho", 220_000, base_ts, compactions=4
            )
            res_h = ac.evaluate_pre_hook(
                {
                    "invocationNum": 0,
                    "conversationId": "cid-idle-ho",
                    "artifactDirectoryPath": str(art_h),
                    "lastUserInput": "继续",
                },
                cfg=dict(cfg_advise, maxAutoCompactions=4, language="en"),
                app_data_dir=app_dir_h,
                now=base_ts + 25 * 60.0,
                ls_log_path=missing_log,
            )
            md_h = res_h["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("idle 25m", md_h)
            self.assertIn("handoff", md_h)
            self.assertNotIn("terminationBehavior", res_h)
            self.assertEqual(
                ac.load_state(art_h / "scratch" / ".auto_compact_state.json")["cid-idle-ho"][
                    "idleColdReadLastTier"
                ],
                "handoff",
            )

            # /compact is always exempt, records handled ts and creates atomic idle claim
            case_mc = tmp / "manual"
            app_dir_m, art_m = create_switch_env(case_mc, "cid-idle-mc", 220_000, base_ts)
            self.assertEqual(
                ac.evaluate_pre_hook(
                    {
                        "invocationNum": 0,
                        "conversationId": "cid-idle-mc",
                        "artifactDirectoryPath": str(art_m),
                        "lastUserInput": "/compact next step",
                    },
                    cfg=cfg_guard,
                    app_data_dir=app_dir_m,
                    now=base_ts + 25 * 60.0,
                    ls_log_path=missing_log,
                ),
                {},
            )
            st_m_path = art_m / "scratch" / ".auto_compact_state.json"
            st_m = ac.load_state(st_m_path)["cid-idle-mc"]
            self.assertEqual(st_m["idleColdReadHandledLastCallTs"], base_ts)
            self.assertEqual(st_m["idleColdReadLastAction"], "manual_compact")
            self.assertTrue(ac._idle_cold_claim_path(st_m_path, "cid-idle-mc", base_ts).is_file())
            self.assertEqual(
                ac.evaluate_pre_hook(
                    {
                        "invocationNum": 0,
                        "conversationId": "cid-idle-mc",
                        "artifactDirectoryPath": str(art_m),
                        "lastUserInput": "继续",
                    },
                    cfg=cfg_guard,
                    app_data_dir=app_dir_m,
                    now=base_ts + 26 * 60.0,
                    ls_log_path=missing_log,
                ),
                {},
            )

            # Account-switch guard takes priority and suppresses idle notification that turn
            case_sw = tmp / "switch-priority"
            case_sw.mkdir(parents=True, exist_ok=True)
            sw_dt = datetime.datetime.fromtimestamp(int(time.time()) - 900)
            sw_ts = sw_dt.timestamp()
            log_path = write_switch_log(case_sw, sw_dt)
            app_dir_w, art_w = create_switch_env(
                case_sw, "cid-idle-swprio", 220_000, int(sw_ts - 700)
            )
            res_sw = ac.evaluate_pre_hook(
                {
                    "invocationNum": 0,
                    "conversationId": "cid-idle-swprio",
                    "artifactDirectoryPath": str(art_w),
                    "lastUserInput": "继续",
                },
                cfg=dict(
                    ac.DEFAULT_CONFIG,
                    language="zh",
                    accountSwitchGuard="guard",
                    accountSwitchThreshold="40%",
                    idleColdReadMinutes=10,
                    idleColdReadMode="guard",
                    idleColdReadThreshold="35%",
                ),
                app_data_dir=app_dir_w,
                now=sw_ts + 25.0,
                ls_log_path=log_path,
                launcher=lambda _job: True,
            )
            self.assertEqual(res_sw.get("terminationBehavior"), "terminate")
            md_sw = res_sw["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("切号", md_sw)
            st_w_path = art_w / "scratch" / ".auto_compact_state.json"
            st_w = ac.load_state(st_w_path)["cid-idle-swprio"]
            # P0-7: account-switch guard handoff marks idle handled to avoid a duplicate idle block
            self.assertEqual(st_w.get("idleColdReadHandledLastCallTs"), float(sw_ts - 700))
            self.assertEqual(st_w.get("idleColdReadLastAction"), "suppressed_by_switch")
            self.assertEqual(st_w.get("idleColdReadLastTier"), "high")
            self.assertIsNotNone(st_w.get("idleColdReadLastMinutes"))
            self.assertTrue(ac._idle_cold_claim_path(st_w_path, "cid-idle-swprio", int(sw_ts - 700)).exists())

            # State save failure fails open (never terminate)
            case_fail = tmp / "failopen"
            app_dir_f, art_f = create_switch_env(case_fail, "cid-idle-failopen", 220_000, base_ts)
            with mock.patch.object(ac, "save_state", side_effect=OSError("disk full")):
                res_f = ac.evaluate_pre_hook(
                    {
                        "invocationNum": 0,
                        "conversationId": "cid-idle-failopen",
                        "artifactDirectoryPath": str(art_f),
                        "lastUserInput": "继续",
                    },
                    cfg=cfg_guard,
                    app_data_dir=app_dir_f,
                    now=base_ts + 25 * 60.0,
                    ls_log_path=missing_log,
                    launcher=lambda _job: True,
                )
            self.assertEqual(res_f, {})
            self.assertNotIn("terminationBehavior", res_f)

            # noticeStyle off + no toast in guard mode still terminates with errorMessage
            case_silent = tmp / "guard-silent"
            app_dir_sil, art_sil = create_switch_env(case_silent, "cid-idle-silent", 220_000, base_ts)
            res_sil = ac.evaluate_pre_hook(
                {
                    "invocationNum": 0,
                    "conversationId": "cid-idle-silent",
                    "artifactDirectoryPath": str(art_sil),
                    "lastUserInput": "继续",
                },
                cfg=dict(cfg_guard, noticeStyle="off", desktopToast=False),
                app_data_dir=app_dir_sil,
                now=base_ts + 25 * 60.0,
                ls_log_path=missing_log,
                launcher=lambda _job: True,
            )
            self.assertEqual(res_sil.get("terminationBehavior"), "terminate")
            self.assertIn("errorMessage", res_sil["injectSteps"][0])

    def test_idle_cold_claim_protocol_dedup_and_fail_open(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            missing_log = tmp / "missing.log"
            base_ts = int(time.time()) - 3600
            st_path = tmp / "brain" / "cid-claim-helper" / "scratch" / ".auto_compact_state.json"
            claim_path = ac._idle_cold_claim_path(st_path, "cid-claim-helper", 1234.9)
            self.assertEqual(
                claim_path.name,
                f".agy_idle_cold_{ac._account_switch_claim_prefix('cid-claim-helper')}_1234.claim",
            )
            self.assertTrue(
                ac._try_claim_idle_cold(
                    st_path,
                    "cid-claim-helper",
                    1000.0,
                    "auto-compact",
                    {"tier": "high", "blocked": False},
                    5000.0,
                )
            )
            claim_file = ac._idle_cold_claim_path(st_path, "cid-claim-helper", 1000.0)
            payload = json.loads(claim_file.read_text(encoding="utf-8"))
            self.assertEqual(payload["owner"], "auto-compact")
            self.assertEqual(payload["ts"], 1000.0)
            self.assertEqual(payload["claimedAt"], 5000.0)
            self.assertEqual(payload["tier"], "high")
            self.assertFalse(payload["blocked"])
            self.assertFalse(
                ac._try_claim_idle_cold(
                    st_path, "cid-claim-helper", 1000.0, "compact-guard", {}, 5001.0
                )
            )
            old_claim = st_path.parent / ".agy_idle_cold_old_500.claim"
            old_claim.write_text("{}", encoding="utf-8")
            old_mtime = 5000.0 - 86401.0
            os.utime(old_claim, (old_mtime, old_mtime))
            fresh_claim = st_path.parent / ".agy_idle_cold_fresh_700.claim"
            fresh_claim.write_text("{}", encoding="utf-8")
            fresh_mtime = 5000.0 - 100.0
            os.utime(fresh_claim, (fresh_mtime, fresh_mtime))
            self.assertTrue(
                ac._try_claim_idle_cold(st_path, "cid-new", 900.0, "auto-compact", {}, 5000.0)
            )
            self.assertFalse(old_claim.exists())
            self.assertTrue(fresh_claim.exists())

            with mock.patch.object(ac.os, "open", side_effect=PermissionError("denied")):
                self.assertTrue(
                    ac._try_claim_idle_cold(
                        st_path, "cid-fail", 800.0, "auto-compact", {}, 5000.0
                    )
                )

            # Sibling claim already exists -> silent dedup, no duplicate guard notice
            case = tmp / "sibling-race"
            app_dir, art_dir = create_switch_env(case, "cid-idle-race", 220_000, base_ts)
            race_st = art_dir / "scratch" / ".auto_compact_state.json"
            self.assertTrue(
                ac._try_claim_idle_cold(
                    race_st,
                    "cid-idle-race",
                    base_ts,
                    "compact-guard",
                    {"tier": "high", "blocked": True},
                    base_ts + 25 * 60.0,
                )
            )
            res_race = ac.evaluate_pre_hook(
                {
                    "invocationNum": 0,
                    "conversationId": "cid-idle-race",
                    "artifactDirectoryPath": str(art_dir),
                    "lastUserInput": "继续",
                },
                cfg=dict(
                    ac.DEFAULT_CONFIG,
                    accountSwitchGuard="off",
                    idleColdReadMinutes=10,
                    idleColdReadMode="guard",
                ),
                app_data_dir=app_dir,
                now=base_ts + 25 * 60.0,
                ls_log_path=missing_log,
            )
            self.assertEqual(res_race, {})
            st_race = ac.load_state(race_st)["cid-idle-race"]
            self.assertEqual(st_race["idleColdReadLastAction"], "deduped_by_sibling")
            self.assertEqual(st_race["idleColdReadHandledLastCallTs"], base_ts)

            # Advise mode with noticeStyle=off and desktopToast=False must not create a claim
            case_silent = tmp / "advise-silent"
            app_dir_s, art_s = create_switch_env(case_silent, "cid-idle-adv-silent", 220_000, base_ts)
            res_s = ac.evaluate_pre_hook(
                {
                    "invocationNum": 0,
                    "conversationId": "cid-idle-adv-silent",
                    "artifactDirectoryPath": str(art_s),
                    "lastUserInput": "继续",
                },
                cfg=dict(
                    ac.DEFAULT_CONFIG,
                    accountSwitchGuard="off",
                    idleColdReadMinutes=10,
                    idleColdReadMode="advise",
                    noticeStyle="off",
                    desktopToast=False,
                ),
                app_data_dir=app_dir_s,
                now=base_ts + 25 * 60.0,
                ls_log_path=missing_log,
            )
            self.assertEqual(res_s, {})
            st_s_path = art_s / "scratch" / ".auto_compact_state.json"
            self.assertFalse(ac._idle_cold_claim_path(st_s_path, "cid-idle-adv-silent", base_ts).exists())

    def test_idle_cold_read_notice_styles_and_bilingual_wording(self) -> None:
        info = {
            "totalInput": 220_000,
            "ctxCap": 512_000,
            "pct": 43.0,
            "compactionCount": 1,
            "tier": "high",
            "idleMinutes": 25.0,
        }
        for lang in ("zh", "en"):
            self.assertEqual(
                ac.build_idle_cold_read_notice("high", info, lang, style="off", blocked=False), ""
            )
            self.assertEqual(
                ac.build_idle_cold_read_notice("high", info, lang, style="off", blocked=True), ""
            )
            for style in ("card", "compact", "detailed"):
                advise = ac.build_idle_cold_read_notice(
                    "high", info, lang, style=style, blocked=False
                )
                blocked = ac.build_idle_cold_read_notice(
                    "high", info, lang, style=style, blocked=True
                )
                self.assertIn("/compact", advise)
                self.assertIn("/compact", blocked)
                if lang == "zh":
                    self.assertIn("已闲置 25 分钟", advise)
                    self.assertIn("已闲置 25 分钟", blocked)
                    self.assertIn("不拦截", advise)
                    self.assertIn("再发一次", blocked)
                else:
                    self.assertIn("idle 25m", advise)
                    self.assertIn("idle 25m", blocked)
                    self.assertIn("non-blocking", advise.lower())
                    self.assertIn("resend once", blocked)
                if style == "card":
                    self.assertIn("[!", advise)
                elif style == "compact":
                    self.assertTrue(advise.startswith("> "))
                else:
                    self.assertTrue(advise.startswith("**[Auto-Compact]"))
            for tier in ("high", "handoff"):
                for style in ("card", "compact", "detailed"):
                    text = ac.build_idle_cold_read_notice(
                        tier, info, lang, style=style, blocked=False
                    )
                    self.assertTrue(text)

        plain_zh = ac._build_idle_cold_plain_block("high", info, "zh")
        plain_en = ac._build_idle_cold_plain_block("handoff", info, "en")
        self.assertIn("已闲置 25 分钟", plain_zh)
        self.assertIn("idle 25m", plain_en)
        t_title, t_body = ac._build_toast_message("idle_advised", info, "en")
        self.assertIn("Idle", t_title)
        self.assertIn("idle 25m", t_body)
        t_title_b, t_body_b = ac._build_toast_message("idle_blocked", info, "zh")
        self.assertIn("已拦下", t_title_b)
        self.assertIn("已闲置 25 分钟", t_body_b)

    def test_history_ring_buffer_privacy_summary_dryrun_and_doctor_readonly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            app_dir = tmp / "app-hist"
            for i in range(25):
                ac._record_history_event(
                    app_dir,
                    {
                        "ts": 1000.0 + i,
                        "cidPrefix": f"abcdef123456{i:04d}",
                        "action": "auto_compact" if i % 2 else "queued",
                        "tier": "high",
                        "pct": 50.0 + i,
                        "totalInput": 250_000 + i,
                        "ctxCap": 512_000,
                        "cacheHitPct": 75.0,
                        "prompt": "TOP SECRET PROMPT",
                        "title": "Private conversation title",
                        "path": "C:\\Users\\secret\\file.txt",
                    },
                )
            history_file = app_dir / ".auto_compact_history.json"
            self.assertTrue(history_file.is_file())
            loaded = ac.load_history(app_dir)
            self.assertEqual(len(loaded), 20)
            self.assertEqual(loaded[0]["ts"], 1024.0)
            self.assertEqual(loaded[-1]["ts"], 1005.0)
            self.assertEqual(loaded[0]["cidPrefix"], "abcdef123456")
            allowed_keys = {
                "ts",
                "cidPrefix",
                "action",
                "tier",
                "pct",
                "totalInput",
                "ctxCap",
                "cacheHitPct",
            }
            raw_text = history_file.read_text(encoding="utf-8")
            for hidden in ("TOP SECRET", "Private conversation", "Users\\\\secret", "Users\\secret"):
                self.assertNotIn(hidden, raw_text)
            for entry in loaded:
                self.assertEqual(set(entry.keys()), allowed_keys)
                self.assertIsInstance(entry["pct"], float)
                self.assertEqual(entry["pct"], round(entry["pct"], 1))

            summary = ac.summarize_history(
                [
                    {"action": "auto_compact"},
                    {"action": "auto_compact"},
                    {"action": "queued"},
                    {"action": "switch_blocked"},
                    {"action": "switch_advised"},
                    {"action": "idle_blocked"},
                    {"action": "idle_advised"},
                    {"action": "handoff_limit"},
                ]
            )
            self.assertEqual(
                summary,
                {
                    "totalEvents": 8,
                    "autoCompacts": 2,
                    "queued": 1,
                    "coldReadsGuarded": 4,
                    "handoffs": 1,
                },
            )

            # dryRun stop hook must not write history; real stop hook records "queued" only
            dry_case = tmp / "dry"
            cid_dry = "dddd0000-0000-0000-0000-000000000001"
            app_dry, art_dry = create_mock_env(dry_case, cid_dry, 10_000, 290_000, gen_idx=5)
            dry_payload = {
                "conversationId": cid_dry,
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
                "continuationActive": False,
                "artifactDirectoryPath": str(art_dry),
                "lastUserInput": "敏感的标题文本 SECRET",
            }
            ac.evaluate_stop_hook(
                dry_payload,
                cfg=dict(ac.DEFAULT_CONFIG, minCallsSinceCompact=0, dryRun=True),
                app_data_dir=app_dry,
                now=1000.0,
                launcher=lambda _job: None,
            )
            self.assertFalse((app_dry / ".auto_compact_history.json").exists())

            real_case = tmp / "real"
            cid_real = "eeee0000-0000-0000-0000-000000000002"
            app_real, art_real = create_mock_env(real_case, cid_real, 10_000, 290_000, gen_idx=5)
            ac.evaluate_stop_hook(
                dict(dry_payload, conversationId=cid_real, artifactDirectoryPath=str(art_real)),
                cfg=dict(ac.DEFAULT_CONFIG, minCallsSinceCompact=0, dryRun=False),
                app_data_dir=app_real,
                now=1000.0,
                launcher=lambda _job: None,
            )
            real_hist = ac.load_history(app_real)
            self.assertEqual(len(real_hist), 1)
            self.assertEqual(real_hist[0]["action"], "queued")
            self.assertEqual(real_hist[0]["cidPrefix"], cid_real[:12])
            self.assertNotIn("SECRET", (app_real / ".auto_compact_history.json").read_text(encoding="utf-8"))

            # Real idle pre-hook action records idle_advised; dryRun pre-hook skips history
            idle_case = tmp / "idle-hist"
            base_ts = int(time.time()) - 3600
            app_i, art_i = create_switch_env(idle_case, "cid-hist-idle", 220_000, base_ts)
            ac.evaluate_pre_hook(
                {
                    "invocationNum": 0,
                    "conversationId": "cid-hist-idle",
                    "artifactDirectoryPath": str(art_i),
                    "lastUserInput": "继续",
                },
                cfg=dict(
                    ac.DEFAULT_CONFIG,
                    accountSwitchGuard="off",
                    idleColdReadMinutes=10,
                    idleColdReadMode="advise",
                ),
                app_data_dir=app_i,
                now=base_ts + 25 * 60.0,
                ls_log_path=tmp / "missing.log",
            )
            idle_hist = ac.load_history(app_i)
            self.assertEqual(len(idle_hist), 1)
            self.assertEqual(idle_hist[0]["action"], "idle_advised")
            self.assertEqual(idle_hist[0]["tier"], "high")

            dry_idle_case = tmp / "dry-idle-hist"
            app_di, art_di = create_switch_env(
                dry_idle_case, "cid-hist-idle-dry", 220_000, base_ts
            )
            ac.evaluate_pre_hook(
                {
                    "invocationNum": 0,
                    "conversationId": "cid-hist-idle-dry",
                    "artifactDirectoryPath": str(art_di),
                    "lastUserInput": "继续",
                },
                cfg=dict(
                    ac.DEFAULT_CONFIG,
                    accountSwitchGuard="off",
                    idleColdReadMinutes=10,
                    idleColdReadMode="advise",
                    dryRun=True,
                ),
                app_data_dir=app_di,
                now=base_ts + 25 * 60.0,
                ls_log_path=tmp / "missing.log",
            )
            self.assertFalse((app_di / ".auto_compact_history.json").exists())

            # run_doctor reads history strictly read-only and exposes status/summary/warnings
            doctor_case = tmp / "doctor-hist"
            diag_dir = doctor_case / "diag_app"
            (diag_dir / "brain").mkdir(parents=True)
            with mock.patch.dict(os.environ, {"AUTO_COMPACT_LS_LOG_PATH": ""}):
                report_empty = ac.run_doctor(
                    workspace_dir=doctor_case,
                    plugin_root=ROOT,
                    user_cfg_file=doctor_case / "missing-user.json",
                    app_data_dir=diag_dir,
                    live_probe=False,
                )
            self.assertFalse((diag_dir / ".auto_compact_history.json").exists())
            self.assertEqual(report_empty["recentHistory"], [])
            self.assertEqual(
                report_empty["historySummary"],
                {"totalEvents": 0, "autoCompacts": 0, "queued": 0, "coldReadsGuarded": 0, "handoffs": 0},
            )
            self.assertIn("idleColdReadThreshold", report_empty["resolvedOn512k"])
            self.assertIn("idleColdReadThreshold", report_empty["resolvedOn200k"])
            idle_status = report_empty["idleColdReadStatus"]
            for key in ("mode", "minutes", "threshold", "resolvedOn512k", "resolvedOn200k"):
                self.assertIn(key, idle_status)
            self.assertIn("healthWarnings", report_empty)

            ac._record_history_event(
                diag_dir,
                {
                    "ts": 2001.0,
                    "cidPrefix": "1234567890ab",
                    "action": "idle_blocked",
                    "tier": "high",
                    "pct": 43.0,
                    "totalInput": 220_000,
                    "ctxCap": 512_000,
                    "cacheHitPct": None,
                },
            )
            ac._record_history_event(
                diag_dir,
                {
                    "ts": 2002.0,
                    "cidPrefix": "1234567890ab",
                    "action": "auto_compact",
                    "tier": "",
                    "pct": 58.0,
                    "totalInput": 297_000,
                    "ctxCap": 512_000,
                    "cacheHitPct": 80.0,
                },
            )
            hist_before = (diag_dir / ".auto_compact_history.json").read_text(encoding="utf-8")
            with mock.patch.dict(os.environ, {"AUTO_COMPACT_LS_LOG_PATH": ""}):
                report_with_hist = ac.run_doctor(
                    workspace_dir=doctor_case,
                    plugin_root=ROOT,
                    user_cfg_file=doctor_case / "missing-user.json",
                    app_data_dir=diag_dir,
                    live_probe=False,
                )
            self.assertEqual(
                (diag_dir / ".auto_compact_history.json").read_text(encoding="utf-8"), hist_before
            )
            self.assertEqual(len(report_with_hist["recentHistory"]), 2)
            self.assertEqual(report_with_hist["recentHistory"][0]["ts"], 2002.0)
            self.assertEqual(
                report_with_hist["historySummary"],
                {
                    "totalEvents": 2,
                    "autoCompacts": 1,
                    "queued": 0,
                    "coldReadsGuarded": 1,
                    "handoffs": 0,
                },
            )

    def test_compute_health_warnings_all_codes_and_healthy_default(self) -> None:
        self.assertEqual(
            ac.compute_health_warnings(dict(ac.DEFAULT_CONFIG), ls_log_found=True), []
        )
        self.assertEqual(ac.compute_health_warnings(dict(ac.DEFAULT_CONFIG)), [])

        def codes(cfg: dict, **kwargs) -> set:
            warnings = ac.compute_health_warnings(cfg, **kwargs)
            for item in warnings:
                self.assertEqual(set(item.keys()), {"code", "severity", "en", "zh"})
                self.assertIn(item["severity"], ("warn", "info"))
                self.assertTrue(item["en"].strip())
                self.assertTrue(item["zh"].strip())
            return {item["code"] for item in warnings}

        self.assertIn(
            "reset_above_trigger",
            codes(dict(ac.DEFAULT_CONFIG, trigger="40%", resetBelow="50%")),
        )
        self.assertIn(
            "reset_above_trigger",
            codes(dict(ac.DEFAULT_CONFIG, trigger="55%", resetBelow="55%")),
        )
        self.assertNotIn(
            "reset_above_trigger",
            codes(dict(ac.DEFAULT_CONFIG, trigger="55%", resetBelow="off")),
        )
        self.assertIn(
            "switch_above_trigger",
            codes(dict(ac.DEFAULT_CONFIG, accountSwitchThreshold="60%", trigger="55%")),
        )
        self.assertNotIn(
            "switch_above_trigger",
            codes(
                dict(ac.DEFAULT_CONFIG, accountSwitchGuard="off", accountSwitchThreshold="60%")
            ),
        )
        self.assertNotIn(
            "switch_above_trigger",
            codes(dict(ac.DEFAULT_CONFIG, accountSwitchThreshold="40%", trigger="55%")),
        )
        self.assertIn(
            "ls_log_missing", codes(dict(ac.DEFAULT_CONFIG), ls_log_found=False)
        )
        self.assertNotIn(
            "ls_log_missing",
            codes(dict(ac.DEFAULT_CONFIG, accountSwitchGuard="off"), ls_log_found=False),
        )
        self.assertNotIn(
            "ls_log_missing", codes(dict(ac.DEFAULT_CONFIG), ls_log_found=None)
        )
        off_codes = codes(
            dict(ac.DEFAULT_CONFIG, idleColdReadMinutes=10, idleColdReadMode="off"),
            ls_log_found=True,
        )
        self.assertIn("idle_mode_off_with_minutes", off_codes)
        self.assertNotIn("idle_threshold_off_with_minutes", off_codes)
        thr_codes = codes(
            dict(
                ac.DEFAULT_CONFIG,
                idleColdReadMinutes=10,
                idleColdReadMode="advise",
                idleColdReadThreshold="off",
            ),
            ls_log_found=True,
        )
        self.assertIn("idle_threshold_off_with_minutes", thr_codes)
        self.assertNotIn("idle_mode_off_with_minutes", thr_codes)
        self.assertNotIn(
            "idle_threshold_off_with_minutes",
            codes(
                dict(
                    ac.DEFAULT_CONFIG,
                    idleColdReadMinutes=10,
                    idleColdReadMode="guard",
                    idleColdReadThreshold="35%",
                ),
                ls_log_found=True,
            ),
        )

    def test_cli_fail_open_on_malformed_stdin(self) -> None:
        for mode, expected in (("stop", {"decision": "allow"}), ("pre", {})):
            proc = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "auto_compact.py"), mode],
                input="{broken json",
                text=True,
                capture_output=True,
                timeout=5,
                check=False,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(json.loads(proc.stdout.strip()), expected)


def _step_usage_blob(uncached: int = 1000) -> bytes:
    return _pb_bytes(9, _pb_varint(2, uncached))


def _stop_payload(cid: str, art_dir: Path, text: str = "hello") -> dict:
    return {
        "terminationReason": "NO_TOOL_CALL",
        "fullyIdle": True,
        "conversationId": cid,
        "artifactDirectoryPath": str(art_dir),
        "lastUserInput": text,
    }


def _pre_payload(cid: str, art_dir: Path, text: str = "continue please") -> dict:
    return {
        "invocationNum": 0,
        "conversationId": cid,
        "artifactDirectoryPath": str(art_dir),
        "lastUserInput": text,
    }


class Wave1CoreHardeningTests(_LocaleIsolatedTestCase):
    """Regressions for Wave 1 P0/P1/P2 fixes (steps.idx vs gen_metadata.idx, soft retries, latch)."""

    def test_calls_since_compact_uses_steps_idx_not_gen_metadata_idx(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            # Real Antigravity layout: compaction step idx (280) exceeds MAX(gen_metadata.idx) (167)
            app_dir, _ = create_mock_env(tmp, "cid-real-idx", uncached=300_000, cached=0, gen_idx=167)
            cdb = app_dir / "conversations" / "cid-real-idx.db"
            con = sqlite3.connect(cdb)
            con.execute("DROP TABLE steps")
            con.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, metadata BLOB)")
            con.execute("INSERT INTO steps VALUES (?, 15, NULL)", (279,))
            con.execute("INSERT INTO steps VALUES (?, ?, NULL)", (280, ac.COMPACTION_STEP_TYPE))
            for i in range(85):
                con.execute("INSERT INTO steps VALUES (?, 15, ?)", (281 + i, _step_usage_blob()))
            con.execute("INSERT INTO steps VALUES (400, 15, NULL)")
            con.commit()
            con.close()
            m = ac.read_conversation_metrics(app_dir, "cid-real-idx")
            self.assertIsNotNone(m)
            self.assertEqual(m["lastGenIdx"], 167)
            self.assertEqual(m["compactionCount"], 1)
            self.assertEqual(m["callsSinceCompact"], 85)
            m_fast = ac.read_conversation_metrics(
                app_dir, "cid-real-idx", include_calls_since_compact=False
            )
            self.assertEqual(m_fast["callsSinceCompact"], 1)

            # Step metadata usage extraction: field 9, field 4 and 1->4 all count, zero usage does not
            f4 = _pb_varint(2, 10) + _pb_varint(5, 5)
            self.assertEqual(ac._step_metadata_usage_calls(_pb_bytes(9, f4)), 1)
            self.assertEqual(ac._step_metadata_usage_calls(_pb_bytes(4, f4)), 1)
            self.assertEqual(ac._step_metadata_usage_calls(_pb_bytes(1, _pb_bytes(4, f4))), 1)
            self.assertEqual(ac._step_metadata_usage_calls(_pb_bytes(9, _pb_varint(2, 0))), 0)
            self.assertEqual(ac._step_metadata_usage_calls(None), 0)

            # Synthetic fixture without steps.metadata: token-drop heuristic
            app_dir2, _ = create_mock_env(tmp, "cid-drop", uncached=10_000, cached=0, ctx_cap=200_000)
            cdb2 = app_dir2 / "conversations" / "cid-drop.db"
            con = sqlite3.connect(cdb2)
            con.execute("DELETE FROM gen_metadata")
            con.execute("INSERT INTO gen_metadata VALUES (0, ?)", (build_fake_gen_metadata(50_000, 50_000, ctx_cap=200_000),))
            con.execute("INSERT INTO gen_metadata VALUES (1, ?)", (build_fake_gen_metadata(10_000, 0, ctx_cap=200_000),))
            con.execute("DELETE FROM steps")
            con.execute("INSERT INTO steps VALUES (?, ?)", (2, ac.COMPACTION_STEP_TYPE))
            con.commit()
            con.close()
            m_drop = ac.read_conversation_metrics(app_dir2, "cid-drop")
            self.assertEqual(m_drop["callsSinceCompact"], 1)

            # No token drop: fall back to counting gen_metadata rows after the compaction idx
            con = sqlite3.connect(cdb2)
            con.execute("UPDATE gen_metadata SET data = ? WHERE idx = 1", (build_fake_gen_metadata(50_000, 50_000, ctx_cap=200_000),))
            con.execute("INSERT INTO gen_metadata VALUES (3, ?)", (build_fake_gen_metadata(50_000, 50_000, ctx_cap=200_000),))
            con.commit()
            con.close()
            m_cnt = ac.read_conversation_metrics(app_dir2, "cid-drop")
            self.assertEqual(m_cnt["callsSinceCompact"], 1)

            # Without any compaction step, callsSinceCompact falls back to the parsed series length
            con = sqlite3.connect(cdb2)
            con.execute("DELETE FROM steps WHERE step_type = ?", (ac.COMPACTION_STEP_TYPE,))
            con.commit()
            con.close()
            m_none = ac.read_conversation_metrics(app_dir2, "cid-drop")
            self.assertIsNotNone(m_none)
            self.assertEqual(m_none["compactionCount"], 0)
            self.assertEqual(m_none["callsSinceCompact"], 3)

    def test_step_llm_timestamp_validation(self) -> None:
        valid = _pb_varint(1, 1_769_900_000) + _pb_varint(2, 999_999_999)
        self.assertEqual(ac._parse_proto_timestamp(valid), round(1_769_900_000.999999999, 6))
        self.assertIsNone(ac._parse_proto_timestamp(_pb_varint(1, 1_769_900_000) + _pb_varint(2, 1_000_000_000)))
        self.assertIsNone(ac._parse_proto_timestamp(_pb_varint(1, 946_684_799) + _pb_varint(2, 0)))
        self.assertIsNone(ac._parse_proto_timestamp(_pb_varint(1, 4_102_444_801) + _pb_varint(2, 0)))
        self.assertIsNone(ac._parse_proto_timestamp(_pb_varint(3, 5)))

    def test_pre_hook_dequeue_marks_superseded_and_stop_hook_soft_retries(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "a1b2c3d4-1111-2222-3333-444455556666"
            app_dir, art_dir = create_mock_env(tmp, cid, uncached=300_000, cached=0, gen_idx=5)
            st_path = art_dir / "scratch" / ".auto_compact_state.json"
            qpath = ac.queue_file_path(app_dir)
            now_ts = time.time()
            cfg = dict(ac.DEFAULT_CONFIG, accountSwitchGuard="off", cooldownSeconds=900)
            ac.save_state(
                st_path,
                {
                    cid: {
                        "queuedAt": now_ts - 50,
                        "triggeredInCycle": True,
                        "compactionCount": 0,
                        "lastOutcome": "queued",
                        "lastAttemptAt": now_ts - 50,
                    }
                },
            )
            ac.enqueue_background_job(
                qpath,
                {"conversationId": cid, "appDataDir": str(app_dir), "statePath": str(st_path)},
                now_ts + 1000,
                now=now_ts - 50,
            )
            self.assertIn(cid, ac.load_queue(qpath))

            res = ac.evaluate_pre_hook(
                _pre_payload(cid, art_dir),
                cfg=cfg,
                app_data_dir=app_dir,
                now=now_ts,
                ls_log_path=tmp / "missing.log",
            )
            self.assertEqual(res, {})
            st = ac.load_state(st_path)[cid]
            self.assertEqual(st["lastOutcome"], "superseded_by_user")
            self.assertEqual(st["queuedAt"], 0)
            self.assertFalse(st["triggeredInCycle"])
            self.assertEqual(st["lastOutcomeAt"], now_ts)
            self.assertNotIn(cid, ac.load_queue(qpath))
            self.assertIn("superseded_by_user", ac.SOFT_SKIP_OUTCOMES)
            self.assertIn("db_changed", ac.SOFT_SKIP_OUTCOMES)

            # Still inside the 90s soft-retry window: no new job
            launched: list = []
            ac.evaluate_stop_hook(
                _stop_payload(cid, art_dir), cfg=cfg, app_data_dir=app_dir, now=now_ts + 50, launcher=launched.append
            )
            self.assertEqual(launched, [])

            # 100s later (>= softSkipRetrySeconds but < 900s cooldown) the job is re-queued
            ac.evaluate_stop_hook(
                _stop_payload(cid, art_dir), cfg=cfg, app_data_dir=app_dir, now=now_ts + 100, launcher=launched.append
            )
            self.assertEqual(len(launched), 1)
            st2 = ac.load_state(st_path)[cid]
            self.assertEqual(st2["queuedAt"], now_ts + 100)

            # Blank outcome with a stale queuedAt is also a soft retry, not a 900s blackout
            ac.clear_queue(qpath)
            cid_blank = "b2c3d4e5-2222-3333-4444-555566667777"
            app_dir_b, art_dir_b = create_mock_env(tmp, cid_blank, uncached=300_000, cached=0, gen_idx=5)
            st_path_b = art_dir_b / "scratch" / ".auto_compact_state.json"
            ac.save_state(st_path_b, {cid_blank: {"queuedAt": now_ts - 200, "lastOutcome": "", "compactionCount": 0}})
            launched_b: list = []
            ac.evaluate_stop_hook(
                _stop_payload(cid_blank, art_dir_b),
                cfg=cfg,
                app_data_dir=app_dir_b,
                now=now_ts + 100,
                launcher=launched_b.append,
            )
            self.assertEqual(len(launched_b), 1)

    def test_stop_hook_recovers_latched_trigger_when_compact_did_not_execute(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = dict(ac.DEFAULT_CONFIG, accountSwitchGuard="off")
            # New turn (gen idx 7) landed after the trigger attempt (gen idx 5) without a compaction
            cid = "c3d4e5f6-3333-4444-5555-666677778888"
            app_dir, art_dir = create_mock_env(tmp, cid, uncached=300_000, cached=0, gen_idx=7)
            st_path = art_dir / "scratch" / ".auto_compact_state.json"
            ac.save_state(
                st_path,
                {
                    cid: {
                        "triggeredInCycle": True,
                        "triggeredGenIdx": 5,
                        "compactionCount": 0,
                        "lastOutcome": "triggered",
                        "lastOutcomeAt": 0,
                        "queuedAt": 0,
                    }
                },
            )
            launched: list = []
            now_ts = time.time()
            ac.evaluate_stop_hook(
                _stop_payload(cid, art_dir), cfg=cfg, app_data_dir=app_dir, now=now_ts, launcher=launched.append
            )
            self.assertEqual(len(launched), 1)
            st = ac.load_state(st_path)[cid]
            self.assertFalse(st["triggeredInCycle"])
            self.assertEqual(st["triggeredGenIdx"], 0)
            self.assertEqual(st["queuedAt"], now_ts)

            # No new turn since the trigger: the latch stays engaged
            ac.clear_queue(ac.queue_file_path(app_dir))
            cid_same = "d4e5f6a7-4444-5555-6666-777788889999"
            app_dir_s, art_dir_s = create_mock_env(tmp, cid_same, uncached=300_000, cached=0, gen_idx=5)
            st_path_s = art_dir_s / "scratch" / ".auto_compact_state.json"
            ac.save_state(
                st_path_s,
                {
                    cid_same: {
                        "triggeredInCycle": True,
                        "triggeredGenIdx": 5,
                        "compactionCount": 0,
                        "lastOutcome": "triggered",
                        "lastOutcomeAt": 0,
                        "queuedAt": 0,
                    }
                },
            )
            launched_s: list = []
            ac.evaluate_stop_hook(
                _stop_payload(cid_same, art_dir_s),
                cfg=cfg,
                app_data_dir=app_dir_s,
                now=now_ts,
                launcher=launched_s.append,
            )
            self.assertEqual(launched_s, [])
            self.assertTrue(ac.load_state(st_path_s)[cid_same]["triggeredInCycle"])


class Wave1WorkerAndGuardTests(_LocaleIsolatedTestCase):
    """Regressions for trigger_worker gates and account-switch / idle cold-read coordination."""

    def test_titles_match_untruncated_prefix_never_matches_but_cjk_truncation_does(self) -> None:
        # Untruncated titles: a shared prefix is NOT a match (wrong-tab protection)
        self.assertFalse(tw.titles_match("Antigravity Auto-Compact", "Antigravity Auto-Compact v1.6.0 Audit"))
        self.assertFalse(tw.titles_match("Antigravity Auto-Compact v1.6.0 Audit", "Antigravity Auto-Compact"))
        self.assertFalse(tw.titles_match("Antigravity Auto-Compact v1.6", "Antigravity Auto-Compact v1.6.0 Audit"))
        # Explicit ellipsis truncation enables prefix matching
        self.assertTrue(tw.titles_match("Antigravity Auto-Compact...", "Antigravity Auto-Compact v1.6.0 Audit"))
        self.assertTrue(tw.titles_match("Antigravity Auto-Compact v1.6.0 Aud...", "Antigravity Auto-Compact v1.6.0 Audit"))
        # CJK: 4+ truncated ideographs (weighted length >= 8) match, 1-3 do not
        self.assertTrue(tw.titles_match("修复自动压缩...", "修复自动压缩插件配置"))
        self.assertTrue(tw.titles_match("修复自动压缩… - Antigravity", "修复自动压缩插件配置"))
        self.assertFalse(tw.titles_match("修...", "修复自动压缩插件配置"))
        self.assertFalse(tw.titles_match("修复...", "修复自动压缩插件配置"))
        self.assertTrue(tw.titles_match("Antigravity Auto-Compact v1.6.0 Audit", "Antigravity Auto-Compact v1.6.0 Audit"))

    def test_mac_composer_check_fails_closed_when_pbpaste_fails(self) -> None:
        with mock.patch.object(tw, "_mac_run_osascript", return_value=(0, "«class utf8», 5")), mock.patch.object(
            tw, "_mac_pbpaste", return_value=(1, "")
        ):
            self.assertEqual(tw._mac_check_composer_empty(), (False, "user_active"))

        copy_calls: list = []
        with mock.patch.object(
            tw, "_mac_run_osascript", side_effect=[(0, "«class utf8», 5"), (0, "")]
        ), mock.patch.object(
            tw, "_mac_pbpaste", side_effect=[(0, "saved clipboard"), (1, "")]
        ), mock.patch.object(tw, "_mac_pbcopy", side_effect=lambda text: copy_calls.append(text) or True):
            self.assertEqual(tw._mac_check_composer_empty(), (False, "user_active"))
        self.assertEqual(copy_calls[-1], "saved clipboard")

        # Happy path still restores the clipboard and reports ok
        copied: list = []

        def fake_pbcopy(text: str) -> bool:
            copied.append(text)
            return True

        def fake_pbpaste() -> tuple:
            return (0, copied[-1] if copied else "saved")

        with mock.patch.object(
            tw, "_mac_run_osascript", return_value=(0, "«class utf8», 5")
        ), mock.patch.object(tw, "_mac_pbcopy", side_effect=fake_pbcopy), mock.patch.object(
            tw, "_mac_pbpaste", side_effect=fake_pbpaste
        ):
            self.assertEqual(tw._mac_check_composer_empty(), (True, "ok"))
        self.assertTrue(copied[0].startswith("__AGY_AC_SENTINEL_"))
        self.assertEqual(copied[-1], "saved")

    def test_record_outcome_records_auto_compact_history_not_stop_hook(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "e5f6a7b8-5555-6666-7777-888899990000"
            app_dir, art_dir = create_mock_env(tmp, cid, uncached=300_000, cached=0, gen_idx=5)
            st_path = art_dir / "scratch" / ".auto_compact_state.json"
            launched: list = []
            ac.evaluate_stop_hook(
                _stop_payload(cid, art_dir),
                cfg=dict(ac.DEFAULT_CONFIG, backgroundQueue=False, accountSwitchGuard="off"),
                app_data_dir=app_dir,
                launcher=launched.append,
            )
            # Single-job mode: the job is handed to the worker, but no "auto_compact" is recorded yet
            self.assertEqual(len(launched), 1)
            self.assertEqual(ac.load_history(app_dir), [])

            job = launched[0]
            job["cacheHitPct"] = 12.0
            tw.record_outcome(job, True, "triggered")
            hist = ac.load_history(app_dir)
            self.assertEqual(len(hist), 1)
            self.assertEqual(hist[0]["action"], "auto_compact")
            self.assertEqual(hist[0]["cidPrefix"], cid[:12])
            self.assertEqual(hist[0]["totalInput"], 300_000)
            self.assertEqual(hist[0]["ctxCap"], 512_000)
            self.assertEqual(hist[0]["cacheHitPct"], 12.0)
            st = ac.load_state(st_path)[cid]
            self.assertEqual(st["lastOutcome"], "triggered")
            self.assertTrue(st["triggeredInCycle"])
            self.assertEqual(st["triggeredGenIdx"], 5)
            self.assertEqual(ac.summarize_history(hist)["autoCompacts"], 1)

            # dryRun never records a completed compaction; db_changed keeps the cycle open
            tw.record_outcome(dict(job, cfg={"dryRun": True}), True, "triggered")
            self.assertEqual(len(ac.load_history(app_dir)), 1)
            tw.record_outcome(dict(job, expectedGenIdx=9), False, "db_changed")
            st_db = ac.load_state(st_path)[cid]
            self.assertFalse(st_db["triggeredInCycle"])
            self.assertEqual(st_db["lastOutcome"], "db_changed")

    def test_account_switch_guard_then_resend_does_not_double_block_idle(self) -> None:
        import datetime

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sw_dt = datetime.datetime.fromtimestamp(int(time.time()) - 900)
            sw_ts = sw_dt.timestamp()
            log_path = write_switch_log(tmp, sw_dt)
            cid = "f6a7b8c9-6666-7777-8888-999900001111"
            last_call = int(sw_ts - 700)
            app_dir, art_dir = create_switch_env(tmp, cid, 220_000, last_call)
            st_path = art_dir / "scratch" / ".auto_compact_state.json"
            cfg = dict(
                ac.DEFAULT_CONFIG,
                language="en",
                accountSwitchGuard="guard",
                accountSwitchThreshold="40%",
                idleColdReadMinutes=10,
                idleColdReadMode="guard",
                idleColdReadThreshold="35%",
            )
            launched: list = []
            first = ac.evaluate_pre_hook(
                _pre_payload(cid, art_dir), cfg=cfg, app_data_dir=app_dir, now=sw_ts + 25.0, ls_log_path=log_path,
                launcher=launched.append,
            )
            self.assertEqual(first.get("terminationBehavior"), "terminate")
            self.assertIn("systemMessage", first["injectSteps"][0])
            st = ac.load_state(st_path)[cid]
            self.assertEqual(st["accountSwitchLastAction"], "guard_blocked")
            self.assertEqual(st["idleColdReadHandledLastCallTs"], float(last_call))
            self.assertTrue(ac._idle_cold_claim_path(st_path, cid, last_call).exists())
            self.assertEqual(len(ac.load_history(app_dir)), 1)

            # User resends as instructed: idle cold-read guard must not block again on the same call ts
            second = ac.evaluate_pre_hook(
                _pre_payload(cid, art_dir), cfg=cfg, app_data_dir=app_dir, now=sw_ts + 30 * 60.0, ls_log_path=log_path,
                launcher=launched.append,
            )
            self.assertEqual(second, {})
            self.assertEqual(len(launched), 1)
            st2 = ac.load_state(st_path)[cid]
            self.assertEqual(st2["accountSwitchLastAction"], "guard_blocked")
            self.assertEqual(st2["idleColdReadLastAction"], "suppressed_by_switch")
            self.assertEqual(st2["idleColdReadLastTier"], st["accountSwitchLastTier"])
            self.assertEqual(st2["idleColdReadLastMinutes"], st["idleColdReadLastMinutes"])
            self.assertEqual(len(ac.load_history(app_dir)), 1)

    def test_idle_guard_honors_skip_subagents_per_model_compact_and_word_boundary(self) -> None:
        self.assertIn("idleColdReadMode", ac._RESOLVABLE_MODEL_OVERRIDE_KEYS)
        self.assertTrue(ac._COMPACT_CMD_RE.match("/compact"))
        self.assertTrue(ac._COMPACT_CMD_RE.match("  /compact now"))
        self.assertTrue(ac._COMPACT_CMD_RE.match("/COMPACT"))
        self.assertFalse(ac._COMPACT_CMD_RE.match("/compaction"))
        self.assertFalse(ac._COMPACT_CMD_RE.match("/compact-status"))

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            base_ts = int(time.time()) - 3600
            last_call = base_ts
            missing_log = tmp / "missing.log"

            # skipSubagents=true suppresses the idle guard for nested conversations
            app_dir_n, art_dir_n = create_switch_env(tmp, "cid-nested", 220_000, last_call, nesting_depth=1)
            st_n = art_dir_n / "scratch" / ".auto_compact_state.json"
            cfg_sub = dict(ac.DEFAULT_CONFIG, accountSwitchGuard="off", idleColdReadMinutes=10, idleColdReadMode="guard")
            res_n = ac.evaluate_pre_hook(
                _pre_payload("cid-nested", art_dir_n), cfg=cfg_sub, app_data_dir=app_dir_n,
                now=base_ts + 25 * 60.0, ls_log_path=missing_log,
            )
            self.assertEqual(res_n, {})
            self.assertFalse(ac._idle_cold_claim_path(st_n, "cid-nested", last_call).exists())
            res_n2 = ac.evaluate_pre_hook(
                _pre_payload("cid-nested", art_dir_n), cfg=dict(cfg_sub, skipSubagents=False),
                app_data_dir=app_dir_n, now=base_ts + 25 * 60.0, ls_log_path=missing_log,
                launcher=lambda _job: True,
            )
            self.assertEqual(res_n2.get("terminationBehavior"), "terminate")

            # Per-model idleColdReadMinutes marks the idle call handled on an explicit /compact
            case_c = tmp / "compact-cmd"
            case_c.mkdir()
            app_dir_c, art_dir_c = create_switch_env(
                case_c, "cid-compact-cmd", 220_000, int(base_ts - 25 * 60), model_name="Claude Sonnet"
            )
            st_c = art_dir_c / "scratch" / ".auto_compact_state.json"
            cfg_model = dict(
                ac.DEFAULT_CONFIG,
                accountSwitchGuard="off",
                thresholdsByModel={"claude": {"idleColdReadMinutes": 10, "idleColdReadMode": "guard"}},
            )
            self.assertEqual(
                ac.resolve_effective_config_for_model(cfg_model, "Claude Sonnet")["idleColdReadMode"], "guard"
            )
            self.assertEqual(
                ac.resolve_effective_config_for_model(cfg_model, "Gemini Neon")["idleColdReadMinutes"], 0
            )
            res_c = ac.evaluate_pre_hook(
                _pre_payload("cid-compact-cmd", art_dir_c, "/compact"), cfg=cfg_model,
                app_data_dir=app_dir_c, now=base_ts, ls_log_path=missing_log,
            )
            self.assertEqual(res_c, {})
            st_c_data = ac.load_state(st_c)["cid-compact-cmd"]
            self.assertEqual(st_c_data["idleColdReadHandledLastCallTs"], float(int(base_ts - 25 * 60)))
            self.assertEqual(st_c_data["idleColdReadLastAction"], "manual_compact")
            self.assertTrue(
                ac._idle_cold_claim_path(st_c, "cid-compact-cmd", int(base_ts - 25 * 60)).exists()
            )

            # "/compaction" is NOT a /compact command: the idle guard still applies
            case_x = tmp / "compaction-cmd"
            case_x.mkdir()
            app_dir_x, art_dir_x = create_switch_env(
                case_x, "cid-compaction-cmd", 220_000, int(base_ts - 25 * 60), model_name="Claude Sonnet"
            )
            res_x = ac.evaluate_pre_hook(
                _pre_payload("cid-compaction-cmd", art_dir_x, "/compaction"), cfg=cfg_model,
                app_data_dir=app_dir_x, now=base_ts, ls_log_path=missing_log,
                launcher=lambda _job: True,
            )
            self.assertEqual(res_x.get("terminationBehavior"), "terminate")
            st_x = ac.load_state(art_dir_x / "scratch" / ".auto_compact_state.json")["cid-compaction-cmd"]
            self.assertEqual(st_x["idleColdReadLastAction"], "guard_blocked")
            self.assertNotEqual(st_x["idleColdReadLastAction"], "manual_compact")


class Wave1ClaimAndDetectionTests(_LocaleIsolatedTestCase):
    """Regressions for the compact-guard claim contract and account-switch log scanning."""

    def _switch_env(self, tmp: Path, cid: str, last_call_offset: int, total: int = 220_000):
        sw_dt = datetime.datetime.fromtimestamp(int(time.time()) - 900)
        sw_ts = sw_dt.timestamp()
        log_path = write_switch_log(tmp, sw_dt)
        last_call = int(sw_ts - 700 + last_call_offset)
        app_dir, art_dir = create_switch_env(tmp, cid, total, last_call)
        return log_path, sw_ts, last_call, app_dir, art_dir

    def test_sibling_silent_skipped_does_not_poison_dedup(self) -> None:
        self.assertEqual(
            ac._sibling_handled_ts(
                {"accountSwitchHandledTs": 100.0, "accountSwitchLastAction": "silent_skipped"},
                "accountSwitchHandledTs",
                "accountSwitchLastAction",
            ),
            0.0,
        )
        self.assertEqual(
            ac._sibling_handled_ts(
                {"accountSwitchHandledTs": 100.0, "accountSwitchLastAction": "advised"},
                "accountSwitchHandledTs",
                "accountSwitchLastAction",
            ),
            100.0,
        )
        self.assertEqual(
            ac._sibling_handled_ts(
                {"idleColdReadHandledLastCallTs": 50.0, "idleColdReadLastAction": "idle_blocked"},
                "idleColdReadHandledLastCallTs",
                "idleColdReadLastAction",
            ),
            50.0,
        )
        self.assertEqual(
            ac._sibling_handled_ts(
                {"idleColdReadHandledLastCallTs": 50.0, "idleColdReadLastAction": "silent_skipped"},
                "idleColdReadHandledLastCallTs",
                "idleColdReadLastAction",
            ),
            0.0,
        )
        self.assertEqual(
            ac._sibling_handled_ts({"idleColdReadHandledLastCallTs": "nan"}, "idleColdReadHandledLastCallTs", "x"),
            0.0,
        )

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            log_path, sw_ts, last_call, app_dir, art_dir = self._switch_env(tmp, "cid-sib-silent", 0)
            st_path = art_dir / "scratch" / ".auto_compact_state.json"
            st_path.parent.mkdir(parents=True, exist_ok=True)
            (st_path.parent / ".compact_guard_state.json").write_text(
                json.dumps(
                    {  # sibling stayed silent: it must not suppress our user-visible guard
                        "cid-sib-silent": {
                            "accountSwitchHandledTs": sw_ts,
                            "accountSwitchLastAction": "silent_skipped",
                            "idleColdReadHandledLastCallTs": last_call,
                            "idleColdReadLastAction": "silent_skipped",
                        }
                    }
                ),
                encoding="utf-8",
            )
            cfg = dict(
                ac.DEFAULT_CONFIG, accountSwitchGuard="guard", idleColdReadMinutes=10, idleColdReadMode="guard"
            )
            res = ac.evaluate_pre_hook(
                _pre_payload("cid-sib-silent", art_dir), cfg=cfg, app_data_dir=app_dir,
                now=sw_ts + 25.0, ls_log_path=log_path, launcher=lambda _job: True,
            )
            self.assertEqual(res.get("terminationBehavior"), "terminate")
            st = ac.load_state(st_path)["cid-sib-silent"]
            self.assertEqual(st["accountSwitchLastAction"], "guard_blocked")
            self.assertTrue(ac._account_switch_claim_path(st_path, "cid-sib-silent", int(sw_ts)).exists())

            # Sibling idle state (real action, idle > 24h ago) dedupes our idle guard
            log_path2, sw_ts2, last_call2, app_dir2, art_dir2 = self._switch_env(
                tmp, "cid-sib-idle", -24 * 3600 - 700
            )
            st_path2 = art_dir2 / "scratch" / ".auto_compact_state.json"
            st_path2.parent.mkdir(parents=True, exist_ok=True)
            (st_path2.parent / ".compact_guard_state.json").write_text(
                json.dumps({"cid-sib-idle": {"idleColdReadHandledLastCallTs": last_call2, "idleColdReadLastAction": "idle_advised"}}),
                encoding="utf-8",
            )
            res2 = ac.evaluate_pre_hook(
                _pre_payload("cid-sib-idle", art_dir2), cfg=dict(cfg, accountSwitchGuard="off"),
                app_data_dir=app_dir2, now=sw_ts2 + 25.0, ls_log_path=tmp / "missing.log",
            )
            self.assertEqual(res2, {})
            st2 = ac.load_state(st_path2)["cid-sib-idle"]
            self.assertEqual(st2["idleColdReadLastAction"], "deduped_by_sibling")
            self.assertFalse(ac._idle_cold_claim_path(st_path2, "cid-sib-idle", last_call2).exists())

    def test_claims_rollback_on_state_failure_and_use_shared_claim_dir_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            log_path, sw_ts, last_call, app_dir, art_dir = self._switch_env(tmp, "cid-rollback", 0)
            st_path = art_dir / "scratch" / ".auto_compact_state.json"
            cfg = dict(ac.DEFAULT_CONFIG, accountSwitchGuard="guard", idleColdReadMinutes=10, idleColdReadMode="guard")
            with mock.patch.object(ac, "save_state", side_effect=OSError("disk full")):
                res = ac.evaluate_pre_hook(
                    _pre_payload("cid-rollback", art_dir), cfg=cfg, app_data_dir=app_dir,
                    now=sw_ts + 25.0, ls_log_path=log_path, launcher=lambda _job: True,
                )
            self.assertEqual(res, {})
            self.assertFalse(st_path.exists())
            self.assertFalse(ac._account_switch_claim_path(st_path, "cid-rollback", int(sw_ts)).exists())
            self.assertFalse(ac._idle_cold_claim_path(st_path, "cid-rollback", last_call).exists())
            self.assertEqual(ac.load_history(app_dir), [])

            # Shared claim dir: normal brain/<cid>/scratch layout vs PLUGIN_DATA fallback
            self.assertEqual(
                ac._shared_claim_dir(Path("C:/x/brain/cid/scratch/.auto_compact_state.json"), Path("C:/app"), "cid"),
                Path("C:/x/brain/cid/scratch"),
            )
            self.assertEqual(
                ac._shared_claim_dir(Path("C:/app/auto_compact_state.json"), Path("C:/app"), "cid"),
                Path("C:/app/.agy_claims"),
            )
            app_dir_f, art_dir_f = create_switch_env(tmp, "cid-fallback", 220_000, last_call)
            with mock.patch.dict(os.environ):
                os.environ.pop("PLUGIN_DATA", None)
                res_f = ac.evaluate_pre_hook(
                    {"invocationNum": 0, "conversationId": "cid-fallback", "lastUserInput": "continue please"},
                    cfg=dict(ac.DEFAULT_CONFIG, accountSwitchGuard="guard"),
                    app_data_dir=app_dir_f,
                    now=sw_ts + 25.0,
                    ls_log_path=log_path,
                    launcher=lambda _job: True,
                )
            self.assertEqual(res_f.get("terminationBehavior"), "terminate")
            fallback_st = app_dir_f / "auto_compact_state.json"
            self.assertTrue(fallback_st.is_file())
            self.assertTrue(
                (app_dir_f / ".agy_claims").joinpath(
                    ac._account_switch_claim_path(fallback_st, "cid-fallback", int(sw_ts)).name
                ).exists()
            )
            self.assertFalse(ac._account_switch_claim_path(st_path, "cid-fallback", int(sw_ts)).exists())

            # Stale (>24h) claims are pruned before O_EXCL; the target path itself is never pruned
            claim_dir = st_path.parent
            claim_dir.mkdir(parents=True, exist_ok=True)
            stale = claim_dir / ".agy_account_switch_stale_1.claim"
            stale.write_text("{}", encoding="utf-8")
            old_ts = time.time() - 86_401
            os.utime(stale, (old_ts, old_ts))
            fresh = claim_dir / ".agy_account_switch_fresh_2.claim"
            fresh.write_text("{}", encoding="utf-8")
            target = ac._account_switch_claim_path(st_path, "cid-prune", 1000.0)
            target.write_text('{"owner": "compact-guard"}', encoding="utf-8")
            os.utime(target, (old_ts, old_ts))
            self.assertFalse(ac._try_claim_account_switch(st_path, "cid-prune", 1000.0, "auto-compact", {}, time.time()))
            self.assertFalse(stale.exists())
            self.assertTrue(fresh.exists())
            self.assertTrue(target.exists())
            self.assertEqual(json.loads(target.read_text(encoding="utf-8"))["owner"], "compact-guard")
            self.assertTrue(ac._try_claim_account_switch(st_path, "cid-prune", 1001.0, "auto-compact", {}, time.time()))

    def test_detect_latest_account_switch_bounds_canonicalizes_and_uses_scan_cache(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            now_dt = datetime.datetime(2026, 12, 29, 2, 0, 0)
            now_ts = now_dt.timestamp()
            # A log line 21h in the future (same year) must not resolve as "tomorrow"
            future_log = tmp / "future.log"
            future_log.write_text(
                "I1229 23:00:00.000000 1 login_session.go:431] [auth-login] attempt=7 done\n",
                encoding="utf-8",
            )
            os.utime(future_log, (now_ts, now_ts))
            sw_future = ac.detect_latest_account_switch(log_path=future_log, now=now_ts)
            self.assertIsNotNone(sw_future)
            self.assertLessEqual(sw_future["timestamp"], now_ts + 300.0)
            self.assertEqual(sw_future["timestamp"], round(sw_future["timestamp"], 6))

            # Canonical 6-decimal microsecond timestamps
            now_dt = datetime.datetime(2026, 12, 29, 14, 0, 0)
            now_ts = now_dt.timestamp()
            log_path = tmp / "language_server.log"
            log_path.write_text(
                "I1229 12:00:00.123456789 1 login_session.go:431] [auth-login] attempt=3 done\n"
                "I1229 12:00:05.000250 2 login_session.go:431] [auth-login] attempt=4 done\n",
                encoding="utf-8",
            )
            mtime = now_ts + 10
            os.utime(log_path, (mtime, mtime))
            expected = round(datetime.datetime(2026, 12, 29, 12, 0, 5, 250).timestamp(), 6)
            cache = tmp / "cache.json"
            first = ac.detect_latest_account_switch(log_path=log_path, now=mtime, cache_path=cache)
            self.assertEqual(first["attempt"], 4)
            self.assertEqual(first["timestamp"], expected)
            self.assertEqual(
                round(datetime.datetime(2026, 12, 29, 12, 0, 5, 250).timestamp(), 6),
                round(first["timestamp"], 6),
            )
            raw = json.loads(cache.read_text(encoding="utf-8"))
            self.assertEqual(raw["timestamp"], expected)
            self.assertEqual(raw["logSize"], log_path.stat().st_size)
            self.assertEqual(raw["logMtimeNs"], log_path.stat().st_mtime_ns)
            self.assertEqual(raw["lastScannedAt"], mtime)

            # Unchanged size/mtime: served from the scan cache with zero log I/O
            reads: list = []
            real_read = ac._read_log_segment

            def spy_read(target: Path, start: int, end: int) -> str:
                reads.append((start, end))
                return real_read(target, start, end)

            with mock.patch.object(ac, "_read_log_segment", side_effect=spy_read):
                cached = ac.detect_latest_account_switch(log_path=log_path, now=mtime + 5, cache_path=cache)
            self.assertEqual(reads, [])
            self.assertTrue(cached["fromCache"])
            self.assertEqual(cached["attempt"], 4)
            self.assertEqual(cached["timestamp"], expected)

            # Appended bytes only: scan just the new tail (with a small line-boundary overlap)
            old_size = log_path.stat().st_size
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write("I1229 12:00:09.500000 3 login_session.go:431] [auth-login] attempt=5 done\n")
            appended_mtime = mtime + 20
            os.utime(log_path, (appended_mtime, appended_mtime))
            reads.clear()
            with mock.patch.object(ac, "_read_log_segment", side_effect=spy_read):
                appended = ac.detect_latest_account_switch(
                    log_path=log_path, now=appended_mtime, cache_path=cache
                )
            self.assertEqual(appended["attempt"], 5)
            self.assertEqual(len(reads), 1)
            self.assertEqual(reads[0][0], max(0, old_size - 256))
            self.assertEqual(reads[0][1], log_path.stat().st_size)

            # Truncated/rotated log falls back to reverse slices and the old cache
            log_path.write_text(
                "I1229 12:00:01.000000 9 login_session.go:431] [auth-login] attempt=2 done\n", encoding="utf-8"
            )
            rotated_mtime = mtime + 30
            os.utime(log_path, (rotated_mtime, rotated_mtime))
            reads.clear()
            with mock.patch.object(ac, "_read_log_segment", side_effect=spy_read):
                rotated = ac.detect_latest_account_switch(log_path=log_path, now=rotated_mtime, cache_path=cache)
            self.assertEqual(rotated["attempt"], 2)
            self.assertEqual(len(reads), 1)
            self.assertEqual(reads[0][0], 0)

            # read_only never writes the cache
            ro_cache = tmp / "ro-cache.json"
            ac.detect_latest_account_switch(log_path=log_path, now=rotated_mtime, cache_path=ro_cache, read_only=True)
            self.assertFalse(ro_cache.exists())

            # Ambiguous wall-clock times resolve to a valid timestamp never beyond now + 5min
            dst_log = tmp / "dst.log"
            dst_log.write_text("I1101 01:30:00.000000 1 login_session.go:431] [auth-login] attempt=8 done\n", encoding="utf-8")
            dst_now = datetime.datetime(2026, 11, 1, 12, 0, 0).timestamp()
            os.utime(dst_log, (dst_now, dst_now))
            sw_dst = ac.detect_latest_account_switch(log_path=dst_log, now=dst_now)
            self.assertIsNotNone(sw_dst)
            self.assertEqual(sw_dst["timestamp"], round(sw_dst["timestamp"], 6))
            self.assertLessEqual(sw_dst["timestamp"], dst_now + 300.0)


class Wave1WorkerReliabilityTests(_LocaleIsolatedTestCase):
    """Regressions for worker backoff, watcher resilience and lockfile staleness rules."""

    def _job(self, app_dir: Path, st_path: Path, cid: str, **cfg) -> dict:
        base_cfg = {"settleDelaySeconds": 0, "focusPollSeconds": 2.0, "requireForeground": True, "requireTitleMatch": True}
        base_cfg.update(cfg)
        return {
            "conversationId": cid,
            "appDataDir": str(app_dir),
            "statePath": str(st_path),
            "expectedTitle": "Refactor auth middleware",
            "expectedGenIdx": 5,
            "expectedCompactions": 0,
            "totalInput": 300_000,
            "ctxCap": 512_000,
            "pct": 58.6,
            "cfg": base_cfg,
        }

    def test_run_job_draft_present_backoff_and_gate_exception(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "a7b8c9d0-7777-8888-9999-000011112222"
            app_dir, art_dir = create_mock_env(tmp, cid, uncached=300_000, cached=0, gen_idx=5)
            st_path = art_dir / "scratch" / ".auto_compact_state.json"
            tick = {"now": 0.0}

            def clock() -> float:
                return tick["now"]

            def sleeper(seconds: float) -> None:
                tick["now"] += max(0.0, seconds)

            gate_times: list = []

            def gate(job: dict) -> tuple:
                gate_times.append(tick["now"])
                if len(gate_times) == 1:
                    return False, "draft_present"
                return True, "triggered"

            job = self._job(app_dir, st_path, cid, waitForFocusSeconds=600)
            ok, reason = tw.run_job(job, clock=clock, sleeper=sleeper, gate_runner=gate, lock_enabled=False)
            self.assertEqual((ok, reason), (True, "triggered"))
            # The draft probe is not repeated immediately: >= 30s backoff before the next attempt
            self.assertEqual(len(gate_times), 2)
            self.assertGreaterEqual(gate_times[1] - gate_times[0], 30.0)
            self.assertLess(gate_times[1] - gate_times[0], 31.0)

            # Escalating backoff 30s -> 60s -> 120s while the draft keeps being present
            hits = {"n": 0}
            tick["now"] = 0.0
            gate_times.clear()

            def gate_sticky(job: dict) -> tuple:
                gate_times.append(tick["now"])
                hits["n"] += 1
                return (True, "triggered") if hits["n"] >= 4 else (False, "draft_present")

            ok2, reason2 = tw.run_job(
                self._job(app_dir, st_path, cid, waitForFocusSeconds=600), clock=clock, sleeper=sleeper,
                gate_runner=gate_sticky, lock_enabled=False,
            )
            self.assertEqual((ok2, reason2), (True, "triggered"))
            self.assertEqual(len(gate_times), 4)
            gaps = [round(gate_times[i + 1] - gate_times[i], 3) for i in range(3)]
            self.assertEqual(gaps, [30.0, 60.0, 120.0])

            # An unexpected gate error never propagates out of the single-job runner
            def boom(job: dict) -> tuple:
                raise RuntimeError("gate exploded")

            ok3, reason3 = tw.run_job(
                self._job(app_dir, st_path, cid, waitForFocusSeconds=0), clock=clock, sleeper=sleeper,
                gate_runner=boom, lock_enabled=False,
            )
            self.assertEqual((ok3, reason3), (False, "gate_error"))

    def test_run_queue_watcher_survives_gate_exception_and_backs_off_drafts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "b8c9d0e1-8888-9999-0000-111122223333"
            app_dir, art_dir = create_mock_env(tmp, cid, uncached=300_000, cached=0, gen_idx=5)
            st_path = art_dir / "scratch" / ".auto_compact_state.json"
            st_path.parent.mkdir(parents=True, exist_ok=True)
            qpath = app_dir / ".auto_compact_queue.json"
            lpath = ac.bg_watcher_lock_path(qpath)
            job = self._job(app_dir, st_path, cid)
            job["enqueuedAt"] = time.time() - 100
            job["expiresAt"] = time.time() + 1000
            ac.save_queue(qpath, {cid: job})
            tick = {"now": 0.0}

            def clock() -> float:
                return tick["now"]

            def sleeper(seconds: float) -> None:
                tick["now"] += max(0.0, seconds)

            gate_log: list = []

            def gate(j: dict) -> tuple:
                gate_log.append(tick["now"])
                if len(gate_log) == 1:
                    raise RuntimeError("gate exploded")
                if len(gate_log) == 2:
                    return False, "draft_present"
                if len(gate_log) == 3:
                    # Synthetic SendInput after the draft probe looks like user activity
                    return False, "user_active"
                return True, "triggered"

            with mock.patch.object(tw, "_probe_idle_seconds", return_value=None):
                outcomes = tw.run_queue_watcher(
                    qpath, lpath, clock=clock, now_wall=time.time, sleeper=sleeper,
                    foreground_probe=lambda: ("antigravity.exe", "Refactor auth middleware"),
                    gate_runner=gate, lock_enabled=False,
                )
            self.assertEqual(outcomes, {cid: "triggered"})
            self.assertEqual(len(gate_log), 4)
            # draft_present backs off 30s; a later user_active does NOT escalate the draft backoff
            self.assertEqual(round(gate_log[1] - gate_log[0], 3), 2.0)
            self.assertEqual(round(gate_log[2] - gate_log[1], 3), 30.0)
            self.assertEqual(round(gate_log[3] - gate_log[2], 3), 2.0)
            self.assertEqual(ac.load_queue(qpath), {})
            st = ac.load_state(st_path)[cid]
            self.assertEqual(st["lastOutcome"], "triggered")
            self.assertEqual([h["action"] for h in ac.load_history(app_dir)], ["auto_compact"])

    def test_acquire_worker_lock_respects_five_second_mtime_on_unparseable_lock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock = Path(td) / ".auto_compact_worker_x.lock"
            now = time.time()
            # Empty lockfile created < 5s ago: treat as a live holder (O_EXCL race), never reclaim
            lock.write_text("", encoding="utf-8")
            os.utime(lock, (now - 1.0, now - 1.0))
            self.assertFalse(tw.acquire_worker_lock(lock, 3600.0, now_wall=lambda: now))
            self.assertTrue(lock.exists())
            # Garbage JSON lockfile older than 5s: reclaim
            lock.write_text("{not json", encoding="utf-8")
            os.utime(lock, (now - 6.0, now - 6.0))
            self.assertTrue(tw.acquire_worker_lock(lock, 3600.0, now_wall=lambda: now))
            self.assertEqual(json.loads(lock.read_text(encoding="utf-8"))["pid"], os.getpid())
            # Live holder with a living pid is never reclaimed regardless of file age
            lock.write_text(json.dumps({"pid": os.getpid(), "startedAt": now - 3600}), encoding="utf-8")
            os.utime(lock, (now - 7200.0, now - 7200.0))
            self.assertFalse(tw.acquire_worker_lock(lock, 7200.0, now_wall=lambda: now, pid_checker=lambda pid: True))
            self.assertTrue(tw.acquire_worker_lock(lock, 7200.0, now_wall=lambda: now, pid_checker=lambda pid: False))


class Wave1ConfigAndIOTests(_LocaleIsolatedTestCase):
    """Regressions for strict CLI/config coercion, SQLite URI handling and tier floor fixes."""

    def test_cli_thresholds_by_model_inner_validation_and_tombstones(self) -> None:
        good = {
            "Claude": {"trigger": "60%", "idleColdReadMode": "guard", "idleColdReadMinutes": 10, "resetBelow": None},
            "GPT": None,
        }
        self.assertEqual(ac._coerce_cli_value("thresholdsByModel", json.dumps(good)), good)
        for raw in (
            '{"Claude": {"trigger": "120%"}}',
            '{"Claude": {"trigger": "garbage"}}',
            '{"Claude": {"unknown": 1}}',
            '{"Claude": {"idleColdReadMode": "block"}}',
            '{"Claude": {"idleColdReadMinutes": 1441}}',
            '{"Claude": {"cooldownSeconds": -1}}',
            '{"Claude": {"trigger": "60%"}, "claude": {"trigger": "50%"}}',
            '{"Claude": "x"}',
            "[]",
            "{bad",
            '{"": {"trigger": "60%"}}',
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    ac._coerce_cli_value("thresholdsByModel", raw)

        # Case-insensitive deep merge: tombstones delete workspace keys, overrides replace in place
        self.assertEqual(
            ac._deep_merge_model_overrides({"Claude": {"trigger": "60%"}, "Gemini": {"trigger": "50%"}}, {"claude": None}),
            {"Gemini": {"trigger": "50%"}},
        )
        merged = ac._deep_merge_model_overrides(
            {"Claude": {"trigger": "60%", "resetBelow": "30%"}}, {"claude": {"trigger": "70%"}}
        )
        self.assertEqual(merged, {"Claude": {"trigger": "70%", "resetBelow": "30%"}})
        self.assertEqual(ac._deep_merge_model_overrides(None, {"Claude": {"trigger": "70%"}}), {"Claude": {"trigger": "70%"}})
        self.assertEqual(ac._deep_merge_model_overrides({"Claude": None}, {"CLAUDE": {"trigger": "70%"}}), {"Claude": {"trigger": "70%"}})

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ws = tmp / "ws"
            (ws / ".agents").mkdir(parents=True)
            (ws / ".agents" / "auto-compact.json").write_text(
                json.dumps({"thresholdsByModel": {"Claude": {"trigger": "60%", "resetBelow": "30%"}}}),
                encoding="utf-8",
            )
            ufile = tmp / "user.json"
            # User tombstone deletes the workspace "Claude" entry entirely
            self.assertEqual(
                ac.run_cli_config(["--set", 'thresholdsByModel={"claude": null}'], user_cfg_file=ufile), 0
            )
            cfg = ac.load_config(plugin_root=ROOT, workspace_dir=ws, user_cfg_file=ufile)
            self.assertEqual(cfg["thresholdsByModel"], {})
            # User override replaces the workspace entry without creating a duplicate key
            self.assertEqual(
                ac.run_cli_config(["--set", 'thresholdsByModel={"claude": {"trigger": "70%"}}'], user_cfg_file=ufile), 0
            )
            cfg2 = ac.load_config(plugin_root=ROOT, workspace_dir=ws, user_cfg_file=ufile)
            self.assertEqual(cfg2["thresholdsByModel"], {"Claude": {"trigger": "70%", "resetBelow": "30%"}})
            self.assertEqual(
                ac.resolve_effective_config_for_model(cfg2, "Claude Sonnet")["trigger"], "70%"
            )

            # Invalid --set never touches the file (boolean typo must raise, not silently set False)
            before = ufile.read_text(encoding="utf-8")
            for argv in (
                ["--set", "enabled=ture"],
                ["--set", "dryRun=yes please"],
                ["--set", 'thresholdsByModel={"Claude": {"trigger": "120%"}}'],
                ["--set", "idleColdReadMinutes=10off"],
            ):
                with self.subTest(argv=argv):
                    self.assertEqual(ac.run_cli_config(argv, user_cfg_file=ufile), 2)
            self.assertEqual(ufile.read_text(encoding="utf-8"), before)
            self.assertEqual(ac._coerce_cli_value("enabled", "TRUE"), True)
            self.assertEqual(ac._coerce_cli_value("dryRun", "0"), False)
            fresh = tmp / "fresh.json"
            self.assertEqual(ac.run_cli_config(["--set", "enabled=ture"], user_cfg_file=fresh), 2)
            self.assertFalse(fresh.exists())

    def test_idle_cold_minutes_env_parsing_and_config_resilience(self) -> None:
        missing = Path(tempfile.gettempdir()) / "definitely-missing-ac-config.json"
        for raw, expected in (("10off", 0), ("OFF", 0), ("false", 0), ("15", 15), ("nan", 0), ("inf", 0), ("2000", 1440), ("-3", 0), (" 20 ", 20)):
            with self.subTest(raw=raw):
                with mock.patch.dict(os.environ, {"AUTO_COMPACT_IDLE_COLD_READ_MINUTES": raw}):
                    self.assertEqual(ac.load_config(plugin_root=ROOT, user_cfg_file=missing)["idleColdReadMinutes"], expected)
        self.assertEqual(ac._coerce_idle_cold_minutes(True, 7), 7)
        self.assertEqual(ac._coerce_idle_cold_minutes(float("nan"), 7), 7)
        self.assertEqual(ac._coerce_idle_cold_minutes("10off", 7), 7)
        self.assertEqual(ac._coerce_idle_cold_minutes("12.6"), 13)
        self.assertEqual(ac._coerce_bool("false", True), False)
        self.assertEqual(ac._coerce_bool("TRUE", False), True)
        self.assertEqual(ac._coerce_bool("garbage", True), True)
        self.assertEqual(ac._coerce_bool(None, False), False)
        self.assertEqual(ac._coerce_bool(float("nan"), True), True)

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ufile = tmp / "user.json"
            ufile.write_text(
                json.dumps(
                    {
                        "trigger": None,
                        "resetBelow": "inf",
                        "accountSwitchThreshold": "NaN",
                        "idleColdReadMinutes": "nan",
                        "idleColdReadMode": None,
                        "idleColdReadThreshold": float("nan"),
                        "enabled": "false",
                        "dryRun": "true",
                        "skipSubagents": "no",
                        "cooldownSeconds": "inf",
                        "focusPollSeconds": None,
                        "minCallsSinceCompact": "abc",
                        "thresholdsByModel": None,
                        "noticeStyle": 5,
                        "language": None,
                        "commandText": None,
                    }
                ),
                encoding="utf-8",
            )
            cfg = ac.load_config(plugin_root=ROOT, user_cfg_file=ufile)
            d = ac.DEFAULT_CONFIG
            self.assertFalse(cfg["enabled"])
            self.assertTrue(cfg["dryRun"])
            self.assertFalse(cfg["skipSubagents"])
            self.assertEqual(cfg["trigger"], d["trigger"])
            self.assertEqual(cfg["resetBelow"], d["resetBelow"])
            self.assertEqual(cfg["accountSwitchThreshold"], d["accountSwitchThreshold"])
            self.assertEqual(cfg["idleColdReadThreshold"], d["idleColdReadThreshold"])
            self.assertEqual(cfg["idleColdReadMinutes"], 0)
            self.assertEqual(cfg["idleColdReadMode"], "advise")
            self.assertEqual(cfg["cooldownSeconds"], d["cooldownSeconds"])
            self.assertEqual(cfg["focusPollSeconds"], d["focusPollSeconds"])
            self.assertEqual(cfg["minCallsSinceCompact"], d["minCallsSinceCompact"])
            self.assertEqual(cfg["thresholdsByModel"], {})
            self.assertEqual(cfg["noticeStyle"], "card")
            self.assertEqual(cfg["language"], "auto")
            self.assertEqual(cfg["commandText"], d["commandText"])

            # Legacy percentage keys still map onto canonical keys
            ufile.write_text(json.dumps({"triggerPct": 58, "enabled": True}), encoding="utf-8")
            legacy = ac.load_config(plugin_root=ROOT, user_cfg_file=ufile)
            self.assertEqual(legacy["trigger"], 58)
            self.assertTrue(legacy["enabled"])

            # Dedup alias env var is accepted alongside the canonical name
            with mock.patch.dict(os.environ, {"AUTO_COMPACT_DEDUPLICATE_WITH_COMPACT_GUARD": "false"}):
                self.assertFalse(ac.load_config(plugin_root=ROOT, user_cfg_file=missing)["deduplicateWithCompactGuard"])
            with mock.patch.dict(
                os.environ,
                {"AUTO_COMPACT_DEDUPLICATE_WITH_COMPACT_GUARD": "false", "AUTO_COMPACT_DEDUPLICATE_COMPACT_GUARD": "true"},
            ):
                self.assertTrue(ac.load_config(plugin_root=ROOT, user_cfg_file=missing)["deduplicateWithCompactGuard"])

    def test_sqlite_uri_escaping_immutable_fallback_and_corrupt_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "c9d0e1f2-9999-0000-1111-222233334444"
            app_dir, art_dir = create_mock_env(tmp / "data #100% done", cid, uncached=300_000, cached=0, gen_idx=5)
            m = ac.read_conversation_metrics(app_dir, cid)
            self.assertIsNotNone(m)
            self.assertEqual(m["totalInput"], 300_000)
            self.assertEqual(m["lastGenIdx"], 5)
            self.assertEqual(ac.read_summary_info(app_dir, cid)["title"], "Refactor auth middleware")
            self.assertEqual(ac._read_conversation_titles(app_dir, [cid]), {cid: "Refactor auth middleware"})

            # First URI probe failing (WAL lock / read-only) falls back to immutable=1
            real_connect = sqlite3.connect
            urls: list = []

            class LockedConn:
                def execute(self, *_a, **_k):
                    raise sqlite3.OperationalError("database is locked")

                def close(self) -> None:
                    pass

            def fake_connect(url: str, **kwargs):
                urls.append(url)
                if "immutable=1" not in url:
                    return LockedConn()
                return real_connect(url, **kwargs)

            with mock.patch.object(sqlite3, "connect", side_effect=fake_connect):
                m_imm = ac.read_conversation_metrics(app_dir, cid)
            self.assertIsNotNone(m_imm)
            self.assertEqual(len(urls), 2)
            self.assertIn("%23100%25", urls[0])
            self.assertIn("immutable=1", urls[1])

            # Corrupt JSON state/queue files recover to empty without crashing
            st_path = art_dir / "scratch" / ".auto_compact_state.json"
            st_path.parent.mkdir(parents=True, exist_ok=True)
            st_path.write_text("{not json", encoding="utf-8")
            self.assertEqual(ac.load_state(st_path), {})
            ac.save_state(st_path, {cid: {"lastOutcome": "ok"}})
            self.assertEqual(ac.load_state(st_path)[cid]["lastOutcome"], "ok")
            qpath = app_dir / ".auto_compact_queue.json"
            qpath.write_text("[1, 2", encoding="utf-8")
            self.assertEqual(ac.load_queue(qpath), {})
            self.assertFalse(ac.remove_from_queue(qpath, cid))
            self.assertEqual(ac.clear_queue(qpath), 0)
            self.assertEqual(ac.load_queue(qpath), {})
            ac.enqueue_background_job(qpath, {"conversationId": cid}, 1.0, now=0.0)
            self.assertEqual(ac.clear_queue(qpath), 1)
            self.assertEqual(ac.load_queue(qpath), {})
            hist = ac._history_file_path(app_dir)
            hist.write_text('{"events": "nope"}', encoding="utf-8")
            self.assertEqual(ac.load_history(app_dir), [])

            # Corrupt SQLite file fails closed to None instead of raising
            (app_dir / "conversations" / f"{cid}.db").write_bytes(b"this is not a sqlite file" * 50)
            self.assertIsNone(ac.read_conversation_metrics(app_dir, cid))
            self.assertIsNone(ac._open_readonly_sqlite(app_dir / "conversations" / f"{cid}.db"))

    def test_trigger_off_does_not_collapse_account_switch_tier_floor(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sw_dt = datetime.datetime.fromtimestamp(int(time.time()) - 900)
            sw_ts = sw_dt.timestamp()
            log_path = write_switch_log(tmp, sw_dt)
            cid = "d0e1f2a3-0000-1111-2222-333344445555"
            app_dir, art_dir = create_switch_env(tmp, cid, 220_000, int(sw_ts - 700))
            res = ac.evaluate_pre_hook(
                _pre_payload(cid, art_dir),
                cfg=dict(ac.DEFAULT_CONFIG, trigger="off", accountSwitchGuard="guard", accountSwitchThreshold="40%"),
                app_data_dir=app_dir,
                now=sw_ts + 25.0,
                ls_log_path=log_path,
                launcher=lambda _job: True,
            )
            self.assertEqual(res.get("terminationBehavior"), "terminate")
            st = ac.load_state(art_dir / "scratch" / ".auto_compact_state.json")[cid]
            # 43% >= 40% guard floor is "high", not "handoff" (handoff requires the compaction limit)
            self.assertEqual(st["accountSwitchLastTier"], "high")

            cid_ho = "e1f2a3b4-1111-2222-3333-444455556666"
            app_dir_ho, art_dir_ho = create_switch_env(tmp, cid_ho, 220_000, int(sw_ts - 700), compactions=4)
            res_ho = ac.evaluate_pre_hook(
                _pre_payload(cid_ho, art_dir_ho),
                cfg=dict(ac.DEFAULT_CONFIG, trigger="off", accountSwitchGuard="advise", accountSwitchThreshold="40%"),
                app_data_dir=app_dir_ho,
                now=sw_ts + 25.0,
                ls_log_path=log_path,
            )
            self.assertNotIn("terminationBehavior", res_ho)
            st_ho = ac.load_state(art_dir_ho / "scratch" / ".auto_compact_state.json")[cid_ho]
            self.assertEqual(st_ho["accountSwitchLastTier"], "handoff")
            self.assertEqual(st_ho["accountSwitchLastAction"], "advised")


class V161HardeningTests(_LocaleIsolatedTestCase):
    """Regressions for v1.6.1 log rotation/TTL, Windows gates, watcher reliability and parity."""

    def test_rotated_log_growing_past_cache_detects_new_switch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            log_path = tmp / "language_server.log"
            cache = tmp / "cache.json"
            now_dt = datetime.datetime(2026, 12, 29, 12, 0, 0)
            now_ts = now_dt.timestamp()

            def _entry(dt: datetime.datetime, attempt: int) -> str:
                stamp = dt.strftime("%m%d %H:%M:%S.%f")
                return f"I{stamp} 100 login_session.go:431] [auth-login] attempt={attempt} done\n"

            filler = "I1229 11:59:00.000000 101 server.go:1] noise " + ("x" * 200) + "\n"
            old_dt = now_dt - datetime.timedelta(seconds=30)
            log_path.write_text(_entry(old_dt, 1) + filler * 20, encoding="utf-8")
            os.utime(log_path, (now_ts, now_ts))
            first = ac.detect_latest_account_switch(log_path=log_path, now=now_ts, cache_path=cache)
            self.assertEqual(first["attempt"], 1)
            raw = json.loads(cache.read_text(encoding="utf-8"))
            self.assertEqual(raw["logHeaderHash"], ac._log_header_hash(log_path))
            old_size = log_path.stat().st_size

            # Recreated/rotated log: new auth entry sits at the start, file grows past cached logSize
            new_text = _entry(now_dt - datetime.timedelta(seconds=5), 2) + filler * 30
            self.assertGreater(len(new_text.encode("utf-8")), old_size)
            log_path.write_text(new_text, encoding="utf-8")
            rotated_mtime = now_ts + 5.0
            os.utime(log_path, (rotated_mtime, rotated_mtime))
            sw = ac.detect_latest_account_switch(
                log_path=log_path, now=rotated_mtime, cache_path=cache
            )
            self.assertIsNotNone(sw)
            self.assertEqual(sw["attempt"], 2)

    def test_append_scan_capped_at_one_mib_falls_back_to_reverse(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            log_path = tmp / "language_server.log"
            cache = tmp / "cache.json"
            now_dt = datetime.datetime(2026, 12, 29, 12, 0, 0)
            now_ts = now_dt.timestamp()

            def _entry(dt: datetime.datetime, attempt: int) -> str:
                stamp = dt.strftime("%m%d %H:%M:%S.%f")
                return f"I{stamp} 200 login_session.go:431] [auth-login] attempt={attempt} done\n"

            filler_line = "I1229 11:59:00.000000 201 server.go:1] noise " + ("q" * 200) + "\n"
            log_path.write_text(
                _entry(now_dt - datetime.timedelta(seconds=30), 1) + filler_line * 20,
                encoding="utf-8",
            )
            os.utime(log_path, (now_ts, now_ts))
            first = ac.detect_latest_account_switch(log_path=log_path, now=now_ts, cache_path=cache)
            self.assertEqual(first["attempt"], 1)
            raw = json.loads(cache.read_text(encoding="utf-8"))
            old_size = log_path.stat().st_size

            noise = filler_line * ((1_048_576 // len(filler_line)) + 2)
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(noise + _entry(now_dt - datetime.timedelta(seconds=2), 9))
            new_size = log_path.stat().st_size
            self.assertGreater(new_size - old_size, 1_048_576)
            appended_mtime = now_ts + 10.0
            os.utime(log_path, (appended_mtime, appended_mtime))

            self.assertEqual(ac._log_header_hash(log_path), raw["logHeaderHash"])
            self.assertIsNone(
                ac._scan_cache_append_offset(
                    raw,
                    str(log_path),
                    new_size,
                    log_path.stat().st_mtime_ns,
                    header_hash=raw["logHeaderHash"],
                    ino=raw.get("logIno"),
                )
            )
            reads: list = []
            real_read = ac._read_log_segment

            def spy_read(target: Path, start: int, end: int) -> str:
                reads.append((start, end))
                return real_read(target, start, end)

            with mock.patch.object(ac, "_read_log_segment", side_effect=spy_read):
                sw = ac.detect_latest_account_switch(
                    log_path=log_path, now=appended_mtime, cache_path=cache
                )
            self.assertIsNotNone(sw)
            self.assertEqual(sw["attempt"], 9)
            self.assertTrue(reads)
            for start, end in reads:
                self.assertLessEqual(end - start, 65_536 + 256)

    def test_account_switch_cached_fallback_enforces_72h_ttl(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            log_path = tmp / "language_server.log"
            cache = tmp / "cache.json"
            now_ts = datetime.datetime(2026, 12, 29, 12, 0, 0).timestamp()
            old_ts = now_ts - ac._ACCOUNT_SWITCH_CACHE_TTL_S - 120.0
            noise = "I1229 11:00:00.000000 1 server.go:1] noise " + ("z" * 240) + "\n"
            log_path.write_text(noise * 3, encoding="utf-8")
            os.utime(log_path, (now_ts - 10.0, now_ts - 10.0))
            st = log_path.stat()
            raw = {
                "timestamp": old_ts,
                "attempt": 5,
                "logPath": str(log_path),
                "logSize": st.st_size,
                "logMtimeNs": st.st_mtime_ns,
                "logHeaderHash": ac._log_header_hash(log_path),
            }
            cache.write_text(json.dumps(raw), encoding="utf-8")

            # Exact-stat fast path must expire stale cached timestamps too
            self.assertIsNone(
                ac._scan_cache_exact(
                    raw, str(log_path), st.st_size, st.st_mtime_ns, now_ts
                )
            )
            self.assertIsNone(
                ac.detect_latest_account_switch(log_path=log_path, now=now_ts, cache_path=cache)
            )

            # Append-no-match fallback must enforce the same TTL
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(noise)
            os.utime(log_path, (now_ts - 5.0, now_ts - 5.0))
            self.assertIsNone(
                ac.detect_latest_account_switch(log_path=log_path, now=now_ts, cache_path=cache)
            )

            # Within TTL the exact-stat cache fast path still returns fromCache
            st2 = log_path.stat()
            raw["timestamp"] = now_ts - 60.0
            raw["logSize"] = st2.st_size
            raw["logMtimeNs"] = st2.st_mtime_ns
            fresh = ac._scan_cache_exact(
                raw, str(log_path), st2.st_size, st2.st_mtime_ns, now_ts
            )
            self.assertIsNotNone(fresh)
            self.assertTrue(fresh["fromCache"])

    @unittest.skipUnless(sys.platform == "win32", "Windows Gate 5 helper")
    def test_windows_gate5_non_text_post_copy_returns_draft_present(self) -> None:
        snapshots = iter([("text", "saved clipboard"), ("non_text", None)])
        with mock.patch.object(
            tw, "_win_clipboard_snapshot", side_effect=lambda: next(snapshots)
        ), mock.patch.object(tw, "_win_clipboard_set_text", return_value=True) as set_clip, mock.patch.object(
            tw, "_win_send_combo"
        ), mock.patch.object(tw, "_win_send_vk") as send_vk, mock.patch.object(
            tw, "user32"
        ) as fake_user32, mock.patch.object(tw.time, "sleep"):
            fake_user32.GetForegroundWindow.return_value = 4242
            ok, reason = tw._win_check_composer_empty(4242)
        self.assertEqual((ok, reason), (False, "draft_present"))
        self.assertTrue(send_vk.called)
        self.assertEqual(set_clip.call_args_list[-1].args[0], "saved clipboard")

    @unittest.skipUnless(sys.platform == "win32", "Windows gate runner")
    def test_windows_execute_gates_aborts_on_title_change_after_gate5(self) -> None:
        job = {
            "expectedTitle": "Chat A",
            "cfg": {
                "requireForeground": True,
                "requireTitleMatch": True,
                "idleSeconds": 2.5,
                "strictDraftCheck": True,
                "commandText": "/compact ",
                "dryRun": False,
            },
        }
        # Title changes after Gate 5 but before typing

        def _run(fg_sequence: list) -> tuple:
            with mock.patch.object(
                tw, "_win_foreground_info", side_effect=fg_sequence
            ), mock.patch.object(tw, "_win_send_unicode_text") as send_text, mock.patch.object(
                tw, "_win_send_vk"
            ) as send_vk:
                fake_u32 = mock.MagicMock()
                fake_u32.GetForegroundWindow.return_value = 4242
                with mock.patch.object(tw, "user32", fake_u32), mock.patch.object(
                    tw, "_win_any_modifier_held", return_value=False
                ), mock.patch.object(tw, "_win_idle_seconds", return_value=10.0), mock.patch.object(
                    tw, "_win_check_composer_empty", return_value=(True, "ok")
                ), mock.patch.object(tw.time, "sleep"), mock.patch.object(
                    tw, "detect_antigravity_send_shortcut", return_value="enter"
                ):
                    ok, reason = tw.execute_windows_gates(job)
                return ok, reason, send_text, send_vk

        ok1, reason1, send_text1, send_vk1 = _run(
            [
                (4242, "antigravity.exe", "Chat A - Antigravity"),
                (4242, "antigravity.exe", "Chat B - Antigravity"),
            ]
        )
        self.assertEqual((ok1, reason1), (False, "different_tab"))
        send_text1.assert_not_called()
        send_vk1.assert_not_called()

        ok2, reason2, send_text2, send_vk2 = _run(
            [
                (4242, "antigravity.exe", "Chat A - Antigravity"),
                (4242, "antigravity.exe", "Chat A - Antigravity"),
                (4242, "antigravity.exe", "Chat B - Antigravity"),
            ]
        )
        self.assertEqual((ok2, reason2), (False, "different_tab"))
        send_text2.assert_called_once_with("/compact")
        send_vk2.assert_not_called()

    @unittest.skipUnless(sys.platform == "win32", "Windows gate runner")
    def test_windows_execute_gates_slash_chip_two_enter_sequence(self) -> None:
        def _make_job(cmd_text: str) -> dict:
            return {
                "expectedTitle": "Chat A",
                "cfg": {
                    "requireForeground": True,
                    "requireTitleMatch": True,
                    "idleSeconds": 2.5,
                    "strictDraftCheck": True,
                    "commandText": cmd_text,
                    "dryRun": False,
                },
            }

        def _run(cmd_text: str):
            events: list = []
            job = _make_job(cmd_text)
            fake_u32 = mock.MagicMock()
            fake_u32.GetForegroundWindow.return_value = 4242

            def record_sleep(sec: float) -> None:
                events.append(("sleep", sec))

            def record_text(text: str) -> None:
                events.append(("text", text))

            def record_vk(vk: int, key_up: bool = False) -> None:
                events.append(("vk", vk, key_up))

            with mock.patch.object(
                tw,
                "_win_foreground_info",
                side_effect=lambda: (4242, "antigravity.exe", "Chat A - Antigravity"),
            ), mock.patch.object(
                tw, "_win_send_unicode_text", side_effect=record_text
            ), mock.patch.object(tw, "_win_send_vk", side_effect=record_vk), mock.patch.object(
                tw, "user32", fake_u32
            ), mock.patch.object(
                tw, "_win_any_modifier_held", return_value=False
            ), mock.patch.object(
                tw, "_win_idle_seconds", return_value=10.0
            ), mock.patch.object(
                tw, "_win_check_composer_empty", return_value=(True, "ok")
            ), mock.patch.object(tw.time, "sleep", side_effect=record_sleep), mock.patch.object(
                tw, "detect_antigravity_send_shortcut", return_value="enter"
            ):
                ok, reason = tw.execute_windows_gates(job)
            return ok, reason, events

        ok1, reason1, events1 = _run("/compact ")
        self.assertEqual((ok1, reason1), (True, "triggered"))
        self.assertEqual(
            events1,
            [
                ("text", "/compact"),
                ("sleep", 0.35),
                ("vk", tw.VK_RETURN, False),
                ("sleep", 0.03),
                ("vk", tw.VK_RETURN, True),
                ("sleep", 0.25),
                ("vk", tw.VK_RETURN, False),
                ("sleep", 0.03),
                ("vk", tw.VK_RETURN, True),
            ],
        )

        ok2, reason2, events2 = _run("/compact 继续")
        self.assertEqual((ok2, reason2), (True, "triggered"))
        self.assertEqual(
            events2,
            [
                ("text", "/compact"),
                ("sleep", 0.35),
                ("vk", tw.VK_RETURN, False),
                ("sleep", 0.03),
                ("vk", tw.VK_RETURN, True),
                ("sleep", 0.25),
                ("text", "继续"),
                ("sleep", 0.16),
                ("vk", tw.VK_RETURN, False),
                ("sleep", 0.03),
                ("vk", tw.VK_RETURN, True),
            ],
        )

        ok3, reason3, events3 = _run("hello world")
        self.assertEqual((ok3, reason3), (True, "triggered"))
        self.assertEqual(
            events3,
            [
                ("text", "hello world"),
                ("sleep", 0.16),
                ("vk", tw.VK_RETURN, False),
                ("sleep", 0.03),
                ("vk", tw.VK_RETURN, True),
            ],
        )

    @unittest.skipUnless(sys.platform == "win32", "Windows gate runner")
    def test_windows_execute_gates_aborts_between_chip_accept_and_submit(self) -> None:
        job = {
            "expectedTitle": "Chat A",
            "cfg": {
                "requireForeground": True,
                "requireTitleMatch": True,
                "idleSeconds": 2.5,
                "strictDraftCheck": True,
                "commandText": "/compact",
                "dryRun": False,
            },
        }
        ok_fg = (4242, "antigravity.exe", "Chat A - Antigravity")
        bad_fg = (4242, "antigravity.exe", "Chat B - Antigravity")

        def _run(
            *,
            fg_sequence: list,
            modifier_sequence: list,
            fg_window_sequence: list,
        ):
            sent_vks: list = []
            fake_u32 = mock.MagicMock()
            fake_u32.GetForegroundWindow.side_effect = fg_window_sequence
            with mock.patch.object(
                tw, "_win_foreground_info", side_effect=fg_sequence
            ), mock.patch.object(
                tw, "_win_send_unicode_text"
            ) as send_text, mock.patch.object(
                tw,
                "_win_send_vk",
                side_effect=lambda vk, key_up=False: sent_vks.append((vk, key_up)),
            ), mock.patch.object(
                tw, "user32", fake_u32
            ), mock.patch.object(
                tw, "_win_any_modifier_held", side_effect=modifier_sequence
            ), mock.patch.object(
                tw, "_win_idle_seconds", return_value=10.0
            ), mock.patch.object(
                tw, "_win_check_composer_empty", return_value=(True, "ok")
            ), mock.patch.object(tw.time, "sleep"), mock.patch.object(
                tw, "detect_antigravity_send_shortcut", return_value="enter"
            ):
                ok, reason = tw.execute_windows_gates(job)
            return ok, reason, send_text, sent_vks

        # Title changes during the 0.25s chip-insertion delay -> abort before submit
        ok1, reason1, text1, vks1 = _run(
            fg_sequence=[ok_fg, ok_fg, ok_fg, bad_fg],
            modifier_sequence=[False, False, False, False],
            fg_window_sequence=[4242, 4242, 4242],
        )
        self.assertEqual((ok1, reason1), (False, "different_tab"))
        text1.assert_called_once_with("/compact")
        self.assertEqual(vks1, [(tw.VK_RETURN, False), (tw.VK_RETURN, True)])

        # Modifier becomes held during the chip-insertion delay -> abort before submit
        ok2, reason2, text2, vks2 = _run(
            fg_sequence=[ok_fg, ok_fg, ok_fg, ok_fg],
            modifier_sequence=[False, False, False, True],
            fg_window_sequence=[4242, 4242, 4242],
        )
        self.assertEqual((ok2, reason2), (False, "modifier_held"))
        text2.assert_called_once_with("/compact")
        self.assertEqual(vks2, [(tw.VK_RETURN, False), (tw.VK_RETURN, True)])

        # Foreground window changes during the chip-insertion delay -> abort before submit
        ok3, reason3, text3, vks3 = _run(
            fg_sequence=[ok_fg, ok_fg, ok_fg, ok_fg],
            modifier_sequence=[False, False, False, False],
            fg_window_sequence=[4242, 4242, 9999],
        )
        self.assertEqual((ok3, reason3), (False, "not_foreground"))
        text3.assert_called_once_with("/compact")
        self.assertEqual(vks3, [(tw.VK_RETURN, False), (tw.VK_RETURN, True)])

    @unittest.skipUnless(sys.platform == "win32", "Windows gate runner")
    def test_windows_execute_gates_modenter_uses_ctrl_enter_submit(self) -> None:
        def _run(cmd_text: str):
            events: list = []
            job = {
                "expectedTitle": "Chat A",
                "cfg": {
                    "requireForeground": True,
                    "requireTitleMatch": True,
                    "idleSeconds": 2.5,
                    "strictDraftCheck": True,
                    "commandText": cmd_text,
                    "dryRun": False,
                },
            }
            fake_u32 = mock.MagicMock()
            fake_u32.GetForegroundWindow.return_value = 4242

            with mock.patch.object(
                tw,
                "_win_foreground_info",
                side_effect=lambda: (4242, "antigravity.exe", "Chat A - Antigravity"),
            ), mock.patch.object(
                tw,
                "_win_send_unicode_text",
                side_effect=lambda text: events.append(("text", text)),
            ), mock.patch.object(
                tw,
                "_win_send_vk",
                side_effect=lambda vk, key_up=False: events.append(("vk", vk, key_up)),
            ), mock.patch.object(tw, "user32", fake_u32), mock.patch.object(
                tw, "_win_any_modifier_held", return_value=False
            ), mock.patch.object(
                tw, "_win_idle_seconds", return_value=10.0
            ), mock.patch.object(
                tw, "_win_check_composer_empty", return_value=(True, "ok")
            ), mock.patch.object(
                tw.time, "sleep", side_effect=lambda sec: events.append(("sleep", sec))
            ), mock.patch.object(
                tw, "detect_antigravity_send_shortcut", return_value="modEnter"
            ):
                ok, reason = tw.execute_windows_gates(job)
            return ok, reason, events

        ctrl_submit = [
            ("vk", tw.VK_CONTROL, False),
            ("sleep", 0.02),
            ("vk", tw.VK_RETURN, False),
            ("sleep", 0.02),
            ("vk", tw.VK_RETURN, True),
            ("sleep", 0.02),
            ("vk", tw.VK_CONTROL, True),
        ]
        chip_accept = [
            ("vk", tw.VK_RETURN, False),
            ("sleep", 0.03),
            ("vk", tw.VK_RETURN, True),
            ("sleep", 0.25),
        ]

        ok1, reason1, events1 = _run("/compact ")
        self.assertEqual((ok1, reason1), (True, "triggered"))
        self.assertEqual(
            events1,
            [("text", "/compact"), ("sleep", 0.35)] + chip_accept + ctrl_submit,
        )

        ok2, reason2, events2 = _run("/compact 继续")
        self.assertEqual((ok2, reason2), (True, "triggered"))
        self.assertEqual(
            events2,
            [("text", "/compact"), ("sleep", 0.35)]
            + chip_accept
            + [("text", "继续"), ("sleep", 0.16)]
            + ctrl_submit,
        )

        ok3, reason3, events3 = _run("hello world")
        self.assertEqual((ok3, reason3), (True, "triggered"))
        self.assertEqual(
            events3,
            [("text", "hello world"), ("sleep", 0.16)] + ctrl_submit,
        )

    @unittest.skipUnless(sys.platform == "win32", "Windows gate runner")
    def test_windows_execute_gates_modenter_abort_never_sends_ctrl_submit(self) -> None:
        job = {
            "expectedTitle": "Chat A",
            "cfg": {
                "requireForeground": True,
                "requireTitleMatch": True,
                "idleSeconds": 2.5,
                "strictDraftCheck": True,
                "commandText": "/compact",
                "dryRun": False,
            },
        }
        ok_fg = (4242, "antigravity.exe", "Chat A - Antigravity")
        bad_fg = (4242, "antigravity.exe", "Chat B - Antigravity")

        def _run(*, fg_sequence: list, modifier_sequence: list, fg_window_sequence: list):
            sent_vks: list = []
            fake_u32 = mock.MagicMock()
            fake_u32.GetForegroundWindow.side_effect = fg_window_sequence
            with mock.patch.object(
                tw, "_win_foreground_info", side_effect=fg_sequence
            ), mock.patch.object(
                tw, "_win_send_unicode_text"
            ), mock.patch.object(
                tw,
                "_win_send_vk",
                side_effect=lambda vk, key_up=False: sent_vks.append((vk, key_up)),
            ), mock.patch.object(tw, "user32", fake_u32), mock.patch.object(
                tw, "_win_any_modifier_held", side_effect=modifier_sequence
            ), mock.patch.object(
                tw, "_win_idle_seconds", return_value=10.0
            ), mock.patch.object(
                tw, "_win_check_composer_empty", return_value=(True, "ok")
            ), mock.patch.object(tw.time, "sleep"), mock.patch.object(
                tw, "detect_antigravity_send_shortcut", return_value="modEnter"
            ):
                ok, reason = tw.execute_windows_gates(job)
            return ok, reason, sent_vks

        ok1, reason1, vks1 = _run(
            fg_sequence=[ok_fg, ok_fg, ok_fg, bad_fg],
            modifier_sequence=[False, False, False, False],
            fg_window_sequence=[4242, 4242, 4242],
        )
        self.assertEqual((ok1, reason1), (False, "different_tab"))
        self.assertEqual(vks1, [(tw.VK_RETURN, False), (tw.VK_RETURN, True)])
        self.assertNotIn((tw.VK_CONTROL, False), vks1)

        ok2, reason2, vks2 = _run(
            fg_sequence=[ok_fg, ok_fg, ok_fg, ok_fg],
            modifier_sequence=[False, False, False, True],
            fg_window_sequence=[4242, 4242, 4242],
        )
        self.assertEqual((ok2, reason2), (False, "modifier_held"))
        self.assertEqual(vks2, [(tw.VK_RETURN, False), (tw.VK_RETURN, True)])
        self.assertNotIn((tw.VK_CONTROL, False), vks2)

    @unittest.skipUnless(sys.platform == "win32", "Windows keyboard helper")
    def test_win_send_vk_uses_map_virtual_key_scan_code_with_fallback(self) -> None:
        class FakeUser32WithMap:
            def __init__(self) -> None:
                self.scan_calls: list = []
                self.inputs: list = []

            def MapVirtualKeyW(self, vk: int, map_type: int) -> int:
                self.scan_calls.append((vk, map_type))
                return 0x1C

            def SendInput(self, n: int, ptr, _size: int) -> int:
                inp = ptr._obj
                self.inputs.append((inp.union.ki.wVk, inp.union.ki.wScan, inp.union.ki.dwFlags))
                return n

        fake1 = FakeUser32WithMap()
        with mock.patch.object(tw, "user32", fake1):
            tw._win_send_vk(tw.VK_RETURN, False)
        self.assertEqual(fake1.scan_calls, [(tw.VK_RETURN, 0)])
        self.assertEqual(fake1.inputs, [(tw.VK_RETURN, 0x1C, 0)])

        class FakeUser32WithoutMap:
            def __init__(self) -> None:
                self.inputs: list = []

            def SendInput(self, n: int, ptr, _size: int) -> int:
                inp = ptr._obj
                self.inputs.append((inp.union.ki.wVk, inp.union.ki.wScan, inp.union.ki.dwFlags))
                return n

        fake2 = FakeUser32WithoutMap()
        with mock.patch.object(tw, "user32", fake2):
            tw._win_send_vk(tw.VK_RETURN, True)
        self.assertEqual(fake2.inputs, [(tw.VK_RETURN, 0, tw.KEYEVENTF_KEYUP)])

    def test_run_queue_watcher_shortens_poll_for_user_active_idle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "c9d0e1f2-3333-4444-5555-666677778888"
            app_dir, art_dir = create_mock_env(tmp, cid, uncached=300_000, cached=0, gen_idx=5)
            st_path = art_dir / "scratch" / ".auto_compact_state.json"
            st_path.parent.mkdir(parents=True, exist_ok=True)
            qpath = app_dir / ".auto_compact_queue.json"
            lpath = ac.bg_watcher_lock_path(qpath)
            job = {
                "conversationId": cid,
                "appDataDir": str(app_dir),
                "statePath": str(st_path),
                "expectedTitle": "Refactor auth middleware",
                "expectedGenIdx": 5,
                "expectedCompactions": 0,
                "totalInput": 300_000,
                "ctxCap": 512_000,
                "pct": 58.6,
                "enqueuedAt": time.time() - 100,
                "expiresAt": time.time() + 1000,
                "cfg": {
                    "settleDelaySeconds": 0,
                    "focusPollSeconds": 2.0,
                    "idleSeconds": 2.5,
                    "requireForeground": True,
                    "requireTitleMatch": True,
                },
            }
            ac.save_queue(qpath, {cid: job})
            tick = {"now": 0.0}
            sleeps: list = []

            def sleeper(seconds: float) -> None:
                sleeps.append(seconds)
                tick["now"] += max(0.0, seconds)

            gate_results = iter([(False, "user_active"), (True, "triggered")])
            with mock.patch.object(tw, "_probe_idle_seconds", return_value=1.0):
                outcomes = tw.run_queue_watcher(
                    qpath,
                    lpath,
                    clock=lambda: tick["now"],
                    now_wall=time.time,
                    sleeper=sleeper,
                    foreground_probe=lambda: ("antigravity.exe", "Refactor auth middleware"),
                    gate_runner=lambda _j: next(gate_results),
                    lock_enabled=False,
                )
            self.assertEqual(outcomes, {cid: "triggered"})
            self.assertTrue(sleeps)
            self.assertAlmostEqual(sleeps[0], 2.5 - 1.0 + 0.05, places=3)

    def test_stop_hook_respawns_dead_watcher_when_queue_non_empty(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "d0e1f2a3-4444-5555-6666-777788889999"
            app_dir, art_dir = create_mock_env(tmp, cid, uncached=10_000, cached=0, gen_idx=1)
            qpath = ac.queue_file_path(app_dir)
            lpath = ac.bg_watcher_lock_path(qpath)
            ac.enqueue_background_job(
                qpath,
                {
                    "conversationId": "other-cid",
                    "appDataDir": str(app_dir),
                    "statePath": str(art_dir / "scratch" / ".auto_compact_state.json"),
                    "expectedTitle": "Other Tab",
                },
                expires_at=1e12,
                now=100.0,
            )
            cfg = dict(ac.DEFAULT_CONFIG, minCallsSinceCompact=0)
            launched: list = []
            ac.evaluate_stop_hook(
                _stop_payload(cid, art_dir),
                cfg=cfg,
                app_data_dir=app_dir,
                now=500.0,
                launcher=launched.append,
            )
            self.assertEqual(len(launched), 1)
            self.assertEqual(launched[0]["mode"], "watch_queue")
            self.assertEqual(launched[0]["queuePath"], str(qpath))
            self.assertEqual(launched[0]["lockPath"], str(lpath))

            lpath.write_text(
                json.dumps({"pid": os.getpid(), "startedAt": 500.0}), encoding="utf-8"
            )
            launched_active: list = []
            ac.evaluate_stop_hook(
                _stop_payload(cid, art_dir),
                cfg=cfg,
                app_data_dir=app_dir,
                now=550.0,
                launcher=launched_active.append,
            )
            self.assertEqual(launched_active, [])

            lpath.unlink()
            with mock.patch.object(ac, "spawn_queue_watcher", return_value=True) as spawn:
                ac.evaluate_stop_hook(
                    _stop_payload(cid, art_dir),
                    cfg=cfg,
                    app_data_dir=app_dir,
                    now=600.0,
                )
            spawn.assert_called_once_with(qpath, lpath)

    def test_handoff_claim_protocol_and_pre_hook_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "e1f2a3b4-5555-6666-7777-888899990000"
            app_dir, art_dir = create_mock_env(tmp / "one", cid, 10_000, 290_000, compactions=4)
            st_path = art_dir / "scratch" / ".auto_compact_state.json"
            claim = ac._handoff_claim_path(st_path, cid, 4)
            self.assertEqual(
                claim.name,
                f".agy_handoff_{ac._account_switch_claim_prefix(cid)}_4.claim",
            )
            self.assertTrue(
                ac._try_claim_handoff(
                    st_path, cid, 4, "auto-compact", {"pct": 56.6}, 5000.0
                )
            )
            payload = json.loads(claim.read_text(encoding="utf-8"))
            self.assertEqual(payload["owner"], "auto-compact")
            self.assertEqual(payload["compactions"], 4)
            self.assertEqual(payload["claimedAt"], 5000.0)
            self.assertFalse(
                ac._try_claim_handoff(st_path, cid, 4, "compact-guard", {}, 5001.0)
            )

            old_claim = st_path.parent / ".agy_handoff_old_1.claim"
            old_claim.write_text("{}", encoding="utf-8")
            os.utime(old_claim, (5000.0 - 86_401.0, 5000.0 - 86_401.0))
            fresh_claim = st_path.parent / ".agy_handoff_fresh_2.claim"
            fresh_claim.write_text("{}", encoding="utf-8")
            os.utime(fresh_claim, (5000.0 - 100.0, 5000.0 - 100.0))
            self.assertTrue(
                ac._try_claim_handoff(st_path, "cid-new", 2, "auto-compact", {}, 5000.0)
            )
            self.assertFalse(old_claim.exists())
            self.assertTrue(fresh_claim.exists())

            # Sibling already claimed this handoff -> silent dedup, no card/toast
            cid_race = "f2a3b4c5-6666-7777-8888-999900001111"
            app_dir_race, art_race = create_mock_env(
                tmp / "race", cid_race, 10_000, 290_000, compactions=4
            )
            st_race = art_race / "scratch" / ".auto_compact_state.json"
            ac.save_state(
                st_race,
                {cid_race: {"handoffLimitReached": True, "handoffNotified": False, "compactionCount": 4}},
            )
            self.assertTrue(
                ac._try_claim_handoff(st_race, cid_race, 4, "compact-guard", {}, 6000.0)
            )
            toasts: list = []
            res_race = ac.evaluate_pre_hook(
                _pre_payload(cid_race, art_race),
                cfg=dict(ac.DEFAULT_CONFIG, desktopToast=True),
                app_data_dir=app_dir_race,
                now=6001.0,
                toast_sender=lambda t, b: toasts.append((t, b)) or True,
            )
            self.assertEqual(res_race, {})
            self.assertEqual(toasts, [])
            self.assertTrue(ac.load_state(st_race)[cid_race]["handoffNotified"])

            # Normal turn claims, emits card + handoff toast, and writes shared toast dedup file
            cid_ok = "a3b4c5d6-7777-8888-9999-000011112222"
            app_dir_ok, art_ok = create_mock_env(
                tmp / "ok", cid_ok, 10_000, 290_000, compactions=4
            )
            st_ok = art_ok / "scratch" / ".auto_compact_state.json"
            ac.save_state(
                st_ok,
                {cid_ok: {"handoffLimitReached": True, "handoffNotified": False, "compactionCount": 4}},
            )
            toasts_ok: list = []
            res_ok = ac.evaluate_pre_hook(
                _pre_payload(cid_ok, art_ok),
                cfg=dict(ac.DEFAULT_CONFIG, desktopToast=True),
                app_data_dir=app_dir_ok,
                now=7000.0,
                toast_sender=lambda t, b: toasts_ok.append((t, b)) or True,
            )
            self.assertIn("injectSteps", res_ok)
            self.assertEqual(len(toasts_ok), 1)
            self.assertTrue(ac._handoff_claim_path(st_ok, cid_ok, 4).is_file())
            self.assertTrue(ac.toast_dedup_path(app_dir_ok).is_file())

    def test_shared_toast_dedup_cooldowns_and_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app_dir = Path(td) / "app"
            app_dir.mkdir()
            sent: list = []

            def sender(t: str, b: str) -> bool:
                sent.append((t, b))
                return True

            self.assertTrue(
                ac.send_toast_with_dedup(
                    app_dir, "T", "B", conversation_id="cid1", handoff=True, now=1000.0, toast_sender=sender
                )
            )
            self.assertFalse(
                ac.send_toast_with_dedup(
                    app_dir, "T", "B", conversation_id="cid2", handoff=False, now=1050.0, toast_sender=sender
                )
            )
            self.assertTrue(
                ac.send_toast_with_dedup(
                    app_dir, "T2", "B2", conversation_id="cid3", handoff=False, now=1060.0, toast_sender=sender
                )
            )
            self.assertFalse(
                ac.send_toast_with_dedup(
                    app_dir, "Dry", "Run", conversation_id="cid4", dry_run=True, now=1100.0, toast_sender=sender
                )
            )
            # Other conversation may get the same message after the 120s global cooldown
            self.assertTrue(
                ac.send_toast_with_dedup(
                    app_dir, "T", "B", conversation_id="cid2", handoff=True, now=1300.0, toast_sender=sender
                )
            )
            # Same conversation handoff remains in its 600s cooldown
            self.assertFalse(
                ac.send_toast_with_dedup(
                    app_dir, "T", "B", conversation_id="cid1", handoff=True, now=1500.0, toast_sender=sender
                )
            )
            self.assertTrue(
                ac.send_toast_with_dedup(
                    app_dir, "T", "B", conversation_id="cid1", handoff=True, now=1601.0, toast_sender=sender
                )
            )
            self.assertTrue((app_dir / ".agy_toast_dedup.json").is_file())
            self.assertEqual(len(sent), 4)

    def test_command_text_control_char_and_length_validation_parity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            good = "x" * 128
            self.assertTrue(ac._is_valid_command_text(good))
            bad_values = [
                "x" * 129,
                "bad\ncmd",
                "bad\rcmd",
                "bad\x00cmd",
                "bad\x1fcmd",
                "bad\x7fcmd",
            ]
            for idx, bad in enumerate(bad_values):
                with self.subTest(bad=bad):
                    ufile = tmp / f"user-{idx}.json"
                    ufile.write_text(json.dumps({"commandText": bad}), encoding="utf-8")
                    cfg = ac.load_config(plugin_root=ROOT, user_cfg_file=ufile)
                    self.assertEqual(cfg["commandText"], ac.DEFAULT_CONFIG["commandText"])
                    out = tmp / f"cli-{idx}.json"
                    self.assertEqual(
                        ac.run_cli_config(["--set", f"commandText={bad}"], user_cfg_file=out),
                        2,
                    )
                    self.assertFalse(out.exists())

            missing = tmp / "missing.json"
            for bad in ("x" * 129, "bad\ncmd"):
                with mock.patch.dict(os.environ, {"AUTO_COMPACT_COMMAND_TEXT": bad}):
                    cfg_env = ac.load_config(plugin_root=ROOT, user_cfg_file=missing)
                    self.assertEqual(
                        cfg_env["commandText"], ac.DEFAULT_CONFIG["commandText"]
                    )
            ok_file = tmp / "ok.json"
            self.assertEqual(
                ac.run_cli_config(["--set", f"commandText={good}"], user_cfg_file=ok_file),
                0,
            )
            self.assertEqual(
                json.loads(ok_file.read_text(encoding="utf-8"))["commandText"], good
            )

    def test_pre_hook_merges_only_mutated_keys_preserving_worker_outcome(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "b4c5d6e7-8888-9999-0000-111122223333"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 30_000, compactions=4)
            st_path = art_dir / "scratch" / ".auto_compact_state.json"
            ac.save_state(
                st_path,
                {
                    cid: {
                        "handoffLimitReached": True,
                        "handoffNotified": False,
                        "compactionCount": 4,
                    }
                },
            )
            orig_read = ac.read_conversation_metrics
            injected = {"done": False}

            def read_and_inject(*args, **kwargs):
                metrics = orig_read(*args, **kwargs)
                if not injected["done"]:
                    injected["done"] = True
                    with ac._locked_file(st_path):
                        disk = ac.load_state(st_path)
                        conv = disk.get(cid) if isinstance(disk.get(cid), dict) else {}
                        conv.update(
                            {
                                "lastOutcome": "triggered",
                                "lastOutcomeAt": 999,
                                "triggeredInCycle": True,
                                "triggeredGenIdx": 7,
                            }
                        )
                        disk[cid] = conv
                        ac.save_state(st_path, disk)
                return metrics

            with mock.patch.object(ac, "read_conversation_metrics", side_effect=read_and_inject):
                res = ac.evaluate_pre_hook(
                    _pre_payload(cid, art_dir),
                    cfg=dict(ac.DEFAULT_CONFIG, accountSwitchGuard="off"),
                    app_data_dir=app_dir,
                    now=5000.0,
                )
            self.assertIn("injectSteps", res)
            st = ac.load_state(st_path)[cid]
            self.assertTrue(st["handoffNotified"])
            self.assertEqual(st["lastOutcome"], "triggered")
            self.assertEqual(st["lastOutcomeAt"], 999)
            self.assertTrue(st["triggeredInCycle"])
            self.assertEqual(st["triggeredGenIdx"], 7)


class V170AutoHandoffAndAfkTests(_LocaleIsolatedTestCase):
    """v1.7.0 auto-handoff, budget circuit-breakers, critical toasts, and opt-in AFK."""

    def test_resolve_conversation_model_slug_mappings(self) -> None:
        self.assertEqual(
            ac.resolve_conversation_model_slug("Gemini Neon (High)", "auto"),
            "gemini-4-neon-high",
        )
        self.assertEqual(
            ac.resolve_conversation_model_slug("Gemini Neon (XHigh)", "auto"),
            "gemini-4-neon-xhigh",
        )
        self.assertEqual(
            ac.resolve_conversation_model_slug("Gemini Carbon (XHigh)", "auto"),
            "gemini-4-carbon-high",
        )
        self.assertEqual(
            ac.resolve_conversation_model_slug("Gemini Hydrogen (Medium)", "auto"),
            "gemini-4-hydrogen-medium",
        )
        self.assertEqual(
            ac.resolve_conversation_model_slug("Gemini Helium (High)", "auto"),
            "gemini-helium-high",
        )
        self.assertEqual(
            ac.resolve_conversation_model_slug("Claude Sonnet (High)", "auto"),
            "claude-sonnet-5-5-high",
        )
        self.assertEqual(
            ac.resolve_conversation_model_slug("Claude Opus (Medium)", "auto"),
            "claude-opus-5-5-medium",
        )
        self.assertEqual(
            ac.resolve_conversation_model_slug("Gemini 3.5 Flash Lite", "auto"),
            "gemini-3.5-flash-lite",
        )
        self.assertEqual(
            ac.resolve_conversation_model_slug("gemini-4-neon-medium", "auto"),
            "gemini-4-neon-medium",
        )
        self.assertEqual(
            ac.resolve_conversation_model_slug("Orchestrator (Neon)", "auto"),
            "gemini-4-neon-high",
        )
        self.assertEqual(
            ac.resolve_conversation_model_slug("Orchestrator (Carbon)", "auto"),
            "gemini-4-carbon-high",
        )
        self.assertEqual(
            ac.resolve_conversation_model_slug("Orchestrator", "auto"),
            "gemini-4-neon-high",
        )
        self.assertEqual(
            ac.resolve_conversation_model_slug("", "auto"),
            "gemini-4-neon-high",
        )
        self.assertEqual(
            ac.resolve_conversation_model_slug("Unknown Model", "auto"),
            "gemini-4-neon-high",
        )
        self.assertEqual(
            ac.resolve_conversation_model_slug("pro", "auto"),
            "gemini-4-neon-high",
        )
        self.assertEqual(
            ac.resolve_conversation_model_slug("Gemini Neon (High)", "claude-sonnet-5-5-high"),
            "claude-sonnet-5-5-high",
        )
        zh_auto = ac._build_auto_handoff_reason("auto", {"pct": 60.0}, "zh")
        self.assertIn('model: "gemini-4-neon-high"', zh_auto)
        self.assertIn("gemini-4-hydrogen-high", zh_auto)
        en_ask = ac._build_auto_handoff_reason("ask", {"pct": 60.0}, "en")
        self.assertIn('model: "gemini-4-neon-high"', en_ask)
        self.assertIn("gemini-4-hydrogen-high", en_ask)

    def test_auto_handoff_stop_hook_auto_ask_guards_and_fail_open(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            # 1) Default autoHandoffMode="off" preserves allow (0-token behavior)
            app_dir, art_off = create_mock_env(
                tmp, "cid-ho-off", 50_000, 250_000, compactions=4, model_name="Gemini Neon (High)"
            )
            res_off = ac.evaluate_stop_hook(
                _stop_payload("cid-ho-off", art_off, "继续"),
                cfg=dict(ac.DEFAULT_CONFIG),
                app_data_dir=app_dir,
                now=1000.0,
            )
            self.assertEqual(res_off, {"decision": "allow"})

            # 2) Below trigger (even with 4 compactions) must NOT fire prematurely
            _, art_low = create_mock_env(
                tmp, "cid-ho-low", 10_000, 26_000, compactions=4, model_name="Gemini Neon (High)"
            )
            cfg_auto = dict(
                ac.DEFAULT_CONFIG,
                autoHandoffMode="auto",
                maxAutoCompactions=4,
                minCallsSinceCompact=0,
            )
            res_low = ac.evaluate_stop_hook(
                _stop_payload("cid-ho-low", art_low, "继续"),
                cfg=cfg_auto,
                app_data_dir=app_dir,
                now=1000.0,
            )
            self.assertEqual(res_low, {"decision": "allow"})

            # 3) At 4 compactions + >= trigger (55% = 281.6k): fires ONE-SHOT continue in "auto"
            _, art_auto = create_mock_env(
                tmp, "cid-ho-auto", 50_000, 250_000, compactions=4, model_name="Gemini Neon (High)"
            )
            res_auto = ac.evaluate_stop_hook(
                _stop_payload("cid-ho-auto", art_auto, "继续推进"),
                cfg=cfg_auto,
                app_data_dir=app_dir,
                now=2000.0,
            )
            self.assertEqual(res_auto.get("decision"), "continue")
            reason = str(res_auto.get("reason", ""))
            self.assertIn("CreateConversation", reason)
            self.assertIn('model: "gemini-4-neon-high"', reason)
            self.assertIn("~/.agents/handoffs/", reason)
            self.assertIn("handoff-depth-1", reason)
            self.assertIn("绝对不要调用 `CreateConversation`", reason)

            # State persisted atomically & single-shot fuse blocks any second firing
            st_auto_path = art_auto / "scratch" / ".auto_compact_state.json"
            st_auto = ac.load_state(st_auto_path)["cid-ho-auto"]
            self.assertTrue(st_auto["autoHandoffTriggered"])
            self.assertEqual(st_auto["autoHandoffModeUsed"], "auto")
            self.assertEqual(st_auto["autoHandoffModelUsed"], "gemini-4-neon-high")
            self.assertEqual(st_auto["autoHandoffTriggerKind"], "compaction_limit")
            self.assertEqual(st_auto["autoHandoffChainDepth"], 1)
            self.assertTrue(st_auto["handoffNotified"])
            # Shared .agy_handoff_* claim is created so sibling compact-guard dedups
            claim_file = ac._handoff_claim_path(st_auto_path, "cid-ho-auto", 4)
            self.assertTrue(claim_file.is_file())
            claim_payload = json.loads(claim_file.read_text(encoding="utf-8"))
            self.assertEqual(claim_payload["owner"], "auto-compact")
            self.assertEqual(claim_payload["action"], "auto_handoff")

            res_second = ac.evaluate_stop_hook(
                _stop_payload("cid-ho-auto", art_auto, "继续推进"),
                cfg=cfg_auto,
                app_data_dir=app_dir,
                now=2010.0,
            )
            self.assertEqual(res_second, {"decision": "allow"})

            # History recorded as auto_handoff and counted in handoffs
            hist = ac.load_history(app_dir)
            self.assertTrue(
                any(e.get("action") == "auto_handoff" and e.get("tier") == "auto" for e in hist)
            )
            self.assertGreaterEqual(ac.summarize_history(hist)["handoffs"], 1)

            # 4) "ask" mode instructs draft + ask without auto-creating conversation
            app_ask, art_ask = create_mock_env(
                tmp / "ask",
                "cid-ho-ask",
                50_000,
                250_000,
                compactions=5,
                model_name="Claude Sonnet (High)",
            )
            cfg_ask = dict(
                ac.DEFAULT_CONFIG,
                autoHandoffMode="ask",
                maxAutoCompactions=4,
                minCallsSinceCompact=0,
            )
            res_ask = ac.evaluate_stop_hook(
                _stop_payload("cid-ho-ask", art_ask, "continue work"),
                cfg=cfg_ask,
                app_data_dir=app_ask,
                now=3500.0,
            )
            self.assertEqual(res_ask.get("decision"), "continue")
            self.assertIn("Do NOT create the new conversation", res_ask.get("reason", ""))
            self.assertIn("claude-sonnet-5-5-high", res_ask.get("reason", ""))

            # 5) Guards: continuationActive=True, fullyIdle=False, subagent, dryRun, save_state error
            _, art_g = create_mock_env(
                tmp, "cid-ho-guard", 50_000, 250_000, compactions=4, model_name="Gemini Neon (High)"
            )
            for bad_payload in (
                {"continuationActive": True, "fullyIdle": True, "terminationReason": "NO_TOOL_CALL"},
                {"continuationActive": False, "fullyIdle": False, "terminationReason": "NO_TOOL_CALL"},
                {"continuationActive": False, "fullyIdle": True, "terminationReason": "USER_CANCELED"},
            ):
                p = {
                    "conversationId": "cid-ho-guard",
                    "artifactDirectoryPath": str(art_g),
                    "lastUserInput": "continue",
                    **bad_payload,
                }
                self.assertEqual(
                    ac.evaluate_stop_hook(p, cfg=cfg_auto, app_data_dir=app_dir, now=4000.0),
                    {"decision": "allow"},
                )

            # dryRun records outcome without returning continue or firing state fuse
            cfg_dry = dict(cfg_auto, dryRun=True)
            res_dry = ac.evaluate_stop_hook(
                _stop_payload("cid-ho-guard", art_g, "continue"),
                cfg=cfg_dry,
                app_data_dir=app_dir,
                now=4010.0,
            )
            self.assertEqual(res_dry, {"decision": "allow"})
            st_dry = ac.load_state(art_g / "scratch" / ".auto_compact_state.json")["cid-ho-guard"]
            self.assertEqual(st_dry.get("lastOutcome"), "auto_handoff_dry_run")
            self.assertFalse(st_dry.get("autoHandoffTriggered", False))

            # save_state failure fails open (allow) to prevent infinite continuation loops
            with mock.patch.object(ac, "save_state", side_effect=OSError("disk full")):
                res_err = ac.evaluate_stop_hook(
                    _stop_payload("cid-ho-guard", art_g, "continue"),
                    cfg=cfg_auto,
                    app_data_dir=app_dir,
                    now=6000.0,
                )
            self.assertEqual(res_err, {"decision": "allow"})

            # Subagent (nestingDepth > 0) must never trigger autoHandoff
            _, art_sub = create_mock_env(
                tmp,
                "cid-ho-sub",
                50_000,
                250_000,
                compactions=4,
                nesting_depth=1,
                model_name="Gemini Neon (High)",
            )
            res_sub = ac.evaluate_stop_hook(
                _stop_payload("cid-ho-sub", art_sub, "continue"),
                cfg=cfg_auto,
                app_data_dir=app_dir,
                now=4030.0,
            )
            self.assertEqual(res_sub, {"decision": "allow"})

    def test_auto_handoff_global_circuit_breakers_and_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg_base = dict(
                ac.DEFAULT_CONFIG,
                autoHandoffMode="auto",
                maxAutoCompactions=4,
                minCallsSinceCompact=0,
                autoHandoffMinIntervalSeconds=1200,
                autoHandoffMaxPerHour=2,
                autoHandoffMaxPerDay=3,
                autoHandoffMaxChainDepth=3,
            )
            ws = str(tmp / "proj-alpha")

            def _fire(cid: str, now_ts: float, cfg_use: dict, text: str = "continue") -> tuple[dict, Path]:
                app_d, art_d = create_mock_env(
                    tmp, cid, 50_000, 250_000, compactions=4, model_name="Gemini Neon (High)"
                )
                res = ac.evaluate_stop_hook(
                    {
                        "conversationId": cid,
                        "artifactDirectoryPath": str(art_d),
                        "cwd": ws,
                        "terminationReason": "NO_TOOL_CALL",
                        "fullyIdle": True,
                        "continuationActive": False,
                        "lastUserInput": text,
                    },
                    cfg=cfg_use,
                    app_data_dir=app_d,
                    now=now_ts,
                )
                return res, art_d

            # 1) First handoff succeeds (depth 0 -> 1)
            r1, _ = _fire("cid-b1", 10_000.0, cfg_base)
            self.assertEqual(r1.get("decision"), "continue")
            self.assertIn("handoff-depth-1", r1.get("reason", ""))
            self.assertIn("do NOT call `CreateConversation`", r1.get("reason", ""))

            # 2) Within minInterval (600s < 1200s): blocked by min_interval
            r_int, art_int = _fire("cid-b-int", 10_600.0, cfg_base)
            self.assertEqual(r_int, {"decision": "allow"})
            st_int = ac.load_state(art_int / "scratch" / ".auto_compact_state.json")["cid-b-int"]
            self.assertEqual(st_int["lastOutcome"], "auto_handoff_budget_blocked")
            self.assertEqual(st_int["autoHandoffBudgetBlockReason"], "min_interval")

            # 3) After minInterval (1500s later): 2nd handoff in same hour succeeds (depth 1 -> 2)
            r2, _ = _fire("cid-b2", 11_500.0, cfg_base)
            self.assertEqual(r2.get("decision"), "continue")
            self.assertIn("handoff-depth-2", r2.get("reason", ""))

            # 4) 3rd handoff still inside same hour (1300s after #2, 2800s after #1 < 3600s): blocked
            r_hr, art_hr = _fire("cid-b-hr", 12_800.0, cfg_base)
            self.assertEqual(r_hr, {"decision": "allow"})
            st_hr = ac.load_state(art_hr / "scratch" / ".auto_compact_state.json")["cid-b-hr"]
            self.assertEqual(st_hr["autoHandoffBudgetBlockReason"], "hourly_limit")

            # 5) After 1 hour window passes (14_000s, >3600s after #1): 3rd handoff succeeds (2 -> 3)
            r3, _ = _fire("cid-b3", 14_000.0, cfg_base)
            self.assertEqual(r3.get("decision"), "continue")
            self.assertIn("handoff-depth-3", r3.get("reason", ""))

            # 6) 4th handoff same day (18_000s): blocked by daily_limit (3/3)
            r_day, art_day = _fire("cid-b-day", 18_000.0, cfg_base)
            self.assertEqual(r_day, {"decision": "allow"})
            st_day = ac.load_state(art_day / "scratch" / ".auto_compact_state.json")["cid-b-day"]
            self.assertEqual(st_day["autoHandoffBudgetBlockReason"], "daily_limit")

            # 7) Raise daily cap to 10; still within 6h chain window -> chain_depth_limit (3 >= 3)
            cfg_hi_day = dict(cfg_base, autoHandoffMaxPerDay=10)
            r_dep, art_dep = _fire("cid-b-dep", 18_100.0, cfg_hi_day)
            self.assertEqual(r_dep, {"decision": "allow"})
            st_dep = ac.load_state(art_dep / "scratch" / ".auto_compact_state.json")["cid-b-dep"]
            self.assertEqual(st_dep["autoHandoffBudgetBlockReason"], "chain_depth_limit")

            # 8) Parsed [handoff-depth:3] tag blocks even on a brand-new project/after 6h reset
            r_tag, art_tag = _fire(
                "cid-b-tag",
                50_000.0,
                cfg_hi_day,
                text="[handoff-depth:3] continue from previous handoff",
            )
            self.assertEqual(r_tag, {"decision": "allow"})
            st_tag = ac.load_state(art_tag / "scratch" / ".auto_compact_state.json")["cid-b-tag"]
            self.assertEqual(st_tag["autoHandoffBudgetBlockReason"], "chain_depth_limit")

            # 9) Budget write failure fails closed to allow and rolls back conv_state
            real_atomic = ac._atomic_write_json

            def _fail_budget(path: Path, data: object, *, raise_on_error: bool = False) -> None:
                if path.name == ac._HANDOFF_BUDGET_FILENAME:
                    raise OSError("budget disk full")
                real_atomic(path, data, raise_on_error=raise_on_error)

            with mock.patch.object(ac, "_atomic_write_json", side_effect=_fail_budget):
                r_err, art_err = _fire("cid-b-err", 50_100.0, cfg_hi_day)
            self.assertEqual(r_err, {"decision": "allow"})
            st_err = ac.load_state(art_err / "scratch" / ".auto_compact_state.json").get(
                "cid-b-err", {}
            )
            self.assertFalse(st_err.get("autoHandoffTriggered", False))

            # 10) Doctor reports budgetStatus accurately
            app_dir = tmp / "antigravity"
            status = ac.read_auto_handoff_budget_status(app_dir, now=14_500.0)
            self.assertEqual(status["eventsLastHour"], 2)
            self.assertEqual(status["eventsLastDay"], 3)
            self.assertEqual(status["activeChains"].get("proj-alpha"), 3)

    def test_idle_cold_read_skips_subagents(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            missing_log = tmp / "missing.log"
            base_ts = int(time.time()) - 3600
            app_dir, art_dir = create_switch_env(tmp, "cid-idle-sub", 220_000, base_ts)
            scon = sqlite3.connect(app_dir / "conversation_summaries.db")
            scon.execute(
                "UPDATE conversation_summaries SET nesting_depth = 1 WHERE conversation_id = ?",
                ("cid-idle-sub",),
            )
            scon.commit()
            scon.close()

            payload = {
                "invocationNum": 0,
                "conversationId": "cid-idle-sub",
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "continue",
            }
            cfg_skip = dict(
                ac.DEFAULT_CONFIG,
                skipSubagents=True,
                accountSwitchGuard="off",
                idleColdReadMinutes=10,
                idleColdReadMode="guard",
                idleColdReadThreshold="35%",
            )
            self.assertEqual(
                ac.evaluate_pre_hook(
                    payload,
                    cfg=cfg_skip,
                    app_data_dir=app_dir,
                    now=base_ts + 25 * 60.0,
                    ls_log_path=missing_log,
                ),
                {},
            )
            cfg_noskip = dict(cfg_skip, skipSubagents=False)
            res = ac.evaluate_pre_hook(
                payload,
                cfg=cfg_noskip,
                app_data_dir=app_dir,
                now=base_ts + 25 * 60.0,
                ls_log_path=missing_log,
                launcher=lambda _job: True,
            )
            self.assertEqual(res.get("terminationBehavior"), "terminate")

    def test_handoff_depth_persisted_in_pre_hook_enforced_on_stop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "cid-depth-turn1"
            app_dir, art_dir = create_mock_env(
                tmp, cid, 50_000, 250_000, compactions=4, model_name="Gemini Neon (High)"
            )
            st_path = art_dir / "scratch" / ".auto_compact_state.json"
            res_pre = ac.evaluate_pre_hook(
                _pre_payload(cid, art_dir, "[handoff-depth:3] continue from previous handoff"),
                cfg=dict(ac.DEFAULT_CONFIG, accountSwitchGuard="off"),
                app_data_dir=app_dir,
                now=1000.0,
            )
            self.assertEqual(res_pre, {})
            st1 = ac.load_state(st_path)[cid]
            self.assertEqual(st1.get("handoffChainDepth"), 3)

            cfg = dict(
                ac.DEFAULT_CONFIG,
                autoHandoffMode="auto",
                maxAutoCompactions=4,
                autoHandoffMaxChainDepth=3,
                autoHandoffMaxPerDay=12,
                autoHandoffMaxPerHour=3,
                autoHandoffMinIntervalSeconds=600,
                minCallsSinceCompact=0,
            )
            launched: list = []
            res_stop = ac.evaluate_stop_hook(
                _stop_payload(cid, art_dir, "continue"),
                cfg=cfg,
                app_data_dir=app_dir,
                now=10_000_000.0,
                launcher=launched.append,
            )
            self.assertEqual(res_stop, {"decision": "allow"})
            st2 = ac.load_state(st_path)[cid]
            self.assertEqual(st2.get("autoHandoffBudgetBlockReason"), "chain_depth_limit")
            self.assertFalse(st2.get("autoHandoffTriggered", False))
            self.assertTrue(st2.get("handoffLimitReached"))
            self.assertEqual(launched, [])

    def test_desktop_toast_critical_only_and_shared_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            app_dir = tmp / "app"
            app_dir.mkdir(parents=True, exist_ok=True)
            sent: list[tuple[str, str]] = []
            sender = lambda t, b: sent.append((t, b)) or True

            info_ho = {
                "totalInput": 300_000,
                "ctxCap": 512_000,
                "pct": 58.6,
                "compactionCount": 4,
                "mode": "auto",
                "triggerKind": "compaction_limit",
            }
            info_skip = {
                "totalInput": 300_000,
                "ctxCap": 512_000,
                "pct": 58.6,
                "compactionCount": 1,
                "skipReason": "not_foreground",
            }

            # 1. Non-critical types are never sent
            for routine in (
                "skip",
                "triggered",
                "account_switch_advise",
                "account_switch_blocked",
                "idle_advised",
                "idle_blocked",
            ):
                self.assertFalse(
                    ac._send_critical_toast(
                        app_dir, "cid-1", routine, info_skip, "zh", toast_fn=sender, now=1000.0
                    )
                )
            self.assertEqual(sent, [])

            # 2. Critical auto_handoff fires; repeat or handoff_limit on SAME conv within 600s suppressed
            self.assertTrue(
                ac._send_critical_toast(
                    app_dir, "cid-1", "auto_handoff", info_ho, "zh", toast_fn=sender, now=1000.0
                )
            )
            self.assertFalse(
                ac._send_critical_toast(
                    app_dir, "cid-1", "auto_handoff", info_ho, "zh", toast_fn=sender, now=1050.0
                )
            )
            self.assertFalse(
                ac._send_critical_toast(
                    app_dir, "cid-1", "handoff_limit", info_ho, "zh", toast_fn=sender, now=1300.0
                )
            )
            self.assertEqual(len(sent), 1)

            # 3. Identical message on a DIFFERENT conversation within 120s suppressed, allowed after 120s
            self.assertFalse(
                ac._send_critical_toast(
                    app_dir, "cid-2", "auto_handoff", info_ho, "zh", toast_fn=sender, now=1060.0
                )
            )
            self.assertTrue(
                ac._send_critical_toast(
                    app_dir, "cid-2", "auto_handoff", info_ho, "zh", toast_fn=sender, now=1130.0
                )
            )
            self.assertEqual(len(sent), 2)

            # 4. Same conversation allowed again once 600s cooldown elapses
            self.assertTrue(
                ac._send_critical_toast(
                    app_dir, "cid-1", "handoff_limit", info_ho, "zh", toast_fn=sender, now=1650.0
                )
            )
            self.assertEqual(len(sent), 3)
            # Unified on existing shared .agy_toast_dedup.json (no second dedup file)
            self.assertTrue((app_dir / ".agy_toast_dedup.json").is_file())
            self.assertFalse((app_dir / ".auto_compact_toast_dedup.json").exists())

            # 5. dryRun suppresses auto_handoff continuation & toast; live auto_handoff fires once
            cid_dry = "dddd1111-1111-1111-1111-111111111111"
            app_dry, art_dry = create_mock_env(
                tmp / "dry",
                cid_dry,
                50_000,
                250_000,
                compactions=4,
                model_name="Gemini Neon (High)",
            )
            stop_payload = _stop_payload(cid_dry, art_dry, "继续")
            with mock.patch.object(ac, "send_desktop_toast", return_value=True) as mock_toast:
                res_dry = ac.evaluate_stop_hook(
                    stop_payload,
                    cfg=dict(
                        ac.DEFAULT_CONFIG,
                        minCallsSinceCompact=0,
                        autoHandoffMode="auto",
                        desktopToast=True,
                        dryRun=True,
                    ),
                    app_data_dir=app_dry,
                    now=2000.0,
                )
                self.assertEqual(res_dry["decision"], "allow")
                mock_toast.assert_not_called()

                res_live = ac.evaluate_stop_hook(
                    stop_payload,
                    cfg=dict(
                        ac.DEFAULT_CONFIG,
                        minCallsSinceCompact=0,
                        autoHandoffMode="auto",
                        desktopToast=True,
                        dryRun=False,
                    ),
                    app_data_dir=app_dry,
                    now=2000.0,
                )
                self.assertEqual(res_live["decision"], "continue")
                self.assertEqual(mock_toast.call_count, 1)

    def test_budget_block_keeps_limit_notice_and_headless_falls_through(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg_base = dict(
                ac.DEFAULT_CONFIG,
                autoHandoffMode="auto",
                maxAutoCompactions=4,
                minCallsSinceCompact=0,
                desktopToast=True,
                language="en",
            )

            # 1) compaction_limit budget block: still sets handoffLimitReached + notice + critical toast
            app_cl, art_cl = create_mock_env(
                tmp / "cl",
                "cid-acb3-cl",
                50_000,
                250_000,
                compactions=4,
                model_name="Gemini Neon (High)",
            )
            ac._atomic_write_json(
                ac.handoff_budget_file_path(app_cl),
                {
                    "events": [
                        {
                            "ts": 1990.0,
                            "cidPrefix": "other",
                            "projectKey": "default",
                            "mode": "auto",
                            "triggerKind": "compaction_limit",
                            "depth": 1,
                        }
                    ],
                    "chains": {},
                },
            )
            toasts: list[tuple[str, str]] = []
            toaster = lambda t, b: toasts.append((t, b)) or True
            res_cl = ac.evaluate_stop_hook(
                _stop_payload("cid-acb3-cl", art_cl, "continue"),
                cfg=cfg_base,
                app_data_dir=app_cl,
                now=2000.0,
                toast_sender=toaster,
            )
            self.assertEqual(res_cl, {"decision": "allow"})
            st_cl_path = art_cl / "scratch" / ".auto_compact_state.json"
            st_cl = ac.load_state(st_cl_path)["cid-acb3-cl"]
            self.assertTrue(st_cl.get("handoffLimitReached"))
            self.assertIsInstance(st_cl.get("pendingSkipNotice"), dict)
            self.assertEqual(st_cl.get("pendingSkipNotice", {}).get("skipReason"), "min_interval")
            self.assertEqual(st_cl.get("autoHandoffBudgetBlockReason"), "min_interval")
            self.assertEqual(len(toasts), 1)
            self.assertIn("Auto-Compact Paused", toasts[0][0])
            self.assertTrue(ac.toast_dedup_path(app_cl).is_file())

            # Dedup suppresses repeat critical toast inside cooldown
            ac.evaluate_stop_hook(
                _stop_payload("cid-acb3-cl", art_cl, "continue"),
                cfg=cfg_base,
                app_data_dir=app_cl,
                now=2050.0,
                toast_sender=toaster,
            )
            self.assertEqual(len(toasts), 1)

            # PreInvocation later consumes handoffLimitReached notice and clears pendingSkipNotice
            pre_res = ac.evaluate_pre_hook(
                _pre_payload("cid-acb3-cl", art_cl, "continue"),
                cfg=dict(cfg_base, accountSwitchGuard="off"),
                app_data_dir=app_cl,
                now=2100.0,
                toast_sender=toaster,
            )
            self.assertIn("injectSteps", pre_res)
            self.assertIn(
                "Auto-Compact Paused",
                pre_res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"],
            )
            self.assertIsNone(ac.load_state(st_cl_path)["cid-acb3-cl"].get("pendingSkipNotice"))

            # 2) headless_fallback budget block: falls through to regular desktop /compact queueing
            app_hl, art_hl = create_mock_env(
                tmp / "hl",
                "cid-acb3-hl",
                48_000,
                320_000,
                compactions=0,
                extra_history=[(10_000, 30_000)] * 7,
                model_name="Gemini Neon (High)",
            )
            ac._atomic_write_json(
                ac.handoff_budget_file_path(app_hl),
                {
                    "events": [
                        {
                            "ts": 1990.0,
                            "cidPrefix": "other",
                            "projectKey": "default",
                            "mode": "auto",
                            "triggerKind": "headless_fallback",
                            "depth": 1,
                        }
                    ],
                    "chains": {},
                },
            )
            cfg_hl = dict(
                cfg_base,
                headlessHandoffFallback=True,
                headlessHandoffThreshold="70%",
                headlessHandoffStallSeconds=300,
                headlessHandoffMinGenCount=6,
            )
            launched: list[dict] = []
            toasts_hl: list[tuple[str, str]] = []
            res_hl = ac.evaluate_stop_hook(
                _stop_payload("cid-acb3-hl", art_hl, "continue"),
                cfg=cfg_hl,
                app_data_dir=app_hl,
                now=2000.0,
                launcher=launched.append,
                desktop_probe=lambda: {
                    "supported": True,
                    "isAntigravityForeground": False,
                    "windowTitle": "Chrome",
                    "idleSeconds": 300.0,
                },
                toast_sender=lambda t, b: toasts_hl.append((t, b)) or True,
            )
            self.assertEqual(res_hl, {"decision": "allow"})
            self.assertEqual(len(launched), 1)
            self.assertIn("cid-acb3-hl", ac.load_queue(ac.queue_file_path(app_hl)))
            st_hl_path = art_hl / "scratch" / ".auto_compact_state.json"
            st_hl = ac.load_state(st_hl_path)["cid-acb3-hl"]
            self.assertFalse(st_hl.get("autoHandoffTriggered", False))
            self.assertEqual(st_hl.get("autoHandoffBudgetBlockReason"), "min_interval")
            self.assertFalse(st_hl.get("handoffLimitReached", False))
            self.assertIsInstance(st_hl.get("pendingSkipNotice"), dict)
            self.assertEqual(st_hl.get("pendingSkipNotice", {}).get("skipReason"), "min_interval")
            self.assertEqual(toasts_hl, [])

    def test_headless_handoff_cases_and_warnings(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg_hl = dict(
                ac.DEFAULT_CONFIG,
                trigger="50%",
                autoHandoffMode="auto",
                maxAutoCompactions=4,
                headlessHandoffFallback=True,
                headlessHandoffThreshold="70%",
                headlessHandoffStallSeconds=300,
                headlessHandoffMinGenCount=6,
                minCallsSinceCompact=0,
            )
            history_7 = [(10_000, 30_000)] * 7

            # Case A (AC-B1): active foreground matching tab at 75% NEVER triggers and clears stall
            app_a, art_a = create_mock_env(
                tmp / "case-a",
                "cid-hl-a",
                48_000,
                336_000,
                compactions=0,
                extra_history=history_7,
                model_name="Gemini Neon (High)",
            )
            st_a_path = art_a / "scratch" / ".auto_compact_state.json"
            ac.save_state(st_a_path, {"cid-hl-a": {"bgStallSince": 100.0, "compactionCount": 0}})
            launched_a: list[dict] = []
            res_a = ac.evaluate_stop_hook(
                _stop_payload("cid-hl-a", art_a, "continue"),
                cfg=cfg_hl,
                app_data_dir=app_a,
                now=2000.0,
                launcher=launched_a.append,
                desktop_probe=lambda: {
                    "supported": True,
                    "isAntigravityForeground": True,
                    "windowTitle": "Refactor auth middleware - Antigravity",
                    "idleSeconds": 1.0,
                },
            )
            self.assertEqual(res_a, {"decision": "allow"})
            st_a = ac.load_state(st_a_path)["cid-hl-a"]
            self.assertEqual(st_a.get("bgStallSince"), 0.0)
            self.assertFalse(st_a.get("autoHandoffTriggered", False))
            self.assertIn("cid-hl-a", ac.load_queue(ac.queue_file_path(app_a)))
            self.assertTrue(any(j.get("conversationId") == "cid-hl-a" for j in launched_a))

            # Case B: brief different-tab switch must NOT fire headless immediately; it latches
            # bgStallSince and fires only after headlessHandoffStallSeconds elapses.
            app_b, art_b = create_mock_env(
                tmp / "case-b",
                "cid-hl-b",
                48_000,
                336_000,
                compactions=0,
                extra_history=history_7,
                model_name="Gemini Neon (High)",
            )
            st_b_path = art_b / "scratch" / ".auto_compact_state.json"
            probe_b = lambda: {
                "supported": True,
                "isAntigravityForeground": True,
                "windowTitle": "Parent Conversation - Antigravity",
                "idleSeconds": 0.0,
            }
            res_b = ac.evaluate_stop_hook(
                _stop_payload("cid-hl-b", art_b, "[handoff-depth:1] continue from parent"),
                cfg=cfg_hl,
                app_data_dir=app_b,
                now=1000.0,
                launcher=lambda _j: None,
                desktop_probe=probe_b,
            )
            self.assertEqual(res_b, {"decision": "allow"})
            st_b_latched = ac.load_state(st_b_path)["cid-hl-b"]
            self.assertEqual(st_b_latched.get("bgStallSince"), 1000.0)
            self.assertFalse(st_b_latched.get("autoHandoffTriggered", False))
            res_b2 = ac.evaluate_stop_hook(
                _stop_payload("cid-hl-b", art_b, "[handoff-depth:1] continue from parent"),
                cfg=cfg_hl,
                app_data_dir=app_b,
                now=1300.1,
                launcher=lambda _j: None,
                desktop_probe=probe_b,
            )
            self.assertEqual(res_b2.get("decision"), "continue")
            self.assertIn("Headless Background Handoff Triggered", res_b2.get("reason", ""))
            self.assertIn("handoff-depth-2", res_b2.get("reason", ""))
            st_b = ac.load_state(st_b_path)["cid-hl-b"]
            self.assertTrue(st_b.get("autoHandoffTriggered"))
            self.assertEqual(st_b.get("autoHandoffTriggerKind"), "headless_fallback")
            self.assertTrue(st_b.get("handoffNotified"))
            self.assertTrue(ac._handoff_claim_path(st_b_path, "cid-hl-b", 0).is_file())

            # Case C: non-foreground with idle < stall latches bgStallSince without firing
            app_c, art_c = create_mock_env(
                tmp / "case-c",
                "cid-hl-c",
                48_000,
                336_000,
                compactions=0,
                extra_history=history_7,
                model_name="Gemini Neon (High)",
            )
            st_c_path = art_c / "scratch" / ".auto_compact_state.json"
            launched_c: list[dict] = []
            res_c = ac.evaluate_stop_hook(
                _stop_payload("cid-hl-c", art_c, "continue"),
                cfg=cfg_hl,
                app_data_dir=app_c,
                now=2000.0,
                launcher=launched_c.append,
                desktop_probe=lambda: {
                    "supported": True,
                    "isAntigravityForeground": False,
                    "windowTitle": "Chrome",
                    "idleSeconds": 10.0,
                },
            )
            self.assertEqual(res_c, {"decision": "allow"})
            st_c = ac.load_state(st_c_path)["cid-hl-c"]
            self.assertEqual(st_c.get("bgStallSince"), 2000.0)
            self.assertFalse(st_c.get("autoHandoffTriggered", False))
            self.assertIn("cid-hl-c", ac.load_queue(ac.queue_file_path(app_c)))

            # Case C: idleSeconds >= stall triggers headless_fallback immediately
            app_c2, art_c2 = create_mock_env(
                tmp / "case-c2",
                "cid-hl-c2",
                48_000,
                336_000,
                compactions=0,
                extra_history=history_7,
                model_name="Gemini Neon (High)",
            )
            res_c2 = ac.evaluate_stop_hook(
                _stop_payload("cid-hl-c2", art_c2, "continue"),
                cfg=cfg_hl,
                app_data_dir=app_c2,
                now=2000.0,
                desktop_probe=lambda: {
                    "supported": True,
                    "isAntigravityForeground": False,
                    "windowTitle": "Chrome",
                    "idleSeconds": 300.0,
                },
            )
            self.assertEqual(res_c2.get("decision"), "continue")
            self.assertEqual(
                ac.load_state(art_c2 / "scratch" / ".auto_compact_state.json")["cid-hl-c2"].get(
                    "autoHandoffTriggerKind"
                ),
                "headless_fallback",
            )

            # Case C: latched bgStallSince elapsed >= stall triggers even when idle is small
            app_c3, art_c3 = create_mock_env(
                tmp / "case-c3",
                "cid-hl-c3",
                48_000,
                336_000,
                compactions=0,
                extra_history=history_7,
                model_name="Gemini Neon (High)",
            )
            ac.save_state(
                art_c3 / "scratch" / ".auto_compact_state.json",
                {"cid-hl-c3": {"bgStallSince": 1000.0, "compactionCount": 0}},
            )
            res_c3 = ac.evaluate_stop_hook(
                _stop_payload("cid-hl-c3", art_c3, "continue"),
                cfg=cfg_hl,
                app_data_dir=app_c3,
                now=1400.0,
                desktop_probe=lambda: {
                    "supported": True,
                    "isAntigravityForeground": False,
                    "windowTitle": "Chrome",
                    "idleSeconds": 5.0,
                },
            )
            self.assertEqual(res_c3.get("decision"), "continue")

            # Case D: unsupported probe falls back to bgStallSince elapsed or stall==0 + bg outcome
            app_d, art_d = create_mock_env(
                tmp / "case-d",
                "cid-hl-d",
                48_000,
                336_000,
                compactions=0,
                extra_history=history_7,
                model_name="Gemini Neon (High)",
            )
            ac.save_state(
                art_d / "scratch" / ".auto_compact_state.json",
                {"cid-hl-d": {"bgStallSince": 1000.0, "compactionCount": 0}},
            )
            res_d = ac.evaluate_stop_hook(
                _stop_payload("cid-hl-d", art_d, "continue"),
                cfg=cfg_hl,
                app_data_dir=app_d,
                now=1400.0,
                desktop_probe=lambda: {"supported": False},
            )
            self.assertEqual(res_d.get("decision"), "continue")

            app_dz, art_dz = create_mock_env(
                tmp / "case-d0",
                "cid-hl-d0",
                48_000,
                336_000,
                compactions=0,
                extra_history=history_7,
                model_name="Gemini Neon (High)",
            )
            ac.save_state(
                art_dz / "scratch" / ".auto_compact_state.json",
                {"cid-hl-d0": {"lastOutcome": "not_foreground", "compactionCount": 0}},
            )
            res_dz = ac.evaluate_stop_hook(
                _stop_payload("cid-hl-d0", art_dz, "continue"),
                cfg=dict(cfg_hl, headlessHandoffStallSeconds=0),
                app_data_dir=app_dz,
                now=1400.0,
                desktop_probe=lambda: {"supported": False},
            )
            self.assertEqual(res_dz.get("decision"), "continue")

            # Compaction cycle reset clears bgStallSince
            app_r, art_r = create_mock_env(tmp / "reset", "cid-reset-hl", 10_000, 20_000, compactions=1)
            st_r_path = art_r / "scratch" / ".auto_compact_state.json"
            ac.save_state(
                st_r_path,
                {"cid-reset-hl": {"bgStallSince": 1000.0, "compactionCount": 0}},
            )
            ac.evaluate_stop_hook(
                _stop_payload("cid-reset-hl", art_r, "ok"),
                cfg=cfg_hl,
                app_data_dir=app_r,
                now=2000.0,
                launcher=lambda _j: None,
            )
            self.assertEqual(ac.load_state(st_r_path)["cid-reset-hl"].get("bgStallSince"), 0.0)

            # Health warnings for misconfigured autoHandoff/headlessHandoffFallback
            w_off = {
                w["code"]
                for w in ac.compute_health_warnings(
                    dict(ac.DEFAULT_CONFIG, autoHandoffMode="off", headlessHandoffFallback=True),
                    ls_log_found=True,
                )
            }
            self.assertIn("headless_fallback_with_handoff_off", w_off)
            w_below = {
                w["code"]
                for w in ac.compute_health_warnings(
                    dict(
                        ac.DEFAULT_CONFIG,
                        autoHandoffMode="auto",
                        trigger="55%",
                        headlessHandoffFallback=True,
                        headlessHandoffThreshold="50%",
                    ),
                    ls_log_found=True,
                )
            }
            self.assertIn("headless_below_trigger", w_below)
            w_thr_off = {
                w["code"]
                for w in ac.compute_health_warnings(
                    dict(
                        ac.DEFAULT_CONFIG,
                        autoHandoffMode="auto",
                        headlessHandoffFallback=True,
                        headlessHandoffThreshold="off",
                    ),
                    ls_log_found=True,
                )
            }
            self.assertIn("headless_threshold_off", w_thr_off)
            w_no_thr = {
                w["code"]
                for w in ac.compute_health_warnings(
                    dict(ac.DEFAULT_CONFIG, autoHandoffMode="auto", maxAutoCompactions=0),
                    ls_log_found=True,
                )
            }
            self.assertIn("auto_handoff_no_threshold", w_no_thr)
            w_trig_off = {
                w["code"]
                for w in ac.compute_health_warnings(
                    dict(ac.DEFAULT_CONFIG, autoHandoffMode="ask", trigger="off"),
                    ls_log_found=True,
                )
            }
            self.assertIn("auto_handoff_trigger_off", w_trig_off)

    def test_auto_handoff_env_cli_config_ranges_doctor_and_per_model(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ufile = tmp / "auto-compact.json"
            missing = tmp / "missing.json"
            defaults = ac.load_config(plugin_root=ROOT, user_cfg_file=missing)
            bundled = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
            self.assertEqual(bundled["autoHandoffMode"], "off")
            self.assertEqual(bundled["autoHandoffMaxPerHour"], 3)
            self.assertEqual(bundled["autoHandoffMaxPerDay"], 12)
            self.assertEqual(bundled["autoHandoffMinIntervalSeconds"], 600)
            self.assertEqual(bundled["autoHandoffMaxChainDepth"], 3)
            self.assertFalse(bundled["headlessHandoffFallback"])
            self.assertEqual(bundled["headlessHandoffThreshold"], "70%")
            self.assertEqual(bundled["headlessHandoffMinGenCount"], 6)
            self.assertEqual(bundled["headlessHandoffStallSeconds"], 300)
            self.assertFalse(bundled["afkAutoFocus"])
            self.assertEqual(bundled["afkIdleSeconds"], 45)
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
                self.assertEqual(defaults[key], bundled[key])

            # Env overrides (including canonical stall env and legacy alias)
            with mock.patch.dict(
                os.environ,
                {
                    "AUTO_COMPACT_AUTO_HANDOFF_MODE": "auto",
                    "AUTO_COMPACT_HEADLESS_HANDOFF_FALLBACK": "true",
                    "AUTO_COMPACT_HEADLESS_HANDOFF_THRESHOLD": "75%",
                    "AUTO_COMPACT_HEADLESS_HANDOFF_STALL_SEC": "240",
                    "AUTO_COMPACT_HEADLESS_HANDOFF_MIN_GEN_COUNT": "8",
                    "AUTO_COMPACT_AUTO_HANDOFF_MAX_PER_HOUR": "5",
                    "AUTO_COMPACT_AUTO_HANDOFF_MAX_PER_DAY": "20",
                    "AUTO_COMPACT_AUTO_HANDOFF_MIN_INTERVAL_SEC": "900",
                    "AUTO_COMPACT_AUTO_HANDOFF_MAX_CHAIN_DEPTH": "4",
                    "AUTO_COMPACT_AFK_AUTO_FOCUS": "true",
                    "AUTO_COMPACT_AFK_IDLE_SECONDS": "60",
                },
            ):
                env_cfg = ac.load_config(plugin_root=ROOT, user_cfg_file=ufile)
            self.assertEqual(env_cfg["autoHandoffMode"], "auto")
            self.assertTrue(env_cfg["headlessHandoffFallback"])
            self.assertEqual(env_cfg["headlessHandoffThreshold"], "75%")
            self.assertEqual(env_cfg["headlessHandoffStallSeconds"], 240)
            self.assertEqual(env_cfg["headlessHandoffMinGenCount"], 8)
            self.assertEqual(env_cfg["autoHandoffMaxPerHour"], 5)
            self.assertEqual(env_cfg["autoHandoffMaxPerDay"], 20)
            self.assertEqual(env_cfg["autoHandoffMinIntervalSeconds"], 900)
            self.assertEqual(env_cfg["autoHandoffMaxChainDepth"], 4)
            self.assertTrue(env_cfg["afkAutoFocus"])
            self.assertEqual(env_cfg["afkIdleSeconds"], 60)

            with mock.patch.dict(
                os.environ, {"AUTO_COMPACT_HEADLESS_HANDOFF_MIN_STALL_SEC": "180"}
            ):
                alias_cfg = ac.load_config(plugin_root=ROOT, user_cfg_file=tmp / "none-alias.json")
            self.assertEqual(alias_cfg["headlessHandoffStallSeconds"], 180)

            # Out-of-range / invalid config file values are clamped/coerced safely
            bad_file = tmp / "bad.json"
            bad_file.write_text(
                json.dumps(
                    {
                        "autoHandoffMode": "bogus",
                        "autoHandoffMaxPerHour": 999,
                        "autoHandoffMaxPerDay": 9999,
                        "autoHandoffMinIntervalSeconds": 999999,
                        "autoHandoffMaxChainDepth": 999,
                        "headlessHandoffFallback": "false",
                        "headlessHandoffThreshold": None,
                        "headlessHandoffMinGenCount": 0,
                        "headlessHandoffStallSeconds": 999999,
                        "afkAutoFocus": "true",
                        "afkIdleSeconds": 5,
                    }
                ),
                encoding="utf-8",
            )
            bad_cfg = ac.load_config(plugin_root=ROOT, user_cfg_file=bad_file)
            self.assertEqual(bad_cfg["autoHandoffMode"], "off")
            self.assertEqual(bad_cfg["autoHandoffMaxPerHour"], 100)
            self.assertEqual(bad_cfg["autoHandoffMaxPerDay"], 500)
            self.assertEqual(bad_cfg["autoHandoffMinIntervalSeconds"], 86400)
            self.assertEqual(bad_cfg["autoHandoffMaxChainDepth"], 20)
            self.assertFalse(bad_cfg["headlessHandoffFallback"])
            self.assertEqual(bad_cfg["headlessHandoffThreshold"], "70%")
            self.assertEqual(bad_cfg["headlessHandoffMinGenCount"], 1)
            self.assertEqual(bad_cfg["headlessHandoffStallSeconds"], 86400)
            self.assertTrue(bad_cfg["afkAutoFocus"])
            self.assertEqual(bad_cfg["afkIdleSeconds"], 15)

            # headlessHandoffThreshold is global-only: a per-model override is ignored and
            # the resolvable key set stays in parity with settings_mcp's pinned 13 keys
            self.assertEqual(len(ac._RESOLVABLE_MODEL_OVERRIDE_KEYS), 13)
            self.assertNotIn("headlessHandoffThreshold", ac._RESOLVABLE_MODEL_OVERRIDE_KEYS)
            eff_m = ac.resolve_effective_config_for_model(
                dict(ac.DEFAULT_CONFIG, thresholdsByModel={"claude": {"headlessHandoffThreshold": "65%"}}),
                "Claude Sonnet (High)",
            )
            self.assertEqual(eff_m["headlessHandoffThreshold"], ac.DEFAULT_CONFIG["headlessHandoffThreshold"])

            # CLI --set validation and persistence
            rc = ac.run_cli_config(
                [
                    "--set",
                    "autoHandoffMode=auto",
                    "--set",
                    "autoHandoffMaxPerHour=5",
                    "--set",
                    "autoHandoffMaxPerDay=20",
                    "--set",
                    "autoHandoffMinIntervalSeconds=900",
                    "--set",
                    "autoHandoffMaxChainDepth=4",
                    "--set",
                    "headlessHandoffFallback=true",
                    "--set",
                    "headlessHandoffThreshold=75%",
                    "--set",
                    "headlessHandoffMinGenCount=8",
                    "--set",
                    "headlessHandoffStallSeconds=240",
                    "--set",
                    "afkAutoFocus=true",
                    "--set",
                    "afkIdleSeconds=60",
                ],
                user_cfg_file=ufile,
            )
            self.assertEqual(rc, 0)
            saved = json.loads(ufile.read_text(encoding="utf-8"))
            self.assertEqual(saved["autoHandoffMode"], "auto")
            self.assertEqual(saved["autoHandoffMaxPerHour"], 5)
            self.assertEqual(saved["autoHandoffMaxPerDay"], 20)
            self.assertEqual(saved["autoHandoffMinIntervalSeconds"], 900)
            self.assertEqual(saved["autoHandoffMaxChainDepth"], 4)
            self.assertTrue(saved["headlessHandoffFallback"])
            self.assertEqual(saved["headlessHandoffThreshold"], "75%")
            self.assertEqual(saved["headlessHandoffMinGenCount"], 8)
            self.assertEqual(saved["headlessHandoffStallSeconds"], 240)
            self.assertTrue(saved["afkAutoFocus"])
            self.assertEqual(saved["afkIdleSeconds"], 60)
            for bad_argv in (
                ["--set", "autoHandoffMode=maybe"],
                ["--set", "autoHandoffMaxPerHour=101"],
                ["--set", "autoHandoffMaxPerDay=501"],
                ["--set", "autoHandoffMinIntervalSeconds=86401"],
                ["--set", "autoHandoffMaxChainDepth=21"],
                ["--set", "headlessHandoffMinGenCount=0"],
                ["--set", "headlessHandoffMinGenCount=201"],
                ["--set", "headlessHandoffStallSeconds=86401"],
                ["--set", "headlessHandoffThreshold=120%"],
                ["--set", "afkAutoFocus=maybe"],
                ["--set", "afkIdleSeconds=14"],
                ["--set", "afkIdleSeconds=3601"],
            ):
                self.assertEqual(ac.run_cli_config(bad_argv, user_cfg_file=ufile), 2, msg=str(bad_argv))

            # Doctor exposes auto-handoff/afk status and resolved threshold previews
            report = ac.run_doctor(
                workspace_dir=tmp,
                plugin_root=ROOT,
                user_cfg_file=ufile,
                app_data_dir=tmp / "antigravity",
                live_probe=False,
            )
            self.assertEqual(report["autoHandoffMode"], "auto")
            self.assertEqual(report["autoHandoffStatus"]["maxPerHour"], 5)
            self.assertEqual(report["autoHandoffStatus"]["maxPerDay"], 20)
            self.assertEqual(report["autoHandoffStatus"]["headlessStallSeconds"], 240)
            self.assertEqual(report["autoHandoffStatus"]["headlessMinGenCount"], 8)
            self.assertIn("headlessHandoffThreshold", report["resolvedOn512k"])
            self.assertIn("headlessHandoffThreshold", report["resolvedOn200k"])
            self.assertTrue(report["afkAutoFocus"])
            self.assertEqual(report["afkIdleSeconds"], 60)

    def test_job_payload_includes_afk_and_record_outcome_clears_stall(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "cid-afk-payload"
            app_dir, art_dir = create_mock_env(
                tmp, cid, 10_000, 290_000, title="Refactor auth middleware", gen_idx=5
            )
            cfg = dict(
                ac.DEFAULT_CONFIG,
                minCallsSinceCompact=0,
                afkAutoFocus=True,
                afkIdleSeconds=77,
            )
            launched: list[dict] = []
            res = ac.evaluate_stop_hook(
                _stop_payload(cid, art_dir, "done"),
                cfg=cfg,
                app_data_dir=app_dir,
                now=1000.0,
                launcher=launched.append,
            )
            self.assertEqual(res, {"decision": "allow"})
            self.assertEqual(len(launched), 1)
            job = ac.load_queue(ac.queue_file_path(app_dir))[cid]
            self.assertIs(job.get("afkAutoFocus"), True)
            self.assertEqual(job.get("afkIdleSeconds"), 77)
            self.assertIs(job.get("cfg", {}).get("afkAutoFocus"), True)
            self.assertEqual(job.get("cfg", {}).get("afkIdleSeconds"), 77)

            st_path = art_dir / "scratch" / ".auto_compact_state.json"
            base_job = {
                "conversationId": cid,
                "statePath": str(st_path),
                "appDataDir": str(app_dir),
                "expectedGenIdx": 5,
                "expectedCompactions": 0,
                "cfg": {},
            }
            ac.save_state(st_path, {cid: {"bgStallSince": 123.0}})
            tw.record_outcome(base_job, False, "different_tab")
            self.assertEqual(ac.load_state(st_path)[cid].get("bgStallSince"), 123.0)
            for ok, reason in (
                (False, "user_active"),
                (False, "draft_present"),
                (False, "db_changed"),
                (True, "triggered"),
            ):
                with self.subTest(reason=reason):
                    ac.save_state(st_path, {cid: {"bgStallSince": 123.0}})
                    tw.record_outcome(base_job, ok, reason)
                    self.assertEqual(ac.load_state(st_path)[cid].get("bgStallSince"), 0.0)

    def test_queue_watcher_survives_corrupted_numeric_fields(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "cid-bad-num"
            app_dir, art_dir = create_mock_env(
                tmp, cid, 10_000, 290_000, title="Corrupted Job", gen_idx=0
            )
            qpath = ac.queue_file_path(app_dir)
            ac.save_queue(
                qpath,
                {
                    cid: {
                        "conversationId": cid,
                        "appDataDir": str(app_dir),
                        "statePath": str(art_dir / "scratch" / ".auto_compact_state.json"),
                        "expectedTitle": "Corrupted Job",
                        "expectedGenIdx": 0,
                        "expectedCompactions": 0,
                        "enqueuedAt": "bad-enqueued",
                        "expiresAt": "bad-expiry",
                        "cfg": {
                            "requireForeground": True,
                            "requireTitleMatch": True,
                            "settleDelaySeconds": "bad",
                            "focusPollSeconds": "bad",
                            "idleSeconds": "bad",
                            "afkAutoFocus": False,
                        },
                    }
                },
            )
            gate_calls: list[str] = []
            outcomes = tw.run_queue_watcher(
                qpath,
                ac.bg_watcher_lock_path(qpath),
                clock=lambda: 100.0,
                now_wall=lambda: 105.0,
                sleeper=lambda _dt: None,
                foreground_probe=lambda: ("antigravity.exe", "Corrupted Job - Antigravity"),
                gate_runner=lambda j: gate_calls.append(j["conversationId"]) or (True, "triggered"),
                lock_enabled=False,
            )
            self.assertEqual(outcomes, {cid: "triggered"})
            self.assertEqual(gate_calls, [cid])
            self.assertEqual(ac.load_queue(qpath), {})

    @unittest.skipUnless(sys.platform == "win32", "Windows-only AFK auto-focus")
    def test_afk_auto_focus_guards_and_focus_restore(self) -> None:
        base_job = {
            "conversationId": "cid-afk",
            "expectedTitle": "AFK Target Tab",
            "afkAutoFocus": True,
            "afkIdleSeconds": 45,
            "cfg": {"afkAutoFocus": True, "afkIdleSeconds": 45},
        }
        disabled = dict(base_job, afkAutoFocus=False, cfg={"afkAutoFocus": False})
        with mock.patch.object(tw, "_win_find_matching_antigravity_window") as find_w:
            self.assertEqual(tw._win_try_afk_auto_focus(disabled), (False, "not_foreground"))
            find_w.assert_not_called()

        # Idle below afkIdleSeconds skips; afkIdleSeconds is clamped to >= 15
        with mock.patch.object(tw, "_win_idle_seconds", return_value=10.0), mock.patch.object(
            tw, "_win_any_modifier_held", return_value=False
        ), mock.patch.object(tw, "_win_find_matching_antigravity_window") as find_w:
            self.assertEqual(tw._win_try_afk_auto_focus(base_job), (False, "not_foreground"))
            find_w.assert_not_called()
            self.assertEqual(
                tw._win_try_afk_auto_focus(dict(base_job, afkIdleSeconds=5)),
                (False, "not_foreground"),
            )
        with mock.patch.object(tw, "_win_idle_seconds", return_value=20.0), mock.patch.object(
            tw, "_win_any_modifier_held", return_value=False
        ), mock.patch.object(
            tw, "_win_foreground_info", return_value=(999, "chrome.exe", "Chrome")
        ), mock.patch.object(
            tw, "_win_find_matching_antigravity_window", return_value=0
        ) as find_w:
            self.assertEqual(
                tw._win_try_afk_auto_focus(dict(base_job, afkIdleSeconds=5)),
                (False, "different_tab"),
            )
            find_w.assert_called_once_with("AFK Target Tab", include_minimized=True)

        # Modifier held skips
        with mock.patch.object(tw, "_win_idle_seconds", return_value=60.0), mock.patch.object(
            tw, "_win_any_modifier_held", return_value=True
        ), mock.patch.object(tw, "_win_find_matching_antigravity_window") as find_w:
            self.assertEqual(tw._win_try_afk_auto_focus(base_job), (False, "not_foreground"))
            find_w.assert_not_called()

        # Locked / logon / screensaver foreground skips
        for proc in ("LockApp.exe", "LogonUI.exe", "photos.scr"):
            with self.subTest(proc=proc):
                with mock.patch.object(tw, "_win_idle_seconds", return_value=60.0), mock.patch.object(
                    tw, "_win_any_modifier_held", return_value=False
                ), mock.patch.object(
                    tw, "_win_foreground_info", return_value=(999, proc, "Lock")
                ), mock.patch.object(tw, "_win_find_matching_antigravity_window") as find_w:
                    self.assertEqual(tw._win_try_afk_auto_focus(base_job), (False, "not_foreground"))
                    find_w.assert_not_called()

        # No matching visible Antigravity window returns different_tab without focusing
        with mock.patch.object(tw, "_win_idle_seconds", return_value=60.0), mock.patch.object(
            tw, "_win_any_modifier_held", return_value=False
        ), mock.patch.object(
            tw, "_win_foreground_info", return_value=(999, "chrome.exe", "Chrome")
        ), mock.patch.object(
            tw,
            "_win_enum_antigravity_windows",
            return_value=[(111, "Other Tab - Antigravity")],
        ), mock.patch.object(tw, "_win_focus_window") as focus_w:
            self.assertEqual(tw._win_try_afk_auto_focus(base_job), (False, "different_tab"))
            focus_w.assert_not_called()

        # Success and Gate-5 abort both restore prev_hwnd in finally
        for gate_result in ((True, "triggered"), (False, "draft_present")):
            with self.subTest(gate_result=gate_result):
                gates: list[dict] = []
                sleeps: list[float] = []

                def fake_gate(job: dict, result=gate_result) -> tuple[bool, str]:
                    gates.append(job)
                    return result

                with mock.patch.object(tw, "_win_idle_seconds", return_value=60.0), mock.patch.object(
                    tw, "_win_any_modifier_held", return_value=False
                ), mock.patch.object(
                    tw, "_win_foreground_info", return_value=(999, "chrome.exe", "Chrome")
                ), mock.patch.object(
                    tw,
                    "_win_enum_antigravity_windows",
                    return_value=[
                        (111, "Other - Antigravity"),
                        (4242, "AFK Target Tab - Antigravity"),
                    ],
                ), mock.patch.object(
                    tw, "_win_focus_window", return_value=True
                ) as focus_w, mock.patch.object(tw, "user32") as fake_user32:
                    fake_user32.IsWindow.return_value = True
                    fake_user32.IsIconic.return_value = False
                    ok, reason = tw._win_try_afk_auto_focus(
                        base_job, gate_runner=fake_gate, sleeper=sleeps.append
                    )
                self.assertEqual((ok, reason), gate_result)
                self.assertEqual(gates, [base_job])
                self.assertEqual(sleeps, [0.15])
                focus_w.assert_called_once_with(4242)
                fake_user32.IsWindow.assert_called_once_with(999)
                fake_user32.SetForegroundWindow.assert_called_once_with(999)

        # Restore skipped when prev window no longer exists
        with mock.patch.object(tw, "_win_idle_seconds", return_value=60.0), mock.patch.object(
            tw, "_win_any_modifier_held", return_value=False
        ), mock.patch.object(
            tw, "_win_foreground_info", return_value=(999, "chrome.exe", "Chrome")
        ), mock.patch.object(
            tw,
            "_win_enum_antigravity_windows",
            return_value=[(4242, "AFK Target Tab - Antigravity")],
        ), mock.patch.object(
            tw, "_win_focus_window", return_value=True
        ), mock.patch.object(tw, "user32") as fake_user32:
            fake_user32.IsWindow.return_value = False
            fake_user32.IsIconic.return_value = False
            ok, reason = tw._win_try_afk_auto_focus(
                base_job, gate_runner=lambda j: (True, "triggered"), sleeper=lambda _d: None
            )
        self.assertEqual((ok, reason), (True, "triggered"))
        fake_user32.IsWindow.assert_called_once_with(999)
        fake_user32.SetForegroundWindow.assert_not_called()

        # Focus failure aborts before sleep/gates
        with mock.patch.object(tw, "_win_idle_seconds", return_value=60.0), mock.patch.object(
            tw, "_win_any_modifier_held", return_value=False
        ), mock.patch.object(
            tw, "_win_foreground_info", return_value=(999, "chrome.exe", "Chrome")
        ), mock.patch.object(tw, "_win_find_matching_antigravity_window", return_value=4242), mock.patch.object(
            tw, "_win_focus_window", return_value=False
        ):
            self.assertEqual(
                tw._win_try_afk_auto_focus(
                    base_job, gate_runner=lambda j: self.fail("gates must not run")
                ),
                (False, "not_foreground"),
            )

    @unittest.skipUnless(sys.platform == "win32", "Windows-only AFK auto-focus")
    def test_win_focus_window_attach_thread_input_fallback(self) -> None:
        fake_user32 = mock.MagicMock()
        fake_user32.SetForegroundWindow.side_effect = [False, True]
        fake_user32.GetForegroundWindow.return_value = 777
        fake_user32.GetWindowThreadProcessId.return_value = 55
        fake_user32.AttachThreadInput.return_value = True
        fake_kernel32 = mock.MagicMock()
        fake_kernel32.GetCurrentThreadId.return_value = 11
        with mock.patch.object(tw, "user32", fake_user32), mock.patch.object(
            tw, "kernel32", fake_kernel32
        ):
            self.assertTrue(tw._win_focus_window(4242))
        self.assertEqual(fake_user32.AttachThreadInput.call_count, 2)
        fake_user32.BringWindowToTop.assert_not_called()

    @unittest.skipUnless(sys.platform == "win32", "Windows-only AFK auto-focus")
    def test_afk_auto_focus_watcher_wiring_and_platform_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            # 1) afkAutoFocus=False: never focuses/gates; expires as not_foreground
            cid_off = "cid-afk-off"
            app_off, art_off = create_mock_env(
                tmp / "off", cid_off, 10_000, 290_000, title="AFK Target Tab", gen_idx=0
            )
            qpath_off = ac.queue_file_path(app_off)
            ac.save_queue(
                qpath_off,
                {
                    cid_off: {
                        "conversationId": cid_off,
                        "appDataDir": str(app_off),
                        "statePath": str(art_off / "scratch" / ".auto_compact_state.json"),
                        "expectedTitle": "AFK Target Tab",
                        "expectedGenIdx": 0,
                        "expectedCompactions": 0,
                        "enqueuedAt": 1000.0,
                        "expiresAt": 1005.0,
                        "afkAutoFocus": False,
                        "afkIdleSeconds": 45,
                        "cfg": {
                            "requireForeground": True,
                            "requireTitleMatch": True,
                            "settleDelaySeconds": 0.0,
                            "focusPollSeconds": 2.0,
                            "afkAutoFocus": False,
                            "afkIdleSeconds": 45,
                        },
                    }
                },
            )
            wall_off = [1000.0]

            def sleep_off(dt: float) -> None:
                wall_off[0] += 10.0

            gate_calls_off: list[dict] = []
            outcomes_off = tw.run_queue_watcher(
                qpath_off,
                ac.bg_watcher_lock_path(qpath_off),
                clock=lambda: wall_off[0],
                now_wall=lambda: wall_off[0],
                sleeper=sleep_off,
                foreground_probe=lambda: ("chrome.exe", "Chrome"),
                gate_runner=lambda j: gate_calls_off.append(j) or (True, "triggered"),
                lock_enabled=False,
            )
            self.assertEqual(outcomes_off, {cid_off: "not_foreground"})
            self.assertEqual(gate_calls_off, [])

            # 2) afkAutoFocus=True on Windows: focuses matching tab, gates, restores, triggers
            cid_on = "cid-afk-on"
            app_on, art_on = create_mock_env(
                tmp / "on", cid_on, 10_000, 290_000, title="AFK Target Tab", gen_idx=0
            )
            qpath_on = ac.queue_file_path(app_on)
            ac.save_queue(
                qpath_on,
                {
                    cid_on: {
                        "conversationId": cid_on,
                        "appDataDir": str(app_on),
                        "statePath": str(art_on / "scratch" / ".auto_compact_state.json"),
                        "expectedTitle": "AFK Target Tab",
                        "expectedGenIdx": 0,
                        "expectedCompactions": 0,
                        "enqueuedAt": 1000.0,
                        "expiresAt": 2000.0,
                        "afkAutoFocus": True,
                        "afkIdleSeconds": 45,
                        "cfg": {
                            "requireForeground": True,
                            "requireTitleMatch": True,
                            "settleDelaySeconds": 0.0,
                            "focusPollSeconds": 2.0,
                            "idleSeconds": 2.5,
                            "afkAutoFocus": True,
                            "afkIdleSeconds": 45,
                        },
                    }
                },
            )
            gate_calls_on: list[str] = []
            with mock.patch.object(tw, "_win_idle_seconds", return_value=60.0), mock.patch.object(
                tw, "_win_any_modifier_held", return_value=False
            ), mock.patch.object(
                tw, "_win_foreground_info", return_value=(999, "chrome.exe", "Chrome")
            ), mock.patch.object(
                tw,
                "_win_enum_antigravity_windows",
                return_value=[(4242, "AFK Target Tab - Antigravity")],
            ), mock.patch.object(
                tw, "_win_focus_window", return_value=True
            ) as focus_win, mock.patch.object(tw, "user32") as fake_user32:
                fake_user32.IsWindow.return_value = True
                fake_user32.IsIconic.return_value = False
                outcomes_on = tw.run_queue_watcher(
                    qpath_on,
                    ac.bg_watcher_lock_path(qpath_on),
                    clock=lambda: 1000.0,
                    now_wall=lambda: 1000.0,
                    sleeper=lambda _dt: None,
                    foreground_probe=lambda: ("chrome.exe", "Chrome"),
                    gate_runner=lambda j: gate_calls_on.append(j["conversationId"])
                    or (True, "triggered"),
                    lock_enabled=False,
                )
            self.assertEqual(outcomes_on, {cid_on: "triggered"})
            self.assertEqual(gate_calls_on, [cid_on])
            focus_win.assert_called_once_with(4242)
            fake_user32.IsWindow.assert_called_once_with(999)
            fake_user32.SetForegroundWindow.assert_called_once_with(999)
            self.assertEqual(ac.load_queue(qpath_on), {})

            # 3) Unsupported platform never activates AFK auto-focus
            job_platform = {
                "conversationId": "cid-afk-platform",
                "expectedTitle": "AFK Target Tab",
                "afkAutoFocus": True,
                "afkIdleSeconds": 45,
                "cfg": {"afkAutoFocus": True},
            }
            with mock.patch.object(tw.sys, "platform", "linux"), mock.patch.object(
                tw, "_win_try_afk_auto_focus"
            ) as direct_fn:
                ok, reason = tw._run_afk_auto_focus_safely(
                    job_platform,
                    runner=lambda j: (True, "triggered"),
                    sleeper=lambda _d: None,
                )
            self.assertEqual((ok, reason), (False, "unsupported_os"))
            direct_fn.assert_not_called()

class Wave1BackendReliabilityTests(_LocaleIsolatedTestCase):
    """Regressions for Wave 1 AFK minimized restore, stall gating, latch reset, and telemetry."""

    @unittest.skipUnless(sys.platform == "win32", "Windows-only AFK auto-focus")
    def test_afk_minimized_window_restores_with_sw_restore_before_focus(self) -> None:
        self.assertEqual(tw.SW_RESTORE, 9)
        base_job = {
            "conversationId": "cid-afk-min",
            "expectedTitle": "AFK Minimized Tab",
            "afkAutoFocus": True,
            "afkIdleSeconds": 45,
            "cfg": {"afkAutoFocus": True, "afkIdleSeconds": 45},
        }
        events: list = []
        fake_user32 = mock.MagicMock()
        fake_user32.IsWindow.return_value = True
        fake_user32.IsIconic.side_effect = lambda hwnd: int(hwnd) == 4242
        fake_user32.ShowWindow.side_effect = lambda hwnd, cmd: events.append(
            ("show", int(hwnd), int(cmd))
        ) or True
        fake_user32.SetForegroundWindow.side_effect = lambda hwnd: events.append(
            ("setfg", int(hwnd))
        ) or True

        def fake_sleep(dt: float) -> None:
            events.append(("sleep", dt))

        def fake_focus(hwnd: int) -> bool:
            events.append(("focus", hwnd))
            return True

        def fake_gate(job: dict) -> tuple[bool, str]:
            events.append(("gate", job["conversationId"]))
            return True, "triggered"

        with mock.patch.object(tw, "_win_idle_seconds", return_value=60.0), mock.patch.object(
            tw, "_win_any_modifier_held", return_value=False
        ), mock.patch.object(
            tw, "_win_foreground_info", return_value=(999, "chrome.exe", "Chrome")
        ), mock.patch.object(
            tw, "_win_find_matching_antigravity_window", return_value=4242
        ) as find_w, mock.patch.object(
            tw, "_win_focus_window", side_effect=fake_focus
        ), mock.patch.object(tw, "user32", fake_user32):
            ok, reason = tw._win_try_afk_auto_focus(
                base_job, gate_runner=fake_gate, sleeper=fake_sleep
            )
        self.assertEqual((ok, reason), (True, "triggered"))
        find_w.assert_called_once_with("AFK Minimized Tab", include_minimized=True)
        fake_user32.IsIconic.assert_any_call(4242)
        self.assertIn(("show", 4242, tw.SW_RESTORE), events)
        show_idx = events.index(("show", 4242, tw.SW_RESTORE))
        first_sleep_idx = events.index(("sleep", 0.15))
        focus_idx = events.index(("focus", 4242))
        gate_idx = events.index(("gate", "cid-afk-min"))
        self.assertLess(show_idx, first_sleep_idx)
        self.assertLess(first_sleep_idx, focus_idx)
        self.assertLess(focus_idx, gate_idx)
        self.assertEqual([e for e in events if e[0] == "sleep"], [("sleep", 0.15), ("sleep", 0.15)])
        self.assertIn(("setfg", 999), events)

    @unittest.skipUnless(sys.platform == "win32", "Windows-only AFK auto-focus")
    def test_win_enum_include_minimized_includes_iconic_visible_windows(self) -> None:
        windows = {
            101: {"visible": True, "iconic": True, "title": "Minimized - Antigravity"},
            102: {"visible": True, "iconic": False, "title": "Visible - Antigravity"},
            103: {"visible": False, "iconic": True, "title": "Hidden - Antigravity"},
            104: {"visible": True, "iconic": True, "title": "Minimized Chrome"},
        }
        fake_user32 = mock.MagicMock()
        fake_user32.IsWindow.side_effect = lambda hwnd: int(hwnd) in windows
        fake_user32.IsWindowVisible.side_effect = lambda hwnd: windows[int(hwnd)]["visible"]
        fake_user32.IsIconic.side_effect = lambda hwnd: windows[int(hwnd)]["iconic"]

        def fake_enum(cb, lparam):
            for hwnd in windows:
                cb(hwnd, lparam)
            return True

        fake_user32.EnumWindows.side_effect = fake_enum
        procs = {101: "antigravity.exe", 102: "antigravity.exe", 103: "antigravity.exe", 104: "chrome.exe"}
        with mock.patch.object(tw, "user32", fake_user32), mock.patch.object(
            tw, "_win_process_name_for_hwnd", side_effect=lambda h: procs[int(h)]
        ), mock.patch.object(
            tw, "_win_window_title", side_effect=lambda h: windows[int(h)]["title"]
        ):
            default_windows = tw._win_enum_antigravity_windows()
            all_windows = tw._win_enum_antigravity_windows(include_minimized=True)
            found_min = tw._win_find_matching_antigravity_window(
                "Minimized - Antigravity", include_minimized=True
            )
            found_default = tw._win_find_matching_antigravity_window("Minimized - Antigravity")
        self.assertEqual(default_windows, [(102, "Visible - Antigravity")])
        self.assertEqual(
            sorted(all_windows),
            [(101, "Minimized - Antigravity"), (102, "Visible - Antigravity")],
        )
        self.assertEqual(found_min, 101)
        self.assertEqual(found_default, 0)

    def _headless_cfg(self, **overrides) -> dict:
        cfg = dict(
            ac.DEFAULT_CONFIG,
            trigger="50%",
            autoHandoffMode="auto",
            maxAutoCompactions=4,
            headlessHandoffFallback=True,
            headlessHandoffThreshold="70%",
            headlessHandoffStallSeconds=300,
            headlessHandoffMinGenCount=6,
            minCallsSinceCompact=0,
            cooldownSeconds=0,
            language="en",
        )
        cfg.update(overrides)
        return cfg

    def test_different_tab_honors_headless_handoff_stall_seconds(self) -> None:
        history_7 = [(10_000, 30_000)] * 7
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = self._headless_cfg()
            app_dir, art_dir = create_mock_env(
                tmp / "stall",
                "cid-dt-stall",
                48_000,
                336_000,
                compactions=0,
                extra_history=history_7,
                model_name="Gemini Neon (High)",
            )
            st_path = art_dir / "scratch" / ".auto_compact_state.json"
            probe = lambda: {
                "supported": True,
                "isAntigravityForeground": True,
                "windowTitle": "Other Tab - Antigravity",
                "idleSeconds": 0.0,
            }
            launched: list = []
            res1 = ac.evaluate_stop_hook(
                _stop_payload("cid-dt-stall", art_dir, "continue"),
                cfg=cfg,
                app_data_dir=app_dir,
                now=1000.0,
                launcher=launched.append,
                desktop_probe=probe,
            )
            self.assertEqual(res1, {"decision": "allow"})
            st1 = ac.load_state(st_path)["cid-dt-stall"]
            self.assertEqual(st1.get("bgStallSince"), 1000.0)
            self.assertFalse(st1.get("autoHandoffTriggered", False))

            res2 = ac.evaluate_stop_hook(
                _stop_payload("cid-dt-stall", art_dir, "continue"),
                cfg=cfg,
                app_data_dir=app_dir,
                now=1299.0,
                launcher=launched.append,
                desktop_probe=probe,
            )
            self.assertEqual(res2, {"decision": "allow"})
            st2 = ac.load_state(st_path)["cid-dt-stall"]
            self.assertEqual(st2.get("bgStallSince"), 1000.0)
            self.assertFalse(st2.get("autoHandoffTriggered", False))

            res3 = ac.evaluate_stop_hook(
                _stop_payload("cid-dt-stall", art_dir, "continue"),
                cfg=cfg,
                app_data_dir=app_dir,
                now=1300.5,
                launcher=launched.append,
                desktop_probe=probe,
            )
            self.assertEqual(res3.get("decision"), "continue")
            self.assertIn("Headless Background Handoff Triggered", res3.get("reason", ""))
            st3 = ac.load_state(st_path)["cid-dt-stall"]
            self.assertTrue(st3.get("autoHandoffTriggered"))
            self.assertEqual(st3.get("autoHandoffTriggerKind"), "headless_fallback")

            # headlessHandoffStallSeconds == 0 fires immediately on a different tab
            app_z, art_z = create_mock_env(
                tmp / "zero",
                "cid-dt-zero",
                48_000,
                336_000,
                compactions=0,
                extra_history=history_7,
                model_name="Gemini Neon (High)",
            )
            res_z = ac.evaluate_stop_hook(
                _stop_payload("cid-dt-zero", art_z, "continue"),
                cfg=self._headless_cfg(headlessHandoffStallSeconds=0),
                app_data_dir=app_z,
                now=1000.0,
                launcher=lambda _j: None,
                desktop_probe=probe,
            )
            self.assertEqual(res_z.get("decision"), "continue")
            st_z = ac.load_state(art_z / "scratch" / ".auto_compact_state.json")["cid-dt-zero"]
            self.assertTrue(st_z.get("autoHandoffTriggered"))
            self.assertEqual(st_z.get("autoHandoffTriggerKind"), "headless_fallback")

    def test_reset_handoff_latch_and_cli(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            app_dir = tmp / "antigravity"
            brain_cid = "handoff-brain-0001"
            fallback_cid = "handoff-fallback-0002"
            other_cid = "other-conversation-0003"
            scratch = app_dir / "brain" / brain_cid / "scratch"
            scratch.mkdir(parents=True, exist_ok=True)
            st_brain = scratch / ".auto_compact_state.json"
            ac.save_state(
                st_brain,
                {
                    brain_cid: {
                        "autoHandoffTriggered": True,
                        "autoHandoffTriggeredAt": 1234.0,
                        "autoHandoffModeUsed": "auto",
                        "handoffLimitReached": True,
                        "bgStallSince": 999.0,
                        "compactionCount": 3,
                        "lastOutcome": "auto_handoff",
                        "historyEvents": [{"action": "auto_handoff"}],
                        "triggeredInCycle": True,
                    },
                    other_cid: {
                        "autoHandoffTriggered": True,
                        "handoffLimitReached": True,
                        "compactionCount": 1,
                    },
                },
            )
            st_fallback = app_dir / "auto_compact_state.json"
            ac.save_state(
                st_fallback,
                {
                    fallback_cid: {
                        "autoHandoffTriggered": True,
                        "autoHandoffModeUsed": "ask",
                        "handoffLimitReached": True,
                        "bgStallSince": 555.0,
                        "compactionCount": 2,
                        "lastOutcome": "auto_handoff",
                    }
                },
            )
            claims_dir = app_dir / ".agy_claims"
            claims_dir.mkdir(parents=True, exist_ok=True)
            prefix_brain = ac._account_switch_claim_prefix(brain_cid)
            prefix_fallback = ac._account_switch_claim_prefix(fallback_cid)
            c_brain_1 = scratch / f".agy_handoff_{prefix_brain}_3.claim"
            c_brain_2 = scratch / f".agy_handoff_{prefix_brain}_4.claim"
            c_fallback = claims_dir / f".agy_handoff_{prefix_fallback}_2.claim"
            c_other = scratch / ".agy_handoff_unrelatedconv_0.claim"
            for cpath in (c_brain_1, c_brain_2, c_fallback, c_other):
                cpath.write_text("{}", encoding="utf-8")

            res = ac.reset_handoff_latch(app_dir, "handoff-")
            self.assertEqual(res.get("status"), "reset")
            self.assertEqual(set(res.get("matched", [])), {brain_cid, fallback_cid})
            st_b = ac.load_state(st_brain)
            conv_b = st_b[brain_cid]
            for key in (
                "autoHandoffTriggered",
                "autoHandoffTriggeredAt",
                "autoHandoffModeUsed",
                "handoffLimitReached",
                "bgStallSince",
            ):
                self.assertNotIn(key, conv_b)
            self.assertEqual(conv_b.get("compactionCount"), 3)
            self.assertEqual(conv_b.get("lastOutcome"), "auto_handoff")
            self.assertEqual(conv_b.get("historyEvents"), [{"action": "auto_handoff"}])
            self.assertTrue(conv_b.get("triggeredInCycle"))
            self.assertTrue(st_b[other_cid].get("autoHandoffTriggered"))
            conv_f = ac.load_state(st_fallback)[fallback_cid]
            self.assertNotIn("autoHandoffTriggered", conv_f)
            self.assertEqual(conv_f.get("compactionCount"), 2)
            self.assertFalse(c_brain_1.exists())
            self.assertFalse(c_brain_2.exists())
            self.assertFalse(c_fallback.exists())
            self.assertTrue(c_other.exists())

            res_nf = ac.reset_handoff_latch(app_dir, "does-not-exist")
            self.assertEqual(res_nf.get("status"), "not_found")
            self.assertEqual(res_nf.get("matched"), [])

            # CLI --reset-handoff returns 0 on reset and 1 when not found / invalid
            cli_cid = "clireset-1234-5678"
            cli_scratch = app_dir / "brain" / cli_cid / "scratch"
            cli_scratch.mkdir(parents=True, exist_ok=True)
            cli_st = cli_scratch / ".auto_compact_state.json"
            ac.save_state(
                cli_st,
                {
                    cli_cid: {
                        "autoHandoffTriggered": True,
                        "handoffLimitReached": True,
                        "bgStallSince": 42.0,
                        "compactionCount": 1,
                    }
                },
            )
            printed: list = []
            with mock.patch.object(
                ac, "resolve_app_data_dir", return_value=app_dir
            ), mock.patch.object(ac, "_write_cli_json", side_effect=printed.append):
                rc_ok = ac.run_cli_config(["--reset-handoff", "clireset"])
                rc_missing = ac.run_cli_config(["--reset-handoff", "no-such-conversation"])
                rc_invalid = ac.run_cli_config(["--reset-handoff"])
            self.assertEqual(rc_ok, 0)
            self.assertEqual(printed[0].get("status"), "reset")
            self.assertIn(cli_cid, printed[0].get("matched", []))
            cli_conv = ac.load_state(cli_st)[cli_cid]
            self.assertNotIn("autoHandoffTriggered", cli_conv)
            self.assertNotIn("handoffLimitReached", cli_conv)
            self.assertEqual(cli_conv.get("compactionCount"), 1)
            self.assertEqual(rc_missing, 1)
            self.assertEqual(printed[1].get("status"), "not_found")
            self.assertEqual(rc_invalid, 1)
            self.assertEqual(printed[2].get("reason"), "invalid_argument")

    def test_headless_budget_block_emits_pending_skip_notice_for_all_reasons(self) -> None:
        history_7 = [(10_000, 30_000)] * 7
        cases = [
            (
                "min_interval",
                {"autoHandoffMinIntervalSeconds": 600, "autoHandoffMaxPerHour": 3, "autoHandoffMaxPerDay": 12},
                {
                    "events": [
                        {"ts": 9990.0, "cidPrefix": "other", "projectKey": "default", "mode": "auto", "triggerKind": "headless_fallback", "depth": 1}
                    ],
                    "chains": {},
                },
            ),
            (
                "hourly_limit",
                {"autoHandoffMinIntervalSeconds": 0, "autoHandoffMaxPerHour": 3, "autoHandoffMaxPerDay": 12},
                {
                    "events": [
                        {"ts": 9990.0 + i, "cidPrefix": "other", "projectKey": "default", "mode": "auto", "triggerKind": "headless_fallback", "depth": 1}
                        for i in range(3)
                    ],
                    "chains": {},
                },
            ),
            (
                "daily_limit",
                {"autoHandoffMinIntervalSeconds": 0, "autoHandoffMaxPerHour": 100, "autoHandoffMaxPerDay": 2},
                {
                    "events": [
                        {"ts": 9990.0 + i, "cidPrefix": "other", "projectKey": "default", "mode": "auto", "triggerKind": "headless_fallback", "depth": 1}
                        for i in range(2)
                    ],
                    "chains": {},
                },
            ),
            (
                "chain_depth_limit",
                {"autoHandoffMinIntervalSeconds": 0, "autoHandoffMaxPerHour": 100, "autoHandoffMaxPerDay": 100, "autoHandoffMaxChainDepth": 2},
                {
                    "events": [],
                    "chains": {"default": {"depth": 2, "lastTs": 9999.0, "lastCidPrefix": "other"}},
                },
            ),
        ]
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            for idx, (reason, cfg_overrides, budget_data) in enumerate(cases):
                with self.subTest(reason=reason):
                    cid = f"cid-hbudget-{idx}"
                    app_dir, art_dir = create_mock_env(
                        tmp / f"case-{idx}",
                        cid,
                        48_000,
                        336_000,
                        compactions=0,
                        extra_history=history_7,
                        model_name="Gemini Neon (High)",
                    )
                    ac._atomic_write_json(ac.handoff_budget_file_path(app_dir), budget_data)
                    toasts: list = []
                    launched: list = []
                    res = ac.evaluate_stop_hook(
                        _stop_payload(cid, art_dir, "continue"),
                        cfg=self._headless_cfg(headlessHandoffStallSeconds=0, **cfg_overrides),
                        app_data_dir=app_dir,
                        now=10_000.0,
                        launcher=launched.append,
                        desktop_probe=lambda: {
                            "supported": True,
                            "isAntigravityForeground": False,
                            "windowTitle": "Chrome",
                            "idleSeconds": 0.0,
                        },
                        toast_sender=lambda t, b: toasts.append((t, b)) or True,
                    )
                    self.assertEqual(res, {"decision": "allow"})
                    st = ac.load_state(art_dir / "scratch" / ".auto_compact_state.json")[cid]
                    self.assertEqual(st.get("autoHandoffBudgetBlockReason"), reason)
                    self.assertIsInstance(st.get("pendingSkipNotice"), dict)
                    self.assertEqual(st.get("pendingSkipNotice", {}).get("skipReason"), reason)
                    self.assertFalse(st.get("handoffLimitReached", False))
                    self.assertEqual(toasts, [])
                    self.assertIn(cid, ac.load_queue(ac.queue_file_path(app_dir)))

    def test_handoff_slash_command_exempt_from_account_switch_and_idle_guards(self) -> None:
        self.assertTrue(ac._COMPACT_CMD_RE.match("/handoff"))
        self.assertTrue(ac._COMPACT_CMD_RE.match("  /handoff now"))
        self.assertTrue(ac._COMPACT_CMD_RE.match("/HANDOFF"))
        self.assertFalse(ac._COMPACT_CMD_RE.match("/handoff-status"))
        self.assertFalse(ac._COMPACT_CMD_RE.match("/handoff-foo"))
        self.assertFalse(ac._COMPACT_CMD_RE.match("/compaction"))
        self.assertFalse(ac._COMPACT_CMD_RE.match("/compact-status"))

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sw_dt = datetime.datetime.fromtimestamp(int(time.time()) - 900)
            sw_ts = sw_dt.timestamp()
            cfg = dict(
                ac.DEFAULT_CONFIG,
                language="en",
                accountSwitchGuard="guard",
                accountSwitchThreshold="40%",
                idleColdReadMinutes=10,
                idleColdReadMode="guard",
                idleColdReadThreshold="35%",
            )

            # /handoff is exempt, marks switch+idle handled so next normal turn is not blocked
            d1 = tmp / "sw-ok"
            d1.mkdir()
            log_path = write_switch_log(d1, sw_dt)
            cid1 = "cid-handoff-ok"
            last_call1 = int(sw_ts - 700)
            app1, art1 = create_switch_env(d1, cid1, 220_000, last_call1)
            st1_path = art1 / "scratch" / ".auto_compact_state.json"
            res1 = ac.evaluate_pre_hook(
                _pre_payload(cid1, art1, "/handoff"),
                cfg=cfg,
                app_data_dir=app1,
                now=sw_ts + 25.0,
                ls_log_path=log_path,
            )
            self.assertEqual(res1, {})
            st1 = ac.load_state(st1_path)[cid1]
            self.assertGreaterEqual(st1["accountSwitchHandledTs"], sw_ts - 1e-3)
            self.assertEqual(st1["accountSwitchLastAction"], "manual_compact")
            self.assertEqual(st1["idleColdReadHandledLastCallTs"], float(last_call1))
            self.assertEqual(st1["idleColdReadLastAction"], "manual_compact")
            res1_next = ac.evaluate_pre_hook(
                _pre_payload(cid1, art1, "continue working"),
                cfg=cfg,
                app_data_dir=app1,
                now=sw_ts + 30.0,
                ls_log_path=log_path,
            )
            self.assertEqual(res1_next, {})

            # /handoff-status is NOT exempt: account-switch guard still blocks once
            d2 = tmp / "sw-block"
            d2.mkdir()
            log_path2 = write_switch_log(d2, sw_dt)
            cid2 = "cid-handoff-status"
            last_call2 = int(sw_ts - 700)
            app2, art2 = create_switch_env(d2, cid2, 220_000, last_call2)
            st2_path = art2 / "scratch" / ".auto_compact_state.json"
            res2 = ac.evaluate_pre_hook(
                _pre_payload(cid2, art2, "/handoff-status"),
                cfg=cfg,
                app_data_dir=app2,
                now=sw_ts + 25.0,
                ls_log_path=log_path2,
                launcher=lambda _job: True,
            )
            self.assertEqual(res2.get("terminationBehavior"), "terminate")
            st2 = ac.load_state(st2_path)[cid2]
            self.assertEqual(st2["accountSwitchLastAction"], "guard_blocked")
            self.assertEqual(st2["idleColdReadLastAction"], "suppressed_by_switch")
            self.assertNotEqual(st2["idleColdReadLastAction"], "manual_compact")

            # Idle cold-read guard alone: /handoff is exempt, /handoff-status still blocks
            d3 = tmp / "idle"
            d3.mkdir()
            missing_log = d3 / "missing.log"
            base_ts = int(time.time()) - 3600
            cid3 = "cid-idle-handoff"
            app3, art3 = create_switch_env(d3, cid3, 220_000, base_ts)
            st3_path = art3 / "scratch" / ".auto_compact_state.json"
            cfg_idle = dict(
                ac.DEFAULT_CONFIG,
                language="en",
                accountSwitchGuard="off",
                idleColdReadMinutes=10,
                idleColdReadMode="guard",
                idleColdReadThreshold="35%",
            )
            res3 = ac.evaluate_pre_hook(
                _pre_payload(cid3, art3, "/handoff next"),
                cfg=cfg_idle,
                app_data_dir=app3,
                now=base_ts + 25 * 60.0,
                ls_log_path=missing_log,
            )
            self.assertEqual(res3, {})
            st3 = ac.load_state(st3_path)[cid3]
            self.assertEqual(st3["idleColdReadHandledLastCallTs"], float(base_ts))
            self.assertEqual(st3["idleColdReadLastAction"], "manual_compact")

            d4 = tmp / "idle-status"
            d4.mkdir()
            cid4 = "cid-idle-handoff-status"
            app4, art4 = create_switch_env(d4, cid4, 220_000, base_ts)
            st4_path = art4 / "scratch" / ".auto_compact_state.json"
            res4 = ac.evaluate_pre_hook(
                _pre_payload(cid4, art4, "/handoff-status"),
                cfg=cfg_idle,
                app_data_dir=app4,
                now=base_ts + 25 * 60.0,
                ls_log_path=d4 / "missing.log",
                launcher=lambda _job: True,
            )
            self.assertEqual(res4.get("terminationBehavior"), "terminate")
            st4 = ac.load_state(st4_path)[cid4]
            self.assertEqual(st4["idleColdReadLastAction"], "guard_blocked")

    def test_queue_soft_reason_persistence_and_real_expiry_reason(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            qpath = tmp / ".auto_compact_queue.json"
            ac.enqueue_background_job(
                qpath, {"conversationId": "cid-q-helper", "expectedTitle": "T"}, expires_at=2000.0, now=1000.0
            )
            self.assertTrue(ac.update_queue_job_soft_reason(qpath, "cid-q-helper", "user_active"))
            self.assertEqual(ac.load_queue(qpath)["cid-q-helper"]["lastSoftReason"], "user_active")
            with mock.patch.object(ac, "save_queue", wraps=ac.save_queue) as save_mock:
                self.assertFalse(ac.update_queue_job_soft_reason(qpath, "cid-q-helper", "user_active"))
                self.assertFalse(ac.update_queue_job_soft_reason(qpath, "missing-cid", "user_active"))
                self.assertFalse(ac.update_queue_job_soft_reason(qpath, "", "user_active"))
                save_mock.assert_not_called()
            self.assertTrue(ac.update_queue_job_soft_reason(qpath, "cid-q-helper", "draft_present"))
            self.assertEqual(ac.load_queue(qpath)["cid-q-helper"]["lastSoftReason"], "draft_present")

            # Watcher persists soft reason and reports it on same-run expiry
            cid = "cid-soft-reason"
            app_dir, art_dir = create_mock_env(
                tmp / "w1", cid, 10_000, 290_000, title="Soft Reason Tab", gen_idx=5
            )
            q1 = ac.queue_file_path(app_dir)
            ac.save_queue(
                q1,
                {
                    cid: {
                        "conversationId": cid,
                        "appDataDir": str(app_dir),
                        "statePath": str(art_dir / "scratch" / ".auto_compact_state.json"),
                        "expectedTitle": "Soft Reason Tab",
                        "expectedGenIdx": 5,
                        "expectedCompactions": 0,
                        "totalInput": 300_000,
                        "ctxCap": 512_000,
                        "pct": 58.6,
                        "enqueuedAt": 1000.0,
                        "expiresAt": 1005.0,
                        "cfg": {
                            "requireForeground": True,
                            "requireTitleMatch": True,
                            "settleDelaySeconds": 0.0,
                            "focusPollSeconds": 2.0,
                        },
                    }
                },
            )
            wall = [1000.0]

            def advance_wall(_dt: float) -> None:
                wall[0] += 10.0

            outcomes = tw.run_queue_watcher(
                q1,
                ac.bg_watcher_lock_path(q1),
                clock=lambda: wall[0],
                now_wall=lambda: wall[0],
                sleeper=advance_wall,
                foreground_probe=lambda: ("antigravity.exe", "Soft Reason Tab - Antigravity"),
                gate_runner=lambda _j: (False, "user_active"),
                lock_enabled=False,
            )
            self.assertEqual(outcomes, {cid: "user_active"})
            self.assertEqual(ac.load_queue(q1), {})
            st1 = ac.load_state(art_dir / "scratch" / ".auto_compact_state.json")[cid]
            self.assertEqual(st1["pendingSkipNotice"]["skipReason"], "user_active")
            self.assertEqual(st1["lastOutcome"], "user_active")

            # Restarted watcher with no in-memory reason falls back to persisted lastSoftReason
            cid2 = "cid-soft-expired"
            app2, art2 = create_mock_env(
                tmp / "w2", cid2, 10_000, 290_000, title="Restart Tab", gen_idx=0
            )
            q2 = ac.queue_file_path(app2)
            ac.save_queue(
                q2,
                {
                    cid2: {
                        "conversationId": cid2,
                        "appDataDir": str(app2),
                        "statePath": str(art2 / "scratch" / ".auto_compact_state.json"),
                        "expectedTitle": "Restart Tab",
                        "expectedGenIdx": 0,
                        "expectedCompactions": 0,
                        "enqueuedAt": 1000.0,
                        "expiresAt": 1005.0,
                        "lastSoftReason": "draft_present",
                        "cfg": {"settleDelaySeconds": 0.0, "focusPollSeconds": 2.0},
                    }
                },
            )
            outcomes2 = tw.run_queue_watcher(
                q2,
                ac.bg_watcher_lock_path(q2),
                clock=lambda: 1010.0,
                now_wall=lambda: 1010.0,
                sleeper=lambda _dt: None,
                foreground_probe=lambda: ("antigravity.exe", "Restart Tab - Antigravity"),
                gate_runner=lambda _j: (True, "triggered"),
                lock_enabled=False,
            )
            self.assertEqual(outcomes2, {cid2: "draft_present"})
            st2 = ac.load_state(art2 / "scratch" / ".auto_compact_state.json")[cid2]
            self.assertEqual(st2["pendingSkipNotice"]["skipReason"], "draft_present")

            # Job with neither in-memory nor persisted reason still reports not_foreground
            cid3 = "cid-soft-default"
            app3, art3 = create_mock_env(
                tmp / "w3", cid3, 10_000, 290_000, title="Default Tab", gen_idx=0
            )
            q3 = ac.queue_file_path(app3)
            ac.save_queue(
                q3,
                {
                    cid3: {
                        "conversationId": cid3,
                        "appDataDir": str(app3),
                        "statePath": str(art3 / "scratch" / ".auto_compact_state.json"),
                        "expectedTitle": "Default Tab",
                        "expectedGenIdx": 0,
                        "expectedCompactions": 0,
                        "enqueuedAt": 1000.0,
                        "expiresAt": 1005.0,
                        "cfg": {"settleDelaySeconds": 0.0, "focusPollSeconds": 2.0},
                    }
                },
            )
            outcomes3 = tw.run_queue_watcher(
                q3,
                ac.bg_watcher_lock_path(q3),
                clock=lambda: 1010.0,
                now_wall=lambda: 1010.0,
                sleeper=lambda _dt: None,
                foreground_probe=lambda: ("antigravity.exe", "Default Tab - Antigravity"),
                gate_runner=lambda _j: (True, "triggered"),
                lock_enabled=False,
            )
            self.assertEqual(outcomes3, {cid3: "not_foreground"})

    def test_save_state_prunes_dot_auto_compact_state_filename(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state = {
                f"cid-{i:04d}": {"lastOutcomeAt": float(i), "compactionCount": 0}
                for i in range(510)
            }
            dot_path = tmp / ".auto_compact_state.json"
            ac.save_state(dot_path, dict(state))
            dot_loaded = ac.load_state(dot_path)
            self.assertEqual(len(dot_loaded), 500)
            self.assertIn("cid-0509", dot_loaded)
            self.assertNotIn("cid-0000", dot_loaded)

            plain_path = tmp / "auto_compact_state.json"
            ac.save_state(plain_path, dict(state))
            self.assertEqual(len(ac.load_state(plain_path)), 500)

            custom_path = tmp / "custom_state.json"
            ac.save_state(custom_path, dict(state))
            self.assertEqual(len(ac.load_state(custom_path)), 510)

    def test_probe_live_desktop_macos_uses_single_osascript_call(self) -> None:
        with mock.patch.object(ac.sys, "platform", "darwin"), mock.patch(
            "subprocess.run",
            return_value=mock.Mock(
                returncode=0, stdout="Antigravity\nMy Chat - Antigravity", stderr=""
            ),
        ) as run_mock:
            probe = ac.probe_live_desktop()
        self.assertEqual(run_mock.call_count, 1)
        cmd = run_mock.call_args.args[0]
        self.assertEqual(cmd[:2], ["osascript", "-e"])
        script = cmd[2]
        self.assertIn("frontmost", script)
        self.assertIn("front window", script)
        self.assertTrue(probe.get("supported"))
        self.assertEqual(probe.get("processName"), "Antigravity")
        self.assertEqual(probe.get("windowTitle"), "My Chat - Antigravity")
        self.assertTrue(probe.get("isAntigravityForeground"))

        with mock.patch.object(ac.sys, "platform", "darwin"), mock.patch(
            "subprocess.run",
            return_value=mock.Mock(returncode=0, stdout="Safari", stderr=""),
        ) as run_mock2:
            probe_non_agy = ac.probe_live_desktop()
        self.assertEqual(run_mock2.call_count, 1)
        self.assertEqual(probe_non_agy.get("processName"), "Safari")
        self.assertEqual(probe_non_agy.get("windowTitle"), "")
        self.assertFalse(probe_non_agy.get("isAntigravityForeground"))

        with mock.patch.object(ac.sys, "platform", "darwin"), mock.patch(
            "subprocess.run",
            return_value=mock.Mock(returncode=1, stdout="", stderr="denied"),
        ) as run_mock3:
            probe_err = ac.probe_live_desktop()
        self.assertEqual(run_mock3.call_count, 1)
        self.assertIn("accessibilityHint", probe_err)

    def test_dead_trigger_toast_removed_and_worker_signatures_preserved(self) -> None:
        self.assertFalse(hasattr(tw, "_maybe_send_trigger_toast"))
        import inspect

        self.assertIn("toast_sender", inspect.signature(tw.run_job).parameters)
        self.assertIn("toast_sender", inspect.signature(tw.run_queue_watcher).parameters)


class HandoffLimitArmedNoticeTests(_LocaleIsolatedTestCase):
    """Handoff-limit notice/toast must reflect armed auto-handoff instead of 'paused'."""

    def _armed_info(self, mode: str) -> dict:
        return {
            "totalInput": 170_000,
            "ctxCap": 512_000,
            "pct": 33.2,
            "compactionCount": 4,
            "autoHandoffArmed": True,
            "autoHandoffMode": mode,
            "triggerTokens": 256_000,
            "triggerPct": 50.0,
        }

    def test_build_pre_notice_armed_variants(self) -> None:
        for mode in ("auto", "ask"):
            info = self._armed_info(mode)
            for lang in ("zh", "en"):
                self.assertEqual(
                    ac._build_pre_notice("handoff_limit", info, lang, style="off"), ""
                )

            card_zh = ac._build_pre_notice("handoff_limit", info, "zh", style="card")
            self.assertTrue(card_zh.startswith("> [!NOTE]\n"))
            self.assertNotIn("[!IMPORTANT]", card_zh)
            self.assertNotIn("已暂停自动压缩", card_zh)
            self.assertIn("**33%**", card_zh)
            self.assertIn("`170.0k / 512k`", card_zh)
            self.assertIn("已压 `4` 次", card_zh)
            self.assertIn("**50%**", card_zh)
            self.assertIn("`256k`", card_zh)

            card_en = ac._build_pre_notice("handoff_limit", info, "en", style="card")
            self.assertTrue(card_en.startswith("> [!NOTE]\n"))
            self.assertNotIn("[!IMPORTANT]", card_en)
            self.assertNotIn("Auto-Compact Paused", card_en)
            self.assertIn("**33%**", card_en)
            self.assertIn("`170.0k / 512k`", card_en)
            self.assertIn("`4` compactions", card_en)
            self.assertIn("**50%**", card_en)
            self.assertIn("`256k`", card_en)

            for lang in ("zh", "en"):
                pill = ac._build_pre_notice("handoff_limit", info, lang, style="compact")
                self.assertNotIn("\n", pill)
                self.assertTrue(pill.startswith("> 🟢 "))
                self.assertIn("**33%**", pill)
                self.assertIn("`170.0k/512k`", pill)
                self.assertIn("**50%**", pill)
                self.assertNotIn("已暂停自动压缩", pill)
                self.assertNotIn("Auto-Compact Paused", pill)

            det_zh = ac._build_pre_notice("handoff_limit", info, "zh", style="detailed")
            self.assertNotIn("已暂停自动压缩", det_zh)
            self.assertIn("**33%**", det_zh)
            self.assertIn("**50%**", det_zh)
            self.assertIn("`256k`", det_zh)

            det_en = ac._build_pre_notice("handoff_limit", info, "en", style="detailed")
            self.assertNotIn("Auto-Compact Paused", det_en)
            self.assertIn("**33%**", det_en)
            self.assertIn("**50%**", det_en)
            self.assertIn("`256k`", det_en)

        auto_info = self._armed_info("auto")
        self.assertIn(
            "自动交接已就绪",
            ac._build_pre_notice("handoff_limit", auto_info, "zh", style="card"),
        )
        self.assertIn(
            "Auto-Handoff Armed",
            ac._build_pre_notice("handoff_limit", auto_info, "en", style="card"),
        )
        self.assertIn(
            "自动交接开新会话",
            ac._build_pre_notice("handoff_limit", auto_info, "zh", style="compact"),
        )
        self.assertIn(
            "auto-handoff armed at **50%**",
            ac._build_pre_notice("handoff_limit", auto_info, "en", style="compact"),
        )
        self.assertIn(
            "自动交接已就绪",
            ac._build_pre_notice("handoff_limit", auto_info, "zh", style="detailed"),
        )
        self.assertIn(
            "auto-handoff armed**",
            ac._build_pre_notice("handoff_limit", auto_info, "en", style="detailed"),
        )

        ask_info = self._armed_info("ask")
        self.assertIn(
            "交接草案已就绪",
            ac._build_pre_notice("handoff_limit", ask_info, "zh", style="card"),
        )
        self.assertIn(
            "Handoff Draft Armed",
            ac._build_pre_notice("handoff_limit", ask_info, "en", style="card"),
        )
        self.assertIn(
            "自动生成交接草案",
            ac._build_pre_notice("handoff_limit", ask_info, "zh", style="compact"),
        )
        self.assertIn(
            "handoff draft armed at **50%**",
            ac._build_pre_notice("handoff_limit", ask_info, "en", style="compact"),
        )
        self.assertIn(
            "交接草案已就绪",
            ac._build_pre_notice("handoff_limit", ask_info, "zh", style="detailed"),
        )
        self.assertIn(
            "handoff draft armed**",
            ac._build_pre_notice("handoff_limit", ask_info, "en", style="detailed"),
        )

        # Non-multiple-of-1000 trigger tokens render with one decimal
        frac_info = dict(auto_info, triggerTokens=281_600, triggerPct=55.0)
        frac_card = ac._build_pre_notice("handoff_limit", frac_info, "en", style="card")
        self.assertIn("**55%**", frac_card)
        self.assertIn("`281.6k`", frac_card)

    def _run_pre_hook_case(
        self,
        tmp: Path,
        *,
        cid: str,
        state_extra: dict | None = None,
        cfg_overrides: dict | None = None,
        model_name: str = "",
    ) -> tuple[Path, Path, dict, list[tuple[str, str]]]:
        app_dir, art_dir = create_mock_env(
            tmp,
            cid,
            10_000,
            160_000,
            compactions=4,
            model_name=model_name,
        )
        st_path = art_dir / "scratch" / ".auto_compact_state.json"
        state = {
            "handoffLimitReached": True,
            "handoffNotified": False,
            "compactionCount": 4,
        }
        if state_extra:
            state.update(state_extra)
        ac.save_state(st_path, {cid: state})
        cfg = dict(
            ac.DEFAULT_CONFIG,
            autoHandoffMode="auto",
            trigger="50%",
            maxAutoCompactions=4,
            minCallsSinceCompact=0,
            desktopToast=True,
            accountSwitchGuard="off",
            language="zh",
        )
        if cfg_overrides:
            cfg.update(cfg_overrides)
        toasts: list[tuple[str, str]] = []
        res = ac.evaluate_pre_hook(
            _pre_payload(cid, art_dir, "继续工作"),
            cfg=cfg,
            app_data_dir=app_dir,
            now=1000.0,
            toast_sender=lambda t, b: toasts.append((t, b)) or True,
        )
        return app_dir, art_dir, res, toasts

    def test_pre_hook_armed_auto_skips_toast_and_stop_hook_still_fires(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "cid-armed-auto"
            app_dir, art_dir, res, toasts = self._run_pre_hook_case(tmp, cid=cid)
            md = res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertTrue(md.startswith("> [!NOTE]\n"))
            self.assertIn("自动交接已就绪", md)
            self.assertIn("50%", md)
            self.assertIn("256k", md)
            self.assertNotIn("已暂停自动压缩", md)
            self.assertEqual(toasts, [])

            st = ac.load_state(art_dir / "scratch" / ".auto_compact_state.json")[cid]
            self.assertTrue(st["handoffNotified"])
            self.assertIsNone(st.get("pendingSkipNotice"))
            hist = ac.load_history(app_dir)
            ho_events = [e for e in hist if e.get("action") == "handoff_limit"]
            self.assertEqual(len(ho_events), 1)
            self.assertEqual(ho_events[0].get("tier"), "armed")

            # Grow context past the 50% trigger; stop hook must still run auto_handoff
            create_mock_env(tmp, cid, 50_000, 250_000, compactions=4)
            stop_cfg = dict(
                ac.DEFAULT_CONFIG,
                autoHandoffMode="auto",
                trigger="50%",
                maxAutoCompactions=4,
                minCallsSinceCompact=0,
                accountSwitchGuard="off",
            )
            res_stop = ac.evaluate_stop_hook(
                _stop_payload(cid, art_dir, "继续工作"),
                cfg=stop_cfg,
                app_data_dir=app_dir,
                now=2000.0,
            )
            self.assertEqual(res_stop.get("decision"), "continue")

    def test_pre_hook_armed_ask_skips_toast(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "cid-armed-ask"
            app_dir, _, res, toasts = self._run_pre_hook_case(
                tmp, cid=cid, cfg_overrides={"autoHandoffMode": "ask"}
            )
            md = res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertTrue(md.startswith("> [!NOTE]\n"))
            self.assertIn("交接草案已就绪", md)
            self.assertIn("50%", md)
            self.assertNotIn("已暂停自动压缩", md)
            self.assertEqual(toasts, [])
            hist = ac.load_history(app_dir)
            self.assertEqual(
                next(
                    e for e in hist if e.get("action") == "handoff_limit"
                ).get("tier"),
                "armed",
            )

    def test_pre_hook_unarmed_off_preserves_paused_notice_and_toast(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "cid-unarmed-off"
            app_dir, _, res, toasts = self._run_pre_hook_case(
                tmp, cid=cid, cfg_overrides={"autoHandoffMode": "off"}
            )
            md = res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertTrue(md.startswith("> [!IMPORTANT]\n"))
            self.assertIn("已暂停自动压缩", md)
            self.assertEqual(len(toasts), 1)
            self.assertIn("已暂停自动压缩", toasts[0][0])
            hist = ac.load_history(app_dir)
            self.assertEqual(
                next(
                    e for e in hist if e.get("action") == "handoff_limit"
                ).get("tier"),
                "handoff",
            )

    def test_pre_hook_unarmed_trigger_off_and_per_model_trigger_off(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            app_g, _, res_g, toasts_g = self._run_pre_hook_case(
                tmp / "global", cid="cid-trigger-off", cfg_overrides={"trigger": "off"}
            )
            md_g = res_g["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("已暂停自动压缩", md_g)
            self.assertNotIn("[!NOTE]", md_g)
            self.assertEqual(len(toasts_g), 1)
            self.assertEqual(
                next(
                    e for e in ac.load_history(app_g) if e.get("action") == "handoff_limit"
                ).get("tier"),
                "handoff",
            )

            model_name = "Gemini Neon (High)"
            _, _, res_m, toasts_m = self._run_pre_hook_case(
                tmp / "model",
                cid="cid-model-trigger-off",
                model_name=model_name,
                cfg_overrides={
                    "trigger": "50%",
                    "thresholdsByModel": {model_name: {"trigger": "off"}},
                },
            )
            md_m = res_m["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("已暂停自动压缩", md_m)
            self.assertNotIn("[!NOTE]", md_m)
            self.assertEqual(len(toasts_m), 1)

    def test_pre_hook_armed_blocked_by_budget_falls_back_to_paused(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "cid-budget-block"
            app_dir, _, res, toasts = self._run_pre_hook_case(
                tmp,
                cid=cid,
                state_extra={"autoHandoffBudgetBlockReason": "min_interval"},
            )
            md = res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("已暂停自动压缩", md)
            self.assertNotIn("[!NOTE]", md)
            self.assertEqual(len(toasts), 1)
            self.assertEqual(
                next(
                    e for e in ac.load_history(app_dir) if e.get("action") == "handoff_limit"
                ).get("tier"),
                "handoff",
            )


class ModelSwitchGuardTests(_LocaleIsolatedTestCase):
    """Pre-call 0-token model-switch cold-read guard (e.g. Gemini -> Claude)."""

    def test_canonical_model_key_matches_display_names_and_slugs(self) -> None:
        self.assertEqual(
            ac.canonical_model_key("Gemini Neon (High)"),
            ac.canonical_model_key("gemini-4-neon-high"),
        )
        self.assertEqual(
            ac.canonical_model_key("Gemini Neon (High)"),
            ac.canonical_model_key("gemini-5-neon-high"),
        )
        self.assertEqual(
            ac.canonical_model_key("Claude Sonnet 5.5 (Medium)"),
            ac.canonical_model_key("claude-sonnet-5-5-medium"),
        )
        self.assertEqual(
            ac.canonical_model_key("Claude Opus 5.5 (High)"),
            ac.canonical_model_key("claude-opus-5-5-high"),
        )
        self.assertEqual(
            ac.canonical_model_key("Orchestrator (Neon)"),
            ac.canonical_model_key("orchestrator-neon"),
        )
        self.assertNotEqual(
            ac.canonical_model_key("Gemini Neon (High)"),
            ac.canonical_model_key("claude-sonnet-5-5-medium"),
        )
        self.assertNotEqual(
            ac.canonical_model_key("Gemini Neon (High)"),
            ac.canonical_model_key("gemini-4-neon-medium"),
        )
        for sentinel in ("", "auto", "AUTO", "default", "unknown", None):
            self.assertEqual(ac.canonical_model_key(sentinel), "")

    def test_same_model_display_vs_slug_never_false_triggers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "cid-ms-same"
            app_dir, art_dir = create_mock_env(
                tmp, cid, 200_000, 50_000, model_name="Gemini Neon (High)", gen_idx=12
            )
            cfg = dict(
                ac.DEFAULT_CONFIG,
                accountSwitchGuard="off",
                modelSwitchGuard="guard",
                modelSwitchThreshold="35%",
                language="zh",
            )
            payload = _pre_payload(cid, art_dir, "继续分析")
            payload["modelName"] = "gemini-4-neon-high"
            self.assertEqual(
                ac.evaluate_pre_hook(payload, cfg=cfg, app_data_dir=app_dir, now=2000.0),
                {},
            )

            # Generic "auto" sentinel also never triggers
            payload["modelName"] = "auto"
            self.assertEqual(
                ac.evaluate_pre_hook(payload, cfg=cfg, app_data_dir=app_dir, now=2001.0),
                {},
            )

    def test_gemini_to_claude_blocks_once_then_resend_passes_and_new_target_rearms(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "cid-ms-block-once"
            app_dir, art_dir = create_mock_env(
                tmp, cid, 100_000, 100_000, model_name="Gemini Neon (High)", gen_idx=42
            )
            cfg = dict(
                ac.DEFAULT_CONFIG,
                accountSwitchGuard="off",
                modelSwitchGuard="guard",
                modelSwitchThreshold="35%",
                language="zh",
            )
            payload = _pre_payload(cid, art_dir, "帮我继续改代码")
            payload["modelName"] = "claude-sonnet-5-5-medium"

            # First attempt: 200k / 512k (39.1%) >= 35% -> 0-token pre-call soft-block
            res1 = ac.evaluate_pre_hook(payload, cfg=cfg, app_data_dir=app_dir, now=2000.0)
            self.assertEqual(res1.get("terminationBehavior"), "terminate")
            step = res1["injectSteps"][0]["systemMessage"]
            self.assertEqual(step["systemMessage"], "")
            md = step["metadata"]["user_markdown"]
            self.assertIn("Gemini Neon (High)", md)
            self.assertIn("Claude Sonnet 5.5 (Medium)", md)
            self.assertIn("再发一次", md)

            st = ac.load_state(art_dir / "scratch" / ".auto_compact_state.json")[cid]
            self.assertEqual(st["modelSwitchLastAction"], "guard_blocked")
            self.assertEqual(st["modelSwitchHandledKey"], "42:gemini-neon-high->claude-sonnet-5-5-medium")
            hist = ac.load_history(app_dir)
            self.assertTrue(any(e.get("action") == "model_switch_blocked" for e in hist))
            self.assertEqual(ac.summarize_history(hist)["coldReadsGuarded"], 1)

            # Second attempt (resend once with same target model): proceeds immediately
            res2 = ac.evaluate_pre_hook(payload, cfg=cfg, app_data_dir=app_dir, now=2005.0)
            self.assertEqual(res2, {})

            # Switching to a different target model (Opus) before LLM ran still guards
            payload_opus = _pre_payload(cid, art_dir, "帮我继续改代码")
            payload_opus["modelName"] = "claude-opus-5-5-high"
            res3 = ac.evaluate_pre_hook(payload_opus, cfg=cfg, app_data_dir=app_dir, now=2010.0)
            self.assertEqual(res3.get("terminationBehavior"), "terminate")

    def test_target_model_override_lowers_claude_threshold_without_affecting_other_models(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "cid-ms-target-override"
            # 115k / 512k = 22.5% (below global 35%, above claude override 20%)
            app_dir, art_dir = create_mock_env(
                tmp, cid, 15_000, 100_000, model_name="Gemini Neon (High)", gen_idx=15
            )
            cfg = dict(
                ac.DEFAULT_CONFIG,
                accountSwitchGuard="off",
                modelSwitchGuard="guard",
                modelSwitchThreshold="35%",
                thresholdsByModel={"claude": {"modelSwitchThreshold": "20%"}},
                language="zh",
            )

            # Switching to Gemini Hydrogen at 22.5% (< global 35%) -> allowed
            p_hydro = _pre_payload(cid, art_dir, "继续")
            p_hydro["modelName"] = "gemini-4-hydrogen-high"
            self.assertEqual(
                ac.evaluate_pre_hook(p_hydro, cfg=cfg, app_data_dir=app_dir, now=2000.0),
                {},
            )

            # Switching to Claude at 22.5% (>= target override 20%) -> blocked!
            p_claude = _pre_payload(cid, art_dir, "继续")
            p_claude["modelName"] = "claude-sonnet-5-5-medium"
            res = ac.evaluate_pre_hook(p_claude, cfg=cfg, app_data_dir=app_dir, now=2005.0)
            self.assertEqual(res.get("terminationBehavior"), "terminate")
            md = res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("Claude Sonnet 5.5 (Medium)", md)

    def test_advise_off_handoff_tier_compact_exemption_and_subagent_skip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)

            # 1) Advise mode returns non-blocking card; handoff tier at compactions >= maxAutoCompactions
            cid_adv = "cid-ms-advise"
            app_adv, art_adv = create_mock_env(
                tmp / "adv", cid_adv, 50_000, 150_000, compactions=4, model_name="Gemini Neon (High)", gen_idx=9
            )
            cfg_adv = dict(
                ac.DEFAULT_CONFIG,
                accountSwitchGuard="off",
                modelSwitchGuard="advise",
                modelSwitchThreshold="35%",
                language="en",
            )
            p_adv = _pre_payload(cid_adv, art_adv, "continue")
            p_adv["modelName"] = "claude-sonnet-5-5-medium"
            res_adv = ac.evaluate_pre_hook(p_adv, cfg=cfg_adv, app_data_dir=app_adv, now=2000.0)
            self.assertNotIn("terminationBehavior", res_adv)
            md_adv = res_adv["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertTrue(md_adv.startswith("> [!WARNING]\n"))
            self.assertIn("Non-Blocking", md_adv)

            # 2) /compact is always exempt and marks pending model switch as manual_compact
            cid_cmp = "cid-ms-compact"
            app_cmp, art_cmp = create_mock_env(
                tmp / "cmp", cid_cmp, 50_000, 150_000, model_name="Gemini Neon (High)", gen_idx=10
            )
            cfg_guard = dict(
                ac.DEFAULT_CONFIG,
                accountSwitchGuard="off",
                modelSwitchGuard="guard",
                modelSwitchThreshold="35%",
            )
            p_cmp = _pre_payload(cid_cmp, art_cmp, "/compact focus on next step")
            p_cmp["modelName"] = "claude-sonnet-5-5-medium"
            self.assertEqual(
                ac.evaluate_pre_hook(p_cmp, cfg=cfg_guard, app_data_dir=app_cmp, now=2000.0),
                {},
            )
            st_cmp = ac.load_state(art_cmp / "scratch" / ".auto_compact_state.json")[cid_cmp]
            self.assertEqual(st_cmp["modelSwitchLastAction"], "manual_compact")

            # 3) Subagents are skipped when skipSubagents=True
            cid_sub = "cid-ms-subagent"
            app_sub, art_sub = create_mock_env(
                tmp / "sub", cid_sub, 50_000, 150_000, nesting_depth=1, model_name="Gemini Neon (High)", gen_idx=3
            )
            p_sub = _pre_payload(cid_sub, art_sub, "subagent prompt")
            p_sub["modelName"] = "claude-sonnet-5-5-medium"
            self.assertEqual(
                ac.evaluate_pre_hook(p_sub, cfg=cfg_guard, app_data_dir=app_sub, now=2000.0),
                {},
            )

            # 4) Off mode (per-model override) suppresses guard
            cid_off = "cid-ms-off"
            app_off, art_off = create_mock_env(
                tmp / "off", cid_off, 50_000, 150_000, model_name="Gemini Neon (High)", gen_idx=5
            )
            cfg_off = dict(
                cfg_guard,
                thresholdsByModel={"claude": {"modelSwitchGuard": "off"}},
            )
            p_off = _pre_payload(cid_off, art_off, "continue")
            p_off["modelName"] = "claude-sonnet-5-5-medium"
            self.assertEqual(
                ac.evaluate_pre_hook(p_off, cfg=cfg_off, app_data_dir=app_off, now=2000.0),
                {},
            )

    def test_cli_env_doctor_and_health_warnings_for_model_switch_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ucfg = tmp / "user-ms.json"
            rc = ac.run_cli_config(
                [
                    "--set",
                    "modelSwitchGuard=advise",
                    "--set",
                    "modelSwitchThreshold=25%",
                    "--set",
                    'thresholdsByModel={"claude":{"modelSwitchGuard":"guard","modelSwitchThreshold":"20%"}}',
                ],
                user_cfg_file=ucfg,
            )
            self.assertEqual(rc, 0)
            cfg = ac.load_config(user_cfg_file=ucfg)
            self.assertEqual(cfg["modelSwitchGuard"], "advise")
            self.assertEqual(cfg["modelSwitchThreshold"], "25%")
            self.assertEqual(cfg["thresholdsByModel"]["claude"]["modelSwitchGuard"], "guard")
            self.assertEqual(cfg["thresholdsByModel"]["claude"]["modelSwitchThreshold"], "20%")

            # Env vars override user config
            env_backup = {
                k: os.environ.get(k)
                for k in ("AUTO_COMPACT_MODEL_SWITCH_GUARD", "AUTO_COMPACT_MODEL_SWITCH_THRESHOLD")
            }
            try:
                os.environ["AUTO_COMPACT_MODEL_SWITCH_GUARD"] = "guard"
                os.environ["AUTO_COMPACT_MODEL_SWITCH_THRESHOLD"] = "18%"
                cfg_env = ac.load_config(user_cfg_file=ucfg)
                self.assertEqual(cfg_env["modelSwitchGuard"], "guard")
                self.assertEqual(cfg_env["modelSwitchThreshold"], "18%")
            finally:
                for k, v in env_backup.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

            # Doctor exposes modelSwitchStatus and health warning when threshold > trigger
            doc = ac.run_doctor(user_cfg_file=ucfg, app_data_dir=tmp / "app", live_probe=False)
            self.assertEqual(doc["modelSwitchGuard"], "advise")
            self.assertEqual(doc["modelSwitchStatus"]["threshold"], "25%")
            warns = ac.compute_health_warnings(
                dict(ac.DEFAULT_CONFIG, trigger="50%", modelSwitchGuard="guard", modelSwitchThreshold="60%"),
                ctx_cap=512_000,
            )
            self.assertTrue(any(w["code"] == "model_switch_above_trigger" for w in warns))

    def test_auto_handoff_reason_includes_resume_branching_and_neutral_opener_rule(self) -> None:
        info = {
            "totalInput": 266_700,
            "ctxCap": 512_000,
            "pct": 52.1,
            "compactionCount": 4,
            "effectiveMinCompactions": 4,
            "modelSlug": "gemini-4-neon-high",
            "triggerKind": "compaction_limit",
            "nextDepth": 1,
        }
        zh_auto = ac._build_auto_handoff_reason("auto", info, "zh")
        en_auto = ac._build_auto_handoff_reason("auto", info, "en")
        self.assertIn("resume: continue", zh_auto)
        self.assertIn("resume: standby", zh_auto)
        self.assertIn("```text", zh_auto)
        self.assertIn("resume: continue", en_auto)
        self.assertIn("resume: standby", en_auto)
        self.assertIn("```text", en_auto)
        for reason in (zh_auto, en_auto):
            self.assertIn("GetConversation", reason)
            self.assertIn("UpdateConversation", reason)
            self.assertIn("annotations.pinned", reason)
            self.assertIn("annotations.conversationGroupId", reason)


class StandbyLatchRearmTests(_LocaleIsolatedTestCase):
    """v1.9.0: auto-handoff latch re-arms after standby without breaking same-turn anti-loop."""

    _CFG = dict(
        ac.DEFAULT_CONFIG,
        autoHandoffMode="auto",
        maxAutoCompactions=4,
        minCallsSinceCompact=0,
        autoHandoffMinIntervalSeconds=60,
        autoHandoffMaxPerHour=10,
        autoHandoffMaxPerDay=50,
    )

    def test_latch_persists_watermarks_and_rearms_via_new_compaction_or_reset_cycle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "cid-rearm-path-a"
            app_dir, art = create_mock_env(
                tmp, cid, 50_000, 250_000, compactions=4, model_name="Gemini Neon (High)"
            )
            st_path = art / "scratch" / ".auto_compact_state.json"
            payload = _stop_payload(cid, art, "继续推进")

            res1 = ac.evaluate_stop_hook(
                payload, cfg=dict(self._CFG), app_data_dir=app_dir, now=1000.0
            )
            self.assertEqual(res1.get("decision"), "continue")
            st = ac.load_state(st_path)[cid]
            self.assertTrue(st["autoHandoffTriggered"])
            self.assertEqual(st["autoHandoffTriggeredAt"], 1000.0)
            self.assertEqual(st["autoHandoffCompactions"], 4)
            self.assertEqual(st["autoHandoffGenCount"], 1)
            self.assertEqual(st["autoHandoffTotalInput"], 300_000)
            self.assertFalse(st["autoHandoffResetSeen"])

            # Same-turn re-evaluation must never loop.
            res2 = ac.evaluate_stop_hook(
                payload, cfg=dict(self._CFG), app_data_dir=app_dir, now=1010.0
            )
            self.assertEqual(res2, {"decision": "allow"})
            self.assertTrue(ac.load_state(st_path)[cid]["autoHandoffTriggered"])

            # Still latched: unchanged context, no new compaction, growth far below +15%.
            create_mock_env(
                tmp,
                cid,
                50_000,
                250_000,
                compactions=4,
                extra_history=[(50_000, 250_000)] * 7,
                model_name="Gemini Neon (High)",
            )
            res3 = ac.evaluate_stop_hook(
                payload, cfg=dict(self._CFG), app_data_dir=app_dir, now=5000.0
            )
            self.assertEqual(res3, {"decision": "allow"})
            st = ac.load_state(st_path)[cid]
            self.assertTrue(st["autoHandoffTriggered"])
            self.assertFalse(st.get("autoHandoffResetSeen", False))

            # Path A (new compaction): 5 > autoHandoffCompactions(4) and >= trigger -> re-arm + fire.
            create_mock_env(
                tmp, cid, 50_000, 250_000, compactions=5, model_name="Gemini Neon (High)"
            )
            res4 = ac.evaluate_stop_hook(
                payload, cfg=dict(self._CFG), app_data_dir=app_dir, now=6000.0
            )
            self.assertEqual(res4.get("decision"), "continue")
            st = ac.load_state(st_path)[cid]
            self.assertTrue(st["autoHandoffTriggered"])
            self.assertEqual(st["autoHandoffTriggeredAt"], 6000.0)
            self.assertEqual(st["autoHandoffCompactions"], 5)
            self.assertEqual(st["autoHandoffTotalInput"], 300_000)
            self.assertFalse(st["autoHandoffResetSeen"])
            self.assertTrue(st["handoffNotified"])

            # Drop below resetBelow (25% = 128k): reset cycle is seen, latch stays armed-off.
            create_mock_env(
                tmp, cid, 20_000, 80_000, compactions=5, model_name="Gemini Neon (High)"
            )
            res5 = ac.evaluate_stop_hook(
                payload, cfg=dict(self._CFG), app_data_dir=app_dir, now=7000.0
            )
            self.assertEqual(res5, {"decision": "allow"})
            st = ac.load_state(st_path)[cid]
            self.assertTrue(st["autoHandoffTriggered"])
            self.assertTrue(st["autoHandoffResetSeen"])

            # Climbing back but still below trigger must NOT re-arm.
            create_mock_env(
                tmp, cid, 50_000, 150_000, compactions=5, model_name="Gemini Neon (High)"
            )
            res6 = ac.evaluate_stop_hook(
                payload, cfg=dict(self._CFG), app_data_dir=app_dir, now=7100.0
            )
            self.assertEqual(res6, {"decision": "allow"})
            st = ac.load_state(st_path)[cid]
            self.assertTrue(st["autoHandoffTriggered"])
            self.assertTrue(st["autoHandoffResetSeen"])

            # Path A (reset cycle): back above trigger -> re-arm + fire again.
            create_mock_env(
                tmp, cid, 50_000, 250_000, compactions=5, model_name="Gemini Neon (High)"
            )
            res7 = ac.evaluate_stop_hook(
                payload, cfg=dict(self._CFG), app_data_dir=app_dir, now=8000.0
            )
            self.assertEqual(res7.get("decision"), "continue")
            st = ac.load_state(st_path)[cid]
            self.assertTrue(st["autoHandoffTriggered"])
            self.assertEqual(st["autoHandoffTriggeredAt"], 8000.0)
            self.assertFalse(st["autoHandoffResetSeen"])

            handoffs = [
                e
                for e in ac.load_history(app_dir)
                if e.get("action") == "auto_handoff" and e.get("tier") == "auto"
            ]
            self.assertEqual(len(handoffs), 3)

    def test_latch_rearms_only_on_meaningful_same_cycle_growth(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "cid-rearm-path-b"
            app_dir, art = create_mock_env(
                tmp, cid, 50_000, 250_000, compactions=4, model_name="Gemini Neon (High)"
            )
            st_path = art / "scratch" / ".auto_compact_state.json"
            payload = _stop_payload(cid, art, "继续推进")
            res1 = ac.evaluate_stop_hook(
                payload, cfg=dict(self._CFG), app_data_dir=app_dir, now=1000.0
            )
            self.assertEqual(res1.get("decision"), "continue")
            st = ac.load_state(st_path)[cid]
            self.assertEqual(st["autoHandoffTotalInput"], 300_000)
            self.assertEqual(st["autoHandoffGenCount"], 1)

            # +15% growth floor: 300k + round(0.15 * 512k) = 376.8k -> 380k qualifies.
            def rebuild(total_rows: int) -> None:
                create_mock_env(
                    tmp,
                    cid,
                    60_000,
                    320_000,
                    compactions=4,
                    extra_history=[(60_000, 320_000)] * (total_rows - 1),
                    model_name="Gemini Neon (High)",
                )

            # Enough growth but only 5 new generations (< 6) -> stay latched.
            rebuild(6)
            res = ac.evaluate_stop_hook(
                payload, cfg=dict(self._CFG), app_data_dir=app_dir, now=5000.0
            )
            self.assertEqual(res, {"decision": "allow"})
            self.assertTrue(ac.load_state(st_path)[cid]["autoHandoffTriggered"])

            # Enough generations but growth below +15% -> stay latched.
            create_mock_env(
                tmp,
                cid,
                50_000,
                270_000,
                compactions=4,
                extra_history=[(50_000, 270_000)] * 7,
                model_name="Gemini Neon (High)",
            )
            res = ac.evaluate_stop_hook(
                payload, cfg=dict(self._CFG), app_data_dir=app_dir, now=5000.0
            )
            self.assertEqual(res, {"decision": "allow"})
            self.assertTrue(ac.load_state(st_path)[cid]["autoHandoffTriggered"])

            # Enough growth + generations but min interval (60s) not elapsed -> stay latched.
            rebuild(8)
            res = ac.evaluate_stop_hook(
                payload, cfg=dict(self._CFG), app_data_dir=app_dir, now=1030.0
            )
            self.assertEqual(res, {"decision": "allow"})
            self.assertTrue(ac.load_state(st_path)[cid]["autoHandoffTriggered"])

            # Path B satisfied -> re-arm and fire again with refreshed watermarks.
            res = ac.evaluate_stop_hook(
                payload, cfg=dict(self._CFG), app_data_dir=app_dir, now=5000.0
            )
            self.assertEqual(res.get("decision"), "continue")
            st = ac.load_state(st_path)[cid]
            self.assertTrue(st["autoHandoffTriggered"])
            self.assertEqual(st["autoHandoffTriggeredAt"], 5000.0)
            self.assertEqual(st["autoHandoffTotalInput"], 380_000)
            self.assertEqual(st["autoHandoffGenCount"], 8)
            self.assertFalse(st["autoHandoffResetSeen"])
            self.assertEqual(st["autoHandoffCompactions"], 4)

    def test_should_rearm_helper_gates_and_legacy_state_stays_latched(self) -> None:
        eff_cfg = dict(self._CFG)
        base = {
            "autoHandoffTriggered": True,
            "autoHandoffTriggeredAt": 1000.0,
            "autoHandoffCompactions": 4,
            "autoHandoffGenCount": 2,
            "autoHandoffTotalInput": 300_000,
            "autoHandoffResetSeen": False,
        }

        def should(state: dict, **over) -> bool:
            kwargs = dict(
                compactions=4,
                total_input=300_000,
                ctx_cap=512_000,
                gen_count=2,
                trigger_tok=281_600,
                eff_cfg=eff_cfg,
                now_ts=5000.0,
            )
            kwargs.update(over)
            return ac._should_rearm_auto_handoff_latch(state, **kwargs)

        # Not latched -> never re-arm.
        self.assertFalse(should({}))
        self.assertFalse(should(dict(base, autoHandoffTriggered=False)))
        # Latched without change -> never re-arm.
        self.assertFalse(should(base))
        # Path A: reset seen + back above trigger.
        self.assertFalse(should(dict(base, autoHandoffResetSeen=True), total_input=200_000))
        self.assertTrue(should(dict(base, autoHandoffResetSeen=True)))
        # Path A: new compaction + above trigger.
        self.assertFalse(should(base, compactions=5, total_input=200_000))
        self.assertTrue(should(base, compactions=5))
        # Path B: growth + generations + min interval must all hold.
        grown = dict(total_input=380_000, gen_count=8)
        self.assertTrue(should(base, **grown))
        self.assertFalse(should(base, **dict(grown, total_input=376_000)))
        self.assertFalse(should(base, **dict(grown, gen_count=7)))
        self.assertFalse(should(base, **grown, now_ts=1059.0))
        self.assertFalse(should(base, **grown, trigger_tok=None))
        # Path B enforces a 60s floor even when the configured min interval is 0.
        self.assertFalse(
            should(base, **grown, eff_cfg={"autoHandoffMinIntervalSeconds": 0}, now_ts=1059.0)
        )
        self.assertTrue(
            should(base, **grown, eff_cfg={"autoHandoffMinIntervalSeconds": 0}, now_ts=1060.0)
        )
        # A larger configured min interval is honoured.
        self.assertFalse(
            should(
                base,
                **grown,
                eff_cfg=dict(eff_cfg, autoHandoffMinIntervalSeconds=9000),
                now_ts=5000.0,
            )
        )
        self.assertTrue(
            should(
                base,
                **grown,
                eff_cfg=dict(eff_cfg, autoHandoffMinIntervalSeconds=9000),
                now_ts=10_500.0,
            )
        )
        # Legacy state with only the latch flag has no watermarks -> stays latched forever.
        legacy = {"autoHandoffTriggered": True}
        self.assertFalse(should(legacy, **grown))
        self.assertFalse(should(legacy, compactions=9, total_input=500_000))
        self.assertFalse(should(legacy, compactions=9, total_input=500_000, gen_count=50))

        # End-to-end: a legacy latched conversation never re-fires in the Stop hook.
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "cid-rearm-legacy"
            app_dir, art = create_mock_env(
                tmp,
                cid,
                60_000,
                320_000,
                compactions=4,
                extra_history=[(60_000, 320_000)] * 7,
                model_name="Gemini Neon (High)",
            )
            ac.save_state(
                art / "scratch" / ".auto_compact_state.json", {cid: {"autoHandoffTriggered": True}}
            )
            res = ac.evaluate_stop_hook(
                _stop_payload(cid, art, "继续推进"),
                cfg=dict(self._CFG),
                app_data_dir=app_dir,
                now=10_000_000.0,
            )
            self.assertEqual(res, {"decision": "allow"})
            st = ac.load_state(art / "scratch" / ".auto_compact_state.json")[cid]
            self.assertTrue(st["autoHandoffTriggered"])
            self.assertNotIn("autoHandoffTotalInput", st)

    def test_pre_hook_armed_notice_reflects_latch_rearm(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "cid-rearm-pre"
            app_dir, art = create_mock_env(
                tmp, cid, 50_000, 250_000, compactions=4, model_name="Gemini Neon (High)"
            )
            cfg = dict(self._CFG, autoHandoffMode="ask", deduplicateWithCompactGuard=False)
            st_path = art / "scratch" / ".auto_compact_state.json"
            latched = {
                "autoHandoffTriggered": True,
                "autoHandoffTriggeredAt": 1000.0,
                "autoHandoffCompactions": 4,
                "autoHandoffGenCount": 1,
                "autoHandoffTotalInput": 300_000,
                "autoHandoffResetSeen": False,
                "handoffLimitReached": True,
            }

            def run(now: float) -> dict:
                return ac.evaluate_pre_hook(
                    _pre_payload(cid, art, "继续推进"), cfg=cfg, app_data_dir=app_dir, now=now
                )

            def last_tier() -> str:
                events = [e for e in ac.load_history(app_dir) if e.get("action") == "handoff_limit"]
                return str(events[0].get("tier")) if events else ""

            # Latched and not re-armed -> legacy paused notice, not an armed handoff notice.
            ac.save_state(st_path, {cid: dict(latched)})
            self.assertNotEqual(run(2000.0), {})
            self.assertEqual(last_tier(), "handoff")

            # Reset cycle seen -> PreInvocation notice reflects the re-armed latch.
            ac.save_state(st_path, {cid: dict(latched, autoHandoffResetSeen=True)})
            self.assertNotEqual(run(3000.0), {})
            self.assertEqual(last_tier(), "armed")

            # New compaction recorded since the handoff -> armed as well.
            create_mock_env(
                tmp, cid, 50_000, 250_000, compactions=5, model_name="Gemini Neon (High)"
            )
            ac.save_state(st_path, {cid: dict(latched)})
            self.assertNotEqual(run(4000.0), {})
            self.assertEqual(last_tier(), "armed")

    def test_reset_handoff_latch_clears_new_latch_fields(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app_dir = Path(td) / "antigravity"
            cid = "handoff-rearm-0001"
            scratch = app_dir / "brain" / cid / "scratch"
            scratch.mkdir(parents=True)
            st_path = scratch / ".auto_compact_state.json"
            ac.save_state(
                st_path,
                {
                    cid: {
                        "autoHandoffTriggered": True,
                        "autoHandoffTriggeredAt": 1234.0,
                        "autoHandoffCompactions": 4,
                        "autoHandoffGenCount": 9,
                        "autoHandoffTotalInput": 300_000,
                        "autoHandoffResetSeen": True,
                        "compactionCount": 4,
                    }
                },
            )
            for key in (
                "autoHandoffCompactions",
                "autoHandoffGenCount",
                "autoHandoffTotalInput",
                "autoHandoffResetSeen",
            ):
                self.assertIn(key, ac._HANDOFF_LATCH_RESET_KEYS)
            res = ac.reset_handoff_latch(app_dir, cid)
            self.assertEqual(res.get("status"), "reset")
            conv = ac.load_state(st_path)[cid]
            for key in (
                "autoHandoffTriggered",
                "autoHandoffTriggeredAt",
                "autoHandoffCompactions",
                "autoHandoffGenCount",
                "autoHandoffTotalInput",
                "autoHandoffResetSeen",
            ):
                self.assertNotIn(key, conv)
                self.assertIn(key, res["clearedKeys"])
            self.assertEqual(conv.get("compactionCount"), 4)


def _build_savings_db(
    app_dir: Path,
    cid: str,
    rows: list[tuple[int, int, str]],
    compactions: int,
    mtime: float | None = None,
) -> Path:
    conv_dir = app_dir / "conversations"
    conv_dir.mkdir(parents=True, exist_ok=True)
    cdb = conv_dir / f"{cid}.db"
    con = sqlite3.connect(cdb)
    con.execute("CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB)")
    con.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER)")
    for i, (uncached, cached, model) in enumerate(rows):
        con.execute(
            "INSERT INTO gen_metadata VALUES (?, ?)",
            (i, build_fake_gen_metadata(uncached, cached, model_name=model)),
        )
    for i in range(compactions):
        con.execute("INSERT INTO steps VALUES (?, ?)", (i, ac.COMPACTION_STEP_TYPE))
    con.commit()
    con.close()
    if mtime is not None:
        os.utime(cdb, (mtime, mtime))
    return cdb


class TokenSavingsAttributionTests(_LocaleIsolatedTestCase):
    """v1.9.0: incremental token-savings ROI + 5-category cache-miss attribution."""

    # (uncached, cached, model) -> see assertions for the expected bucket of each row.
    ROWS_A = [
        (100_000, 0, "Gemini Neon (High)"),
        (10_000, 190_000, "Gemini Neon (High)"),
        (1_000, 199_000, "Gemini Neon (High)"),
        (80_000, 20_000, "Gemini Neon (High)"),
        (5_000, 95_000, "Gemini Neon (High)"),
        (90_000, 10_000, "Claude Sonnet (High)"),
        (55_000, 45_000, "Claude Sonnet (High)"),
        (30_000, 50_000, "Claude Sonnet (High)"),
    ]
    EVENTS = [
        {"ts": 1, "action": "switch_blocked", "totalInput": 120_000},
        {"ts": 2, "action": "switch_advised", "totalInput": 90_000, "cacheHitPct": 30.0},
        {"ts": 3, "action": "switch_advised", "totalInput": 50_000, "cacheHitPct": 90.0},
        {"ts": 4, "action": "switch_advised", "totalInput": 50_000},
        {"ts": 5, "action": "model_switch_blocked", "totalInput": 70_000},
        {"ts": 6, "action": "model_switch_advised", "totalInput": 10_000},
        {"ts": 7, "action": "idle_blocked", "totalInput": 40_000},
        {"ts": 8, "action": "idle_advised", "totalInput": 5_000},
    ]

    def test_compute_token_savings_dual_metrics_windows_and_attribution(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app_dir = Path(td) / "antigravity"
            now = time.time()
            _build_savings_db(app_dir, "conv-a", self.ROWS_A, compactions=2)
            _build_savings_db(
                app_dir, "conv-old", [(20_000, 0, "")], compactions=0, mtime=now - 40 * 86400
            )

            res = ac.compute_token_savings_and_attribution(
                app_dir, history_events=self.EVENTS, now=now
            )
            self.assertEqual(res["schemaVersion"], ac.TOKEN_SAVINGS_CACHE_SCHEMA_VERSION)
            self.assertEqual(ac.TOKEN_SAVINGS_CACHE_FILENAME, ".agy_token_savings_cache.json")
            self.assertEqual(
                res["cacheStats"], {"scannedDbs": 2, "cachedDbs": 0, "totalDbs": 2}
            )

            summary = res["tokenSavingsSummary"]
            self.assertEqual(summary["methodology"], "dual_metric_uncached_equiv")
            lifetime = summary["lifetime"]
            self.assertEqual(lifetime["conversations"], 2)
            self.assertEqual(lifetime["compactedConversations"], 1)
            self.assertEqual(lifetime["compactions"], 2)
            self.assertEqual(lifetime["matchedDrops"], 1)
            self.assertEqual(lifetime["positiveRoiDrops"], 1)
            self.assertEqual(lifetime["positiveRoiPct"], 100.0)
            self.assertEqual(lifetime["llmCalls"], 9)
            self.assertEqual(lifetime["totalInput"], 1_000_000)
            self.assertEqual(lifetime["cachedInput"], 609_000)
            self.assertEqual(lifetime["uncachedInput"], 391_000)
            self.assertEqual(lifetime["cacheHitPct"], round(100.0 * 609_000 / 1_000_000, 1))
            # Drop 200k -> 100k over a 5-call segment (2 warm, 2 cold):
            #   gross = 100k * 5 ; net = 100k * (0.1*2 + 2) - 80k - (0.1*200k + 12k)
            self.assertEqual(lifetime["grossInputAvoided"], 500_000)
            self.assertEqual(lifetime["netUncachedEquivSaved"], 108_000)

            for window in ("last7d", "last30d"):
                recent = summary[window]
                self.assertEqual(recent["conversations"], 1)
                self.assertEqual(recent["compactedConversations"], 1)
                self.assertEqual(recent["compactions"], 2)
                self.assertEqual(recent["llmCalls"], 8)
                self.assertEqual(recent["positiveRoiPct"], 100.0)
                self.assertEqual(recent["grossInputAvoided"], 500_000)
                self.assertEqual(recent["netUncachedEquivSaved"], 108_000)

            attribution = res["cacheMissAttribution"]
            buckets = attribution["buckets"]
            self.assertEqual(
                set(buckets),
                {"newContent", "compactionRebuild", "modelSwitch", "accountSwitch", "idleTtlOrCold"},
            )
            self.assertEqual(attribution["totalUncached"], 481_000)
            expected = {
                "newContent": (6, 166_000),  # rows 0,1,2,4,7 + the single-call old DB
                "compactionRebuild": (1, 80_000),
                "modelSwitch": (1, 90_000),
                "accountSwitch": (1, 90_000),  # only cold (cacheHitPct < 50) advised switches
                "idleTtlOrCold": (1, 55_000),
            }
            for name, (calls, uncached) in expected.items():
                self.assertEqual(
                    buckets[name],
                    {
                        "calls": calls,
                        "uncached": uncached,
                        "sharePct": round(100.0 * uncached / 481_000, 1),
                    },
                    name,
                )
            self.assertAlmostEqual(
                sum(b["sharePct"] for b in buckets.values()), 100.0, delta=0.2
            )

            self.assertEqual(
                attribution["guardedEvents"],
                {
                    "accountSwitchBlocked": 1,
                    "accountSwitchAdvised": 3,
                    "modelSwitchBlocked": 1,
                    "modelSwitchAdvised": 1,
                    "idleBlocked": 1,
                    "idleAdvised": 1,
                    "totalColdReadsGuarded": 8,
                    "estimatedColdReadTokensGuarded": 230_000,
                },
            )

    def test_token_savings_cache_incremental_hit_invalidation_and_pruning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app_dir = Path(td) / "antigravity"
            now = time.time()
            _build_savings_db(app_dir, "conv-a", self.ROWS_A, compactions=2)
            db_b = _build_savings_db(app_dir, "conv-b", [(20_000, 0, "")], compactions=0)
            cache_path = app_dir / ac.TOKEN_SAVINGS_CACHE_FILENAME

            first = ac.compute_token_savings_and_attribution(app_dir, now=now)
            self.assertEqual(first["cacheStats"], {"scannedDbs": 2, "cachedDbs": 0, "totalDbs": 2})
            self.assertTrue(cache_path.is_file())
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
            self.assertEqual(cache["schemaVersion"], ac.TOKEN_SAVINGS_CACHE_SCHEMA_VERSION)
            self.assertEqual(set(cache["dbs"]), {"conv-a", "conv-b"})
            self.assertEqual(cache["dbs"]["conv-a"]["compactions"], 2)
            self.assertEqual(cache["dbs"]["conv-a"]["netUncachedEquivSaved"], 108_000)
            self.assertGreater(cache["dbs"]["conv-a"]["estSavedUsd"], 0.0)
            self.assertEqual(
                first["tokenSavingsSummary"]["lifetime"]["estSavedUsd"],
                round(cache["dbs"]["conv-a"]["estSavedUsd"], 2),
            )
            self.assertEqual(
                first["tokenSavingsSummary"]["lifetime"]["estSavedCny"],
                round(first["tokenSavingsSummary"]["lifetime"]["estSavedUsd"] * ac.EST_USD_TO_CNY_RATE, 2),
            )
            self.assertEqual(ac._reference_input_usd_per_1m("Claude Opus (High)"), 5.0)
            self.assertEqual(ac._reference_input_usd_per_1m("Claude Sonnet (High)"), 3.0)
            self.assertEqual(ac._reference_input_usd_per_1m("Gemini Carbon (High)"), 2.5)
            self.assertEqual(ac._reference_input_usd_per_1m("Gemini Neon (High)"), 2.0)
            self.assertEqual(ac._reference_input_usd_per_1m("Gemini Hydrogen (High)"), 0.5)
            self.assertEqual(ac._reference_input_usd_per_1m("Gemini 3.5 Flash Lite"), 0.1)
            self.assertEqual(cache["dbs"]["conv-b"]["llmCalls"], 1)
            self.assertIn("mtimeNs", cache["dbs"]["conv-a"])

            # Unchanged DBs are served entirely from the mtime/size-validated cache.
            second = ac.compute_token_savings_and_attribution(app_dir, now=now)
            self.assertEqual(second["cacheStats"], {"scannedDbs": 0, "cachedDbs": 2, "totalDbs": 2})
            self.assertEqual(second["tokenSavingsSummary"], first["tokenSavingsSummary"])
            self.assertEqual(second["cacheMissAttribution"], first["cacheMissAttribution"])

            # Modifying a DB invalidates only that entry.
            con = sqlite3.connect(db_b)
            con.execute(
                "INSERT INTO gen_metadata VALUES (?, ?)",
                (1, build_fake_gen_metadata(5_000, 5_000)),
            )
            con.commit()
            con.close()
            third = ac.compute_token_savings_and_attribution(app_dir, now=now)
            self.assertEqual(third["cacheStats"], {"scannedDbs": 1, "cachedDbs": 1, "totalDbs": 2})
            self.assertEqual(third["tokenSavingsSummary"]["lifetime"]["llmCalls"], 10)

            # Deleted DBs are pruned from the cache and the window aggregates.
            db_b.unlink()
            fourth = ac.compute_token_savings_and_attribution(app_dir, now=now)
            self.assertEqual(fourth["cacheStats"], {"scannedDbs": 0, "cachedDbs": 1, "totalDbs": 1})
            self.assertEqual(fourth["tokenSavingsSummary"]["lifetime"]["llmCalls"], 8)
            self.assertEqual(
                set(json.loads(cache_path.read_text(encoding="utf-8"))["dbs"]), {"conv-a"}
            )

            # No conversations directory -> honest zeros; a missing cache file is written once.
            empty_dir = Path(td) / "empty"
            empty = ac.compute_token_savings_and_attribution(empty_dir, history_events=[], now=now)
            self.assertEqual(empty["cacheStats"], {"scannedDbs": 0, "cachedDbs": 0, "totalDbs": 0})
            self.assertEqual(empty["tokenSavingsSummary"]["lifetime"]["compactions"], 0)
            self.assertEqual(empty["cacheMissAttribution"]["totalUncached"], 0)
            for bucket in empty["cacheMissAttribution"]["buckets"].values():
                self.assertEqual(bucket, {"calls": 0, "uncached": 0, "sharePct": 0.0})
            empty_cache = json.loads(
                (empty_dir / ac.TOKEN_SAVINGS_CACHE_FILENAME).read_text(encoding="utf-8")
            )
            self.assertEqual(
                empty_cache,
                {"schemaVersion": ac.TOKEN_SAVINGS_CACHE_SCHEMA_VERSION, "dbs": {}},
            )
            # Unwritable cache directory still returns computed results (fail-open).
            with mock.patch.object(ac, "_atomic_write_json", side_effect=OSError("read-only")):
                resilient = ac.compute_token_savings_and_attribution(
                    app_dir, history_events=[], now=now
                )
            self.assertEqual(resilient["tokenSavingsSummary"]["lifetime"]["llmCalls"], 8)

    def test_run_doctor_exposes_token_savings_fail_open(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            app_dir = tmp / "antigravity"
            _build_savings_db(app_dir, "conv-a", self.ROWS_A, compactions=2)
            report = ac.run_doctor(
                workspace_dir=tmp / "ws",
                plugin_root=tmp / "plugin",
                user_cfg_file=tmp / "missing-user.json",
                app_data_dir=app_dir,
                live_probe=False,
            )
            self.assertEqual(report["version"], "1.10.0")
            self.assertEqual(report["tokenSavingsCacheStats"]["totalDbs"], 1)
            self.assertEqual(report["tokenSavingsSummary"]["lifetime"]["compactions"], 2)
            self.assertEqual(report["tokenSavingsSummary"]["lifetime"]["netUncachedEquivSaved"], 108_000)
            self.assertIn("accountSwitch", report["cacheMissAttribution"]["buckets"])
            self.assertTrue((app_dir / ac.TOKEN_SAVINGS_CACHE_FILENAME).is_file())

            with mock.patch.object(
                ac, "compute_token_savings_and_attribution", side_effect=RuntimeError("boom")
            ):
                degraded = ac.run_doctor(
                    workspace_dir=tmp / "ws",
                    plugin_root=tmp / "plugin",
                    user_cfg_file=tmp / "missing-user.json",
                    app_data_dir=app_dir,
                    live_probe=False,
                )
            self.assertEqual(
                degraded["tokenSavingsCacheStats"],
                {"scannedDbs": 0, "cachedDbs": 0, "totalDbs": 0},
            )
            self.assertIn("lifetime", degraded["tokenSavingsSummary"])
            self.assertIn("buckets", degraded["cacheMissAttribution"])


class PreHookAutoScheduleCompactTests(_LocaleIsolatedTestCase):
    """PreInvocation cold-read blocks auto-schedule desktop /compact at high tier."""

    def _idle_cfg(self, **overrides) -> dict:
        cfg = dict(
            ac.DEFAULT_CONFIG,
            language="zh",
            accountSwitchGuard="off",
            idleColdReadMinutes=10,
            idleColdReadMode="guard",
            idleColdReadThreshold="35%",
        )
        cfg.update(overrides)
        return cfg

    def test_idle_blocked_high_auto_schedules_with_full_gate_config_and_notice(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            base_ts = int(time.time()) - 3600
            now_ts = base_ts + 25 * 60.0
            cid = "cid-auto-idle-zh"
            app_dir, art_dir = create_switch_env(tmp / "zh", cid, 220_000, base_ts)
            st_path = art_dir / "scratch" / ".auto_compact_state.json"
            qpath = ac.queue_file_path(app_dir)
            cfg = self._idle_cfg(
                settleDelaySeconds=2.25,
                waitForFocusSeconds=77,
                backgroundWaitSeconds=456,
                focusPollSeconds=1.25,
                idleSeconds=3.5,
                requireForeground=False,
                requireTitleMatch=False,
                strictDraftCheck=False,
                commandText="/compact custom next",
                desktopToast=True,
                afkAutoFocus=True,
                afkIdleSeconds=61,
            )
            launched: list = []
            res = ac.evaluate_pre_hook(
                _pre_payload(cid, art_dir, "继续"),
                cfg=cfg,
                app_data_dir=app_dir,
                now=now_ts,
                ls_log_path=tmp / "missing.log",
                launcher=launched.append,
            )
            self.assertEqual(res.get("terminationBehavior"), "terminate")
            self.assertEqual(len(launched), 1)
            job = launched[0]
            self.assertEqual(job["mode"], "watch_queue")
            self.assertEqual(job["queuePath"], str(qpath))
            self.assertEqual(job["lockPath"], str(ac.bg_watcher_lock_path(qpath)))
            self.assertEqual(job["enqueuedAt"], now_ts)
            self.assertEqual(job["expiresAt"], now_ts + 456.0)
            self.assertEqual(job["conversationId"], cid)
            self.assertEqual(job["appDataDir"], str(app_dir))
            self.assertEqual(job["statePath"], str(st_path))
            self.assertEqual(job["expectedTitle"], "Refactor auth middleware")
            self.assertEqual(job["expectedGenIdx"], 0)
            self.assertEqual(job["expectedCompactions"], 0)
            self.assertEqual(job["totalInput"], 220_000)
            self.assertEqual(job["ctxCap"], 512_000)
            self.assertEqual(job["pct"], 43.0)
            self.assertEqual(job["cacheHitPct"], 0.0)
            self.assertIs(job["afkAutoFocus"], True)
            self.assertEqual(job["afkIdleSeconds"], 61)
            self.assertEqual(job["cfg"]["settleDelaySeconds"], 2.25)
            self.assertEqual(job["cfg"]["waitForFocusSeconds"], 77)
            self.assertEqual(job["cfg"]["backgroundWaitSeconds"], 456)
            self.assertEqual(job["cfg"]["focusPollSeconds"], 1.25)
            self.assertEqual(job["cfg"]["idleSeconds"], 3.5)
            self.assertIs(job["cfg"]["requireForeground"], False)
            self.assertIs(job["cfg"]["requireTitleMatch"], False)
            self.assertIs(job["cfg"]["strictDraftCheck"], False)
            self.assertEqual(job["cfg"]["commandText"], "/compact custom next")
            self.assertIs(job["cfg"]["desktopToast"], True)
            self.assertIs(job["cfg"]["afkAutoFocus"], True)
            self.assertEqual(job["cfg"]["afkIdleSeconds"], 61)
            self.assertEqual(job["cfg"]["language"], "zh")
            self.assertIs(job["cfg"]["dryRun"], False)

            queued = ac.load_queue(qpath)
            self.assertIn(cid, queued)
            self.assertNotIn("mode", queued[cid])
            self.assertEqual(queued[cid]["cfg"]["strictDraftCheck"], False)
            self.assertEqual(queued[cid]["cfg"]["commandText"], "/compact custom next")

            st = ac.load_state(st_path)[cid]
            self.assertEqual(st["lastAttemptAt"], now_ts)
            self.assertEqual(st["lastTriggerAttemptAt"], now_ts)
            self.assertEqual(st["lastPct"], 43.0)
            self.assertEqual(st["queuedAt"], now_ts)
            self.assertEqual(st["idleColdReadLastAction"], "guard_blocked")
            self.assertEqual(st["idleColdReadLastTier"], "high")

            hist = ac.load_history(app_dir)
            self.assertEqual([e.get("action") for e in hist], ["idle_blocked"])

            md = res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("已拦下", md)
            self.assertIn("再发一次", md)
            self.assertIn("/compact", md)
            self.assertIn("已自动调度", md)

            # EN card wording indicates auto-scheduled desktop /compact
            cid_en = "cid-auto-idle-en"
            app_en, art_en = create_switch_env(tmp / "en", cid_en, 220_000, base_ts)
            cfg_en = self._idle_cfg(language="en")
            launched_en: list = []
            res_en = ac.evaluate_pre_hook(
                _pre_payload(cid_en, art_en, "continue"),
                cfg=cfg_en,
                app_data_dir=app_en,
                now=now_ts,
                ls_log_path=tmp / "missing.log",
                launcher=launched_en.append,
            )
            self.assertEqual(res_en.get("terminationBehavior"), "terminate")
            self.assertEqual(len(launched_en), 1)
            md_en = res_en["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("blocked", md_en.lower())
            self.assertIn("/compact", md_en)
            self.assertIn("resend", md_en.lower())
            self.assertIn("automatically scheduled", md_en.lower())

            # noticeStyle=off plain block also signals auto-scheduled with manual fallback
            cid_off = "cid-auto-idle-off"
            app_off, art_off = create_switch_env(tmp / "off", cid_off, 220_000, base_ts)
            cfg_off = self._idle_cfg(noticeStyle="off")
            launched_off: list = []
            res_off = ac.evaluate_pre_hook(
                _pre_payload(cid_off, art_off, "继续"),
                cfg=cfg_off,
                app_data_dir=app_off,
                now=now_ts,
                ls_log_path=tmp / "missing.log",
                launcher=launched_off.append,
            )
            self.assertEqual(res_off.get("terminationBehavior"), "terminate")
            self.assertEqual(len(launched_off), 1)
            user_msg = res_off["injectSteps"][0]["errorMessage"]["userMessage"]
            self.assertIn("已拦下", user_msg)
            self.assertIn("/compact", user_msg)
            self.assertIn("再发一次", user_msg)
            self.assertIn("已自动调度", user_msg)

    def test_switch_blocked_high_auto_schedules_queue_and_single_job_modes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sw_dt = datetime.datetime(2026, 12, 29, 13, 58, 59, 500000)
            sw_ts = sw_dt.timestamp()
            now_ts = sw_ts + 25.0
            before_sw = int(sw_ts - 60)

            # Queue mode
            cid_q = "cid-auto-sw-q"
            case_q = tmp / "queue"
            case_q.mkdir()
            app_q, art_q = create_switch_env(case_q, cid_q, 220_000, before_sw)
            log_q = write_switch_log(case_q, sw_dt)
            st_q = art_q / "scratch" / ".auto_compact_state.json"
            cfg_q = dict(
                ac.DEFAULT_CONFIG,
                accountSwitchGuard="guard",
                accountSwitchThreshold="40%",
                language="zh",
            )
            launched_q: list = []
            res_q = ac.evaluate_pre_hook(
                _pre_payload(cid_q, art_q, "继续"),
                cfg=cfg_q,
                app_data_dir=app_q,
                now=now_ts,
                ls_log_path=log_q,
                launcher=launched_q.append,
            )
            self.assertEqual(res_q.get("terminationBehavior"), "terminate")
            self.assertEqual(len(launched_q), 1)
            job_q = launched_q[0]
            self.assertEqual(job_q["mode"], "watch_queue")
            self.assertEqual(job_q["cfg"]["commandText"], "/compact")
            self.assertEqual(job_q["cfg"]["strictDraftCheck"], True)
            self.assertEqual(job_q["cfg"]["requireTitleMatch"], True)
            self.assertEqual(job_q["cfg"]["requireForeground"], True)
            self.assertEqual(job_q["expectedTitle"], "Refactor auth middleware")
            self.assertEqual(job_q["expectedGenIdx"], 0)
            self.assertEqual(job_q["expectedCompactions"], 0)
            self.assertIn(cid_q, ac.load_queue(ac.queue_file_path(app_q)))
            st_q_data = ac.load_state(st_q)[cid_q]
            self.assertEqual(st_q_data["queuedAt"], now_ts)
            self.assertEqual(st_q_data["lastAttemptAt"], now_ts)
            self.assertEqual(st_q_data["accountSwitchLastAction"], "guard_blocked")
            md_q = res_q["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("已拦下切号冷读确认", md_q)
            self.assertIn("已自动调度", md_q)

            # Single-job mode (backgroundQueue=False)
            cid_s = "cid-auto-sw-single"
            case_s = tmp / "single"
            case_s.mkdir()
            app_s, art_s = create_switch_env(case_s, cid_s, 220_000, before_sw)
            log_s = write_switch_log(case_s, sw_dt)
            st_s = art_s / "scratch" / ".auto_compact_state.json"
            cfg_s = dict(
                ac.DEFAULT_CONFIG,
                backgroundQueue=False,
                accountSwitchGuard="guard",
                accountSwitchThreshold="40%",
                language="en",
            )
            launched_s: list = []
            res_s = ac.evaluate_pre_hook(
                _pre_payload(cid_s, art_s, "continue"),
                cfg=cfg_s,
                app_data_dir=app_s,
                now=now_ts,
                ls_log_path=log_s,
                launcher=launched_s.append,
            )
            self.assertEqual(res_s.get("terminationBehavior"), "terminate")
            self.assertEqual(len(launched_s), 1)
            job_s = launched_s[0]
            self.assertNotIn("mode", job_s)
            self.assertEqual(job_s["conversationId"], cid_s)
            self.assertEqual(job_s["cfg"]["strictDraftCheck"], True)
            self.assertEqual(job_s["cfg"]["requireTitleMatch"], True)
            self.assertEqual(job_s["cfg"]["requireForeground"], True)
            self.assertEqual(job_s["cfg"]["commandText"], "/compact")
            self.assertEqual(job_s["expectedTitle"], "Refactor auth middleware")
            self.assertEqual(job_s["expectedGenIdx"], 0)
            self.assertEqual(job_s["expectedCompactions"], 0)
            self.assertFalse(ac.queue_file_path(app_s).exists())
            st_s_data = ac.load_state(st_s)[cid_s]
            self.assertEqual(st_s_data["lastAttemptAt"], now_ts)
            self.assertEqual(st_s_data["lastTriggerAttemptAt"], now_ts)
            md_s = res_s["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("blocked", md_s.lower())
            self.assertIn("/compact", md_s)
            self.assertIn("resend", md_s.lower())
            self.assertIn("automatically scheduled", md_s.lower())

            # Active worker lock: no duplicate worker launch, still considered scheduled
            cid_l = "cid-auto-sw-lock"
            case_l = tmp / "lock"
            case_l.mkdir()
            app_l, art_l = create_switch_env(case_l, cid_l, 220_000, before_sw)
            log_l = write_switch_log(case_l, sw_dt)
            st_l = art_l / "scratch" / ".auto_compact_state.json"
            lock_path = ac.worker_lock_path(st_l, cid_l)
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            lock_path.write_text(
                json.dumps({"pid": os.getpid(), "startedAt": now_ts - 5.0}),
                encoding="utf-8",
            )
            cfg_l = dict(cfg_s, language="zh")
            launched_l: list = []
            with mock.patch.object(ac, "is_pid_alive", return_value=True):
                res_l = ac.evaluate_pre_hook(
                    _pre_payload(cid_l, art_l, "继续"),
                    cfg=cfg_l,
                    app_data_dir=app_l,
                    now=now_ts,
                    ls_log_path=log_l,
                    launcher=launched_l.append,
                )
            self.assertEqual(res_l.get("terminationBehavior"), "terminate")
            self.assertEqual(launched_l, [])
            md_l = res_l["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("已自动调度", md_l)

    def test_launch_failure_rolls_back_queue_and_falls_back_to_manual_notice(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            base_ts = int(time.time()) - 3600
            now_ts = base_ts + 25 * 60.0

            # Queue mode: launcher returns False -> rollback queue + manual wording
            cid_false = "cid-auto-false"
            case_false = tmp / "false"
            case_false.mkdir()
            app_f, art_f = create_switch_env(case_false, cid_false, 220_000, base_ts)
            st_f = art_f / "scratch" / ".auto_compact_state.json"
            attempts: list = []

            def fail_launcher(_job):
                attempts.append(_job)
                return False

            res_f = ac.evaluate_pre_hook(
                _pre_payload(cid_false, art_f, "继续"),
                cfg=self._idle_cfg(),
                app_data_dir=app_f,
                now=now_ts,
                ls_log_path=tmp / "missing.log",
                launcher=fail_launcher,
            )
            self.assertEqual(res_f.get("terminationBehavior"), "terminate")
            self.assertEqual(len(attempts), 1)
            self.assertNotIn(cid_false, ac.load_queue(ac.queue_file_path(app_f)))
            self.assertEqual(ac.load_state(st_f)[cid_false]["queuedAt"], 0)
            md_f = res_f["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertNotIn("已自动调度", md_f)
            self.assertIn("已拦下", md_f)
            self.assertIn("/compact", md_f)
            self.assertIn("再发一次", md_f)
            self.assertEqual(
                [e.get("action") for e in ac.load_history(app_f)], ["idle_blocked"]
            )

            # Queue mode: launcher raises -> rollback queue + manual wording
            sw_dt = datetime.datetime(2026, 12, 29, 13, 58, 59, 500000)
            sw_ts = sw_dt.timestamp()
            sw_now = sw_ts + 25.0
            before_sw = int(sw_ts - 60)
            cid_raise = "cid-auto-raise"
            case_raise = tmp / "raise"
            case_raise.mkdir()
            app_r, art_r = create_switch_env(case_raise, cid_raise, 220_000, before_sw)
            log_r = write_switch_log(case_raise, sw_dt)
            st_r = art_r / "scratch" / ".auto_compact_state.json"
            attempts_r: list = []

            def raising_launcher(job):
                attempts_r.append(job)
                raise RuntimeError("launch failed")

            res_r = ac.evaluate_pre_hook(
                _pre_payload(cid_raise, art_r, "继续"),
                cfg=dict(
                    ac.DEFAULT_CONFIG,
                    accountSwitchGuard="guard",
                    accountSwitchThreshold="40%",
                    language="zh",
                ),
                app_data_dir=app_r,
                now=sw_now,
                ls_log_path=log_r,
                launcher=raising_launcher,
            )
            self.assertEqual(res_r.get("terminationBehavior"), "terminate")
            self.assertEqual(len(attempts_r), 1)
            self.assertNotIn(cid_raise, ac.load_queue(ac.queue_file_path(app_r)))
            self.assertEqual(ac.load_state(st_r)[cid_raise]["queuedAt"], 0)
            md_r = res_r["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertNotIn("已自动调度", md_r)
            self.assertIn("已拦下", md_r)
            self.assertIn("/compact", md_r)

            # Single-job mode launch failure also falls back to manual wording
            cid_sf = "cid-auto-single-false"
            case_sf = tmp / "single-false"
            case_sf.mkdir()
            app_sf, art_sf = create_switch_env(case_sf, cid_sf, 220_000, before_sw)
            log_sf = write_switch_log(case_sf, sw_dt)
            launched_sf: list = []
            res_sf = ac.evaluate_pre_hook(
                _pre_payload(cid_sf, art_sf, "继续"),
                cfg=dict(
                    ac.DEFAULT_CONFIG,
                    backgroundQueue=False,
                    accountSwitchGuard="guard",
                    accountSwitchThreshold="40%",
                    language="zh",
                ),
                app_data_dir=app_sf,
                now=sw_now,
                ls_log_path=log_sf,
                launcher=lambda job: launched_sf.append(job) or False,
            )
            self.assertEqual(res_sf.get("terminationBehavior"), "terminate")
            self.assertEqual(len(launched_sf), 1)
            md_sf = res_sf["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertNotIn("已自动调度", md_sf)
            self.assertIn("已拦下", md_sf)
            self.assertIn("/compact", md_sf)

            # State commit failure fails open and never schedules desktop /compact
            cid_cf = "cid-auto-commit-fail"
            case_cf = tmp / "commit-fail"
            case_cf.mkdir()
            app_cf, art_cf = create_switch_env(case_cf, cid_cf, 220_000, base_ts)
            launched_cf: list = []
            with mock.patch.object(ac, "save_state", side_effect=OSError("disk full")):
                res_cf = ac.evaluate_pre_hook(
                    _pre_payload(cid_cf, art_cf, "继续"),
                    cfg=self._idle_cfg(),
                    app_data_dir=app_cf,
                    now=now_ts,
                    ls_log_path=tmp / "missing.log",
                    launcher=launched_cf.append,
                )
            self.assertEqual(res_cf, {})
            self.assertEqual(launched_cf, [])

    def test_preserved_boundaries_never_auto_schedule(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            base_ts = int(time.time()) - 3600
            now_idle = base_ts + 25 * 60.0
            sw_dt = datetime.datetime(2026, 12, 29, 13, 58, 59, 500000)
            sw_ts = sw_dt.timestamp()
            before_sw = int(sw_ts - 60)
            now_sw = sw_ts + 25.0

            # model_switch_blocked at high and handoff tiers never auto-schedules (even with compactions == 0)
            for label, compactions, trigger in (
                ("high", 0, "55%"),
                ("handoff", 4, "55%"),
                ("handoff-trigger", 0, "35%"),
            ):
                case = tmp / f"ms-{label}"
                cid = f"cid-ms-boundary-{label}"
                app_d, art_d = create_mock_env(
                    case,
                    cid,
                    100_000,
                    100_000,
                    compactions=compactions,
                    model_name="Gemini Neon (High)",
                    gen_idx=42,
                )
                payload = _pre_payload(cid, art_d, "继续改代码")
                payload["modelName"] = "claude-sonnet-5-5-medium"
                launched: list = []
                res = ac.evaluate_pre_hook(
                    payload,
                    cfg=dict(
                        ac.DEFAULT_CONFIG,
                        accountSwitchGuard="off",
                        modelSwitchGuard="guard",
                        modelSwitchThreshold="35%",
                        trigger=trigger,
                        maxAutoCompactions=4,
                        language="zh",
                    ),
                    app_data_dir=app_d,
                    now=2000.0,
                    launcher=launched.append,
                )
                self.assertEqual(res.get("terminationBehavior"), "terminate")
                self.assertEqual(launched, [])
                md = res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
                self.assertNotIn("已自动调度", md)
                self.assertIn("/compact", md)

            # idle_blocked at handoff tier (compaction limit reached) never auto-schedules
            for label, total_in, compactions in (
                ("compactions", 220_000, 4),
                ("trigger-and-compactions", 300_000, 4),
            ):
                case = tmp / f"idle-ho-{label}"
                cid = f"cid-idle-ho-{label}"
                app_d, art_d = create_switch_env(case, cid, total_in, base_ts, compactions=compactions)
                launched = []
                res = ac.evaluate_pre_hook(
                    _pre_payload(cid, art_d, "继续"),
                    cfg=self._idle_cfg(maxAutoCompactions=4),
                    app_data_dir=app_d,
                    now=now_idle,
                    ls_log_path=tmp / "missing.log",
                    launcher=launched.append,
                )
                self.assertEqual(res.get("terminationBehavior"), "terminate")
                self.assertEqual(launched, [])
                md = res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
                self.assertNotIn("已自动调度", md)
                self.assertIn("handoff", md)

            # switch_blocked at handoff tier (compaction limit reached) never auto-schedules
            for label, total_in, compactions in (
                ("compactions", 220_000, 4),
                ("trigger-and-compactions", 300_000, 4),
            ):
                case = tmp / f"sw-ho-{label}"
                case.mkdir()
                cid = f"cid-sw-ho-{label}"
                app_d, art_d = create_switch_env(case, cid, total_in, before_sw, compactions=compactions)
                log_d = write_switch_log(case, sw_dt)
                launched = []
                res = ac.evaluate_pre_hook(
                    _pre_payload(cid, art_d, "继续"),
                    cfg=dict(
                        ac.DEFAULT_CONFIG,
                        accountSwitchGuard="guard",
                        accountSwitchThreshold="40%",
                        maxAutoCompactions=4,
                        language="zh",
                    ),
                    app_data_dir=app_d,
                    now=now_sw,
                    ls_log_path=log_d,
                    launcher=launched.append,
                )
                self.assertEqual(res.get("terminationBehavior"), "terminate")
                self.assertEqual(launched, [])
                md = res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
                self.assertNotIn("已自动调度", md)
                self.assertIn("handoff", md)

            # Non-blocking advisories never auto-schedule
            case_ia = tmp / "idle-advise"
            cid_ia = "cid-idle-advise-boundary"
            app_ia, art_ia = create_switch_env(case_ia, cid_ia, 220_000, base_ts)
            launched_ia: list = []
            res_ia = ac.evaluate_pre_hook(
                _pre_payload(cid_ia, art_ia, "继续"),
                cfg=self._idle_cfg(idleColdReadMode="advise"),
                app_data_dir=app_ia,
                now=now_idle,
                ls_log_path=tmp / "missing.log",
                launcher=launched_ia.append,
            )
            self.assertNotIn("terminationBehavior", res_ia)
            self.assertEqual(launched_ia, [])
            self.assertNotIn(
                "已自动调度",
                res_ia["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"],
            )

            case_sa = tmp / "switch-advise"
            case_sa.mkdir()
            cid_sa = "cid-switch-advise-boundary"
            app_sa, art_sa = create_switch_env(case_sa, cid_sa, 220_000, before_sw)
            log_sa = write_switch_log(case_sa, sw_dt)
            launched_sa: list = []
            res_sa = ac.evaluate_pre_hook(
                _pre_payload(cid_sa, art_sa, "继续"),
                cfg=dict(
                    ac.DEFAULT_CONFIG,
                    accountSwitchGuard="advise",
                    accountSwitchThreshold="40%",
                    language="zh",
                ),
                app_data_dir=app_sa,
                now=now_sw,
                ls_log_path=log_sa,
                launcher=launched_sa.append,
            )
            self.assertNotIn("terminationBehavior", res_sa)
            self.assertEqual(launched_sa, [])
            self.assertNotIn(
                "已自动调度",
                res_sa["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"],
            )

            case_sl = tmp / "switch-low"
            case_sl.mkdir()
            cid_sl = "cid-switch-low-boundary"
            app_sl, art_sl = create_switch_env(case_sl, cid_sl, 94_000, before_sw)
            log_sl = write_switch_log(case_sl, sw_dt)
            launched_sl: list = []
            res_sl = ac.evaluate_pre_hook(
                _pre_payload(cid_sl, art_sl, "继续"),
                cfg=dict(
                    ac.DEFAULT_CONFIG,
                    accountSwitchGuard="guard",
                    accountSwitchThreshold="40%",
                    language="zh",
                ),
                app_data_dir=app_sl,
                now=now_sw,
                ls_log_path=log_sl,
                launcher=launched_sl.append,
            )
            self.assertNotIn("terminationBehavior", res_sl)
            self.assertEqual(launched_sl, [])

    def test_idle_blocked_above_trigger_auto_schedules_all_styles_bilingual(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            base_ts = int(time.time()) - 3600
            now_ts = base_ts + 25 * 60.0
            for lang in ("zh", "en"):
                for style in ("card", "compact", "detailed", "off"):
                    case = tmp / f"idle-{lang}-{style}"
                    cid = f"cid-idle-ho-auto-{lang}-{style}"
                    app_dir, art_dir = create_switch_env(
                        case, cid, 300_000, base_ts, compactions=0
                    )
                    cfg = self._idle_cfg(
                        language=lang,
                        noticeStyle=style,
                        maxAutoCompactions=4,
                        settleDelaySeconds=2.25,
                        waitForFocusSeconds=77,
                        backgroundWaitSeconds=456,
                        focusPollSeconds=1.25,
                        idleSeconds=3.5,
                        requireForeground=False,
                        requireTitleMatch=False,
                        strictDraftCheck=False,
                        commandText="/compact custom next",
                    )
                    launched: list = []
                    res = ac.evaluate_pre_hook(
                        _pre_payload(cid, art_dir, "继续"),
                        cfg=cfg,
                        app_data_dir=app_dir,
                        now=now_ts,
                        ls_log_path=tmp / "missing.log",
                        launcher=launched.append,
                    )
                    self.assertEqual(res.get("terminationBehavior"), "terminate")
                    self.assertEqual(len(launched), 1)
                    job = launched[0]
                    self.assertEqual(job["totalInput"], 300_000)
                    self.assertEqual(job["expectedCompactions"], 0)
                    self.assertEqual(job["pct"], 58.6)
                    self.assertEqual(job["cfg"]["settleDelaySeconds"], 2.25)
                    self.assertEqual(job["cfg"]["waitForFocusSeconds"], 77)
                    self.assertEqual(job["cfg"]["backgroundWaitSeconds"], 456)
                    self.assertEqual(job["cfg"]["focusPollSeconds"], 1.25)
                    self.assertEqual(job["cfg"]["idleSeconds"], 3.5)
                    self.assertIs(job["cfg"]["requireForeground"], False)
                    self.assertIs(job["cfg"]["requireTitleMatch"], False)
                    self.assertIs(job["cfg"]["strictDraftCheck"], False)
                    self.assertEqual(job["cfg"]["commandText"], "/compact custom next")
                    st = ac.load_state(art_dir / "scratch" / ".auto_compact_state.json")[cid]
                    self.assertEqual(st["idleColdReadLastTier"], "handoff")
                    self.assertEqual(st["idleColdReadLastAction"], "guard_blocked")
                    self.assertEqual(st["queuedAt"], now_ts)
                    if style == "off":
                        text = res["injectSteps"][0]["errorMessage"]["userMessage"]
                    else:
                        text = res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
                    if lang == "zh":
                        for phrase in ("已拦", "已自动调度", "handoff", "/compact", "再发"):
                            self.assertIn(phrase, text)
                    else:
                        low = text.lower()
                        for phrase in (
                            "blocked",
                            "automatically scheduled",
                            "handoff",
                            "/compact",
                            "resend",
                        ):
                            self.assertIn(phrase, low)

    def test_switch_blocked_above_trigger_auto_schedules_and_launch_failure_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sw_dt = datetime.datetime(2026, 12, 29, 13, 58, 59, 500000)
            sw_ts = sw_dt.timestamp()
            now_ts = sw_ts + 25.0
            before_sw = int(sw_ts - 60)
            for lang in ("zh", "en"):
                for style in ("card", "compact", "detailed", "off"):
                    case = tmp / f"sw-{lang}-{style}"
                    cid = f"cid-sw-ho-auto-{lang}-{style}"
                    app_dir, art_dir = create_switch_env(
                        case, cid, 300_000, before_sw, compactions=0
                    )
                    log_path = write_switch_log(case, sw_dt)
                    cfg = dict(
                        ac.DEFAULT_CONFIG,
                        language=lang,
                        noticeStyle=style,
                        accountSwitchGuard="guard",
                        accountSwitchThreshold="40%",
                        maxAutoCompactions=4,
                        settleDelaySeconds=2.25,
                        waitForFocusSeconds=77,
                        backgroundWaitSeconds=456,
                        focusPollSeconds=1.25,
                        idleSeconds=3.5,
                        requireForeground=False,
                        requireTitleMatch=False,
                        strictDraftCheck=False,
                        commandText="/compact custom next",
                    )
                    launched: list = []
                    res = ac.evaluate_pre_hook(
                        _pre_payload(cid, art_dir, "继续"),
                        cfg=cfg,
                        app_data_dir=app_dir,
                        now=now_ts,
                        ls_log_path=log_path,
                        launcher=launched.append,
                    )
                    self.assertEqual(res.get("terminationBehavior"), "terminate")
                    self.assertEqual(len(launched), 1)
                    job = launched[0]
                    self.assertEqual(job["totalInput"], 300_000)
                    self.assertEqual(job["expectedCompactions"], 0)
                    self.assertEqual(job["pct"], 58.6)
                    self.assertEqual(job["cfg"]["commandText"], "/compact custom next")
                    self.assertIs(job["cfg"]["strictDraftCheck"], False)
                    st = ac.load_state(art_dir / "scratch" / ".auto_compact_state.json")[cid]
                    self.assertEqual(st["accountSwitchLastTier"], "handoff")
                    self.assertEqual(st["accountSwitchLastAction"], "guard_blocked")
                    self.assertEqual(st["queuedAt"], now_ts)
                    if style == "off":
                        text = res["injectSteps"][0]["errorMessage"]["userMessage"]
                    else:
                        text = res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
                    if lang == "zh":
                        for phrase in ("已拦", "已自动调度", "handoff", "/compact", "再发"):
                            self.assertIn(phrase, text)
                    else:
                        low = text.lower()
                        for phrase in (
                            "blocked",
                            "automatically scheduled",
                            "handoff",
                            "/compact",
                            "resend",
                        ):
                            self.assertIn(phrase, low)

            # Launch failure rolls back the queue and preserves manual handoff wording
            case_f = tmp / "sw-ho-launch-fail"
            cid_f = "cid-sw-ho-auto-launch-fail"
            app_f, art_f = create_switch_env(case_f, cid_f, 300_000, before_sw)
            log_f = write_switch_log(case_f, sw_dt)
            st_f = art_f / "scratch" / ".auto_compact_state.json"
            attempts: list = []

            def fail_launcher(_job):
                attempts.append(_job)
                return False

            res_f = ac.evaluate_pre_hook(
                _pre_payload(cid_f, art_f, "继续"),
                cfg=dict(
                    ac.DEFAULT_CONFIG,
                    language="zh",
                    accountSwitchGuard="guard",
                    accountSwitchThreshold="40%",
                    maxAutoCompactions=4,
                ),
                app_data_dir=app_f,
                now=now_ts,
                ls_log_path=log_f,
                launcher=fail_launcher,
            )
            self.assertEqual(res_f.get("terminationBehavior"), "terminate")
            self.assertEqual(len(attempts), 1)
            self.assertNotIn(cid_f, ac.load_queue(ac.queue_file_path(app_f)))
            self.assertEqual(ac.load_state(st_f)[cid_f]["queuedAt"], 0)
            md_f = res_f["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertNotIn("已自动调度", md_f)
            self.assertIn("已拦下", md_f)
            self.assertIn("handoff", md_f)
            self.assertIn("/compact", md_f)
            self.assertEqual(
                ac.load_state(st_f)[cid_f]["accountSwitchLastTier"], "handoff"
            )

    def test_max_auto_compactions_zero_above_trigger_auto_schedules(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            base_ts = int(time.time()) - 3600
            now_idle = base_ts + 25 * 60.0
            sw_dt = datetime.datetime(2026, 12, 29, 13, 58, 59, 500000)
            sw_ts = sw_dt.timestamp()
            now_sw = sw_ts + 25.0
            before_sw = int(sw_ts - 60)

            # idle_blocked with maxAutoCompactions == 0 (at_handoff is never true)
            case_i = tmp / "idle-zero"
            cid_i = "cid-idle-ho-zero-max"
            app_i, art_i = create_switch_env(case_i, cid_i, 300_000, base_ts, compactions=5)
            launched_i: list = []
            res_i = ac.evaluate_pre_hook(
                _pre_payload(cid_i, art_i, "继续"),
                cfg=self._idle_cfg(language="zh", maxAutoCompactions=0),
                app_data_dir=app_i,
                now=now_idle,
                ls_log_path=tmp / "missing.log",
                launcher=launched_i.append,
            )
            self.assertEqual(res_i.get("terminationBehavior"), "terminate")
            self.assertEqual(len(launched_i), 1)
            self.assertEqual(launched_i[0]["expectedCompactions"], 5)
            md_i = res_i["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("已自动调度", md_i)
            self.assertIn("已拦", md_i)
            self.assertIn("handoff", md_i)
            self.assertIn("/compact", md_i)
            st_i = ac.load_state(art_i / "scratch" / ".auto_compact_state.json")[cid_i]
            self.assertEqual(st_i["idleColdReadLastTier"], "handoff")

            # switch_blocked with maxAutoCompactions == 0 (at_handoff is never true)
            case_s = tmp / "sw-zero"
            cid_s = "cid-sw-ho-zero-max"
            app_s, art_s = create_switch_env(case_s, cid_s, 300_000, before_sw, compactions=5)
            log_s = write_switch_log(case_s, sw_dt)
            launched_s: list = []
            res_s = ac.evaluate_pre_hook(
                _pre_payload(cid_s, art_s, "继续"),
                cfg=dict(
                    ac.DEFAULT_CONFIG,
                    language="en",
                    accountSwitchGuard="guard",
                    accountSwitchThreshold="40%",
                    maxAutoCompactions=0,
                ),
                app_data_dir=app_s,
                now=now_sw,
                ls_log_path=log_s,
                launcher=launched_s.append,
            )
            self.assertEqual(res_s.get("terminationBehavior"), "terminate")
            self.assertEqual(len(launched_s), 1)
            self.assertEqual(launched_s[0]["expectedCompactions"], 5)
            md_s = res_s["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("automatically scheduled", md_s.lower())
            self.assertIn("blocked", md_s.lower())
            self.assertIn("handoff", md_s)
            self.assertIn("/compact", md_s)
            st_s = ac.load_state(art_s / "scratch" / ".auto_compact_state.json")[cid_s]
            self.assertEqual(st_s["accountSwitchLastTier"], "handoff")

    def test_resend_cancels_queued_desktop_compact_job(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            base_ts = int(time.time()) - 3600
            now_ts = base_ts + 25 * 60.0

            # Idle guard block then immediate resend dequeues the scheduled job
            cid_i = "cid-auto-resend-idle"
            case_i = tmp / "idle"
            app_i, art_i = create_switch_env(case_i, cid_i, 220_000, base_ts)
            qpath_i = ac.queue_file_path(app_i)
            st_i = art_i / "scratch" / ".auto_compact_state.json"
            launched_i: list = []
            payload_i = _pre_payload(cid_i, art_i, "继续")
            res_i1 = ac.evaluate_pre_hook(
                payload_i,
                cfg=self._idle_cfg(),
                app_data_dir=app_i,
                now=now_ts,
                ls_log_path=tmp / "missing.log",
                launcher=launched_i.append,
            )
            self.assertEqual(res_i1.get("terminationBehavior"), "terminate")
            self.assertEqual(len(launched_i), 1)
            self.assertIn(cid_i, ac.load_queue(qpath_i))
            self.assertEqual(ac.load_state(st_i)[cid_i]["queuedAt"], now_ts)

            res_i2 = ac.evaluate_pre_hook(
                payload_i,
                cfg=self._idle_cfg(),
                app_data_dir=app_i,
                now=now_ts + 5.0,
                ls_log_path=tmp / "missing.log",
                launcher=launched_i.append,
            )
            self.assertEqual(res_i2, {})
            self.assertEqual(len(launched_i), 1)
            self.assertNotIn(cid_i, ac.load_queue(qpath_i))
            st_i2 = ac.load_state(st_i)[cid_i]
            self.assertEqual(st_i2["queuedAt"], 0)
            self.assertEqual(st_i2["lastOutcome"], "superseded_by_user")

            # Account-switch block then immediate resend dequeues the scheduled job
            sw_dt = datetime.datetime(2026, 12, 29, 13, 58, 59, 500000)
            sw_ts = sw_dt.timestamp()
            before_sw = int(sw_ts - 60)
            cid_s = "cid-auto-resend-switch"
            case_s = tmp / "switch"
            case_s.mkdir()
            app_s, art_s = create_switch_env(case_s, cid_s, 220_000, before_sw)
            log_s = write_switch_log(case_s, sw_dt)
            qpath_s = ac.queue_file_path(app_s)
            launched_s: list = []
            payload_s = _pre_payload(cid_s, art_s, "继续")
            cfg_s = dict(
                ac.DEFAULT_CONFIG,
                accountSwitchGuard="guard",
                accountSwitchThreshold="40%",
                language="zh",
            )
            res_s1 = ac.evaluate_pre_hook(
                payload_s,
                cfg=cfg_s,
                app_data_dir=app_s,
                now=sw_ts + 25.0,
                ls_log_path=log_s,
                launcher=launched_s.append,
            )
            self.assertEqual(res_s1.get("terminationBehavior"), "terminate")
            self.assertEqual(len(launched_s), 1)
            self.assertIn(cid_s, ac.load_queue(qpath_s))

            res_s2 = ac.evaluate_pre_hook(
                payload_s,
                cfg=cfg_s,
                app_data_dir=app_s,
                now=sw_ts + 30.0,
                ls_log_path=log_s,
                launcher=launched_s.append,
            )
            self.assertEqual(res_s2, {})
            self.assertEqual(len(launched_s), 1)
            self.assertNotIn(cid_s, ac.load_queue(qpath_s))

    def test_default_config_has_no_new_keys_and_version_unchanged(self) -> None:
        expected_keys = {
            "enabled",
            "trigger",
            "resetBelow",
            "cooldownSeconds",
            "softSkipRetrySeconds",
            "minCallsSinceCompact",
            "maxAutoCompactions",
            "settleDelaySeconds",
            "waitForFocusSeconds",
            "backgroundQueue",
            "backgroundWaitSeconds",
            "focusPollSeconds",
            "idleSeconds",
            "requireForeground",
            "requireTitleMatch",
            "strictDraftCheck",
            "skipSubagents",
            "commandText",
            "notifyOnSkip",
            "noticeStyle",
            "desktopToast",
            "deduplicateWithCompactGuard",
            "accountSwitchGuard",
            "accountSwitchThreshold",
            "modelSwitchGuard",
            "modelSwitchThreshold",
            "idleColdReadMinutes",
            "idleColdReadMode",
            "idleColdReadThreshold",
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
            "dryRun",
            "language",
            "thresholdsByModel",
        }
        self.assertEqual(set(ac.DEFAULT_CONFIG.keys()), expected_keys)
        self.assertEqual(ac.VERSION, "1.10.0")

    def test_auto_scheduled_notice_wording_all_styles_bilingual(self) -> None:
        info_sw = {
            "totalInput": 220_000,
            "ctxCap": 512_000,
            "pct": 43.0,
            "compactionCount": 1,
            "tier": "high",
            "autoCompactScheduled": True,
        }
        info_sw_manual = dict(info_sw, autoCompactScheduled=False)
        for lang in ("zh", "en"):
            auto_phrase = "已自动调度" if lang == "zh" else "automatically scheduled"
            resend_phrase = "再发" if lang == "zh" else "resend"
            blocked_phrase = "已拦" if lang == "zh" else "blocked"
            for style in ("card", "compact", "detailed"):
                auto_text = ac._build_account_switch_notice(
                    "high", info_sw, lang, style=style, blocked=True
                )
                self.assertIn(auto_phrase, auto_text.lower() if lang == "en" else auto_text)
                self.assertIn("/compact", auto_text)
                self.assertIn(resend_phrase, auto_text.lower() if lang == "en" else auto_text)
                self.assertIn(blocked_phrase, auto_text.lower() if lang == "en" else auto_text)
                manual_text = ac._build_account_switch_notice(
                    "high", info_sw_manual, lang, style=style, blocked=True
                )
                self.assertNotIn(auto_phrase, manual_text)
                self.assertIn("/compact", manual_text)

            plain_auto = ac._build_account_switch_plain_block("high", info_sw, lang)
            self.assertIn(auto_phrase, plain_auto.lower() if lang == "en" else plain_auto)
            self.assertIn("/compact", plain_auto)
            self.assertIn(blocked_phrase, plain_auto.lower() if lang == "en" else plain_auto)
            plain_manual = ac._build_account_switch_plain_block("high", info_sw_manual, lang)
            self.assertNotIn(auto_phrase, plain_manual)
            self.assertIn("/compact", plain_manual)

            handoff_info = dict(info_sw, tier="handoff", autoCompactScheduled=True)
            handoff_manual_info = dict(handoff_info, autoCompactScheduled=False)
            for style in ("card", "compact", "detailed"):
                handoff_text = ac._build_account_switch_notice(
                    "handoff", handoff_info, lang, style=style, blocked=True
                )
                self.assertIn(
                    auto_phrase, handoff_text.lower() if lang == "en" else handoff_text
                )
                self.assertIn("handoff", handoff_text)
                self.assertIn("/compact", handoff_text)
                self.assertIn(
                    resend_phrase, handoff_text.lower() if lang == "en" else handoff_text
                )
                self.assertIn(
                    blocked_phrase, handoff_text.lower() if lang == "en" else handoff_text
                )
                handoff_manual_text = ac._build_account_switch_notice(
                    "handoff", handoff_manual_info, lang, style=style, blocked=True
                )
                self.assertNotIn(
                    auto_phrase,
                    handoff_manual_text.lower() if lang == "en" else handoff_manual_text,
                )
                self.assertIn("handoff", handoff_manual_text)
            handoff_plain = ac._build_account_switch_plain_block(
                "handoff", handoff_info, lang
            )
            self.assertIn(
                auto_phrase, handoff_plain.lower() if lang == "en" else handoff_plain
            )
            self.assertIn("handoff", handoff_plain)
            self.assertIn("/compact", handoff_plain)
            handoff_plain_manual = ac._build_account_switch_plain_block(
                "handoff", handoff_manual_info, lang
            )
            self.assertNotIn(
                auto_phrase,
                handoff_plain_manual.lower() if lang == "en" else handoff_plain_manual,
            )
            self.assertIn("handoff", handoff_plain_manual)

        info_idle = {
            "totalInput": 220_000,
            "ctxCap": 512_000,
            "pct": 43.0,
            "compactionCount": 1,
            "tier": "high",
            "idleMinutes": 25.0,
            "autoCompactScheduled": True,
        }
        info_idle_manual = dict(info_idle, autoCompactScheduled=False)
        for lang in ("zh", "en"):
            auto_phrase = "已自动调度" if lang == "zh" else "automatically scheduled"
            resend_phrase = "再发" if lang == "zh" else "resend"
            blocked_phrase = "已拦" if lang == "zh" else "blocked"
            for style in ("card", "compact", "detailed"):
                auto_text = ac.build_idle_cold_read_notice(
                    "high", info_idle, lang, style=style, blocked=True
                )
                self.assertIn(auto_phrase, auto_text.lower() if lang == "en" else auto_text)
                self.assertIn("/compact", auto_text)
                self.assertIn(resend_phrase, auto_text.lower() if lang == "en" else auto_text)
                self.assertIn(blocked_phrase, auto_text.lower() if lang == "en" else auto_text)
                manual_text = ac.build_idle_cold_read_notice(
                    "high", info_idle_manual, lang, style=style, blocked=True
                )
                self.assertNotIn(auto_phrase, manual_text)
                self.assertIn("/compact", manual_text)

            plain_auto = ac._build_idle_cold_plain_block("high", info_idle, lang)
            self.assertIn(auto_phrase, plain_auto.lower() if lang == "en" else plain_auto)
            self.assertIn("/compact", plain_auto)
            self.assertIn(blocked_phrase, plain_auto.lower() if lang == "en" else plain_auto)
            plain_manual = ac._build_idle_cold_plain_block("high", info_idle_manual, lang)
            self.assertNotIn(auto_phrase, plain_manual)
            self.assertIn("/compact", plain_manual)

            handoff_idle = dict(info_idle, tier="handoff", autoCompactScheduled=True)
            handoff_idle_manual = dict(handoff_idle, autoCompactScheduled=False)
            for style in ("card", "compact", "detailed"):
                handoff_idle_text = ac.build_idle_cold_read_notice(
                    "handoff", handoff_idle, lang, style=style, blocked=True
                )
                self.assertIn(
                    auto_phrase,
                    handoff_idle_text.lower() if lang == "en" else handoff_idle_text,
                )
                self.assertIn("handoff", handoff_idle_text)
                self.assertIn("/compact", handoff_idle_text)
                self.assertIn(
                    resend_phrase,
                    handoff_idle_text.lower() if lang == "en" else handoff_idle_text,
                )
                self.assertIn(
                    blocked_phrase,
                    handoff_idle_text.lower() if lang == "en" else handoff_idle_text,
                )
                handoff_idle_manual_text = ac.build_idle_cold_read_notice(
                    "handoff", handoff_idle_manual, lang, style=style, blocked=True
                )
                self.assertNotIn(
                    auto_phrase,
                    handoff_idle_manual_text.lower()
                    if lang == "en"
                    else handoff_idle_manual_text,
                )
                self.assertIn("handoff", handoff_idle_manual_text)
            handoff_idle_plain = ac._build_idle_cold_plain_block(
                "handoff", handoff_idle, lang
            )
            self.assertIn(
                auto_phrase,
                handoff_idle_plain.lower() if lang == "en" else handoff_idle_plain,
            )
            self.assertIn("handoff", handoff_idle_plain)
            self.assertIn("/compact", handoff_idle_plain)
            handoff_idle_plain_manual = ac._build_idle_cold_plain_block(
                "handoff", handoff_idle_manual, lang
            )
            self.assertNotIn(
                auto_phrase,
                handoff_idle_plain_manual.lower()
                if lang == "en"
                else handoff_idle_plain_manual,
            )
            self.assertIn("handoff", handoff_idle_plain_manual)


class LiveRecentConversationsWaterlineTests(_LocaleIsolatedTestCase):
    def test_db_only_discovery_merges_state_and_skips_empty_dbs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid_backed = "cid-state-backed-0001"
            cid_db_only = "cid-db-only-0002"
            cid_db_old = "cid-db-old-0003"

            app_dir, art_backed = create_mock_env(tmp, cid_backed, 10_000, 30_000, title="Backed")
            create_mock_env(tmp, cid_db_only, 10_000, 30_000, title="Only DB")
            create_mock_env(tmp, cid_db_old, 10_000, 30_000, title="Old DB")

            st_path = art_backed / "scratch" / ".auto_compact_state.json"
            ac.save_state(
                st_path,
                {cid_backed: {"lastPct": 10.0, "lastOutcomeAt": 1000}},
            )
            os.utime(st_path, (1000, 1000))

            conv_dir = app_dir / "conversations"
            os.utime(conv_dir / f"{cid_backed}.db", (5000, 5000))
            os.utime(conv_dir / f"{cid_db_only}.db", (4000, 4000))
            os.utime(conv_dir / f"{cid_db_old}.db", (3000, 3000))

            # Newest DBs are empty/corrupt and must be skipped instead of crowding out real ones.
            empty_db = conv_dir / "cid-empty-db-0004.db"
            empty_db.write_bytes(b"")
            os.utime(empty_db, (9000, 9000))
            corrupt_db = conv_dir / "cid-corrupt-db-0005.db"
            ccon = sqlite3.connect(corrupt_db)
            ccon.execute("CREATE TABLE unrelated (x INTEGER)")
            ccon.commit()
            ccon.close()
            os.utime(corrupt_db, (8000, 8000))

            rows = ac._collect_recent_conversations(app_dir, limit=8)
            self.assertEqual(
                [r["cidPrefix"] for r in rows],
                [cid_backed[:12], cid_db_only[:12], cid_db_old[:12]],
            )
            by_prefix = {r["cidPrefix"]: r for r in rows}
            self.assertEqual(by_prefix[cid_backed[:12]]["title"], "Backed")
            self.assertEqual(by_prefix[cid_db_only[:12]]["title"], "Only DB")
            self.assertEqual(by_prefix[cid_db_only[:12]]["lastOutcome"], "")
            self.assertIsNone(by_prefix[cid_db_only[:12]]["lastPct"])
            self.assertEqual(by_prefix[cid_db_only[:12]]["totalInput"], 40_000)

            limited = ac._collect_recent_conversations(app_dir, limit=2)
            self.assertEqual(
                [r["cidPrefix"] for r in limited],
                [cid_backed[:12], cid_db_only[:12]],
            )

    def test_idle_minutes_from_last_llm_call_ts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            base_ts = 1_700_000_000
            cid = "cid-idle-minutes-0001"
            app_dir, _ = create_switch_env(
                tmp / "live", cid, 100_000, base_ts, model_name="claude-sonnet-4"
            )
            rows = ac._collect_recent_conversations(
                app_dir, cfg=dict(ac.DEFAULT_CONFIG), now_ts=base_ts + 600.0
            )
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["idleMinutes"], 10.0)

            rows_future = ac._collect_recent_conversations(
                app_dir, cfg=dict(ac.DEFAULT_CONFIG), now_ts=base_ts - 120.0
            )
            self.assertEqual(rows_future[0]["idleMinutes"], 0.0)

            app_none, _ = create_mock_env(tmp / "no-ts", "cid-no-ts-0002", 10_000, 30_000)
            rows_none = ac._collect_recent_conversations(
                app_none, cfg=dict(ac.DEFAULT_CONFIG), now_ts=base_ts
            )
            self.assertEqual(len(rows_none), 1)
            self.assertIsNone(rows_none[0]["idleMinutes"])

    def test_advice_ok_above_trigger_and_handoff_limit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)

            app_ok, _ = create_mock_env(tmp / "ok", "cid-ok-0001", 10_000, 30_000)
            rows_ok = ac._collect_recent_conversations(app_ok, cfg=dict(ac.DEFAULT_CONFIG))
            self.assertEqual(rows_ok[0]["advice"], "ok")
            self.assertEqual(rows_ok[0]["adviceReason"], "ready")
            self.assertFalse(rows_ok[0]["handoffLimitReached"])

            app_trig, _ = create_mock_env(tmp / "trig", "cid-trig-0002", 10_000, 300_000)
            rows_trig = ac._collect_recent_conversations(app_trig, cfg=dict(ac.DEFAULT_CONFIG))
            self.assertEqual(rows_trig[0]["advice"], "compact")
            self.assertEqual(rows_trig[0]["adviceReason"], "above_trigger")

            app_ho, _ = create_mock_env(tmp / "ho", "cid-ho-0003", 10_000, 30_000, compactions=4)
            rows_ho = ac._collect_recent_conversations(app_ho, cfg=dict(ac.DEFAULT_CONFIG))
            self.assertEqual(rows_ho[0]["advice"], "handoff")
            self.assertEqual(rows_ho[0]["adviceReason"], "handoff_limit")
            self.assertTrue(rows_ho[0]["handoffLimitReached"])

            # Legacy positional keyword max_auto_compactions still drives the limit without cfg.
            rows_ho5 = ac._collect_recent_conversations(app_ho, max_auto_compactions=5)
            self.assertEqual(rows_ho5[0]["advice"], "ok")
            self.assertEqual(rows_ho5[0]["adviceReason"], "ready")
            self.assertFalse(rows_ho5[0]["handoffLimitReached"])

            # State flag alone also yields handoff advice.
            app_flag, art_flag = create_mock_env(tmp / "flag", "cid-flag-0004", 10_000, 30_000)
            st_flag = art_flag / "scratch" / ".auto_compact_state.json"
            ac.save_state(st_flag, {"cid-flag-0004": {"lastPct": 5.0, "handoffLimitReached": True}})
            rows_flag = ac._collect_recent_conversations(app_flag, cfg=dict(ac.DEFAULT_CONFIG))
            self.assertEqual(rows_flag[0]["advice"], "handoff")
            self.assertEqual(rows_flag[0]["adviceReason"], "handoff_limit")

    def test_advice_idle_cold_read_and_per_model_override(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            now_ts = 1_700_000_600.0
            base_cfg = dict(
                ac.DEFAULT_CONFIG,
                idleColdReadMinutes=10,
                idleColdReadMode="advise",
                idleColdReadThreshold="35%",
            )

            cid_idle = "cid-idle-cold-0001"
            app_idle, _ = create_switch_env(
                tmp / "idle", cid_idle, 200_000, int(now_ts - 12 * 60), model_name="gemini-pro"
            )
            rows_idle = ac._collect_recent_conversations(app_idle, cfg=base_cfg, now_ts=now_ts)
            self.assertEqual(rows_idle[0]["advice"], "compact")
            self.assertEqual(rows_idle[0]["adviceReason"], "idle_cold_read")
            self.assertEqual(rows_idle[0]["idleMinutes"], 12.0)

            # Recent call -> idle rule skipped; cold cache (<20%) at/above threshold wins.
            cid_recent = "cid-idle-recent-0002"
            app_recent, _ = create_switch_env(
                tmp / "recent", cid_recent, 200_000, int(now_ts - 120), model_name="gemini-pro"
            )
            rows_recent = ac._collect_recent_conversations(app_recent, cfg=base_cfg, now_ts=now_ts)
            self.assertEqual(rows_recent[0]["advice"], "compact")
            self.assertEqual(rows_recent[0]["adviceReason"], "cold_cache")

            # idleColdReadMode off disables the idle path.
            cid_off = "cid-idle-off-0003"
            app_off, _ = create_switch_env(
                tmp / "off", cid_off, 200_000, int(now_ts - 12 * 60), model_name="gemini-pro"
            )
            rows_off = ac._collect_recent_conversations(
                app_off,
                cfg=dict(base_cfg, idleColdReadMode="off"),
                now_ts=now_ts,
            )
            self.assertEqual(rows_off[0]["advice"], "compact")
            self.assertEqual(rows_off[0]["adviceReason"], "cold_cache")

            # Idle and cold cache but below idle threshold -> ready.
            cid_low = "cid-idle-low-0004"
            app_low, _ = create_switch_env(
                tmp / "low", cid_low, 150_000, int(now_ts - 12 * 60), model_name="gemini-pro"
            )
            rows_low = ac._collect_recent_conversations(app_low, cfg=base_cfg, now_ts=now_ts)
            self.assertEqual(rows_low[0]["advice"], "ok")
            self.assertEqual(rows_low[0]["adviceReason"], "ready")

            # Per-model override: claude 5 min & 25% triggers idle_cold_read at 6 min idle.
            cid_ov = "cid-idle-ov-0005"
            app_ov, _ = create_switch_env(
                tmp / "ov", cid_ov, 150_000, int(now_ts - 6 * 60), model_name="claude-sonnet-4"
            )
            cfg_ov = dict(
                base_cfg,
                thresholdsByModel={"claude": {"idleColdReadMinutes": 5, "idleColdReadThreshold": "25%"}},
            )
            rows_ov = ac._collect_recent_conversations(app_ov, cfg=cfg_ov, now_ts=now_ts)
            self.assertEqual(rows_ov[0]["advice"], "compact")
            self.assertEqual(rows_ov[0]["adviceReason"], "idle_cold_read")

            rows_ov_base = ac._collect_recent_conversations(app_ov, cfg=base_cfg, now_ts=now_ts)
            self.assertEqual(rows_ov_base[0]["advice"], "ok")
            self.assertEqual(rows_ov_base[0]["adviceReason"], "ready")

    def test_advice_cold_cache_threshold_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            now_ts = 1_700_000_600.0

            app_cold, _ = create_switch_env(
                tmp / "cold", "cid-cold-0001", 200_000, int(now_ts - 60), model_name="gemini-pro"
            )
            rows_cold = ac._collect_recent_conversations(
                app_cold, cfg=dict(ac.DEFAULT_CONFIG), now_ts=now_ts
            )
            self.assertEqual(rows_cold[0]["cacheHitPct"], 0.0)
            self.assertEqual(rows_cold[0]["advice"], "compact")
            self.assertEqual(rows_cold[0]["adviceReason"], "cold_cache")

            app_below, _ = create_switch_env(
                tmp / "below", "cid-cold-0002", 100_000, int(now_ts - 60), model_name="gemini-pro"
            )
            rows_below = ac._collect_recent_conversations(
                app_below, cfg=dict(ac.DEFAULT_CONFIG), now_ts=now_ts
            )
            self.assertEqual(rows_below[0]["advice"], "ok")
            self.assertEqual(rows_below[0]["adviceReason"], "ready")

    def test_run_doctor_passes_config_for_per_model_advice(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            base_ts = int(time.time()) - 3600
            cid = "cid-doctor-advice-0001"
            app_dir, _ = create_switch_env(
                tmp / "app", cid, 150_000, base_ts, model_name="claude-sonnet-4"
            )
            ws = tmp / "ws"
            (ws / ".agents").mkdir(parents=True)
            (ws / ".agents" / "auto-compact.json").write_text(
                json.dumps(
                    {
                        "thresholdsByModel": {
                            "claude": {
                                "idleColdReadMinutes": 5,
                                "idleColdReadThreshold": "25%",
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"AUTO_COMPACT_LS_LOG_PATH": str(tmp / "missing.log")}):
                report = ac.run_doctor(
                    workspace_dir=ws,
                    plugin_root=ROOT,
                    user_cfg_file=tmp / "missing-user.json",
                    app_data_dir=app_dir,
                    live_probe=False,
                )
            recent = report["recentConversations"]
            self.assertEqual(len(recent), 1)
            row = recent[0]
            self.assertEqual(row["cidPrefix"], cid[:12])
            self.assertEqual(row["modelName"], "claude-sonnet-4")
            self.assertEqual(row["advice"], "compact")
            self.assertEqual(row["adviceReason"], "idle_cold_read")


class ClientLocaleAndLanguageSyncTests(unittest.TestCase):
    def test_antigravity_app_storage_and_argv_paths_cross_platform(self) -> None:
        home = Path("/fake/home")
        self.assertEqual(
            ac.antigravity_app_storage_path(
                platform_name="win32",
                env={"APPDATA": "/win/roaming"},
                home=home,
            ),
            Path("/win/roaming") / "Antigravity" / "app_storage.json",
        )
        self.assertEqual(
            ac.antigravity_app_storage_path(
                platform_name="win32",
                env={},
                home=home,
            ),
            home / "AppData" / "Roaming" / "Antigravity" / "app_storage.json",
        )
        self.assertEqual(
            ac.antigravity_app_storage_path(
                platform_name="darwin",
                env={"XDG_CONFIG_HOME": "/ignored"},
                home=home,
            ),
            home / "Library" / "Application Support" / "Antigravity" / "app_storage.json",
        )
        self.assertEqual(
            ac.antigravity_app_storage_path(
                platform_name="linux",
                env={"XDG_CONFIG_HOME": "/xdg/cfg"},
                home=home,
            ),
            Path("/xdg/cfg") / "Antigravity" / "app_storage.json",
        )
        self.assertEqual(
            ac.antigravity_app_storage_path(
                platform_name="linux",
                env={},
                home=home,
            ),
            home / ".config" / "Antigravity" / "app_storage.json",
        )
        self.assertEqual(
            ac.antigravity_argv_path(home=home),
            home / ".antigravity" / "argv.json",
        )

    def test_strip_jsonc_comments_preserves_strings_and_removes_trailing_commas(self) -> None:
        raw = (
            "// leading comment\n"
            "{\n"
            '  "url": "https://example.com/a//b/*not-comment*/,}", // inline comment\n'
            '  "escaped": "quote \\"//still-inside\\" and slash \\\\", /* trailing block */\n'
            "  /* multi-line\n"
            "     block comment */\n"
            '  "items": [1, 2, /* c */ ],\n'
            '  "locale": "zh-cn", // trailing comma with comment\n'
            "}\n"
        )
        parsed = json.loads(ac._strip_jsonc_comments(raw))
        self.assertEqual(parsed["url"], "https://example.com/a//b/*not-comment*/,}")
        self.assertEqual(parsed["escaped"], 'quote "//still-inside" and slash \\')
        self.assertEqual(parsed["items"], [1, 2])
        self.assertEqual(parsed["locale"], "zh-cn")

    def test_normalize_client_locale_variants(self) -> None:
        for raw, expected in (
            ("zh", "zh"),
            ("zh-cn", "zh"),
            ("zh_TW.UTF-8", "zh"),
            ("'zh-Hans'", "zh"),
            ('"zh-CN"', "zh"),
            ("Chinese (Simplified)_China.936", "zh"),
            ("en", "en"),
            ("en_US.UTF-8@euro", "en"),
            ('"en-GB"', "en"),
            ("English_United States.1252", "en"),
            ("ja", "en"),
            ("ja-JP", "en"),
            ("ko-KR", "en"),
            ("fr", "en"),
            ("de-DE", "en"),
            ("pt-BR", "en"),
            ("", None),
            ("   ", None),
            ("auto", None),
            ("system", None),
            ("default", None),
            ("C", None),
            ("C.UTF-8", None),
            ("POSIX", None),
            ("not a valid locale!!!", None),
            (None, None),
            (123, None),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(ac._normalize_client_locale(raw), expected)

    def test_detect_antigravity_locale_precedence_guards_and_fail_open(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            storage = tmp / "app_storage.json"
            argv = tmp / "argv.json"

            # Missing both files -> None
            self.assertIsNone(ac.detect_antigravity_locale(storage_path=storage, argv_path=argv))

            # app_storage.json agy.locale wins over argv.json locale
            storage.write_text(json.dumps({"agy.locale": "zh-cn"}), encoding="utf-8")
            argv.write_text('// argv\n{"locale": "en",}\n', encoding="utf-8")
            self.assertEqual(ac.detect_antigravity_locale(storage_path=storage, argv_path=argv), "zh")

            # Quoted values work
            storage.write_text(json.dumps({"agy.locale": '"zh-CN"'}), encoding="utf-8")
            self.assertEqual(ac.detect_antigravity_locale(storage_path=storage, argv_path=argv), "zh")

            # Non-zh/en valid BCP-47 (ja/fr) returns "en" WITHOUT falling through to stale argv.json ("zh-cn")
            argv.write_text('{"locale": "zh-cn",}\n', encoding="utf-8")
            for non_zh in ("ja", "ja-JP", "fr", "de-DE"):
                storage.write_text(json.dumps({"agy.locale": non_zh}), encoding="utf-8")
                self.assertEqual(
                    ac.detect_antigravity_locale(storage_path=storage, argv_path=argv),
                    "en",
                    non_zh,
                )

            # Empty / "auto" in app_storage.json falls through to JSONC argv.json
            argv.write_text(
                '// VS Code / Antigravity argv\n'
                '{\n'
                '  "crash-reporter-id": "http://example.com/a",\n'
                '  "locale": "zh-cn", /* comment */\n'
                '}\n',
                encoding="utf-8",
            )
            for sentinel in ("", "auto", "system"):
                storage.write_text(json.dumps({"agy.locale": sentinel}), encoding="utf-8")
                self.assertEqual(
                    ac.detect_antigravity_locale(storage_path=storage, argv_path=argv),
                    "zh",
                    sentinel,
                )

            # > 2 MB size guard skips oversized app_storage.json and falls through to argv.json
            storage.write_bytes(b" " * (ac._APP_STORAGE_MAX_BYTES + 16))
            self.assertEqual(ac.detect_antigravity_locale(storage_path=storage, argv_path=argv), "zh")
            argv.write_bytes(b" " * (ac._APP_STORAGE_MAX_BYTES + 16))
            self.assertIsNone(ac.detect_antigravity_locale(storage_path=storage, argv_path=argv))

            # Corrupt JSON fails open cleanly
            storage.write_text("{corrupt json", encoding="utf-8")
            argv.write_text("[1, 2, 3]", encoding="utf-8")
            self.assertIsNone(ac.detect_antigravity_locale(storage_path=storage, argv_path=argv))

    def test_detect_os_locale_env_and_fallback(self) -> None:
        base_env = {"LC_ALL": "", "LC_MESSAGES": "", "LANG": "", "LANGUAGE": ""}
        with mock.patch.dict(os.environ, dict(base_env, LC_ALL="zh_CN.UTF-8", LANG="en_US.UTF-8")):
            self.assertEqual(ac._detect_os_locale(), "zh")
        with mock.patch.dict(os.environ, dict(base_env, LANGUAGE=":zh_CN:en_US")):
            self.assertEqual(ac._detect_os_locale(), "zh")
        with mock.patch.dict(os.environ, dict(base_env, LANG="ja_JP.UTF-8")):
            self.assertEqual(ac._detect_os_locale(), "en")
        with mock.patch.dict(os.environ, base_env), mock.patch.object(sys, "platform", "linux"):
            import locale as _locale

            with mock.patch.object(_locale, "getlocale", return_value=("zh_CN", "UTF-8")):
                self.assertEqual(ac._detect_os_locale(), "zh")
            with mock.patch.object(_locale, "getlocale", return_value=(None, None)):
                self.assertIsNone(ac._detect_os_locale())

    def test_detect_language_all_four_modes_and_neutral_inputs(self) -> None:
        # Forced zh / en
        self.assertEqual(ac.detect_language("zh", "Please refactor auth", client_locale="en"), "zh")
        self.assertEqual(ac.detect_language("zh-CN", "Please refactor auth", client_locale="en"), "zh")
        self.assertEqual(ac.detect_language("en", "帮我重构鉴权模块", client_locale="zh"), "en")
        self.assertEqual(ac.detect_language("en-US", "帮我重构鉴权模块", client_locale="zh"), "en")

        # Client mode: strictly follows client_locale -> os_locale -> "en", ignoring user text
        self.assertEqual(
            ac.detect_language("client", "Please refactor auth middleware", client_locale="zh-cn", os_locale="en"),
            "zh",
        )
        self.assertEqual(
            ac.detect_language("client", "帮我重构鉴权中间件", client_locale="en", os_locale="zh"),
            "en",
        )
        self.assertEqual(
            ac.detect_language("client", "帮我重构鉴权中间件", client_locale="ja-JP", os_locale="zh"),
            "en",
        )
        self.assertEqual(
            ac.detect_language("client", "Please refactor auth middleware", client_locale=None, os_locale="zh_CN"),
            "zh",
        )
        self.assertEqual(
            ac.detect_language("client", "帮我重构鉴权中间件", client_locale=None, os_locale=None),
            "en",
        )

        # Auto mode: explicit CJK / multi-word English prose
        self.assertEqual(
            ac.detect_language("auto", "请修复这个接口", session_lang="en", client_locale="en"),
            "zh",
        )
        self.assertEqual(
            ac.detect_language("auto", "Please refactor auth middleware", session_lang="zh", client_locale="zh"),
            "en",
        )

        # Auto mode: neutral inputs preserve session_lang -> CJK title -> client_locale -> "en"
        neutral_samples = (
            "",
            "   ",
            "<SYSTEM_MESSAGE>Background task finished cleanly</SYSTEM_MESSAGE>",
            "<context_summary>Compacted context summary</context_summary>",
            "<subagent_result>done</subagent_result>",
            "<background_task>complete</background_task>",
            "[system] notification payload",
            "/compact",
            "/handoff",
            "/plan",
            "1",
            "ok",
            "go",
            "yes",
            "continue",
        )
        for sample in neutral_samples:
            with self.subTest(sample=sample):
                self.assertTrue(ac._is_neutral_language_input(sample))
                self.assertIsNone(ac.infer_input_language(sample))
                self.assertEqual(
                    ac.detect_language("auto", sample, session_lang="zh", title="English Title", client_locale="en"),
                    "zh",
                )
                self.assertEqual(
                    ac.detect_language("auto", sample, session_lang="en", title="中文标题", client_locale="zh"),
                    "en",
                )
                self.assertEqual(
                    ac.detect_language("auto", sample, session_lang=None, title="排查登录超时", client_locale="en"),
                    "zh",
                )
                self.assertEqual(
                    ac.detect_language("auto", sample, session_lang=None, title="Auth Debug", client_locale="zh-cn"),
                    "zh",
                )
                self.assertEqual(
                    ac.detect_language("auto", sample, session_lang=None, title="Auth Debug", client_locale=None),
                    "en",
                )

        # Backward-compatible 2-arg call
        self.assertEqual(ac.detect_language("auto", "你好世界"), "zh")
        self.assertEqual(ac.detect_language("auto", "Refactor auth middleware"), "en")

    def test_e2e_session_sticky_pre_and_stop_hooks_client_mode_and_cli(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            now_dt = datetime.datetime.now()
            last_call = int(now_dt.timestamp()) - 120
            sw_dt = datetime.datetime.fromtimestamp(last_call + 60)
            log_path = write_switch_log(tmp, sw_dt)

            # 1) Pre-hook: Turn 1 Chinese (no guard fires) -> Turn 2 English <SYSTEM_MESSAGE> stays Chinese
            cid_pre = "cid-lang-sticky-pre"
            app_pre, art_pre = create_switch_env(tmp / "pre", cid_pre, 220_000, last_call)
            st_pre = art_pre / "scratch" / ".auto_compact_state.json"
            with mock.patch.object(ac, "detect_antigravity_locale", return_value=None), mock.patch.object(
                ac, "_detect_os_locale", return_value=None
            ):
                res_t1 = ac.evaluate_pre_hook(
                    _pre_payload(cid_pre, art_pre, text="帮我排查一下这个登录超时问题"),
                    cfg=dict(ac.DEFAULT_CONFIG, language="auto", accountSwitchGuard="off"),
                    app_data_dir=app_pre,
                    now=float(last_call + 70),
                    ls_log_path=tmp / "missing.log",
                )
                self.assertEqual(res_t1, {})
                self.assertEqual(ac.load_state(st_pre)[cid_pre]["detectedLang"], "zh")

                res_t2 = ac.evaluate_pre_hook(
                    _pre_payload(
                        cid_pre,
                        art_pre,
                        text="<SYSTEM_MESSAGE>Background task finished with status OK</SYSTEM_MESSAGE>",
                    ),
                    cfg=dict(ac.DEFAULT_CONFIG, language="auto", accountSwitchGuard="guard"),
                    app_data_dir=app_pre,
                    now=float(last_call + 80),
                    ls_log_path=log_path,
                    launcher=lambda _job: True,
                )
                self.assertEqual(res_t2.get("terminationBehavior"), "terminate")
                md_t2 = res_t2["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
                self.assertIn("切号", md_t2)

                # Subagent Turn 1 must NOT write detectedLang state
                cid_sub = "cid-lang-subagent"
                app_sub, art_sub = create_switch_env(
                    tmp / "sub", cid_sub, 100_000, last_call, nesting_depth=1
                )
                st_sub = art_sub / "scratch" / ".auto_compact_state.json"
                ac.evaluate_pre_hook(
                    _pre_payload(cid_sub, art_sub, text="子代理中文输入"),
                    cfg=dict(ac.DEFAULT_CONFIG, language="auto", accountSwitchGuard="off"),
                    app_data_dir=app_sub,
                    now=float(last_call + 70),
                    ls_log_path=tmp / "missing.log",
                )
                self.assertFalse(st_sub.exists())

            # 2) Stop-hook: Turn 1 Chinese below trigger -> Turn 2 <SYSTEM_MESSAGE> above trigger keeps "zh"
            cid_stop = "cid-lang-sticky-stop"
            app_stop, art_stop = create_mock_env(tmp / "stop", cid_stop, 10_000, 100_000, title="Refactor Task")
            launched_stop: list[dict] = []
            with mock.patch.object(ac, "detect_antigravity_locale", return_value=None), mock.patch.object(
                ac, "_detect_os_locale", return_value=None
            ):
                ac.evaluate_stop_hook(
                    _stop_payload(cid_stop, art_stop, text="继续帮我优化这部分代码"),
                    cfg=dict(ac.DEFAULT_CONFIG, language="auto", minCallsSinceCompact=0),
                    app_data_dir=app_stop,
                    now=1000.0,
                    launcher=launched_stop.append,
                )
                self.assertEqual(launched_stop, [])
                st_stop = art_stop / "scratch" / ".auto_compact_state.json"
                self.assertEqual(ac.load_state(st_stop)[cid_stop]["detectedLang"], "zh")

                create_mock_env(tmp / "stop", cid_stop, 10_000, 290_000, title="Refactor Task", gen_idx=5)
                ac.evaluate_stop_hook(
                    _stop_payload(
                        cid_stop,
                        art_stop,
                        text="<SYSTEM_MESSAGE>Subagent completed build</SYSTEM_MESSAGE>",
                    ),
                    cfg=dict(ac.DEFAULT_CONFIG, language="auto", minCallsSinceCompact=0),
                    app_data_dir=app_stop,
                    now=1100.0,
                    launcher=launched_stop.append,
                )
                self.assertEqual(len(launched_stop), 1)
                self.assertEqual(launched_stop[0]["cfg"]["language"], "zh")

            # 3) "client" mode strictly follows app_storage.json agy.locale even with opposite-language user input
            storage_file = tmp / "app_storage.json"
            missing_argv = tmp / "missing_argv.json"
            storage_file.write_text(json.dumps({"agy.locale": "zh-cn"}), encoding="utf-8")
            with mock.patch.object(ac, "antigravity_app_storage_path", return_value=storage_file), mock.patch.object(
                ac, "antigravity_argv_path", return_value=missing_argv
            ):
                cid_cz = "cid-client-zh"
                app_cz, art_cz = create_switch_env(tmp / "cz", cid_cz, 220_000, last_call)
                res_cz = ac.evaluate_pre_hook(
                    _pre_payload(cid_cz, art_cz, text="Please refactor the authentication middleware now"),
                    cfg=dict(ac.DEFAULT_CONFIG, language="client", accountSwitchGuard="guard"),
                    app_data_dir=app_cz,
                    now=float(last_call + 80),
                    ls_log_path=log_path,
                    launcher=lambda _job: True,
                )
                md_cz = res_cz["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
                self.assertIn("切号", md_cz)

                storage_file.write_text(json.dumps({"agy.locale": "en"}), encoding="utf-8")
                cid_ce = "cid-client-en"
                app_ce, art_ce = create_switch_env(tmp / "ce", cid_ce, 220_000, last_call)
                res_ce = ac.evaluate_pre_hook(
                    _pre_payload(cid_ce, art_ce, text="帮我重构一下身份认证中间件代码"),
                    cfg=dict(ac.DEFAULT_CONFIG, language="client", accountSwitchGuard="guard"),
                    app_data_dir=app_ce,
                    now=float(last_call + 80),
                    ls_log_path=log_path,
                    launcher=lambda _job: True,
                )
                md_ce = res_ce["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
                self.assertIn("Account-Switch", md_ce)

            # 4) CLI --set language=client accepted, language=fr rejected with exact error
            ufile = tmp / "cli-user-cfg.json"
            self.assertEqual(ac.run_cli_config(["--set", "language=client"], user_cfg_file=ufile), 0)
            self.assertEqual(json.loads(ufile.read_text(encoding="utf-8"))["language"], "client")
            self.assertEqual(ac.run_cli_config(["--set", "language=fr"], user_cfg_file=ufile), 2)
            with self.assertRaises(ValueError) as ctx_err:
                ac._coerce_cli_value("language", "fr")
            self.assertEqual(str(ctx_err.exception), "language must be one of: auto, client, zh, en")


if __name__ == "__main__":
    unittest.main()
