"""Unit tests for Antigravity Auto-Compact v1.3.0 5-gate plugin."""

from __future__ import annotations

import json
import os
import sqlite3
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

            # Second Stop within 900s cooldown -> blocked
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

            report = ac.run_doctor(
                workspace_dir=ws_dir,
                plugin_root=ROOT,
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
            self.assertTrue(report["siblingCompactGuardDetected"])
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
            self.assertEqual(cli_report["version"], "1.3.0")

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

            # 3. Handoff limit (>= 4 compactions) even at 90k -> soft-blocks with handoff warning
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
            self.assertEqual(res_ho.get("terminationBehavior"), "terminate")
            self.assertIn("Blocked High-Cost Cold Read", res_ho["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"])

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


if __name__ == "__main__":
    unittest.main()
