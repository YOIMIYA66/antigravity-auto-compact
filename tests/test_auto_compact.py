"""Unit tests for Antigravity Auto-Compact v1.2.0 5-gate plugin."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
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
                    "focusPollSeconds=1.5",
                    "--set",
                    'thresholdsByModel={"claude":{"trigger":"45%","waitForFocusSeconds":90}}',
                ],
                user_cfg_file=ufile,
            )
            self.assertEqual(rc, 0)
            loaded = ac.load_config(plugin_root=ROOT, user_cfg_file=ufile)
            self.assertEqual(loaded["trigger"], "310K")
            self.assertEqual(loaded["cooldownSeconds"], 1200)
            self.assertEqual(loaded["maxAutoCompactions"], 0)
            self.assertEqual(loaded["waitForFocusSeconds"], 240)
            self.assertEqual(loaded["focusPollSeconds"], 1.5)
            self.assertEqual(loaded["thresholdsByModel"], {"claude": {"trigger": "45%", "waitForFocusSeconds": 90}})

            # Invalid JSON for thresholdsByModel fails cleanly with exit code 2
            rc_bad = ac.run_cli_config(["--set", "thresholdsByModel=not-json"], user_cfg_file=ufile)
            self.assertEqual(rc_bad, 2)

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
            self.assertIn("另一个对话标签页", md)
            self.assertIn("零 Token 注入", md)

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
                    cfg=dict(ac.DEFAULT_CONFIG, cooldownSeconds=0, minCallsSinceCompact=0, waitForFocusSeconds=180),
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

            report = ac.run_doctor(
                workspace_dir=ws_dir,
                plugin_root=ROOT,
                user_cfg_file=tmp / "missing-user.json",
                app_data_dir=app_dir,
                live_probe=False,
            )
            self.assertEqual(report["version"], ac.VERSION)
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
                "configSources",
                "effectiveConfig",
                "resolvedOn512k",
                "resolvedOn200k",
                "siblingCompactGuardDetected",
                "liveDesktopProbe",
                "recentConversations",
            ):
                self.assertIn(key, cli_report)
            self.assertEqual(cli_report["version"], "1.2.1")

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
