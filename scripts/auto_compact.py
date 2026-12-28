#!/usr/bin/env python3
"""Auto-Compact: Low-risk, 5-gate automatic /compact plugin for Google Antigravity Desktop.

Architecture:
- Uses ONLY official Antigravity lifecycle hooks (`Stop` + `PreInvocation`) and
  strictly read-only local SQLite telemetry (`?mode=ro` with `immutable=1` fallback).
- Zero client patching, zero undocumented RPCs, zero network calls, zero model
  token injection (`systemMessage: ""` + `metadata.user_markdown`).
- On `Stop` (when a turn ends cleanly with `NO_TOOL_CALL` and `fullyIdle=true`),
  if context >= `triggerPct` and safety preconditions hold, spawns a short-lived
  detached OS helper (`trigger_worker.py`) and immediately exits with `{"decision": "allow"}`.
- The detached worker enforces 5 live desktop safety gates before sending `/compact`:
  1. Turn settled & live DB re-verified (no race with manual /compact or new turn)
  2. Foreground window is Antigravity Desktop (never steals focus)
  3. Foreground window title matches this exact conversationId (never compacts wrong tab)
  4. User idle >= idleSeconds & zero modifier keys/mouse buttons held
  5. Composer is verified 100% empty without clobbering user clipboard (never destroys drafts)
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_CONFIG: Dict[str, Any] = {
    "enabled": True,
    "triggerPct": 50,
    "resetBelowPct": 25,
    "cooldownSeconds": 600,
    "maxAutoCompactions": 4,
    "settleDelaySeconds": 1.5,
    "idleSeconds": 2.5,
    "requireForeground": True,
    "requireTitleMatch": True,
    "strictDraftCheck": True,
    "skipSubagents": True,
    "commandText": "/compact ",
    "notifyOnSkip": True,
    "dryRun": False,
    "language": "auto",
}

DEFAULT_CTX_CAP = 512_000
COMPACTION_STEP_TYPE = 23
_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")


# ---------------------------------------------------------------------------
# Lightweight stdlib-only protobuf wire parser
# ---------------------------------------------------------------------------

def _read_varint(buf: bytes, pos: int) -> Tuple[int, int]:
    shift = 0
    val = 0
    n = len(buf)
    while pos < n:
        byte = buf[pos]
        pos += 1
        val |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return val, pos
        shift += 7
        if shift > 70:
            raise ValueError("varint overflow")
    raise ValueError("truncated varint")


def decode_protobuf(buf: bytes) -> Optional[List[Tuple[int, int, Any]]]:
    if not isinstance(buf, (bytes, bytearray)) or not buf:
        return None
    pos = 0
    n = len(buf)
    out: List[Tuple[int, int, Any]] = []
    while pos < n:
        try:
            tag, pos = _read_varint(buf, pos)
        except ValueError:
            return None
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num == 0 or field_num > 10_000:
            return None
        if wire_type == 0:
            try:
                val, pos = _read_varint(buf, pos)
            except ValueError:
                return None
            out.append((field_num, 0, val))
        elif wire_type == 1:
            if pos + 8 > n:
                return None
            out.append((field_num, 1, buf[pos : pos + 8]))
            pos += 8
        elif wire_type == 2:
            try:
                length, pos = _read_varint(buf, pos)
            except ValueError:
                return None
            if length < 0 or pos + length > n:
                return None
            out.append((field_num, 2, buf[pos : pos + length]))
            pos += length
        elif wire_type == 5:
            if pos + 4 > n:
                return None
            out.append((field_num, 5, buf[pos : pos + 4]))
            pos += 4
        else:
            return None
    return out


def _get_fields(items: Optional[List[Tuple[int, int, Any]]], field_num: int) -> List[Any]:
    if not items:
        return []
    return [val for f, _wt, val in items if f == field_num]


def parse_gen_metadata(blob: bytes) -> Optional[Dict[str, Any]]:
    top = decode_protobuf(blob)
    f1_list = _get_fields(top, 1)
    if not f1_list or not isinstance(f1_list[0], (bytes, bytearray)):
        return None
    f1 = decode_protobuf(f1_list[0])
    f4_list = _get_fields(f1, 4)
    if not f4_list or not isinstance(f4_list[0], (bytes, bytearray)):
        return None
    usage = decode_protobuf(f4_list[0])
    if not usage:
        return None

    usage_map = {f: v for f, wt, v in usage if wt == 0}
    uncached = int(usage_map.get(2, 0))
    cached = int(usage_map.get(5, 0))
    total_input = uncached + cached
    if total_input <= 0:
        return None

    ctx_cap = DEFAULT_CTX_CAP
    f9_list = _get_fields(f1, 9)
    if f9_list and isinstance(f9_list[0], (bytes, bytearray)):
        f9 = decode_protobuf(f9_list[0])
        f10_list = _get_fields(f9, 10)
        if f10_list and isinstance(f10_list[0], (bytes, bytearray)):
            f10 = decode_protobuf(f10_list[0])
            cap_fields = _get_fields(f10, 4)
            if cap_fields and isinstance(cap_fields[0], int) and cap_fields[0] >= 16_000:
                ctx_cap = int(cap_fields[0])

    return {
        "uncached": uncached,
        "cached": cached,
        "totalInput": total_input,
        "cacheHitPct": (cached / total_input) * 100.0,
        "ctxCap": ctx_cap,
    }


# ---------------------------------------------------------------------------
# Configuration & paths
# ---------------------------------------------------------------------------

def _parse_bool(val: str) -> bool:
    return val.strip().lower() in ("1", "true", "yes", "on")


def load_config(plugin_root: Optional[Path] = None) -> Dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    roots: List[Path] = []
    if plugin_root is not None:
        roots.append(plugin_root)
    else:
        env_root = os.environ.get("PLUGIN_ROOT")
        if env_root:
            roots.append(Path(env_root))
        roots.append(Path(__file__).resolve().parent.parent)
    env_data = os.environ.get("PLUGIN_DATA")
    if env_data:
        roots.append(Path(env_data))

    for root in roots:
        cfg_file = root / "config.json"
        if cfg_file.is_file():
            try:
                loaded = json.loads(cfg_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    cfg.update(loaded)
            except Exception:
                pass

    int_envs = {
        "AUTO_COMPACT_TRIGGER_PCT": "triggerPct",
        "AUTO_COMPACT_RESET_BELOW_PCT": "resetBelowPct",
        "AUTO_COMPACT_COOLDOWN_SEC": "cooldownSeconds",
        "AUTO_COMPACT_MAX_COMPACTIONS": "maxAutoCompactions",
    }
    for ek, ck in int_envs.items():
        if os.environ.get(ek):
            try:
                cfg[ck] = int(float(os.environ[ek]))
            except ValueError:
                pass

    float_envs = {
        "AUTO_COMPACT_SETTLE_SEC": "settleDelaySeconds",
        "AUTO_COMPACT_IDLE_SEC": "idleSeconds",
    }
    for ek, ck in float_envs.items():
        if os.environ.get(ek):
            try:
                cfg[ck] = float(os.environ[ek])
            except ValueError:
                pass

    bool_envs = {
        "AUTO_COMPACT_ENABLED": "enabled",
        "AUTO_COMPACT_DRY_RUN": "dryRun",
        "AUTO_COMPACT_REQUIRE_FOREGROUND": "requireForeground",
        "AUTO_COMPACT_REQUIRE_TITLE_MATCH": "requireTitleMatch",
        "AUTO_COMPACT_STRICT_DRAFT_CHECK": "strictDraftCheck",
        "AUTO_COMPACT_NOTIFY_ON_SKIP": "notifyOnSkip",
    }
    for ek, ck in bool_envs.items():
        if os.environ.get(ek):
            cfg[ck] = _parse_bool(os.environ[ek])

    if os.environ.get("AUTO_COMPACT_LANG"):
        cfg["language"] = os.environ["AUTO_COMPACT_LANG"].strip().lower()

    cfg["triggerPct"] = max(15, min(92, int(cfg["triggerPct"])))
    cfg["resetBelowPct"] = max(5, min(cfg["triggerPct"] - 5, int(cfg["resetBelowPct"])))
    cfg["cooldownSeconds"] = max(30, int(cfg["cooldownSeconds"]))
    cfg["maxAutoCompactions"] = max(1, int(cfg["maxAutoCompactions"]))
    cfg["settleDelaySeconds"] = max(0.5, min(10.0, float(cfg["settleDelaySeconds"])))
    cfg["idleSeconds"] = max(0.5, min(30.0, float(cfg["idleSeconds"])))
    return cfg


def resolve_app_data_dir(payload: Dict[str, Any]) -> Path:
    art_dir = payload.get("artifactDirectoryPath")
    if isinstance(art_dir, str) and art_dir.strip():
        p = Path(art_dir).resolve()
        if p.parent.name == "brain":
            return p.parent.parent
        for parent in p.parents:
            if (parent / "conversations").is_dir():
                return parent
    transcript = payload.get("transcriptPath")
    if isinstance(transcript, str) and transcript.strip():
        for parent in Path(transcript).resolve().parents:
            if (parent / "conversations").is_dir():
                return parent
    return Path.home() / ".gemini" / "antigravity"


def state_file_path(payload: Dict[str, Any], app_data_dir: Path) -> Path:
    art_dir = payload.get("artifactDirectoryPath")
    if isinstance(art_dir, str) and art_dir.strip():
        return Path(art_dir) / "scratch" / ".auto_compact_state.json"
    env_data = os.environ.get("PLUGIN_DATA")
    if env_data:
        return Path(env_data) / "auto_compact_state.json"
    return app_data_dir / "auto_compact_state.json"


def load_state(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_state(path: Path, state: Dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Read-only SQLite queries
# ---------------------------------------------------------------------------

def _open_readonly_sqlite(db_path: Path) -> Optional[sqlite3.Connection]:
    if not db_path.is_file():
        return None
    posix = db_path.as_posix()
    for suffix in ("?mode=ro", "?mode=ro&immutable=1"):
        try:
            return sqlite3.connect(f"file:{posix}{suffix}", uri=True, timeout=0.5)
        except Exception:
            continue
    return None


def read_summary_info(app_data_dir: Path, conversation_id: str) -> Dict[str, Any]:
    """Read title and nesting_depth from conversation_summaries.db (read-only)."""
    info = {"title": "", "nestingDepth": 0}
    conn = _open_readonly_sqlite(app_data_dir / "conversation_summaries.db")
    if conn is None:
        return info
    try:
        row = conn.execute(
            "SELECT title, nesting_depth FROM conversation_summaries WHERE conversation_id = ? LIMIT 1",
            (conversation_id,),
        ).fetchone()
        if row:
            info["title"] = str(row[0] or "")
            info["nestingDepth"] = int(row[1] or 0)
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return info


def read_conversation_metrics(app_data_dir: Path, conversation_id: str) -> Optional[Dict[str, Any]]:
    db_path = app_data_dir / "conversations" / f"{conversation_id}.db"
    conn = _open_readonly_sqlite(db_path)
    if conn is None:
        return None
    try:
        rows = conn.execute(
            "SELECT idx, data FROM gen_metadata ORDER BY idx DESC LIMIT 8"
        ).fetchall()
        latest: Optional[Dict[str, Any]] = None
        last_gen_idx = -1
        for idx, data in rows:
            if isinstance(data, memoryview):
                data = data.tobytes()
            parsed = parse_gen_metadata(data)
            if parsed is not None:
                latest = parsed
                last_gen_idx = int(idx)
                break
        if latest is None:
            return None

        compactions = 0
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM steps WHERE step_type = ?",
                (COMPACTION_STEP_TYPE,),
            ).fetchone()
            if row and row[0]:
                compactions = int(row[0])
        except Exception:
            compactions = 0

        latest["compactionCount"] = compactions
        latest["lastGenIdx"] = last_gen_idx
        return latest
    except Exception:
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Language & skip-reason rendering (zero-injection user_markdown)
# ---------------------------------------------------------------------------

def detect_language(cfg_lang: str, text: str) -> str:
    if cfg_lang in ("zh", "zh-cn", "cn"):
        return "zh"
    if cfg_lang in ("en", "en-us"):
        return "en"
    if text and _CJK_RE.search(text):
        return "zh"
    return "en"


_SKIP_REASONS_ZH = {
    "not_foreground": "Antigravity 不在前台（未抢焦点）",
    "different_tab": "当前焦点在另一个对话标签页（已防止误压）",
    "user_active": "检测到你正在操作键鼠（已礼让）",
    "modifier_held": "检测到快捷键正在按下（已礼让）",
    "draft_present": "输入框内有未发送草稿（已保护草稿）",
    "clipboard_non_text": "剪贴板为图片/文件，严格草稿检查已跳过以避免改动剪贴板",
    "db_changed": "会话已产生新变动或已完成压缩",
    "unsupported_os": "当前操作系统暂不支持桌面自动触发",
    "dry_run": "Dry-Run 演练模式（全部 5 道安全闸门均通过，未实际按键）",
}

_SKIP_REASONS_EN = {
    "not_foreground": "Antigravity was not the foreground window (refused to steal focus)",
    "different_tab": "A different Antigravity conversation tab was active (prevented wrong-tab compact)",
    "user_active": "Keyboard/mouse activity detected (yielded to user)",
    "modifier_held": "Modifier key or mouse button was held down",
    "draft_present": "Unsent draft text detected in composer (draft preserved)",
    "clipboard_non_text": "Non-text clipboard content (image/file) present; skipped to preserve clipboard",
    "db_changed": "Conversation changed or already compacted before trigger",
    "unsupported_os": "Automatic desktop trigger not supported on this OS",
    "dry_run": "Dry-run mode (all 5 safety gates passed; no keystrokes sent)",
}


def _build_pre_notice(notice_type: str, info: Dict[str, Any], lang: str) -> str:
    used_k = f"{info.get('totalInput', 0) / 1000.0:.1f}k"
    cap_k = f"{info.get('ctxCap', DEFAULT_CTX_CAP) // 1000}k"
    pct_i = int(round(float(info.get("pct", 0.0))))
    compactions = int(info.get("compactionCount", 0))

    if notice_type == "handoff_limit":
        if lang == "zh":
            return (
                f"**[Auto-Compact] 已达到自动压缩上限（累计 {compactions} 次），已自动暂停自动压缩**\n"
                f"- 当前上下文：`{used_k} / {cap_k}`（**{pct_i}%**）\n"
                f"- 连续多次压缩会导致摘要底座膨胀，建议本节点完成后直接 `handoff` 开启新会话。"
            )
        return (
            f"**[Auto-Compact] Auto-compact paused after {compactions} compactions**\n"
            f"- Current context: `{used_k} / {cap_k}` (**{pct_i}%**)\n"
            f"- Repeated compactions inflate summary overhead; start a clean `handoff` conversation after this milestone."
        )

    reason_code = str(info.get("skipReason", "unknown"))
    if lang == "zh":
        reason_text = _SKIP_REASONS_ZH.get(reason_code, reason_code)
        return (
            f"**[Auto-Compact] 上轮未自动压缩（安全闸门已拦截）**\n"
            f"- 原因：{reason_text}\n"
            f"- 当前上下文：`{used_k} / {cap_k}`（**{pct_i}%**）· 如需压缩，直接输入 `/compact <下一步>` 即可。（零 Token 注入）"
        )
    reason_text = _SKIP_REASONS_EN.get(reason_code, reason_code)
    return (
        f"**[Auto-Compact] Skipped auto-compact on last turn (safety gate held)**\n"
        f"- Reason: {reason_text}\n"
        f"- Current context: `{used_k} / {cap_k}` (**{pct_i}%**) — run `/compact <next-step>` manually when ready. *(0 tokens injected.)*"
    )


# ---------------------------------------------------------------------------
# Detached worker launcher
# ---------------------------------------------------------------------------

def spawn_trigger_worker(job: Dict[str, Any], worker_script: Optional[Path] = None) -> bool:
    script = worker_script or (Path(__file__).resolve().parent / "trigger_worker.py")
    if not script.is_file():
        return False

    cmd = [sys.executable, str(script), "--job-json", json.dumps(job, ensure_ascii=False)]
    kwargs: Dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        CREATE_NO_WINDOW = 0x08000000
        DETACHED_PROCESS = 0x00000008
        CREATE_NEW_PROCESS_GROUP = 0x00000200
        kwargs["creationflags"] = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
    else:
        kwargs["start_new_session"] = True

    try:
        subprocess.Popen(cmd, **kwargs)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Hook evaluators (Stop + PreInvocation)
# ---------------------------------------------------------------------------

def evaluate_stop_hook(
    payload: Dict[str, Any],
    cfg: Optional[Dict[str, Any]] = None,
    app_data_dir: Optional[Path] = None,
    now: Optional[float] = None,
    launcher=None,
) -> Dict[str, Any]:
    """Evaluate Stop hook; spawns detached 5-gate trigger worker when eligible."""
    allow = {"decision": "allow"}
    if not isinstance(payload, dict):
        return allow

    cfg = cfg if cfg is not None else load_config()
    if not cfg.get("enabled", True):
        return allow

    # Only act when turn completed cleanly and conversation is fully idle
    if payload.get("terminationReason") != "NO_TOOL_CALL":
        return allow
    if payload.get("fullyIdle") is False:
        return allow
    if payload.get("continuationActive") is True:
        return allow

    conversation_id = payload.get("conversationId")
    if not isinstance(conversation_id, str) or not conversation_id.strip():
        return allow
    conversation_id = conversation_id.strip()

    # Never re-trigger right after user ran /compact
    last_input = str(payload.get("lastUserInput") or "")
    if last_input.lstrip().lower().startswith("/compact"):
        return allow

    app_dir = app_data_dir if app_data_dir is not None else resolve_app_data_dir(payload)
    summary = read_summary_info(app_dir, conversation_id)
    if cfg.get("skipSubagents", True) and summary.get("nestingDepth", 0) > 0:
        return allow

    metrics = read_conversation_metrics(app_dir, conversation_id)
    if metrics is None:
        return allow

    ctx_cap = max(1, int(metrics["ctxCap"]))
    pct = (metrics["totalInput"] / ctx_cap) * 100.0
    compactions = int(metrics["compactionCount"])
    now_ts = float(now if now is not None else time.time())

    st_path = state_file_path(payload, app_dir)
    all_state = load_state(st_path)
    conv_state = all_state.get(conversation_id)
    if not isinstance(conv_state, dict):
        conv_state = {}

    last_comp = int(conv_state.get("compactionCount", -1))
    # Reset cycle flag when compacted or dropped below reset floor
    if (last_comp >= 0 and compactions != last_comp) or pct < float(cfg["resetBelowPct"]):
        conv_state["triggeredInCycle"] = False
        conv_state["pendingSkipNotice"] = None

    # Stop auto-compacting once maxAutoCompactions reached (handoff territory)
    if compactions >= int(cfg["maxAutoCompactions"]):
        conv_state["compactionCount"] = compactions
        conv_state["handoffLimitReached"] = True
        all_state[conversation_id] = conv_state
        save_state(st_path, all_state)
        return allow

    if pct < float(cfg["triggerPct"]):
        conv_state["compactionCount"] = compactions
        all_state[conversation_id] = conv_state
        save_state(st_path, all_state)
        return allow

    # Anti-loop guards: once per compaction cycle + cooldown timer
    if conv_state.get("triggeredInCycle", False):
        return allow
    last_attempt = float(conv_state.get("lastAttemptAt", 0.0))
    last_outcome = str(conv_state.get("lastOutcome", ""))
    effective_cooldown = (
        min(float(cfg["cooldownSeconds"]), 60.0)
        if last_outcome in ("not_foreground", "different_tab", "user_active", "modifier_held", "draft_present")
        else float(cfg["cooldownSeconds"])
    )
    if now_ts - last_attempt < effective_cooldown:
        return allow

    # Record attempt timestamp BEFORE spawning worker to prevent duplicate triggers
    conv_state["compactionCount"] = compactions
    conv_state["lastAttemptAt"] = now_ts
    conv_state["lastPct"] = round(pct, 1)
    all_state[conversation_id] = conv_state
    save_state(st_path, all_state)

    job = {
        "conversationId": conversation_id,
        "appDataDir": str(app_dir),
        "statePath": str(st_path),
        "expectedTitle": summary.get("title", ""),
        "expectedGenIdx": metrics.get("lastGenIdx", -1),
        "expectedCompactions": compactions,
        "totalInput": metrics["totalInput"],
        "ctxCap": ctx_cap,
        "pct": round(pct, 1),
        "cfg": {
            "settleDelaySeconds": cfg["settleDelaySeconds"],
            "idleSeconds": cfg["idleSeconds"],
            "requireForeground": cfg["requireForeground"],
            "requireTitleMatch": cfg["requireTitleMatch"],
            "strictDraftCheck": cfg["strictDraftCheck"],
            "commandText": cfg["commandText"],
            "dryRun": cfg["dryRun"],
        },
    }

    launch_fn = launcher if launcher is not None else spawn_trigger_worker
    launch_fn(job)
    return allow


def evaluate_pre_hook(
    payload: Dict[str, Any],
    cfg: Optional[Dict[str, Any]] = None,
    app_data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Emit a one-time zero-injection user_markdown card if last auto-compact safely stood down."""
    if not isinstance(payload, dict) or payload.get("invocationNum", 0) != 0:
        return {}

    conversation_id = payload.get("conversationId")
    if not isinstance(conversation_id, str) or not conversation_id.strip():
        return {}
    conversation_id = conversation_id.strip()

    last_input = str(payload.get("lastUserInput") or "")
    if last_input.lstrip().lower().startswith("/compact"):
        return {}

    cfg = cfg if cfg is not None else load_config()
    app_dir = app_data_dir if app_data_dir is not None else resolve_app_data_dir(payload)
    st_path = state_file_path(payload, app_dir)
    all_state = load_state(st_path)
    conv_state = all_state.get(conversation_id)
    if not isinstance(conv_state, dict):
        return {}

    lang = detect_language(str(cfg.get("language", "auto")), last_input)

    # Handoff ceiling notice (once per conversation)
    if conv_state.get("handoffLimitReached") and not conv_state.get("handoffNotified"):
        metrics = read_conversation_metrics(app_dir, conversation_id) or {}
        ctx_cap = max(1, int(metrics.get("ctxCap", DEFAULT_CTX_CAP)))
        total_in = int(metrics.get("totalInput", 0))
        info = {
            "totalInput": total_in,
            "ctxCap": ctx_cap,
            "pct": (total_in / ctx_cap) * 100.0,
            "compactionCount": int(metrics.get("compactionCount", conv_state.get("compactionCount", 0))),
        }
        conv_state["handoffNotified"] = True
        all_state[conversation_id] = conv_state
        save_state(st_path, all_state)
        return {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": "",
                        "metadata": {"user_markdown": _build_pre_notice("handoff_limit", info, lang)},
                    }
                }
            ]
        }

    # Skip notice (one-shot transparency notice)
    pending = conv_state.get("pendingSkipNotice")
    if cfg.get("notifyOnSkip", True) and isinstance(pending, dict):
        conv_state["pendingSkipNotice"] = None
        all_state[conversation_id] = conv_state
        save_state(st_path, all_state)
        return {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": "",
                        "metadata": {"user_markdown": _build_pre_notice("skip", pending, lang)},
                    }
                }
            ]
        }

    return {}


def main() -> int:
    mode = sys.argv[1].strip().lower() if len(sys.argv) > 1 else "stop"
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw and raw.strip() else {}
        if mode == "pre":
            result = evaluate_pre_hook(payload)
        else:
            result = evaluate_stop_hook(payload)
        sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    except Exception:
        fallback = {"decision": "allow"} if mode != "pre" else {}
        sys.stdout.write(json.dumps(fallback) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
