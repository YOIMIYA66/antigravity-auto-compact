"""Unit tests for Antigravity Auto-Compact v1.1.0 5-gate plugin."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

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


def build_fake_gen_metadata(uncached: int, cached: int, ctx_cap: int = 512_000) -> bytes:
    f4 = _pb_varint(2, uncached) + _pb_varint(5, cached)
    f10 = _pb_varint(4, ctx_cap)
    f9 = _pb_bytes(10, f10)
    f1 = _pb_bytes(4, f4) + _pb_bytes(9, f9)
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
            con.execute("INSERT INTO gen_metadata VALUES (?, ?)", (i, build_fake_gen_metadata(u, c)))
        con.execute(
            "INSERT INTO gen_metadata VALUES (?, ?)",
            (max(gen_idx, len(extra_history)), build_fake_gen_metadata(uncached, cached)),
        )
    else:
        con.execute("INSERT INTO gen_metadata VALUES (?, ?)", (gen_idx, build_fake_gen_metadata(uncached, cached)))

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

            # Cross 55% (290k / 512k = 56.6%) -> launches worker once
            create_mock_env(tmp, cid, 10_000, 280_000, gen_idx=5)
            ac.evaluate_stop_hook(stop_payload, cfg=cfg, app_data_dir=app_dir, now=2000.0, launcher=launched.append)
            self.assertEqual(len(launched), 1)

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
            # History: pre-compact 290k -> post-compact 40k -> sudden spike to 295k in only 2 calls!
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
            # Only 2 calls since compact (< 5) -> MUST NOT bounce-compact
            ac.evaluate_stop_hook(stop_payload, cfg=cfg, app_data_dir=app_dir, now=1000.0, launcher=launched.append)
            self.assertEqual(len(launched), 0)

            # After 6 calls since compact (>= 5) -> allowed
            hist2 = [(10_000, 280_000), (5_000, 35_000), (5_000, 80_000), (5_000, 120_000), (5_000, 180_000), (5_000, 240_000)]
            create_mock_env(tmp, cid, 10_000, 285_000, compactions=1, extra_history=hist2)
            ac.evaluate_stop_hook(stop_payload, cfg=cfg, app_data_dir=app_dir, now=2000.0, launcher=launched.append)
            self.assertEqual(len(launched), 1)

    def test_custom_token_trigger_and_cli_config_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ufile = Path(td) / "auto-compact.json"
            rc = ac.run_cli_config(
                ["--set", "trigger=310K", "--set", "cooldownSeconds=1200", "--set", "maxAutoCompactions=0"],
                user_cfg_file=ufile,
            )
            self.assertEqual(rc, 0)
            loaded = ac.load_config(plugin_root=ROOT, user_cfg_file=ufile)
            self.assertEqual(loaded["trigger"], "310K")
            self.assertEqual(loaded["cooldownSeconds"], 1200)
            self.assertEqual(loaded["maxAutoCompactions"], 0)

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
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 280_000)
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
                "cfg": {"settleDelaySeconds": 0.0, "dryRun": True},
            }
            ok, reason = tw.run_job(job)
            self.assertFalse(ok)
            self.assertEqual(reason, "db_changed")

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
