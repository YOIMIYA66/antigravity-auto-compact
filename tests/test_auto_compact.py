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


class AutoCompactTests(unittest.TestCase):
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
        ), mock.patch.object(tw, "_mac_idle_seconds", return_value=0.5):
            self.assertEqual(tw.execute_macos_gates(job), (False, "user_active"))

        with mock.patch.object(
            tw,
            "_mac_run_osascript",
            side_effect=[(0, "Antigravity"), (0, "Refactor auth middleware - Antigravity")],
        ), mock.patch.object(tw, "_mac_idle_seconds", return_value=5.0), mock.patch.object(
            tw, "_mac_check_composer_empty", return_value=(False, "clipboard_non_text")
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
            self.assertEqual(cli_report["version"], "1.6.0")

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
            self.assertEqual(len(toasts), 2)
            self.assertIn("Tab Beta Benchmark", toasts[0][1])
            self.assertIn("Tab Alpha Refactor", toasts[1][1])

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
            self.assertEqual(len(toasts), 1)
            self.assertIn("Safety Gate Held", toasts[0][0])

            # Handoff limit with noticeStyle="off" + desktopToast=True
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
            self.assertEqual(len(toasts), 2)
            self.assertIn("已暂停自动压缩", toasts[1][0])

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
            self.assertEqual(len(toasts), 1)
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
                payload_high, cfg=cfg_guard, app_data_dir=app_dir, now=now_ts, toast_sender=noop_toast, ls_log_path=log_path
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

        for lang in ("auto", "zh", "en"):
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

            # threshold off, above trigger -> high tier and blocks in guard mode
            _, art_off_hi = create_switch_env(tmp, "cid-aw-off-hi", 300_000, before)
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
            )
            self.assertEqual(res_hi.get("terminationBehavior"), "terminate")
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
        ):
            ok, reason = tw._mac_inject_command_text("/compact ", focus_composer=False)
        self.assertTrue(ok)
        self.assertEqual(reason, "triggered")
        self.assertEqual(copied, ["/compact ", "old clipboard"])
        paste_scripts = [s for s in scripts if "keystroke" in s]
        self.assertEqual(len(paste_scripts), 1)
        self.assertIn('keystroke "v" using command down', paste_scripts[0])
        self.assertNotIn("/compact", paste_scripts[0])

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
            self.assertEqual(len(toasts), 1)
            self.assertIn("25", toasts[0][1])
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
            )
            self.assertEqual(res_sw.get("terminationBehavior"), "terminate")
            md_sw = res_sw["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("切号", md_sw)
            st_w_path = art_w / "scratch" / ".auto_compact_state.json"
            st_w = ac.load_state(st_w_path)["cid-idle-swprio"]
            # P0-7: account-switch guard handoff marks idle handled to avoid a duplicate idle block
            self.assertEqual(st_w.get("idleColdReadHandledLastCallTs"), float(sw_ts - 700))
            self.assertEqual(st_w.get("idleColdReadLastAction"), "guard_blocked")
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


class Wave1CoreHardeningTests(unittest.TestCase):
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


class Wave1WorkerAndGuardTests(unittest.TestCase):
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
            first = ac.evaluate_pre_hook(
                _pre_payload(cid, art_dir), cfg=cfg, app_data_dir=app_dir, now=sw_ts + 25.0, ls_log_path=log_path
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
                _pre_payload(cid, art_dir), cfg=cfg, app_data_dir=app_dir, now=sw_ts + 30 * 60.0, ls_log_path=log_path
            )
            self.assertEqual(second, {})
            st2 = ac.load_state(st_path)[cid]
            self.assertEqual(st2["accountSwitchLastAction"], "guard_blocked")
            self.assertEqual(st2["idleColdReadLastAction"], "guard_blocked")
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
            )
            self.assertEqual(res_x.get("terminationBehavior"), "terminate")
            st_x = ac.load_state(art_dir_x / "scratch" / ".auto_compact_state.json")["cid-compaction-cmd"]
            self.assertEqual(st_x["idleColdReadLastAction"], "guard_blocked")
            self.assertNotEqual(st_x["idleColdReadLastAction"], "manual_compact")


class Wave1ClaimAndDetectionTests(unittest.TestCase):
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
                now=sw_ts + 25.0, ls_log_path=log_path,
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
                    now=sw_ts + 25.0, ls_log_path=log_path,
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


class Wave1WorkerReliabilityTests(unittest.TestCase):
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


class Wave1ConfigAndIOTests(unittest.TestCase):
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


class V161HardeningTests(unittest.TestCase):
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
                ), mock.patch.object(tw.time, "sleep"):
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
        send_text2.assert_called_once_with("/compact ")
        send_vk2.assert_not_called()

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


if __name__ == "__main__":
    unittest.main()
