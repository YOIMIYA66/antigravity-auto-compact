#!/usr/bin/env python3
"""Auto-Compact v1.6.0: Low-risk, 5-gate, fully customizable automatic /compact plugin.

Architecture:
- Uses ONLY official Antigravity lifecycle hooks (`Stop` + `PreInvocation`) and
  strictly read-only local SQLite telemetry (`?mode=ro`, `immutable=1` fallback).
- Zero client patching, zero undocumented RPCs, zero network calls, zero model
  token injection (`systemMessage: ""` + `metadata.user_markdown`).
- Strict UTF-8 stdin decoding and ASCII-escaped UTF-8 hook JSON stdout so Windows
  CJK locales (`cp936`) never fail Go `protojson.Unmarshal`.
- 4-layer config (bundled < workspace `.agents/auto-compact.json` < user persistent
  `~/.gemini/config/auto-compact.json` < env vars) + per-model `thresholdsByModel`.
- Persistent multi-conversation background queue (`backgroundQueue`, default True;
  `backgroundWaitSeconds`, default 1800s) backed by a single lightweight shared
  watcher, plus backward-compatible single-job wait-for-focus mode.
- Customizable notice styles (`card`, `compact`, `detailed`, `off`) with native
  GFM alert callouts and optional non-blocking desktop native toast notifications.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple


VERSION = "1.10.0"

DEFAULT_CONFIG: Dict[str, Any] = {
    "enabled": True,
    "trigger": "55%",
    "resetBelow": "25%",
    "cooldownSeconds": 900,
    "softSkipRetrySeconds": 90,
    "minCallsSinceCompact": 12,
    "maxAutoCompactions": 4,
    "settleDelaySeconds": 1.5,
    "waitForFocusSeconds": 180,
    "backgroundQueue": True,
    "backgroundWaitSeconds": 1800,
    "focusPollSeconds": 2.0,
    "idleSeconds": 2.5,
    "requireForeground": True,
    "requireTitleMatch": True,
    "strictDraftCheck": True,
    "skipSubagents": True,
    "commandText": "/compact",
    "notifyOnSkip": True,
    "noticeStyle": "card",
    "desktopToast": False,
    "deduplicateWithCompactGuard": True,
    "accountSwitchGuard": "guard",
    "accountSwitchThreshold": "40%",
    "modelSwitchGuard": "guard",
    "modelSwitchThreshold": "35%",
    "idleColdReadMinutes": 0,
    "idleColdReadMode": "advise",
    "idleColdReadThreshold": "35%",
    "autoHandoffMode": "off",
    "autoHandoffMaxPerHour": 3,
    "autoHandoffMaxPerDay": 12,
    "autoHandoffMinIntervalSeconds": 600,
    "autoHandoffMaxChainDepth": 3,
    "headlessHandoffFallback": False,
    "headlessHandoffThreshold": "70%",
    "headlessHandoffMinGenCount": 6,
    "headlessHandoffStallSeconds": 300,
    "afkAutoFocus": False,
    "afkIdleSeconds": 45,
    "dryRun": False,
    "language": "auto",
    "thresholdsByModel": {},
}

_LEGACY_KEY_MAP = {
    "triggerPct": "trigger",
    "resetBelowPct": "resetBelow",
}

_MODEL_OVERRIDE_KEYS = (
    "trigger",
    "resetBelow",
    "accountSwitchThreshold",
    "cooldownSeconds",
    "minCallsSinceCompact",
    "maxAutoCompactions",
    "waitForFocusSeconds",
    "backgroundWaitSeconds",
)
_RESOLVABLE_MODEL_OVERRIDE_KEYS = _MODEL_OVERRIDE_KEYS + (
    "modelSwitchGuard",
    "modelSwitchThreshold",
    "idleColdReadMinutes",
    "idleColdReadMode",
    "idleColdReadThreshold",
)

_VALID_NOTICE_STYLES = ("card", "compact", "detailed", "off")
_VALID_LANGUAGES = ("auto", "client", "zh", "en")
_APP_STORAGE_MAX_BYTES = 2 * 1024 * 1024
_BCP47_TAG_RE = re.compile(r"^[a-z]{2,3}(?:-[a-z0-9]{2,8})*$")
_LANG_UNSET = object()
_LATIN_WORD_RE = re.compile(r"[A-Za-z]{2,}")
_SYSTEM_INPUT_PREFIXES = (
    "<system_message",
    "<context_summary",
    "<subagent",
    "<background_task",
    "[system",
)
_VALID_ACCOUNT_SWITCH_MODES = ("guard", "advise", "off")
VALID_MODEL_SWITCH_MODES = ("guard", "advise", "off")
_VALID_MODEL_SWITCH_MODES = VALID_MODEL_SWITCH_MODES
VALID_IDLE_COLD_READ_MODES = ("advise", "guard", "off")
_VALID_IDLE_COLD_READ_MODES = VALID_IDLE_COLD_READ_MODES
VALID_AUTO_HANDOFF_MODES = ("off", "ask", "auto")
_VALID_AUTO_HANDOFF_MODES = VALID_AUTO_HANDOFF_MODES
MAX_AUTO_HANDOFF_PER_HOUR = 100
MAX_AUTO_HANDOFF_PER_DAY = 500
MAX_AUTO_HANDOFF_MIN_INTERVAL = 86400
MAX_AUTO_HANDOFF_CHAIN_DEPTH = 20
MAX_HEADLESS_STALL_SECONDS = 86400
MIN_HEADLESS_MIN_GEN_COUNT = 1
MAX_HEADLESS_MIN_GEN_COUNT = 200
MIN_AFK_IDLE_SECONDS = 15
MAX_AFK_IDLE_SECONDS = 3600
CRITICAL_TOAST_TYPES = frozenset({"auto_handoff", "handoff_limit"})
_HANDOFF_BUDGET_FILENAME = ".auto_compact_handoff_budget.json"
_HANDOFF_BUDGET_WINDOW_HOUR = 3600.0
_HANDOFF_BUDGET_WINDOW_DAY = 86400.0
_HANDOFF_CHAIN_RESET_SEC = 6.0 * 3600.0
_HANDOFF_DEPTH_TAG_RE = re.compile(
    r"(?:^|[^a-z0-9])handoff[-_]depth[:=_-](\d{1,3})\b", re.IGNORECASE
)
_MODEL_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,79}$")
_EFFORT_RE = re.compile(r"\b(xhigh|high|medium|low)\b", re.IGNORECASE)
_CLAUDE_VER_RE = re.compile(r"\b(\d+)[._-](\d+)\b")
_KNOWN_TIER_SLUGS = frozenset({"pro", "flash", "flash_lite"})
_UNKNOWN_MODEL_SENTINELS = frozenset({"", "auto", "default", "unknown"})
BG_WATCHER_LOCK_MAX_AGE = 90.0

_AUTH_LOGIN_DONE_RE = re.compile(
    r"[IWEF](\d{2})(\d{2})\s+(\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?\s+.*\[auth-login\]\s+attempt=(\d+)\s+done\b"
)

SOFT_SKIP_OUTCOMES = frozenset({
    "not_foreground",
    "different_tab",
    "user_active",
    "modifier_held",
    "draft_present",
    "clipboard_non_text",
    "db_changed",
    "superseded_by_user",
    "gate_error",
})

DEFAULT_CTX_CAP = 512_000
COMPACTION_STEP_TYPE = 23
TOKEN_SAVINGS_CACHE_FILENAME = ".agy_token_savings_cache.json"
TOKEN_SAVINGS_CACHE_SCHEMA_VERSION = 2
EST_USD_TO_CNY_RATE = 7.2
_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")
_THRESH_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*(%|k|m)?\s*$", re.IGNORECASE)
_SAFE_LOCK_PREFIX_RE = re.compile(r"[^A-Za-z0-9_-]")
_COMPACT_CMD_RE = re.compile(r"^\s*/(?:compact|handoff)(?:\s|$)", re.IGNORECASE)

_TRUNC_ANTIGRAVITY_SUFFIX_RE = re.compile(
    r"\s+[-—|]\s+antig(?:r(?:a(?:v(?:i(?:t(?:y)?)?)?)?)?)?(?:\s*(?:\.{2,3}|…))?\s*$"
)
_CJK_WEIGHT_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf\u3040-\u30ff\uac00-\ud7af]")


def _norm_title(s: str) -> str:
    s = (s or "").strip().lower()
    s = _TRUNC_ANTIGRAVITY_SUFFIX_RE.sub("", s).strip()
    s = s.rstrip(".… ").strip()
    s = re.sub(r"\s+", " ", s)
    return s


def _has_truncation_ellipsis(raw_title: str) -> bool:
    s = (raw_title or "").strip().lower()
    s = _TRUNC_ANTIGRAVITY_SUFFIX_RE.sub("", s).strip()
    return s.endswith("...") or s.endswith("…") or bool(re.search(r"\.{2,3}$", s))


def _weighted_title_len(text: str) -> int:
    total = 0
    for ch in text:
        total += 2 if _CJK_WEIGHT_RE.match(ch) else 1
    return total


def titles_match(window_title: str, expected_title: str) -> bool:
    """Safely match Antigravity desktop window title against conversation summary title."""
    wt_truncated = _has_truncation_ellipsis(window_title)
    et_truncated = _has_truncation_ellipsis(expected_title)
    wt = _norm_title(window_title)
    et = _norm_title(expected_title)
    if not et:
        return wt in ("", "antigravity", "new conversation")
    if not wt:
        return False
    if wt == et:
        return True
    seps = (" - ", " — ", " | ")
    if any(wt.startswith(et + sep) for sep in seps):
        return True
    if any(et.startswith(wt + sep) for sep in seps):
        return True
    if len(wt) <= len(et):
        short, long_s, short_trunc = wt, et, wt_truncated
    else:
        short, long_s, short_trunc = et, wt, et_truncated
    if short_trunc and long_s.startswith(short) and _weighted_title_len(short) >= 8:
        return True
    return False


# ---------------------------------------------------------------------------
# Safe UTF-8 / ASCII-safe I/O helpers (Windows cp936 / protojson safe)
# ---------------------------------------------------------------------------

def _read_stdin_utf8() -> str:
    buf = getattr(sys.stdin, "buffer", None)
    if buf is not None:
        return buf.read().decode("utf-8", errors="replace")
    return sys.stdin.read()


def _write_hook_stdout_json(obj: Any) -> None:
    """Write strictly ASCII-escaped UTF-8 JSON bytes for Go protojson compatibility."""
    raw = (json.dumps(obj, ensure_ascii=True) + "\n").encode("utf-8")
    buf = getattr(sys.stdout, "buffer", None)
    if buf is not None:
        buf.write(raw)
        buf.flush()
    else:
        sys.stdout.write(raw.decode("ascii"))
        sys.stdout.flush()


def _write_cli_json(obj: Any) -> None:
    """Write human-readable JSON safely on Windows cp936 and UTF-8 terminals alike."""
    text = json.dumps(obj, ensure_ascii=False, indent=2) + "\n"
    buf = getattr(sys.stdout, "buffer", None)
    if buf is not None:
        try:
            buf.write(text.encode("utf-8"))
            buf.flush()
            return
        except Exception:
            pass
    try:
        sys.stdout.write(text)
        sys.stdout.flush()
    except UnicodeEncodeError:
        sys.stdout.write(json.dumps(obj, ensure_ascii=True, indent=2) + "\n")
        sys.stdout.flush()


# ---------------------------------------------------------------------------
# Flexible threshold parsing (% or K/M/raw tokens)
# ---------------------------------------------------------------------------

def parse_threshold(value: Any, ctx_cap: int) -> Optional[int]:
    """Resolve percentage or token threshold into absolute tokens, or None if disabled."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            fval = float(value)
        except (OverflowError, ValueError):
            return None
        if not math.isfinite(fval):
            return None
        if fval <= 0:
            return None
        if fval <= 100:
            return max(1, int(round(ctx_cap * (fval / 100.0))))
        try:
            return int(round(fval))
        except (OverflowError, ValueError):
            return None

    text = str(value).strip()
    if not text or text.lower() in ("off", "none", "null", "false", "0"):
        return None
    m = _THRESH_RE.match(text)
    if not m:
        return None
    try:
        num = float(m.group(1))
    except (OverflowError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    unit = (m.group(2) or "").lower()
    if num <= 0:
        return None
    try:
        if unit == "%":
            return max(1, int(round(ctx_cap * (min(num, 100.0) / 100.0))))
        if unit == "k":
            return int(round(num * 1_000))
        if unit == "m":
            return int(round(num * 1_000_000))
        if num <= 100:
            return max(1, int(round(ctx_cap * (num / 100.0))))
        return int(round(num))
    except (OverflowError, ValueError):
        return None


def format_threshold_label(raw_value: Any, resolved_tokens: Optional[int], ctx_cap: int) -> str:
    if resolved_tokens is None:
        return "off"
    pct = int(round((resolved_tokens / max(1, ctx_cap)) * 100.0))
    tok_k = f"{resolved_tokens / 1000.0:.0f}k"
    if isinstance(raw_value, str) and raw_value.strip().lower().endswith(("k", "m")):
        return f"{tok_k} ({pct}%)"
    return f"{pct}% (~{tok_k})"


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

    model_name = ""
    f21_list = _get_fields(f1, 21) or _get_fields(top, 21)
    for raw_model in f21_list:
        if isinstance(raw_model, (bytes, bytearray)):
            decoded = raw_model.decode("utf-8", errors="ignore").strip()
            if decoded:
                model_name = decoded
                break

    return {
        "uncached": uncached,
        "cached": cached,
        "totalInput": total_input,
        "cacheHitPct": (cached / total_input) * 100.0,
        "ctxCap": ctx_cap,
        "modelName": model_name,
    }


# ---------------------------------------------------------------------------
# 4-layer configuration (bundled < workspace < user override < env vars)
# ---------------------------------------------------------------------------

def _parse_bool(val: str) -> bool:
    return val.strip().lower() in ("1", "true", "yes", "on")


def _coerce_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return default
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
    return default


def _coerce_int_value(
    value: Any,
    default: int,
    *,
    min_value: int = 0,
    max_value: Optional[int] = None,
) -> int:
    if isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(num):
        return default
    try:
        ival = int(num)
    except (TypeError, ValueError, OverflowError):
        return default
    if ival < min_value:
        ival = min_value
    if max_value is not None and ival > max_value:
        ival = max_value
    return ival


def _coerce_float_value(
    value: Any,
    default: float,
    *,
    min_value: Optional[float] = None,
    max_value: Optional[float] = None,
) -> float:
    if isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(num):
        return default
    if min_value is not None and num < min_value:
        num = min_value
    if max_value is not None and num > max_value:
        num = max_value
    return num


def _is_valid_command_text(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    if len(value) > 128:
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        return False
    return True


def _coerce_idle_cold_minutes(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("off", "false", "none", "null"):
            return 0
        if low == "":
            return 0
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(num):
        return default
    return max(0, min(1440, int(round(num))))


def resolve_conversation_model_slug(model_name: Optional[str], override: str = "auto") -> str:
    """Resolve an Antigravity ConversationService/CreateConversation lowercase model slug."""
    ov = str(override or "auto").strip().lower()
    if ov and ov != "auto" and _MODEL_SLUG_RE.match(ov):
        return ov

    raw = str(model_name or "").strip()
    if not raw:
        return "gemini-4-neon-high"

    low = raw.lower()
    m_eff = _EFFORT_RE.search(low)
    effort = m_eff.group(1).lower() if m_eff else "high"
    tiered = "tiered" in low

    if "orchestrator" in low:
        if "carbon" in low:
            c_eff = "high" if effort == "xhigh" else effort
            return f"gemini-4-carbon-{c_eff}"
        return f"gemini-4-neon-{effort}"
    if low == "pro":
        return "gemini-4-neon-high"
    if _MODEL_SLUG_RE.match(low) and ("-" in low or low in _KNOWN_TIER_SLUGS):
        return low

    if "neon" in low:
        return f"gemini-4-neon-{effort}"
    if "carbon" in low:
        c_eff = "high" if effort == "xhigh" else effort
        return f"gemini-4-carbon-{c_eff}"
    if "hydrogen" in low:
        if tiered and effort in ("high", "xhigh"):
            return f"gemini-4-hydrogen-tiered-{effort}"
        return f"gemini-4-hydrogen-{effort}"
    if "helium" in low:
        if tiered:
            return "gemini-helium-tiered-high"
        h_eff = "high" if effort == "xhigh" else effort
        return f"gemini-helium-{h_eff}"
    if "opus" in low:
        o_eff = "high" if effort == "xhigh" else effort
        return f"claude-opus-5-5-{o_eff}"
    if "sonnet" in low:
        s_eff = "high" if effort == "xhigh" else effort
        return f"claude-sonnet-5-5-{s_eff}"
    if "flash" in low:
        if "lite" in low:
            return "gemini-3.5-flash-lite"
        return "flash"
    return "gemini-4-neon-high"


def canonical_model_key(model_name: Optional[str]) -> str:
    """Normalize both display names ('Gemini Neon (High)') and slugs ('gemini-4-neon-high')
    into one stable comparison key so same-model turns never false-trigger."""
    raw = str(model_name or "").strip()
    if not raw:
        return ""
    low = raw.lower()
    if low in _UNKNOWN_MODEL_SENTINELS:
        return ""

    tokens = [tok for tok in re.split(r"[^a-z0-9]+", low) if tok]
    if not tokens:
        return ""
    joined = "-".join(tokens)
    if joined in _UNKNOWN_MODEL_SENTINELS:
        return ""

    m_eff = _EFFORT_RE.search(low)
    effort = m_eff.group(1).lower() if m_eff else ""
    tiered = "tiered" in tokens

    if "orchestrator" in tokens:
        for variant in ("neon", "carbon", "hydrogen", "helium", "opus", "sonnet"):
            if variant in tokens:
                return f"orchestrator-{variant}"
        return "orchestrator"

    if "opus" in tokens or "sonnet" in tokens or "haiku" in tokens:
        family = "opus" if "opus" in tokens else ("sonnet" if "sonnet" in tokens else "haiku")
        ver_m = _CLAUDE_VER_RE.search(low)
        ver = f"-{ver_m.group(1)}-{ver_m.group(2)}" if ver_m else ""
        eff_part = f"-{effort}" if effort else ""
        return f"claude-{family}{ver}{eff_part}"

    for g_model in ("neon", "carbon", "hydrogen", "helium"):
        if g_model in tokens:
            tier_part = "-tiered" if tiered else ""
            eff_part = f"-{effort}" if effort else ""
            return f"gemini-{g_model}{tier_part}{eff_part}"

    if "flash" in tokens:
        if "lite" in tokens:
            return "gemini-flash-lite"
        return "gemini-flash"

    return joined


def format_model_display(model_name: Optional[str]) -> str:
    """Format a model slug or display name cleanly for user-facing cards."""
    raw = str(model_name or "").strip()
    if not raw:
        return "unknown"
    if " " in raw or any(ch.isupper() for ch in raw):
        return raw
    low = raw.lower()
    m_eff = _EFFORT_RE.search(low)
    effort_label = ""
    if m_eff:
        eff_raw = m_eff.group(1).lower()
        effort_label = "XHigh" if eff_raw == "xhigh" else eff_raw.capitalize()
    if "orchestrator" in low:
        for variant in ("neon", "carbon"):
            if variant in low:
                return f"Orchestrator ({variant.capitalize()})"
        return "Orchestrator"
    for family in ("opus", "sonnet", "haiku"):
        if family in low:
            ver_m = _CLAUDE_VER_RE.search(low)
            ver = f" {ver_m.group(1)}.{ver_m.group(2)}" if ver_m else ""
            eff = f" ({effort_label})" if effort_label else ""
            return f"Claude {family.capitalize()}{ver}{eff}"
    for g_model in ("neon", "carbon", "hydrogen", "helium"):
        if g_model in low:
            eff = f" ({effort_label})" if effort_label else ""
            return f"Gemini {g_model.capitalize()}{eff}"
    return raw


def user_config_path() -> Path:
    custom = os.environ.get("AUTO_COMPACT_CONFIG")
    if custom and custom.strip():
        return Path(custom.strip()).expanduser()
    return Path.home() / ".gemini" / "config" / "auto-compact.json"


def resolve_workspace_dir(payload: Dict[str, Any]) -> Optional[Path]:
    if not isinstance(payload, dict):
        return None
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        return Path(cwd.strip())
    ws_paths = payload.get("workspacePaths")
    if isinstance(ws_paths, list) and ws_paths:
        first = ws_paths[0]
        if isinstance(first, str) and first.strip():
            return Path(first.strip())
    return None


def _deep_merge_model_overrides(base: Any, incoming: Dict[str, Any]) -> Dict[str, Any]:
    merged: Dict[str, Any] = {}
    lower_index: Dict[str, str] = {}
    if isinstance(base, dict):
        for k, v in base.items():
            merged[k] = dict(v) if isinstance(v, dict) else v
            if isinstance(k, str):
                lower_index[k.strip().lower()] = k
    for k, mv in incoming.items():
        low = str(k).strip().lower()
        target_key = lower_index.get(low, k)
        if mv is None:
            merged.pop(target_key, None)
            lower_index.pop(low, None)
        elif isinstance(mv, dict):
            prev = merged.get(target_key)
            row = dict(prev) if isinstance(prev, dict) else {}
            row.update(mv)
            merged[target_key] = row
            if isinstance(target_key, str):
                lower_index[low] = target_key
        else:
            merged[target_key] = mv
            if isinstance(target_key, str):
                lower_index[low] = target_key
    return merged


def _merge_dict_with_legacy(cfg: Dict[str, Any], loaded: Dict[str, Any]) -> None:
    for k, v in loaded.items():
        canonical = _LEGACY_KEY_MAP.get(k, k)
        if canonical == "thresholdsByModel":
            if isinstance(v, dict):
                cfg["thresholdsByModel"] = _deep_merge_model_overrides(
                    cfg.get("thresholdsByModel"), v
                )
        elif canonical in DEFAULT_CONFIG:
            cfg[canonical] = v


def _load_config_with_sources(
    plugin_root: Optional[Path] = None,
    workspace_dir: Optional[Path] = None,
    user_cfg_file: Optional[Path] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    cfg = dict(DEFAULT_CONFIG)
    cfg["thresholdsByModel"] = {}

    # Layer 1: Plugin bundled config.json
    roots: List[Path] = []
    default_root = Path(__file__).resolve().parent.parent
    if plugin_root is not None:
        roots.append(plugin_root)
    else:
        env_root = os.environ.get("PLUGIN_ROOT")
        if env_root and env_root.strip():
            roots.append(Path(env_root.strip()))
        default_key = default_root.resolve()
        if all(r.resolve() != default_key for r in roots):
            roots.append(default_root)

    bundled_files: List[Path] = []
    seen_bundled: set = set()
    for root in roots:
        f = root / "config.json"
        try:
            f_key = f.resolve()
        except OSError:
            f_key = f
        if f.is_file() and f_key not in seen_bundled:
            seen_bundled.add(f_key)
            bundled_files.append(f)

    # Layer 2: Workspace <workspace_dir>/.agents/auto-compact.json
    ws_file: Optional[Path] = None
    if workspace_dir is not None:
        ws_file = Path(workspace_dir) / ".agents" / "auto-compact.json"

    # Layer 3: Persistent user config (PLUGIN_DATA/config.json + ~/.gemini/config/auto-compact.json)
    plugin_data_file: Optional[Path] = None
    env_data = os.environ.get("PLUGIN_DATA")
    if env_data and env_data.strip():
        plugin_data_file = Path(env_data.strip()) / "config.json"

    ufile = user_cfg_file if user_cfg_file is not None else user_config_path()

    ordered_files: List[Path] = list(bundled_files)
    if ws_file is not None and ws_file.is_file():
        ordered_files.append(ws_file)
    if plugin_data_file is not None and plugin_data_file.is_file():
        ordered_files.append(plugin_data_file)
    if ufile.is_file():
        ordered_files.append(ufile)

    for cfg_file in ordered_files:
        try:
            loaded = json.loads(cfg_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                _merge_dict_with_legacy(cfg, loaded)
        except Exception:
            pass

    # Layer 4: Environment variable overrides
    active_env_keys: List[str] = []

    # Legacy *_PCT keys are applied first so canonical keys always win
    thresh_envs = (
        ("AUTO_COMPACT_TRIGGER_PCT", "trigger"),
        ("AUTO_COMPACT_RESET_BELOW_PCT", "resetBelow"),
        ("AUTO_COMPACT_TRIGGER", "trigger"),
        ("AUTO_COMPACT_RESET_BELOW", "resetBelow"),
        ("AUTO_COMPACT_ACCOUNT_SWITCH_THRESHOLD", "accountSwitchThreshold"),
        ("AUTO_COMPACT_MODEL_SWITCH_THRESHOLD", "modelSwitchThreshold"),
        ("AUTO_COMPACT_IDLE_COLD_READ_THRESHOLD", "idleColdReadThreshold"),
        ("AUTO_COMPACT_HEADLESS_HANDOFF_THRESHOLD", "headlessHandoffThreshold"),
    )
    for ek, ck in thresh_envs:
        raw = os.environ.get(ek)
        if raw is not None and raw.strip() != "":
            cfg[ck] = raw.strip()
            active_env_keys.append(ek)

    int_envs = {
        "AUTO_COMPACT_COOLDOWN_SEC": "cooldownSeconds",
        "AUTO_COMPACT_SOFT_RETRY_SEC": "softSkipRetrySeconds",
        "AUTO_COMPACT_MIN_CALLS": "minCallsSinceCompact",
        "AUTO_COMPACT_MAX_COMPACTIONS": "maxAutoCompactions",
        "AUTO_COMPACT_WAIT_FOR_FOCUS_SEC": "waitForFocusSeconds",
        "AUTO_COMPACT_BACKGROUND_WAIT_SEC": "backgroundWaitSeconds",
        "AUTO_COMPACT_AUTO_HANDOFF_MAX_PER_HOUR": "autoHandoffMaxPerHour",
        "AUTO_COMPACT_AUTO_HANDOFF_MAX_PER_DAY": "autoHandoffMaxPerDay",
        "AUTO_COMPACT_AUTO_HANDOFF_MIN_INTERVAL_SEC": "autoHandoffMinIntervalSeconds",
        "AUTO_COMPACT_AUTO_HANDOFF_MAX_CHAIN_DEPTH": "autoHandoffMaxChainDepth",
        "AUTO_COMPACT_HEADLESS_HANDOFF_STALL_SEC": "headlessHandoffStallSeconds",
        "AUTO_COMPACT_HEADLESS_HANDOFF_MIN_GEN_COUNT": "headlessHandoffMinGenCount",
        "AUTO_COMPACT_AFK_IDLE_SECONDS": "afkIdleSeconds",
    }
    for ek, ck in int_envs.items():
        raw = os.environ.get(ek)
        if raw is not None and raw.strip() != "":
            try:
                num = float(raw.strip())
                if math.isfinite(num):
                    cfg[ck] = int(num)
                    active_env_keys.append(ek)
            except (ValueError, OverflowError):
                pass
    if "AUTO_COMPACT_HEADLESS_HANDOFF_STALL_SEC" not in active_env_keys:
        raw_stall_alias = os.environ.get("AUTO_COMPACT_HEADLESS_HANDOFF_MIN_STALL_SEC")
        if raw_stall_alias is not None and raw_stall_alias.strip() != "":
            try:
                num = float(raw_stall_alias.strip())
                if math.isfinite(num):
                    cfg["headlessHandoffStallSeconds"] = int(num)
                    active_env_keys.append("AUTO_COMPACT_HEADLESS_HANDOFF_MIN_STALL_SEC")
            except (ValueError, OverflowError):
                pass

    float_envs = {
        "AUTO_COMPACT_SETTLE_SEC": "settleDelaySeconds",
        "AUTO_COMPACT_FOCUS_POLL_SEC": "focusPollSeconds",
        "AUTO_COMPACT_IDLE_SEC": "idleSeconds",
    }
    for ek, ck in float_envs.items():
        raw = os.environ.get(ek)
        if raw is not None and raw.strip() != "":
            try:
                num = float(raw.strip())
                if math.isfinite(num):
                    cfg[ck] = num
                    active_env_keys.append(ek)
            except (ValueError, OverflowError):
                pass

    bool_envs = {
        "AUTO_COMPACT_ENABLED": "enabled",
        "AUTO_COMPACT_DRY_RUN": "dryRun",
        "AUTO_COMPACT_REQUIRE_FOREGROUND": "requireForeground",
        "AUTO_COMPACT_REQUIRE_TITLE_MATCH": "requireTitleMatch",
        "AUTO_COMPACT_STRICT_DRAFT_CHECK": "strictDraftCheck",
        "AUTO_COMPACT_SKIP_SUBAGENTS": "skipSubagents",
        "AUTO_COMPACT_NOTIFY_ON_SKIP": "notifyOnSkip",
        "AUTO_COMPACT_DEDUPLICATE_COMPACT_GUARD": "deduplicateWithCompactGuard",
        "AUTO_COMPACT_BACKGROUND_QUEUE": "backgroundQueue",
        "AUTO_COMPACT_DESKTOP_TOAST": "desktopToast",
        "AUTO_COMPACT_HEADLESS_HANDOFF_FALLBACK": "headlessHandoffFallback",
        "AUTO_COMPACT_AFK_AUTO_FOCUS": "afkAutoFocus",
    }
    for ek, ck in bool_envs.items():
        raw = os.environ.get(ek)
        if raw is not None and raw.strip() != "":
            cfg[ck] = _coerce_bool(raw, False)
            active_env_keys.append(ek)
    if "AUTO_COMPACT_DEDUPLICATE_COMPACT_GUARD" not in active_env_keys:
        raw_dedup_alias = os.environ.get("AUTO_COMPACT_DEDUPLICATE_WITH_COMPACT_GUARD")
        if raw_dedup_alias is not None and raw_dedup_alias.strip() != "":
            cfg["deduplicateWithCompactGuard"] = _coerce_bool(raw_dedup_alias, True)
            active_env_keys.append("AUTO_COMPACT_DEDUPLICATE_WITH_COMPACT_GUARD")

    raw_cmd = os.environ.get("AUTO_COMPACT_COMMAND_TEXT")
    if raw_cmd is not None and raw_cmd.strip() != "":
        if _is_valid_command_text(raw_cmd):
            cfg["commandText"] = raw_cmd
            active_env_keys.append("AUTO_COMPACT_COMMAND_TEXT")
    raw_lang = os.environ.get("AUTO_COMPACT_LANG")
    if raw_lang is not None and raw_lang.strip() != "":
        cfg["language"] = raw_lang.strip().lower()
        active_env_keys.append("AUTO_COMPACT_LANG")
    raw_style = os.environ.get("AUTO_COMPACT_NOTICE_STYLE")
    if raw_style is not None and raw_style.strip() != "":
        cfg["noticeStyle"] = raw_style.strip().lower()
        active_env_keys.append("AUTO_COMPACT_NOTICE_STYLE")
    raw_sw_guard = os.environ.get("AUTO_COMPACT_ACCOUNT_SWITCH_GUARD")
    if raw_sw_guard is not None and raw_sw_guard.strip() != "":
        cfg["accountSwitchGuard"] = raw_sw_guard.strip().lower()
        active_env_keys.append("AUTO_COMPACT_ACCOUNT_SWITCH_GUARD")
    raw_ms_guard = os.environ.get("AUTO_COMPACT_MODEL_SWITCH_GUARD")
    if raw_ms_guard is not None and raw_ms_guard.strip() != "":
        cfg["modelSwitchGuard"] = raw_ms_guard.strip().lower()
        active_env_keys.append("AUTO_COMPACT_MODEL_SWITCH_GUARD")
    raw_idle_min = os.environ.get("AUTO_COMPACT_IDLE_COLD_READ_MINUTES")
    if raw_idle_min is not None and raw_idle_min.strip() != "":
        idle_low = raw_idle_min.strip().lower()
        parsed_idle_min: Optional[int] = None
        if idle_low in ("off", "false", "none", "null"):
            parsed_idle_min = 0
        else:
            try:
                num = float(idle_low)
                if math.isfinite(num):
                    parsed_idle_min = max(0, min(1440, int(round(num))))
            except (ValueError, OverflowError):
                parsed_idle_min = None
        if parsed_idle_min is not None:
            cfg["idleColdReadMinutes"] = parsed_idle_min
            active_env_keys.append("AUTO_COMPACT_IDLE_COLD_READ_MINUTES")
    raw_idle_mode = os.environ.get("AUTO_COMPACT_IDLE_COLD_READ_MODE")
    if raw_idle_mode is not None and raw_idle_mode.strip() != "":
        cfg["idleColdReadMode"] = raw_idle_mode.strip().lower()
        active_env_keys.append("AUTO_COMPACT_IDLE_COLD_READ_MODE")
    raw_ho_mode = os.environ.get("AUTO_COMPACT_AUTO_HANDOFF_MODE")
    if raw_ho_mode is not None and raw_ho_mode.strip() != "":
        cfg["autoHandoffMode"] = raw_ho_mode.strip().lower()
        active_env_keys.append("AUTO_COMPACT_AUTO_HANDOFF_MODE")
    raw_tbm = os.environ.get("AUTO_COMPACT_THRESHOLDS_BY_MODEL")
    if raw_tbm is not None and raw_tbm.strip() != "":
        try:
            parsed_tbm = json.loads(raw_tbm)
            if isinstance(parsed_tbm, dict):
                cfg["thresholdsByModel"] = _deep_merge_model_overrides(
                    cfg.get("thresholdsByModel"), parsed_tbm
                )
                active_env_keys.append("AUTO_COMPACT_THRESHOLDS_BY_MODEL")
        except Exception:
            pass

    # Coerce non-threshold scalars cleanly without crashing on null/nan/inf
    for tk in (
        "trigger",
        "resetBelow",
        "accountSwitchThreshold",
        "modelSwitchThreshold",
        "idleColdReadThreshold",
        "headlessHandoffThreshold",
    ):
        raw_t = cfg.get(tk, DEFAULT_CONFIG[tk])
        invalid_t = raw_t is None or (
            isinstance(raw_t, float) and not math.isfinite(raw_t)
        ) or (
            isinstance(raw_t, str)
            and raw_t.strip().lower() in ("nan", "inf", "-inf", "+inf", "infinity", "-infinity")
        )
        if invalid_t:
            cfg[tk] = DEFAULT_CONFIG[tk]
    cfg["cooldownSeconds"] = _coerce_int_value(
        cfg.get("cooldownSeconds", DEFAULT_CONFIG["cooldownSeconds"]),
        int(DEFAULT_CONFIG["cooldownSeconds"]),
    )
    cfg["softSkipRetrySeconds"] = _coerce_int_value(
        cfg.get("softSkipRetrySeconds", DEFAULT_CONFIG["softSkipRetrySeconds"]),
        int(DEFAULT_CONFIG["softSkipRetrySeconds"]),
    )
    cfg["minCallsSinceCompact"] = _coerce_int_value(
        cfg.get("minCallsSinceCompact", DEFAULT_CONFIG["minCallsSinceCompact"]),
        int(DEFAULT_CONFIG["minCallsSinceCompact"]),
    )
    cfg["maxAutoCompactions"] = _coerce_int_value(
        cfg.get("maxAutoCompactions", DEFAULT_CONFIG["maxAutoCompactions"]),
        int(DEFAULT_CONFIG["maxAutoCompactions"]),
    )
    cfg["settleDelaySeconds"] = _coerce_float_value(
        cfg.get("settleDelaySeconds", DEFAULT_CONFIG["settleDelaySeconds"]),
        float(DEFAULT_CONFIG["settleDelaySeconds"]),
        min_value=0.3,
        max_value=15.0,
    )
    cfg["waitForFocusSeconds"] = _coerce_int_value(
        cfg.get("waitForFocusSeconds", DEFAULT_CONFIG["waitForFocusSeconds"]),
        int(DEFAULT_CONFIG["waitForFocusSeconds"]),
    )
    cfg["backgroundQueue"] = _coerce_bool(
        cfg.get("backgroundQueue", DEFAULT_CONFIG["backgroundQueue"]),
        bool(DEFAULT_CONFIG["backgroundQueue"]),
    )
    cfg["backgroundWaitSeconds"] = _coerce_int_value(
        cfg.get("backgroundWaitSeconds", DEFAULT_CONFIG["backgroundWaitSeconds"]),
        int(DEFAULT_CONFIG["backgroundWaitSeconds"]),
        max_value=86400,
    )
    cfg["focusPollSeconds"] = _coerce_float_value(
        cfg.get("focusPollSeconds", DEFAULT_CONFIG["focusPollSeconds"]),
        float(DEFAULT_CONFIG["focusPollSeconds"]),
        min_value=0.2,
        max_value=30.0,
    )
    cfg["idleSeconds"] = _coerce_float_value(
        cfg.get("idleSeconds", DEFAULT_CONFIG["idleSeconds"]),
        float(DEFAULT_CONFIG["idleSeconds"]),
        min_value=0.3,
        max_value=60.0,
    )
    for bk in (
        "enabled",
        "dryRun",
        "requireForeground",
        "requireTitleMatch",
        "strictDraftCheck",
        "skipSubagents",
        "notifyOnSkip",
        "deduplicateWithCompactGuard",
        "desktopToast",
        "headlessHandoffFallback",
        "afkAutoFocus",
    ):
        default_b = bool(DEFAULT_CONFIG[bk])
        cfg[bk] = _coerce_bool(cfg.get(bk, default_b), default_b)
    style_raw = str(cfg.get("noticeStyle", "card")).strip().lower()
    cfg["noticeStyle"] = style_raw if style_raw in _VALID_NOTICE_STYLES else "card"
    sw_mode_raw = str(cfg.get("accountSwitchGuard", "guard")).strip().lower()
    cfg["accountSwitchGuard"] = sw_mode_raw if sw_mode_raw in _VALID_ACCOUNT_SWITCH_MODES else "guard"
    ms_mode_raw = str(cfg.get("modelSwitchGuard", "guard")).strip().lower()
    cfg["modelSwitchGuard"] = ms_mode_raw if ms_mode_raw in _VALID_MODEL_SWITCH_MODES else "guard"
    cfg["idleColdReadMinutes"] = _coerce_idle_cold_minutes(cfg.get("idleColdReadMinutes", 0), 0)
    idle_mode_raw = str(cfg.get("idleColdReadMode", "advise")).strip().lower()
    cfg["idleColdReadMode"] = idle_mode_raw if idle_mode_raw in _VALID_IDLE_COLD_READ_MODES else "advise"
    ho_mode_raw = str(cfg.get("autoHandoffMode", "off")).strip().lower()
    cfg["autoHandoffMode"] = ho_mode_raw if ho_mode_raw in _VALID_AUTO_HANDOFF_MODES else "off"
    cfg["autoHandoffMaxPerHour"] = _coerce_int_value(
        cfg.get("autoHandoffMaxPerHour", DEFAULT_CONFIG["autoHandoffMaxPerHour"]),
        int(DEFAULT_CONFIG["autoHandoffMaxPerHour"]),
        min_value=0,
        max_value=MAX_AUTO_HANDOFF_PER_HOUR,
    )
    cfg["autoHandoffMaxPerDay"] = _coerce_int_value(
        cfg.get("autoHandoffMaxPerDay", DEFAULT_CONFIG["autoHandoffMaxPerDay"]),
        int(DEFAULT_CONFIG["autoHandoffMaxPerDay"]),
        min_value=0,
        max_value=MAX_AUTO_HANDOFF_PER_DAY,
    )
    cfg["autoHandoffMinIntervalSeconds"] = _coerce_int_value(
        cfg.get(
            "autoHandoffMinIntervalSeconds",
            DEFAULT_CONFIG["autoHandoffMinIntervalSeconds"],
        ),
        int(DEFAULT_CONFIG["autoHandoffMinIntervalSeconds"]),
        min_value=0,
        max_value=MAX_AUTO_HANDOFF_MIN_INTERVAL,
    )
    cfg["autoHandoffMaxChainDepth"] = _coerce_int_value(
        cfg.get("autoHandoffMaxChainDepth", DEFAULT_CONFIG["autoHandoffMaxChainDepth"]),
        int(DEFAULT_CONFIG["autoHandoffMaxChainDepth"]),
        min_value=0,
        max_value=MAX_AUTO_HANDOFF_CHAIN_DEPTH,
    )
    cfg["headlessHandoffMinGenCount"] = _coerce_int_value(
        cfg.get("headlessHandoffMinGenCount", DEFAULT_CONFIG["headlessHandoffMinGenCount"]),
        int(DEFAULT_CONFIG["headlessHandoffMinGenCount"]),
        min_value=MIN_HEADLESS_MIN_GEN_COUNT,
        max_value=MAX_HEADLESS_MIN_GEN_COUNT,
    )
    cfg["headlessHandoffStallSeconds"] = _coerce_int_value(
        cfg.get("headlessHandoffStallSeconds", DEFAULT_CONFIG["headlessHandoffStallSeconds"]),
        int(DEFAULT_CONFIG["headlessHandoffStallSeconds"]),
        min_value=0,
        max_value=MAX_HEADLESS_STALL_SECONDS,
    )
    cfg["afkIdleSeconds"] = _coerce_int_value(
        cfg.get("afkIdleSeconds", DEFAULT_CONFIG["afkIdleSeconds"]),
        int(DEFAULT_CONFIG["afkIdleSeconds"]),
        min_value=MIN_AFK_IDLE_SECONDS,
        max_value=MAX_AFK_IDLE_SECONDS,
    )
    lang_raw = cfg.get("language", "auto")
    lang_norm = lang_raw.strip().lower() if isinstance(lang_raw, str) else ""
    if lang_norm in ("zh-cn", "cn") or lang_norm.startswith("zh-"):
        lang_norm = "zh"
    elif lang_norm in ("en-us",) or lang_norm.startswith("en-"):
        lang_norm = "en"
    cfg["language"] = lang_norm if lang_norm in _VALID_LANGUAGES else "auto"
    cmd_text = cfg.get("commandText", DEFAULT_CONFIG["commandText"])
    if not _is_valid_command_text(cmd_text):
        cfg["commandText"] = DEFAULT_CONFIG["commandText"]
    if not isinstance(cfg.get("thresholdsByModel"), dict):
        cfg["thresholdsByModel"] = {}

    sources = {
        "pluginBundled": [str(f) for f in bundled_files],
        "workspace": {
            "path": str(ws_file) if ws_file is not None else None,
            "loaded": bool(ws_file is not None and ws_file.is_file()),
        },
        "pluginData": {
            "path": str(plugin_data_file) if plugin_data_file is not None else None,
            "loaded": bool(plugin_data_file is not None and plugin_data_file.is_file()),
        },
        "userGlobal": {
            "path": str(ufile),
            "loaded": ufile.is_file(),
        },
        "envOverrides": active_env_keys,
    }
    return cfg, sources


def load_config(
    plugin_root: Optional[Path] = None,
    workspace_dir: Optional[Path] = None,
    user_cfg_file: Optional[Path] = None,
) -> Dict[str, Any]:
    cfg, _sources = _load_config_with_sources(
        plugin_root=plugin_root,
        workspace_dir=workspace_dir,
        user_cfg_file=user_cfg_file,
    )
    return cfg


def collect_lower_layer_model_keys(cwd: Optional[Any] = None) -> List[str]:
    """Return effective per-model keys from bundled + workspace + pluginData layers."""
    roots: List[Path] = []
    default_root = Path(__file__).resolve().parent.parent
    env_root = os.environ.get("PLUGIN_ROOT", "").strip()
    if env_root:
        roots.append(Path(env_root).expanduser())
    try:
        if all(r.resolve() != default_root.resolve() for r in roots):
            roots.append(default_root)
    except OSError:
        if default_root not in roots:
            roots.append(default_root)
    config_files: List[Path] = []
    seen: set = set()
    for root in roots:
        f = root / "config.json"
        try:
            key = f.resolve()
        except OSError:
            key = f
        if f.is_file() and key not in seen:
            seen.add(key)
            config_files.append(f)
    if cwd is not None:
        try:
            ws_dir = cwd if isinstance(cwd, Path) else Path(str(cwd))
            ws_file = ws_dir / ".agents" / "auto-compact.json"
            if ws_file.is_file():
                config_files.append(ws_file)
        except Exception:
            pass
    env_data = os.environ.get("PLUGIN_DATA", "").strip()
    if env_data:
        pd_file = Path(env_data) / "config.json"
        if pd_file.is_file():
            config_files.append(pd_file)
    merged: Dict[str, Any] = {}
    for cfg_file in config_files:
        try:
            loaded = json.loads(_read_text_with_retry(cfg_file))
        except Exception:
            continue
        if not isinstance(loaded, dict):
            continue
        tbm = loaded.get("thresholdsByModel")
        if isinstance(tbm, dict):
            merged = _deep_merge_model_overrides(merged, tbm)
    return list(merged.keys())


def resolve_effective_config_for_model(
    cfg: Dict[str, Any],
    model_name: Optional[str],
) -> Dict[str, Any]:
    """Apply longest case-insensitive substring match from `thresholdsByModel`."""
    resolved = dict(cfg)
    if not model_name or not isinstance(cfg.get("thresholdsByModel"), dict):
        return resolved

    target = str(model_name).strip().lower()
    if not target:
        return resolved

    best_len = -1
    best_override: Optional[Dict[str, Any]] = None
    for pattern, override in cfg["thresholdsByModel"].items():
        if not isinstance(pattern, str) or not isinstance(override, dict):
            continue
        pat = pattern.strip().lower()
        if pat and pat in target and len(pat) > best_len:
            best_len = len(pat)
            best_override = override

    if not best_override:
        return resolved

    for raw_k, val in best_override.items():
        k = _LEGACY_KEY_MAP.get(raw_k, raw_k)
        if k not in _RESOLVABLE_MODEL_OVERRIDE_KEYS:
            continue
        if k == "backgroundWaitSeconds":
            try:
                resolved[k] = max(0, min(86400, int(float(val))))
            except (TypeError, ValueError):
                pass
        elif k == "modelSwitchGuard":
            ms_val = str(val).strip().lower()
            if ms_val in _VALID_MODEL_SWITCH_MODES:
                resolved[k] = ms_val
        elif k == "idleColdReadMinutes":
            resolved[k] = _coerce_idle_cold_minutes(val, int(resolved.get(k, 0) or 0))
        elif k == "idleColdReadMode":
            mode_val = str(val).strip().lower()
            if mode_val in _VALID_IDLE_COLD_READ_MODES:
                resolved[k] = mode_val
        elif k in ("cooldownSeconds", "minCallsSinceCompact", "maxAutoCompactions", "waitForFocusSeconds"):
            try:
                resolved[k] = max(0, int(float(val)))
            except (TypeError, ValueError):
                pass
        else:
            resolved[k] = val
    return resolved


# ---------------------------------------------------------------------------
# Path, state, and single-worker lockfile helpers
# ---------------------------------------------------------------------------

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


def _safe_lock_prefix(conversation_id: str) -> str:
    return _SAFE_LOCK_PREFIX_RE.sub("_", str(conversation_id)[:12])


_RMW_LOCK_MAX_AGE = 10.0
_RMW_LOCK_TIMEOUT = 2.0


class _FileLock:
    """Lightweight cross-platform O_EXCL lockfile with stale-lock cleanup."""

    def __init__(
        self,
        target_path: Path,
        *,
        max_age: float = _RMW_LOCK_MAX_AGE,
        timeout: float = _RMW_LOCK_TIMEOUT,
    ) -> None:
        self.target_path = Path(target_path)
        self.lock_path = self.target_path.with_name(f"{self.target_path.name}.lock")
        self.max_age = float(max_age)
        self.timeout = float(timeout)
        self._acquired = False

    def _lock_age(self) -> float:
        try:
            text = self.lock_path.read_text(encoding="utf-8")
            data = json.loads(text)
            if isinstance(data, dict):
                started = data.get("startedAt")
                if isinstance(started, (int, float)) and math.isfinite(float(started)):
                    return time.time() - float(started)
        except Exception:
            pass
        try:
            return time.time() - self.lock_path.stat().st_mtime
        except OSError:
            return self.max_age

    def _try_once(self) -> bool:
        try:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            return False
        token = f"{os.getpid()}-{time.time_ns()}"
        payload = json.dumps({"pid": os.getpid(), "startedAt": time.time(), "token": token}).encode("utf-8")
        for _attempt in range(2):
            try:
                fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                if self._lock_age() < self.max_age:
                    return False
                try:
                    self.lock_path.unlink(missing_ok=True)
                except OSError:
                    return False
                continue
            except OSError:
                return False
            try:
                os.write(fd, payload)
            except OSError:
                pass
            finally:
                try:
                    os.close(fd)
                except OSError:
                    pass
            self._token = token
            return True
        return False

    def acquire(self) -> bool:
        deadline = time.monotonic() + self.timeout
        while True:
            if self._try_once():
                self._acquired = True
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.01)

    def release(self) -> None:
        if not self._acquired:
            return
        self._acquired = False
        token = getattr(self, "_token", None)
        try:
            if token is not None:
                try:
                    data = json.loads(self.lock_path.read_text(encoding="utf-8"))
                    if isinstance(data, dict) and data.get("token") != token:
                        return
                except OSError:
                    return
                except Exception:
                    pass
            self.lock_path.unlink(missing_ok=True)
        except OSError:
            pass

    def __enter__(self) -> "_FileLock":
        self.acquire()
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> bool:
        self.release()
        return False


def _locked_file(target_path: Path) -> _FileLock:
    return _FileLock(target_path)


def worker_lock_path(state_path: Path, conversation_id: str) -> Path:
    prefix = _safe_lock_prefix(conversation_id)
    return state_path.parent / f".auto_compact_worker_{prefix}.lock"


def _account_switch_claim_prefix(conversation_id: str) -> str:
    return _SAFE_LOCK_PREFIX_RE.sub("_", str(conversation_id or "")[:16]) or "conv"


def _shared_claim_dir(state_path: Path, app_data_dir: Path, conversation_id: str) -> Path:
    if state_path.name == ".auto_compact_state.json" and state_path.parent.name == "scratch":
        return state_path.parent
    return Path(app_data_dir) / ".agy_claims"


def _account_switch_claim_path(
    state_path: Path,
    conversation_id: str,
    switch_ts: float,
    claim_dir: Optional[Path] = None,
) -> Path:
    base = Path(claim_dir) if claim_dir is not None else state_path.parent
    return base / f".agy_account_switch_{_account_switch_claim_prefix(conversation_id)}_{int(switch_ts)}.claim"


def _prune_stale_claims(
    claim_dir: Path,
    glob_pattern: str,
    now_ts: float,
    keep_path: Optional[Path] = None,
) -> None:
    try:
        cutoff = float(now_ts) - 86400.0
        for old_claim in Path(claim_dir).glob(glob_pattern):
            try:
                if keep_path is not None and old_claim == keep_path:
                    continue
                if old_claim.stat().st_mtime < cutoff:
                    old_claim.unlink()
            except OSError:
                pass
    except Exception:
        pass


def _try_claim_account_switch(
    state_path: Path,
    conversation_id: str,
    switch_ts: float,
    owner: str,
    meta: Dict[str, Any],
    now_ts: float,
    *,
    claim_dir: Optional[Path] = None,
) -> bool:
    path = _account_switch_claim_path(state_path, conversation_id, switch_ts, claim_dir=claim_dir)
    payload = json.dumps(
        {
            "owner": owner,
            "switchTs": float(switch_ts),
            "claimedAt": float(now_ts),
            **meta,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    claimed = False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    _prune_stale_claims(path.parent, ".agy_account_switch_*.claim", now_ts, keep_path=path)
    try:
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        claimed = False
    except OSError:
        claimed = True
    else:
        try:
            os.write(fd, payload)
            claimed = True
        except OSError:
            claimed = True
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        finally:
            os.close(fd)
    return claimed


def _idle_cold_claim_path(
    state_path: Path,
    conversation_id: str,
    last_call_ts: float,
    claim_dir: Optional[Path] = None,
) -> Path:
    base = Path(claim_dir) if claim_dir is not None else state_path.parent
    return base / f".agy_idle_cold_{_account_switch_claim_prefix(conversation_id)}_{int(last_call_ts)}.claim"


def _try_claim_idle_cold(
    state_path: Path,
    conversation_id: str,
    last_call_ts: float,
    owner: str,
    meta: Dict[str, Any],
    now_ts: float,
    *,
    claim_dir: Optional[Path] = None,
) -> bool:
    path = _idle_cold_claim_path(state_path, conversation_id, last_call_ts, claim_dir=claim_dir)
    payload = json.dumps(
        {
            "owner": owner,
            "ts": float(last_call_ts),
            "claimedAt": float(now_ts),
            **meta,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    claimed = False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    _prune_stale_claims(path.parent, ".agy_idle_cold_*.claim", now_ts, keep_path=path)
    try:
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        claimed = False
    except OSError:
        claimed = True
    else:
        try:
            os.write(fd, payload)
            claimed = True
        except OSError:
            claimed = True
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        finally:
            os.close(fd)
    return claimed


def _handoff_claim_path(
    state_path: Path,
    conversation_id: str,
    compactions: int,
    claim_dir: Optional[Path] = None,
) -> Path:
    base = Path(claim_dir) if claim_dir is not None else state_path.parent
    return base / f".agy_handoff_{_account_switch_claim_prefix(conversation_id)}_{int(compactions)}.claim"


def _try_claim_handoff(
    state_path: Path,
    conversation_id: str,
    compactions: int,
    owner: str,
    meta: Dict[str, Any],
    now_ts: float,
    *,
    claim_dir: Optional[Path] = None,
) -> bool:
    path = _handoff_claim_path(state_path, conversation_id, compactions, claim_dir=claim_dir)
    payload = json.dumps(
        {
            "owner": owner,
            "compactions": int(compactions),
            "claimedAt": float(now_ts),
            **meta,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    claimed = False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    _prune_stale_claims(path.parent, ".agy_handoff_*.claim", now_ts, keep_path=path)
    try:
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        claimed = False
    except OSError:
        claimed = True
    else:
        try:
            os.write(fd, payload)
            claimed = True
        except OSError:
            claimed = True
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        finally:
            os.close(fd)
    return claimed


_TOAST_DEDUP_FILENAME = ".agy_toast_dedup.json"
_TOAST_DEDUP_HANDOFF_COOLDOWN_S = 600.0
_TOAST_DEDUP_GLOBAL_MESSAGE_COOLDOWN_S = 120.0


def toast_dedup_path(app_data_dir: Path) -> Path:
    return Path(app_data_dir) / _TOAST_DEDUP_FILENAME


def _toast_message_key(title: str, body: str) -> str:
    return hashlib.sha256(f"{title}\x00{body}".encode("utf-8", errors="replace")).hexdigest()


def _claim_toast_dedup(
    app_data_dir: Path,
    title: str,
    body: str,
    *,
    conversation_id: str = "",
    handoff: bool = False,
    now: Optional[float] = None,
) -> bool:
    """Return True if a toast should be emitted, recording the claim under a file lock."""
    now_ts = float(now if now is not None else time.time())
    msg_key = _toast_message_key(title, body)
    cid = str(conversation_id or "")
    path = toast_dedup_path(app_data_dir)
    try:
        with _locked_file(path):
            status, data = _read_json_dict_with_status(path)
            state = data if status == "ok" and isinstance(data, dict) else {}
            handoff_raw = state.get("handoff") if isinstance(state.get("handoff"), dict) else {}
            messages_raw = state.get("messages") if isinstance(state.get("messages"), dict) else {}

            handoff_map: Dict[str, float] = {}
            for key, val in handoff_raw.items():
                try:
                    ts = float(val)
                except (TypeError, ValueError, OverflowError):
                    continue
                if math.isfinite(ts) and (now_ts - ts) < _TOAST_DEDUP_HANDOFF_COOLDOWN_S:
                    handoff_map[str(key)] = ts
            messages_map: Dict[str, float] = {}
            for key, val in messages_raw.items():
                try:
                    ts = float(val)
                except (TypeError, ValueError, OverflowError):
                    continue
                if math.isfinite(ts) and (now_ts - ts) < _TOAST_DEDUP_GLOBAL_MESSAGE_COOLDOWN_S:
                    messages_map[str(key)] = ts

            if handoff and cid and cid in handoff_map:
                return False
            if msg_key in messages_map:
                return False
            if handoff and cid:
                handoff_map[cid] = now_ts
            messages_map[msg_key] = now_ts
            _atomic_write_json(path, {"handoff": handoff_map, "messages": messages_map})
        return True
    except Exception:
        return True


def send_toast_with_dedup(
    app_data_dir: Optional[Path],
    title: str,
    body: str,
    *,
    conversation_id: str = "",
    handoff: bool = False,
    dry_run: bool = False,
    now: Optional[float] = None,
    toast_sender: Optional[Callable[[str, str], bool]] = None,
) -> bool:
    """Send a desktop toast with shared cross-plugin dedup; suppressed during dryRun."""
    if dry_run:
        return False
    if app_data_dir is not None:
        try:
            if not _claim_toast_dedup(
                Path(app_data_dir),
                title,
                body,
                conversation_id=conversation_id,
                handoff=handoff,
                now=now,
            ):
                return False
        except Exception:
            pass
    sender = toast_sender if toast_sender is not None else send_desktop_toast
    try:
        return bool(sender(title, body))
    except Exception:
        return False


def _send_critical_toast(
    app_data_dir: Optional[Path],
    conversation_id: str,
    notice_type: str,
    info: Dict[str, Any],
    lang: str,
    *,
    toast_fn: Optional[Callable[[str, str], bool]] = None,
    dry_run: bool = False,
    now: Optional[float] = None,
) -> bool:
    """Emit an OS desktop toast only for critical handoff events, via shared dedup."""
    if dry_run or notice_type not in CRITICAL_TOAST_TYPES:
        return False
    t_title, t_body = _build_toast_message(notice_type, info, lang)
    sender = toast_fn
    if sender is None:
        def sender(t: str, b: str) -> bool:
            return send_desktop_toast(t, b, locale=lang)
    return send_toast_with_dedup(
        app_data_dir,
        t_title,
        t_body,
        conversation_id=conversation_id,
        handoff=True,
        dry_run=dry_run,
        now=now,
        toast_sender=sender,
    )


def queue_file_path(app_data_dir: Path) -> Path:
    custom = os.environ.get("AUTO_COMPACT_QUEUE_PATH")
    if custom and custom.strip():
        return Path(custom.strip()).expanduser()
    return app_data_dir / ".auto_compact_queue.json"


def bg_watcher_lock_path(queue_path: Path) -> Path:
    return queue_path.parent / ".auto_compact_bg_watcher.lock"


def is_pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k32.OpenProcess.restype = wintypes.HANDLE
            k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            k32.GetExitCodeProcess.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            ERROR_ACCESS_DENIED = 5

            hproc = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not hproc:
                return ctypes.get_last_error() == ERROR_ACCESS_DENIED
            try:
                exit_code = wintypes.DWORD(0)
                if k32.GetExitCodeProcess(hproc, ctypes.byref(exit_code)):
                    return exit_code.value == STILL_ACTIVE
                return False
            finally:
                k32.CloseHandle(hproc)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def is_lock_file_active(
    lock_path: Path,
    max_age_seconds: float,
    *,
    now: Optional[float] = None,
    pid_checker: Optional[Callable[[int], bool]] = None,
) -> bool:
    if not lock_path.is_file():
        return False
    now_ts = float(now if now is not None else time.time())
    checker = pid_checker if pid_checker is not None else is_pid_alive
    try:
        data = json.loads(lock_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return False
        pid = data.get("pid")
        started_at = float(data.get("startedAt", 0.0))
        if not isinstance(pid, int) or pid <= 0:
            return False
        age = now_ts - started_at
        if age >= max_age_seconds:
            return False
        return bool(checker(pid))
    except Exception:
        return False


def is_worker_lock_active(
    state_path: Path,
    conversation_id: str,
    max_age_seconds: float,
    *,
    now: Optional[float] = None,
    pid_checker: Optional[Callable[[int], bool]] = None,
) -> bool:
    lock_path = worker_lock_path(state_path, conversation_id)
    return is_lock_file_active(
        lock_path,
        max_age_seconds,
        now=now,
        pid_checker=pid_checker,
    )


def _atomic_write_json(path: Path, data: Any, *, raise_on_error: bool = False) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    replace_delays = (0.01, 0.02, 0.03, 0.04, 0.05)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        for attempt in range(len(replace_delays) + 1):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt >= len(replace_delays):
                    raise
                time.sleep(replace_delays[attempt])
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        if raise_on_error:
            raise


def _unlink_with_retry(path: Path, *, attempts: int = 6, delay: float = 0.02) -> None:
    """Unlink a file with a short retry loop for transient Windows sharing errors."""
    last_err: Optional[BaseException] = None
    for attempt in range(max(1, attempts)):
        try:
            path.unlink(missing_ok=True)
            return
        except PermissionError as exc:
            last_err = exc
            if attempt + 1 < max(1, attempts):
                time.sleep(delay * (attempt + 1))
    if last_err is not None:
        raise last_err


def _read_text_with_retry(path: Path, *, attempts: int = 4, delay: float = 0.015) -> str:
    last_err: Optional[BaseException] = None
    for attempt in range(max(1, attempts)):
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise
        except (PermissionError, OSError) as exc:
            last_err = exc
            if attempt + 1 < max(1, attempts):
                time.sleep(delay)
    if last_err is not None:
        raise last_err
    raise FileNotFoundError(str(path))


def _read_json_dict_with_status(path: Path) -> Tuple[str, Any]:
    """Return (status, data) where status is ok|missing|io_error|parse_error."""
    try:
        text = _read_text_with_retry(path)
    except FileNotFoundError:
        return "missing", None
    except OSError:
        return "io_error", None
    try:
        data = json.loads(text)
    except Exception:
        return "parse_error", None
    if not isinstance(data, dict):
        return "parse_error", None
    return "ok", data


def _prune_state_dict(state: Dict[str, Any], max_entries: int = 500) -> Dict[str, Any]:
    if not isinstance(state, dict) or len(state) <= max_entries:
        return state

    def _recency(conv: Any) -> float:
        if not isinstance(conv, dict):
            return 0.0
        best = 0.0
        for key in (
            "lastOutcomeAt",
            "lastAttemptAt",
            "lastTriggerAttemptAt",
            "queuedAt",
            "lastNotifiedAt",
        ):
            try:
                val = float(conv.get(key, 0.0) or 0.0)
            except (TypeError, ValueError, OverflowError):
                continue
            if math.isfinite(val) and val > best:
                best = val
        return best

    ranked = sorted(state.items(), key=lambda kv: _recency(kv[1]), reverse=True)[:max_entries]
    return dict(ranked)


def load_state(path: Path) -> Dict[str, Any]:
    status, data = _read_json_dict_with_status(path)
    return data if status == "ok" and isinstance(data, dict) else {}


def save_state(path: Path, state: Dict[str, Any], *, raise_on_error: bool = False) -> None:
    if (
        path.name in ("auto_compact_state.json", ".auto_compact_state.json")
        and isinstance(state, dict)
        and len(state) > 500
    ):
        state = _prune_state_dict(state, 500)
    _atomic_write_json(path, state, raise_on_error=raise_on_error)


def load_queue(path: Path) -> Dict[str, Any]:
    status, data = _read_json_dict_with_status(path)
    return data if status == "ok" and isinstance(data, dict) else {}


def save_queue(path: Path, data: Dict[str, Any]) -> None:
    _atomic_write_json(path, data)


def enqueue_background_job(
    queue_path: Path,
    job: Dict[str, Any],
    expires_at: float,
    *,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    cid = str(job["conversationId"])
    now_ts = float(now if now is not None else time.time())
    entry = dict(job)
    entry["enqueuedAt"] = now_ts
    entry["expiresAt"] = float(expires_at)
    with _locked_file(queue_path):
        status, q = _read_json_dict_with_status(queue_path)
        if status == "io_error":
            return entry
        if status != "ok" or not isinstance(q, dict):
            q = {}
        q[cid] = entry
        save_queue(queue_path, q)
    return entry


def remove_from_queue(queue_path: Path, cid: str) -> bool:
    if not cid:
        return False
    with _locked_file(queue_path):
        status, q = _read_json_dict_with_status(queue_path)
        if status != "ok" or not isinstance(q, dict):
            return False
        if cid not in q:
            return False
        del q[cid]
        save_queue(queue_path, q)
        return True


def update_queue_job_soft_reason(queue_path: Path, cid: str, reason: str) -> bool:
    if not cid or not reason:
        return False
    with _locked_file(queue_path):
        status, q = _read_json_dict_with_status(queue_path)
        if status != "ok" or not isinstance(q, dict):
            return False
        job = q.get(cid)
        if not isinstance(job, dict):
            return False
        if job.get("lastSoftReason") == reason:
            return False
        job["lastSoftReason"] = reason
        save_queue(queue_path, q)
        return True


def clear_queue(queue_path: Path) -> int:
    with _locked_file(queue_path):
        status, q = _read_json_dict_with_status(queue_path)
        if status == "io_error":
            return 0
        removed = len(q) if status == "ok" and isinstance(q, dict) else 0
        _atomic_write_json(queue_path, {}, raise_on_error=True)
        return removed


_HANDOFF_LATCH_RESET_KEYS = (
    "autoHandoffTriggered",
    "autoHandoffTriggeredAt",
    "autoHandoffModeUsed",
    "autoHandoffCompactions",
    "autoHandoffGenCount",
    "autoHandoffTotalInput",
    "autoHandoffResetSeen",
    "handoffLimitReached",
    "bgStallSince",
)


def _handoff_state_files(app_data_dir: Path) -> List[Path]:
    app_dir = Path(app_data_dir)
    candidates: List[Path] = []
    brain_dir = app_dir / "brain"
    if brain_dir.is_dir():
        try:
            candidates.extend(sorted(brain_dir.glob("*/scratch/.auto_compact_state.json")))
        except OSError:
            pass
    for fallback in (
        app_dir / ".auto_compact_state.json",
        app_dir / "auto_compact_state.json",
    ):
        if fallback.is_file():
            candidates.append(fallback)
    unique: List[Path] = []
    seen: set = set()
    for path in candidates:
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        unique.append(path)
    return unique


def reset_handoff_latch(
    app_data_dir: Path,
    conversation_id_or_prefix: str,
) -> Dict[str, Any]:
    query = str(conversation_id_or_prefix or "").strip()
    if not query:
        return {"status": "not_found", "matched": [], "reason": "invalid_argument"}
    app_dir = Path(app_data_dir)
    matched: List[str] = []
    state_files: List[str] = []
    removed_claims: List[str] = []
    for st_path in _handoff_state_files(app_dir):
        with _locked_file(st_path):
            all_state = load_state(st_path)
            if not isinstance(all_state, dict) or not all_state:
                continue
            changed = False
            for cid in list(all_state.keys()):
                if not isinstance(cid, str):
                    continue
                if not (cid == query or cid.startswith(query)):
                    continue
                conv = all_state.get(cid)
                if not isinstance(conv, dict):
                    continue
                cleared_any = False
                for key in _HANDOFF_LATCH_RESET_KEYS:
                    if key in conv:
                        conv.pop(key, None)
                        cleared_any = True
                if cleared_any:
                    changed = True
                if cid not in matched:
                    matched.append(cid)
                if str(st_path) not in state_files:
                    state_files.append(str(st_path))
                claim_prefix = _account_switch_claim_prefix(cid)
                claim_dirs = [st_path.parent, app_dir / ".agy_claims", app_dir]
                seen_dirs: set = set()
                for cdir in claim_dirs:
                    cdir_key = str(cdir)
                    if cdir_key in seen_dirs:
                        continue
                    seen_dirs.add(cdir_key)
                    try:
                        for claim in cdir.glob(f".agy_handoff_{claim_prefix}_*.claim"):
                            try:
                                claim.unlink(missing_ok=True)
                                removed_claims.append(str(claim))
                            except OSError:
                                pass
                    except OSError:
                        pass
            if changed:
                save_state(st_path, all_state)
    if not matched:
        return {"status": "not_found", "matched": [], "query": query}
    return {
        "status": "reset",
        "matched": matched,
        "stateFiles": state_files,
        "removedClaims": removed_claims,
        "clearedKeys": list(_HANDOFF_LATCH_RESET_KEYS),
    }


def handoff_budget_file_path(app_data_dir: Path) -> Path:
    return Path(app_data_dir) / _HANDOFF_BUDGET_FILENAME


def _resolve_project_key(payload: Dict[str, Any]) -> str:
    ws_dir = resolve_workspace_dir(payload)
    if ws_dir is not None:
        raw = ws_dir.name.strip().lower()
        cleaned = re.sub(r"[^a-z0-9._-]+", "-", raw).strip("-")
        if cleaned:
            return cleaned[:64]
    pid = payload.get("projectId")
    if isinstance(pid, str) and pid.strip():
        cleaned = re.sub(r"[^a-z0-9._-]+", "-", pid.strip().lower()).strip("-")
        if cleaned:
            return cleaned[:64]
    return "default"


def _extract_handoff_depth_from_payload(payload: Dict[str, Any]) -> int:
    max_depth = 0
    candidates: List[str] = []
    last_input = payload.get("lastUserInput")
    if isinstance(last_input, str) and last_input:
        candidates.append(last_input)
    tags = payload.get("tags")
    if isinstance(tags, list):
        for tag in tags:
            if isinstance(tag, str) and tag:
                candidates.append(tag)
    for text in candidates:
        for m in _HANDOFF_DEPTH_TAG_RE.finditer(text):
            try:
                val = int(m.group(1))
                if 0 <= val <= 99:
                    max_depth = max(max_depth, val)
            except ValueError:
                pass
    return max_depth


def _load_pruned_handoff_budget(budget_path: Path, now_ts: float) -> Dict[str, Any]:
    raw_events: List[Dict[str, Any]] = []
    raw_chains: Dict[str, Any] = {}
    try:
        if budget_path.is_file():
            loaded = json.loads(budget_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                if isinstance(loaded.get("events"), list):
                    raw_events = [e for e in loaded["events"] if isinstance(e, dict)]
                if isinstance(loaded.get("chains"), dict):
                    raw_chains = dict(loaded["chains"])
    except Exception:
        raw_events = []
        raw_chains = {}

    pruned_events: List[Dict[str, Any]] = []
    for ev in raw_events:
        try:
            ev_ts = float(ev.get("ts", 0.0))
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(ev_ts) or ev_ts <= 0:
            continue
        if now_ts - ev_ts <= _HANDOFF_BUDGET_WINDOW_DAY:
            pruned_events.append(ev)

    pruned_chains: Dict[str, Dict[str, Any]] = {}
    for pk, entry in raw_chains.items():
        if not isinstance(pk, str) or not isinstance(entry, dict):
            continue
        try:
            last_ts = float(entry.get("lastTs", 0.0))
            depth = int(entry.get("depth", 0))
        except (TypeError, ValueError, OverflowError):
            continue
        if depth > 0 and last_ts > 0 and (now_ts - last_ts) < _HANDOFF_CHAIN_RESET_SEC:
            pruned_chains[pk] = {
                "depth": depth,
                "lastTs": last_ts,
                "lastCidPrefix": str(entry.get("lastCidPrefix", ""))[:12],
            }

    return {"events": pruned_events, "chains": pruned_chains}


def _evaluate_handoff_budget(
    data: Dict[str, Any],
    cfg: Dict[str, Any],
    project_key: str,
    now_ts: float,
    parsed_depth: int = 0,
) -> Tuple[bool, str, Dict[str, Any]]:
    events = data.get("events") or []
    chains = data.get("chains") or {}

    last_ts = 0.0
    count_hour = 0
    for ev in events:
        try:
            ev_ts = float(ev.get("ts", 0.0))
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(ev_ts):
            continue
        if ev_ts > last_ts:
            last_ts = ev_ts
        if (now_ts - ev_ts) < _HANDOFF_BUDGET_WINDOW_HOUR:
            count_hour += 1
    count_day = len(events)

    chain_entry = chains.get(project_key) if isinstance(chains, dict) else None
    ledger_depth = int(chain_entry.get("depth", 0)) if isinstance(chain_entry, dict) else 0
    current_depth = max(ledger_depth, max(0, int(parsed_depth)))

    min_interval = max(
        0,
        int(
            float(
                cfg.get(
                    "autoHandoffMinIntervalSeconds",
                    DEFAULT_CONFIG["autoHandoffMinIntervalSeconds"],
                )
                or 0
            )
        ),
    )
    max_hour = max(
        0,
        int(float(cfg.get("autoHandoffMaxPerHour", DEFAULT_CONFIG["autoHandoffMaxPerHour"]) or 0)),
    )
    max_day = max(
        0,
        int(float(cfg.get("autoHandoffMaxPerDay", DEFAULT_CONFIG["autoHandoffMaxPerDay"]) or 0)),
    )
    max_depth = max(
        0,
        int(
            float(
                cfg.get("autoHandoffMaxChainDepth", DEFAULT_CONFIG["autoHandoffMaxChainDepth"])
                or 0
            )
        ),
    )

    meta = {
        "eventsLastHour": count_hour,
        "eventsLastDay": count_day,
        "lastHandoffAt": last_ts if last_ts > 0 else None,
        "currentDepth": current_depth,
        "nextDepth": current_depth + 1,
        "projectKey": project_key,
    }

    if min_interval > 0 and last_ts > 0 and (now_ts - last_ts) < float(min_interval):
        return False, "min_interval", meta
    if max_hour > 0 and count_hour >= max_hour:
        return False, "hourly_limit", meta
    if max_day > 0 and count_day >= max_day:
        return False, "daily_limit", meta
    if max_depth > 0 and current_depth >= max_depth:
        return False, "chain_depth_limit", meta
    return True, "", meta


def read_auto_handoff_budget_status(
    app_data_dir: Path,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    now_ts = float(now if now is not None else time.time())
    bpath = handoff_budget_file_path(app_data_dir)
    data = _load_pruned_handoff_budget(bpath, now_ts)
    events = data["events"]
    chains = data["chains"]
    last_ts = max((float(e.get("ts", 0.0)) for e in events), default=0.0)
    count_hour = sum(
        1 for e in events if (now_ts - float(e.get("ts", 0.0))) < _HANDOFF_BUDGET_WINDOW_HOUR
    )
    return {
        "budgetPath": str(bpath),
        "eventsLastHour": count_hour,
        "eventsLastDay": len(events),
        "lastHandoffAt": last_ts if last_ts > 0 else None,
        "activeChains": {pk: int(entry.get("depth", 0)) for pk, entry in chains.items()},
    }


_HISTORY_FILENAME = ".auto_compact_history.json"
_HISTORY_MAX_ENTRIES = 20


def _history_file_path(app_dir: Path) -> Path:
    return Path(app_dir) / _HISTORY_FILENAME


def load_history(app_dir: Path) -> List[Dict[str, Any]]:
    """Load the newest-first telemetry history list; strictly read-only and fail-silent."""
    path = _history_file_path(app_dir)
    try:
        text = _read_text_with_retry(path)
        data = json.loads(text)
        if isinstance(data, dict):
            data = data.get("events")
        if not isinstance(data, list):
            return []
        return [item for item in data if isinstance(item, dict)]
    except Exception:
        return []


def summarize_history(events: List[Dict[str, Any]]) -> Dict[str, int]:
    summary = {
        "totalEvents": 0,
        "autoCompacts": 0,
        "queued": 0,
        "coldReadsGuarded": 0,
        "handoffs": 0,
    }
    if not isinstance(events, list):
        return summary
    for event in events:
        if not isinstance(event, dict):
            continue
        summary["totalEvents"] += 1
        action = str(event.get("action", ""))
        if action == "auto_compact":
            summary["autoCompacts"] += 1
        elif action == "queued":
            summary["queued"] += 1
        elif action in (
            "switch_blocked",
            "switch_advised",
            "model_switch_blocked",
            "model_switch_advised",
            "idle_blocked",
            "idle_advised",
        ):
            summary["coldReadsGuarded"] += 1
        elif action in ("handoff_limit", "auto_handoff"):
            summary["handoffs"] += 1
    return summary


def _record_history_event(app_dir: Path, event: Dict[str, Any], max_entries: int = 20) -> None:
    """Append one sanitized telemetry event (newest-first, bounded list, fail-silent)."""
    if not isinstance(event, dict):
        return
    try:
        raw_ts = event.get("ts", time.time())
        ts = float(raw_ts) if raw_ts is not None else time.time()
        if not math.isfinite(ts):
            ts = time.time()
        raw_pct = event.get("pct", 0.0)
        try:
            pct = round(float(raw_pct), 1) if raw_pct is not None else 0.0
            if not math.isfinite(pct):
                pct = 0.0
        except (TypeError, ValueError, OverflowError):
            pct = 0.0
        try:
            total_input = int(event.get("totalInput", 0) or 0)
        except (TypeError, ValueError, OverflowError):
            total_input = 0
        try:
            ctx_cap = int(event.get("ctxCap", DEFAULT_CTX_CAP) or DEFAULT_CTX_CAP)
        except (TypeError, ValueError, OverflowError):
            ctx_cap = DEFAULT_CTX_CAP
        raw_hit = event.get("cacheHitPct")
        cache_hit: Optional[float]
        try:
            cache_hit = round(float(raw_hit), 1) if raw_hit is not None else None
            if cache_hit is not None and not math.isfinite(cache_hit):
                cache_hit = None
        except (TypeError, ValueError, OverflowError):
            cache_hit = None
        clean = {
            "ts": ts,
            "cidPrefix": str(event.get("cidPrefix", ""))[:12],
            "action": str(event.get("action", ""))[:40],
            "tier": str(event.get("tier", ""))[:20],
            "pct": pct,
            "totalInput": total_input,
            "ctxCap": ctx_cap,
            "cacheHitPct": cache_hit,
        }
        path = _history_file_path(app_dir)
        limit = max(1, int(max_entries))
        with _locked_file(path):
            existing = load_history(app_dir)
            updated = [clean] + [e for e in existing if isinstance(e, dict)]
            _atomic_write_json(path, updated[:limit])
    except Exception:
        return


# ---------------------------------------------------------------------------
# Read-only SQLite queries
# ---------------------------------------------------------------------------

def _open_readonly_sqlite(
    db_path: Path,
    *,
    timeout: float = 0.5,
) -> Optional["sqlite3.Connection"]:
    if not db_path.is_file():
        return None
    import sqlite3
    from urllib.parse import quote

    quoted = quote(db_path.resolve().as_posix(), safe="/:")
    for suffix in ("?mode=ro", "?mode=ro&immutable=1"):
        conn = None
        try:
            conn = sqlite3.connect(f"file:{quoted}{suffix}", uri=True, timeout=timeout)
            # Touch the schema (not just the server) so locked or non-SQLite files fall through
            conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
            return conn
        except Exception:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            continue
    return None


def read_summary_info(app_data_dir: Path, conversation_id: str) -> Dict[str, Any]:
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


def _read_conversation_titles(app_data_dir: Path, conversation_ids: List[str]) -> Dict[str, str]:
    ids = [str(cid) for cid in conversation_ids if cid]
    if not ids:
        return {}
    conn = _open_readonly_sqlite(app_data_dir / "conversation_summaries.db")
    if conn is None:
        return {}
    titles: Dict[str, str] = {}
    try:
        placeholders = ",".join("?" for _ in ids)
        rows = conn.execute(
            f"SELECT conversation_id, title FROM conversation_summaries WHERE conversation_id IN ({placeholders})",
            tuple(ids),
        ).fetchall()
        for row in rows:
            if row and row[0]:
                title = str(row[1] or "").strip()
                if title:
                    titles[str(row[0])] = title
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return titles


def _usage_tokens_from_proto(blob: Any) -> Tuple[int, int]:
    if not isinstance(blob, (bytes, bytearray)):
        return 0, 0
    items = decode_protobuf(bytes(blob))
    if not items:
        return 0, 0
    umap = {f: v for f, wt, v in items if wt == 0}
    try:
        return int(umap.get(2, 0)), int(umap.get(5, 0))
    except (TypeError, ValueError, OverflowError):
        return 0, 0


def _step_metadata_usage_calls(meta_blob: Any) -> int:
    """Return 1 when step metadata carries positive LLM usage (fields 9, 4, or 1->4)."""
    if not isinstance(meta_blob, (bytes, bytearray)):
        return 0
    top = decode_protobuf(bytes(meta_blob))
    if not top:
        return 0
    candidates: List[bytes] = []
    for field_num in (9, 4):
        for val in _get_fields(top, field_num):
            if isinstance(val, (bytes, bytearray)):
                candidates.append(bytes(val))
    for f1_val in _get_fields(top, 1):
        if isinstance(f1_val, (bytes, bytearray)):
            f1_items = decode_protobuf(bytes(f1_val))
            for f4_val in _get_fields(f1_items, 4):
                if isinstance(f4_val, (bytes, bytearray)):
                    candidates.append(bytes(f4_val))
    for blob in candidates:
        uncached, cached = _usage_tokens_from_proto(blob)
        if uncached + cached > 0:
            return 1
    return 0


def _parse_proto_timestamp(blob: bytes) -> Optional[float]:
    items = decode_protobuf(blob)
    if not items:
        return None
    fields = {f: v for f, wt, v in items if wt == 0}
    sec = fields.get(1)
    if not isinstance(sec, int) or sec < 946_684_800 or sec > 4_102_444_800:
        return None
    nanos = fields.get(2, 0)
    if not isinstance(nanos, int) or nanos < 0 or nanos >= 1_000_000_000:
        return None
    return round(float(sec) + (nanos / 1_000_000_000.0), 6)


def _extract_step_llm_call_ts(meta_blob: bytes) -> Optional[float]:
    """Return completion/start epoch timestamp if step metadata represents a real LLM call."""
    top = decode_protobuf(meta_blob)
    if not top:
        return None
    if _step_metadata_usage_calls(meta_blob) <= 0:
        return None

    for field_num in (7, 8, 6, 32, 1):
        vals = _get_fields(top, field_num)
        if vals and isinstance(vals[0], (bytes, bytearray)):
            ts = _parse_proto_timestamp(bytes(vals[0]))
            if ts is not None:
                return ts
    return None


def language_server_log_path() -> Path:
    custom = os.environ.get("AUTO_COMPACT_LS_LOG_PATH")
    if custom and custom.strip():
        return Path(custom.strip()).expanduser()
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        base = Path(appdata) if appdata else (Path.home() / "AppData" / "Roaming")
        return base / "Antigravity" / "logs" / "language_server.log"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Antigravity" / "logs" / "language_server.log"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else (Path.home() / ".config")
    return base / "Antigravity" / "logs" / "language_server.log"


_ACCOUNT_SWITCH_CACHE_TTL_S = 259_200.0
_ACCOUNT_SWITCH_CACHE_TTL = _ACCOUNT_SWITCH_CACHE_TTL_S
_ACCOUNT_SWITCH_CACHE_FUTURE_SKEW = 86_400.0
_ACCOUNT_SWITCH_YEAR_FUTURE_SKEW = 300.0
_ACCOUNT_SWITCH_LOG_HEADER_BYTES = 256
_ACCOUNT_SWITCH_APPEND_SCAN_MAX_BYTES = 1_048_576


def _log_header_hash(target: Path) -> Optional[str]:
    """SHA-256 hex of the first 256 bytes of the log, used as a rotation fingerprint."""
    try:
        with target.open("rb") as fh:
            header = fh.read(_ACCOUNT_SWITCH_LOG_HEADER_BYTES)
    except OSError:
        return None
    return hashlib.sha256(header).hexdigest()


def _read_cache_raw(cache_path: Optional[Path]) -> Optional[Dict[str, Any]]:
    if cache_path is None:
        return None
    try:
        text = _read_text_with_retry(cache_path)
        data = json.loads(text)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _read_cached_account_switch_from_raw(
    data: Optional[Dict[str, Any]],
    ref_ts: float,
) -> Optional[Dict[str, Any]]:
    if not isinstance(data, dict):
        return None
    try:
        cached_ts = float(data.get("timestamp"))
        if not math.isfinite(cached_ts):
            return None
        if (
            cached_ts <= ref_ts + _ACCOUNT_SWITCH_CACHE_FUTURE_SKEW
            and (ref_ts - cached_ts) <= _ACCOUNT_SWITCH_CACHE_TTL
        ):
            return {
                "timestamp": round(cached_ts, 6),
                "attempt": int(data.get("attempt", 0) or 0),
                "logPath": str(data.get("logPath", "")),
                "fromCache": True,
            }
    except Exception:
        return None
    return None


def _read_cached_account_switch(
    cache_path: Optional[Path],
    ref_ts: float,
) -> Optional[Dict[str, Any]]:
    return _read_cached_account_switch_from_raw(_read_cache_raw(cache_path), ref_ts)


def _cache_stat_matches(
    raw: Optional[Dict[str, Any]],
    target_str: str,
    file_size: int,
    mtime_ns: int,
) -> bool:
    if not isinstance(raw, dict):
        return False
    try:
        if str(raw.get("logPath", "")) != target_str:
            return False
        if raw.get("logSize") is None or raw.get("logMtimeNs") is None:
            return False
        return int(raw["logSize"]) == file_size and int(raw["logMtimeNs"]) == mtime_ns
    except Exception:
        return False


def _scan_cache_exact(
    raw: Optional[Dict[str, Any]],
    target_str: str,
    file_size: int,
    mtime_ns: int,
    ref_ts: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    try:
        if not _cache_stat_matches(raw, target_str, file_size, mtime_ns):
            return None
        ts = float(raw.get("timestamp"))
        if not math.isfinite(ts):
            return None
        if ref_ts is not None:
            if ts > float(ref_ts) + _ACCOUNT_SWITCH_YEAR_FUTURE_SKEW:
                return None
            if (float(ref_ts) - ts) > _ACCOUNT_SWITCH_CACHE_TTL_S:
                return None
        return {
            "timestamp": round(ts, 6),
            "attempt": int(raw.get("attempt", 0) or 0),
            "logPath": target_str,
            "fromCache": True,
        }
    except Exception:
        return None


def _scan_cache_append_offset(
    raw: Optional[Dict[str, Any]],
    target_str: str,
    file_size: int,
    mtime_ns: int,
    *,
    header_hash: Optional[str] = None,
    ino: Optional[int] = None,
) -> Optional[int]:
    if not isinstance(raw, dict):
        return None
    try:
        if str(raw.get("logPath", "")) != target_str:
            return None
        if raw.get("logSize") is None or raw.get("logMtimeNs") is None:
            return None
        cached_size = int(raw["logSize"])
        cached_mtime_ns = int(raw["logMtimeNs"])
        if cached_size < 0 or file_size <= cached_size:
            return None
        if cached_mtime_ns == mtime_ns:
            return None
        if (file_size - cached_size) > _ACCOUNT_SWITCH_APPEND_SCAN_MAX_BYTES:
            return None
        cached_hash = raw.get("logHeaderHash")
        if not isinstance(cached_hash, str) or not cached_hash:
            return None
        if header_hash is None:
            header_hash = _log_header_hash(Path(target_str))
        if not header_hash or cached_hash != header_hash:
            return None
        cached_ino = raw.get("logIno")
        if cached_ino is not None and ino:
            try:
                cached_ino_i = int(cached_ino)
                if cached_ino_i and cached_ino_i != int(ino):
                    return None
            except (TypeError, ValueError, OverflowError):
                return None
        return cached_size
    except Exception:
        return None


def _reverse_log_segments(file_size: int) -> List[Tuple[int, int]]:
    tail_64 = max(0, file_size - 65_536)
    tail_256 = max(0, file_size - 262_144)
    tail_1m = max(0, file_size - 1_048_576)
    segments: List[Tuple[int, int]] = []
    if tail_64 < file_size:
        segments.append((tail_64, file_size))
    if tail_256 < tail_64:
        segments.append((tail_256, min(file_size, tail_64 + 256)))
    if tail_1m < tail_256:
        segments.append((tail_1m, min(file_size, tail_256 + 256)))
    if not segments and file_size > 0:
        segments.append((0, file_size))
    return segments


def _read_log_segment(target: Path, start: int, end: int) -> str:
    if end <= start:
        return ""
    with target.open("rb") as fh:
        fh.seek(start)
        return fh.read(end - start).decode("utf-8", errors="ignore")


def _parse_auth_match_timestamp(
    match: Any,
    ref_ts: float,
    log_mtime: float,
) -> Optional[Tuple[float, int]]:
    import datetime

    month = int(match.group(1))
    day = int(match.group(2))
    hour = int(match.group(3))
    minute = int(match.group(4))
    second = int(match.group(5))
    frac = match.group(6) or "0"
    micros = int(frac[:6].ljust(6, "0"))
    attempt = int(match.group(7))

    upper_bound = min(
        float(ref_ts) + _ACCOUNT_SWITCH_YEAR_FUTURE_SKEW,
        float(log_mtime) + _ACCOUNT_SWITCH_YEAR_FUTURE_SKEW,
    )
    ref_year = datetime.datetime.fromtimestamp(float(ref_ts)).year
    best_ts: Optional[float] = None
    best_dist: Optional[float] = None
    for cand_year in (ref_year, ref_year - 1):
        try:
            base = datetime.datetime(cand_year, month, day, hour, minute, second, micros)
        except ValueError:
            continue
        seen: set = set()
        for fold in (0, 1):
            try:
                cand_dt = base.replace(fold=fold)
                cand_ts = round(cand_dt.timestamp(), 6)
            except (ValueError, OverflowError, OSError):
                continue
            if cand_ts in seen:
                continue
            seen.add(cand_ts)
            if cand_ts > upper_bound + 1e-6:
                continue
            dist = abs(cand_ts - float(log_mtime))
            if (
                best_ts is None
                or best_dist is None
                or dist < best_dist - 1e-9
                or (abs(dist - best_dist) <= 1e-9 and cand_ts < best_ts)
            ):
                best_ts = cand_ts
                best_dist = dist
    if best_ts is None:
        return None
    return round(best_ts, 6), attempt


def detect_latest_account_switch(
    log_path: Optional[Path] = None,
    *,
    now: Optional[float] = None,
    cache_path: Optional[Path] = None,
    write_cache: bool = True,
    read_only: bool = False,
) -> Optional[Dict[str, Any]]:
    """Tail-read language_server.log for the most recent `[auth-login] ... done` event.

    Reads only non-sensitive auth-login lifecycle timestamps (zero credentials/PII).
    """
    if read_only:
        write_cache = False
    if cache_path is not None:
        effective_cache: Optional[Path] = Path(cache_path)
    elif log_path is None:
        effective_cache = Path.home() / ".gemini" / "antigravity" / ".agy_last_account_switch.json"
    else:
        effective_cache = None

    target = log_path if log_path is not None else language_server_log_path()
    now_ts = float(now if now is not None else time.time())
    if not target or not target.is_file():
        return _read_cached_account_switch(effective_cache, now_ts)
    try:
        st = target.stat()
        file_size = int(st.st_size)
        mtime_ns = int(st.st_mtime_ns)
        log_mtime = float(st.st_mtime)
        if file_size <= 0:
            return _read_cached_account_switch(effective_cache, now_ts)
        ref_ts = float(now if now is not None else max(time.time(), log_mtime))
        target_str = str(target)
        raw_cache = _read_cache_raw(effective_cache)

        exact = _scan_cache_exact(raw_cache, target_str, file_size, mtime_ns, ref_ts)
        if exact is not None:
            return exact
        if _cache_stat_matches(raw_cache, target_str, file_size, mtime_ns):
            try:
                stale_ts = float((raw_cache or {}).get("timestamp"))
            except (TypeError, ValueError, OverflowError):
                stale_ts = float("nan")
            if (
                math.isfinite(stale_ts)
                and stale_ts <= ref_ts + _ACCOUNT_SWITCH_YEAR_FUTURE_SKEW
                and (ref_ts - stale_ts) > _ACCOUNT_SWITCH_CACHE_TTL_S
            ):
                return None

        parsed_result: Optional[Tuple[float, int]] = None
        current_header_hash = _log_header_hash(target)
        current_log_ino = int(getattr(st, "st_ino", 0) or 0)
        append_offset = _scan_cache_append_offset(
            raw_cache,
            target_str,
            file_size,
            mtime_ns,
            header_hash=current_header_hash,
            ino=current_log_ino,
        )
        if append_offset is not None:
            chunk = _read_log_segment(target, max(0, append_offset - 256), file_size)
            matches = list(_AUTH_LOGIN_DONE_RE.finditer(chunk))
            if matches:
                parsed_result = _parse_auth_match_timestamp(matches[-1], ref_ts, log_mtime)
            else:
                fallback_cached = _read_cached_account_switch_from_raw(raw_cache, ref_ts)
                if fallback_cached is not None:
                    parsed_result = (
                        round(float(fallback_cached["timestamp"]), 6),
                        int(fallback_cached.get("attempt", 0) or 0),
                    )

        if parsed_result is None:
            last_match = None
            for seg_start, seg_end in _reverse_log_segments(file_size):
                chunk = _read_log_segment(target, seg_start, seg_end)
                matches = list(_AUTH_LOGIN_DONE_RE.finditer(chunk))
                if matches:
                    last_match = matches[-1]
                    break
            if last_match is None:
                return _read_cached_account_switch(effective_cache, ref_ts)
            parsed_result = _parse_auth_match_timestamp(last_match, ref_ts, log_mtime)
            if parsed_result is None:
                return _read_cached_account_switch(effective_cache, now_ts)

        matched_ts, attempt = parsed_result
        matched_ts = round(float(matched_ts), 6)
        if write_cache and effective_cache is not None:
            skip_write = False
            if isinstance(raw_cache, dict) and current_header_hash is not None:
                try:
                    existing_ts = float(raw_cache.get("timestamp"))
                    existing_attempt = int(raw_cache.get("attempt", -1) or 0)
                    existing_size = raw_cache.get("logSize")
                    existing_mtime_ns = raw_cache.get("logMtimeNs")
                    existing_hash = str(raw_cache.get("logHeaderHash", ""))
                    existing_ino_raw = raw_cache.get("logIno")
                    existing_ino = (
                        int(existing_ino_raw)
                        if existing_ino_raw is not None
                        else current_log_ino
                    )
                    if (
                        math.isfinite(existing_ts)
                        and round(existing_ts, 6) == matched_ts
                        and existing_attempt == attempt
                        and str(raw_cache.get("logPath", "")) == target_str
                        and existing_size is not None
                        and int(existing_size) == file_size
                        and existing_mtime_ns is not None
                        and int(existing_mtime_ns) == mtime_ns
                        and existing_hash == current_header_hash
                        and (current_log_ino == 0 or existing_ino == current_log_ino)
                    ):
                        skip_write = True
                except Exception:
                    skip_write = False
            if not skip_write:
                try:
                    cache_payload: Dict[str, Any] = {
                        "timestamp": matched_ts,
                        "attempt": attempt,
                        "logPath": target_str,
                        "recordedAt": ref_ts,
                        "logSize": file_size,
                        "logMtimeNs": mtime_ns,
                        "logHeaderHash": current_header_hash,
                        "lastScannedAt": ref_ts,
                    }
                    if current_log_ino:
                        cache_payload["logIno"] = current_log_ino
                    _atomic_write_json(effective_cache, cache_payload)
                except Exception:
                    pass

        return {
            "timestamp": matched_ts,
            "attempt": attempt,
            "logPath": target_str,
        }
    except Exception:
        return _read_cached_account_switch(effective_cache, now_ts)


def read_conversation_metrics(
    app_data_dir: Path,
    conversation_id: str,
    *,
    include_calls_since_compact: bool = True,
    include_last_call_ts: bool = True,
) -> Optional[Dict[str, Any]]:
    conn = _open_readonly_sqlite(app_data_dir / "conversations" / f"{conversation_id}.db")
    if conn is None:
        return None
    try:
        row_limit = 40 if include_calls_since_compact else 5
        rows = conn.execute(
            f"SELECT idx, data FROM gen_metadata ORDER BY idx DESC LIMIT {row_limit}"
        ).fetchall()
        parsed_series: List[Tuple[int, Dict[str, Any]]] = []
        for idx, data in rows:
            if isinstance(data, memoryview):
                data = data.tobytes()
            if data is None:
                continue
            parsed = parse_gen_metadata(data)
            if parsed is not None:
                parsed_series.append((int(idx), parsed))
        if not parsed_series:
            return None

        last_gen_idx, latest = parsed_series[0]

        gen_count = len(parsed_series)
        try:
            grow = conn.execute("SELECT COUNT(*) FROM gen_metadata").fetchone()
            if grow is not None and grow[0] is not None:
                gen_count = int(grow[0])
        except Exception:
            gen_count = len(parsed_series)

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

        # Count LLM calls after the most recent compaction step index
        calls_since_compact = len(parsed_series)
        if include_calls_since_compact and compactions > 0:
            last_comp_idx: Optional[int] = None
            try:
                mrow = conn.execute(
                    "SELECT MAX(idx) FROM steps WHERE step_type = ?",
                    (COMPACTION_STEP_TYPE,),
                ).fetchone()
                if mrow and mrow[0] is not None:
                    last_comp_idx = int(mrow[0])
            except Exception:
                last_comp_idx = None

            counted = False
            if last_comp_idx is not None:
                steps_scan_ok = False
                steps_rows_with_meta = 0
                usage_calls = 0
                try:
                    srows = conn.execute(
                        "SELECT metadata FROM steps WHERE idx > ? AND metadata IS NOT NULL "
                        "ORDER BY idx DESC LIMIT 500",
                        (last_comp_idx,),
                    ).fetchall()
                    steps_scan_ok = True
                    for (meta_blob,) in srows:
                        if isinstance(meta_blob, memoryview):
                            meta_blob = meta_blob.tobytes()
                        if not isinstance(meta_blob, (bytes, bytearray)):
                            continue
                        steps_rows_with_meta += 1
                        if _step_metadata_usage_calls(meta_blob) > 0:
                            usage_calls += 1
                            if usage_calls >= 100:
                                break
                except Exception:
                    steps_scan_ok = False
                    steps_rows_with_meta = 0
                    usage_calls = 0
                if steps_scan_ok and steps_rows_with_meta > 0:
                    calls_since_compact = usage_calls
                    counted = True

            if not counted and len(parsed_series) >= 2:
                ctx_cap = max(1, int(latest.get("ctxCap", DEFAULT_CTX_CAP)))
                older_floor = ctx_cap * 0.20
                for i in range(len(parsed_series) - 1):
                    newer_tot = parsed_series[i][1]["totalInput"]
                    older_tot = parsed_series[i + 1][1]["totalInput"]
                    if older_tot >= older_floor and newer_tot <= older_tot * 0.60:
                        calls_since_compact = i + 1
                        counted = True
                        break

            if not counted and last_comp_idx is not None and last_gen_idx >= last_comp_idx:
                try:
                    crow = conn.execute(
                        "SELECT COUNT(*) FROM gen_metadata WHERE idx > ?",
                        (last_comp_idx,),
                    ).fetchone()
                    if crow is not None and crow[0] is not None:
                        calls_since_compact = int(crow[0])
                        counted = True
                except Exception:
                    pass

        last_llm_call_ts: Optional[float] = None
        if include_last_call_ts:
            try:
                meta_rows = conn.execute(
                    "SELECT metadata FROM steps WHERE metadata IS NOT NULL "
                    "ORDER BY idx DESC LIMIT 200"
                ).fetchall()
                for (meta_blob,) in meta_rows:
                    if isinstance(meta_blob, memoryview):
                        meta_blob = meta_blob.tobytes()
                    if not isinstance(meta_blob, (bytes, bytearray)):
                        continue
                    ts = _extract_step_llm_call_ts(meta_blob)
                    if ts is not None:
                        last_llm_call_ts = round(float(ts), 6)
                        break
            except Exception:
                last_llm_call_ts = None

        latest["compactionCount"] = compactions
        latest["lastGenIdx"] = last_gen_idx
        latest["genCount"] = gen_count
        latest["callsSinceCompact"] = calls_since_compact
        latest["lastLlmCallTs"] = last_llm_call_ts
        return latest
    except Exception:
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Incremental token-savings ROI & cache-miss attribution analytics
# ---------------------------------------------------------------------------

_TOKEN_SAVINGS_ATTR_BUCKETS = (
    "newContent",
    "compactionRebuild",
    "modelSwitch",
    "idleTtlOrCold",
)
_TOKEN_SAVINGS_ALL_BUCKETS = (
    "newContent",
    "compactionRebuild",
    "modelSwitch",
    "accountSwitch",
    "idleTtlOrCold",
)


def _empty_token_savings_window() -> Dict[str, Any]:
    return {
        "conversations": 0,
        "compactedConversations": 0,
        "compactions": 0,
        "matchedDrops": 0,
        "positiveRoiDrops": 0,
        "positiveRoiPct": 0.0,
        "llmCalls": 0,
        "totalInput": 0,
        "cachedInput": 0,
        "uncachedInput": 0,
        "cacheHitPct": 0.0,
        "grossInputAvoided": 0,
        "netUncachedEquivSaved": 0,
        "estSavedUsd": 0.0,
        "estSavedCny": 0.0,
    }


def _reference_input_usd_per_1m(model_name: Optional[str]) -> float:
    """Conservative reference uncached API input USD rate per 1M tokens by model family."""
    low = str(model_name or "").strip().lower()
    if "opus" in low:
        return 5.0
    if "sonnet" in low:
        return 3.0
    if "carbon" in low:
        return 2.5
    if "flash" in low and "lite" in low:
        return 0.1
    if any(tok in low for tok in ("hydrogen", "helium", "flash")):
        return 0.5
    return 2.0


def _empty_cache_miss_attribution() -> Dict[str, Any]:
    return {
        "totalUncached": 0,
        "buckets": {
            name: {"calls": 0, "uncached": 0, "sharePct": 0.0}
            for name in _TOKEN_SAVINGS_ALL_BUCKETS
        },
        "guardedEvents": {
            "accountSwitchBlocked": 0,
            "accountSwitchAdvised": 0,
            "modelSwitchBlocked": 0,
            "modelSwitchAdvised": 0,
            "idleBlocked": 0,
            "idleAdvised": 0,
            "totalColdReadsGuarded": 0,
            "estimatedColdReadTokensGuarded": 0,
        },
    }


def _empty_token_savings_result() -> Dict[str, Any]:
    return {
        "schemaVersion": TOKEN_SAVINGS_CACHE_SCHEMA_VERSION,
        "cacheStats": {"scannedDbs": 0, "cachedDbs": 0, "totalDbs": 0},
        "tokenSavingsSummary": {
            "last7d": _empty_token_savings_window(),
            "last30d": _empty_token_savings_window(),
            "lifetime": _empty_token_savings_window(),
            "methodology": "dual_metric_uncached_equiv",
            "usdToCnyRate": EST_USD_TO_CNY_RATE,
        },
        "cacheMissAttribution": _empty_cache_miss_attribution(),
    }


def _is_sharp_compaction_drop(prev_ti: int, curr_ti: int) -> bool:
    return prev_ti >= 40_000 and curr_ti < prev_ti * 0.72 and (prev_ti - curr_ti) >= 20_000


def _scan_conversation_db_for_token_savings(db_path: Path) -> Optional[Dict[str, Any]]:
    conn = _open_readonly_sqlite(db_path, timeout=2.0)
    if conn is None:
        return None
    try:
        parsed: List[Dict[str, Any]] = []
        try:
            rows = conn.execute(
                "SELECT idx, data FROM gen_metadata ORDER BY idx ASC"
            ).fetchall()
        except Exception:
            rows = []
        for _idx, data in rows:
            if isinstance(data, memoryview):
                data = data.tobytes()
            if data is None:
                continue
            item = parse_gen_metadata(data)
            if item is not None:
                parsed.append(item)

        compactions = 0
        try:
            has_steps = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'steps' LIMIT 1"
            ).fetchone()
            if has_steps is not None:
                row = conn.execute(
                    "SELECT COUNT(*) FROM steps WHERE step_type = ?",
                    (COMPACTION_STEP_TYPE,),
                ).fetchone()
                if row and row[0]:
                    compactions = int(row[0])
        except Exception:
            compactions = 0

        drop_indices: List[int] = []
        for i in range(1, len(parsed)):
            prev_ti = int(parsed[i - 1].get("totalInput", 0) or 0)
            curr_ti = int(parsed[i].get("totalInput", 0) or 0)
            if _is_sharp_compaction_drop(prev_ti, curr_ti):
                drop_indices.append(i)

        matched_drops = 0
        positive_roi_drops = 0
        gross_input_avoided = 0
        net_uncached_equiv_saved = 0
        est_saved_usd = 0.0
        if compactions > 0:
            for pos, drop_i in enumerate(drop_indices):
                next_i = drop_indices[pos + 1] if pos + 1 < len(drop_indices) else len(parsed)
                seg = parsed[drop_i:next_i]
                prev_ti = int(parsed[drop_i - 1].get("totalInput", 0) or 0)
                curr_m = parsed[drop_i]
                curr_ti = int(curr_m.get("totalInput", 0) or 0)
                drop_tok = prev_ti - curr_ti
                cold_calls = sum(
                    1 for x in seg[1:] if float(x.get("cacheHitPct", 0.0) or 0.0) < 50.0
                )
                warm_calls = max(0, len(seg) - 1 - cold_calls)
                gross = drop_tok * len(seg)
                compact_call_est = int(0.1 * prev_ti) + 12_000
                net = int(
                    round(
                        drop_tok * (0.1 * warm_calls + 1.0 * cold_calls)
                        - int(curr_m.get("uncached", 0) or 0)
                        - compact_call_est
                    )
                )
                gross_input_avoided += gross
                net_uncached_equiv_saved += net
                model_rate = _reference_input_usd_per_1m(
                    curr_m.get("modelName") or parsed[drop_i - 1].get("modelName")
                )
                est_saved_usd += (net / 1_000_000.0) * model_rate
                matched_drops += 1
                if net > 0:
                    positive_roi_drops += 1

        drop_index_set = set(drop_indices)
        attribution: Dict[str, Dict[str, int]] = {
            name: {"calls": 0, "uncached": 0} for name in _TOKEN_SAVINGS_ATTR_BUCKETS
        }
        total_input_sum = 0
        cached_sum = 0
        uncached_sum = 0
        for i, curr in enumerate(parsed):
            row_ti = int(curr.get("totalInput", 0) or 0)
            row_uncached = int(curr.get("uncached", 0) or 0)
            row_cached = int(curr.get("cached", 0) or 0)
            total_input_sum += row_ti
            cached_sum += row_cached
            uncached_sum += row_uncached
            if row_ti <= 0 or row_uncached <= 0:
                continue
            hit = float(curr.get("cacheHitPct", 0.0) or 0.0)
            if i == 0:
                bucket = "newContent"
            elif i in drop_index_set:
                bucket = "compactionRebuild"
            else:
                prev = parsed[i - 1]
                prev_model = canonical_model_key(prev.get("modelName"))
                curr_model = canonical_model_key(curr.get("modelName"))
                if prev_model and curr_model and prev_model != curr_model and hit < 50.0:
                    bucket = "modelSwitch"
                elif hit < 50.0 and row_ti >= 50_000:
                    bucket = "idleTtlOrCold"
                else:
                    bucket = "newContent"
            attribution[bucket]["calls"] += 1
            attribution[bucket]["uncached"] += row_uncached

        return {
            "compactions": compactions,
            "matchedDrops": matched_drops,
            "positiveRoiDrops": positive_roi_drops,
            "llmCalls": len(parsed),
            "totalInput": total_input_sum,
            "cachedInput": cached_sum,
            "uncachedInput": uncached_sum,
            "grossInputAvoided": gross_input_avoided,
            "netUncachedEquivSaved": net_uncached_equiv_saved,
            "estSavedUsd": round(est_saved_usd, 4),
            "attribution": attribution,
        }
    except Exception:
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass


def compute_token_savings_and_attribution(
    app_data_dir: Path,
    *,
    history_events: Optional[List[Dict[str, Any]]] = None,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    app_dir = Path(app_data_dir)
    conversations_dir = app_dir / "conversations"
    now_ts = float(now if now is not None else time.time())
    cache_path = app_dir / TOKEN_SAVINGS_CACHE_FILENAME

    db_paths: List[Tuple[str, Path]] = []
    try:
        if conversations_dir.is_dir():
            for db_path in sorted(conversations_dir.glob("*.db")):
                db_paths.append((db_path.stem, db_path))
    except OSError:
        db_paths = []

    scanned_dbs = 0
    cached_dbs = 0
    pruned = 0
    cache_missing = False
    cache_entries: Dict[str, Any] = {}

    lock = _locked_file(cache_path)
    try:
        lock.acquire()
    except Exception:
        pass
    try:
        try:
            raw_cache = json.loads(_read_text_with_retry(cache_path))
            if (
                isinstance(raw_cache, dict)
                and raw_cache.get("schemaVersion") == TOKEN_SAVINGS_CACHE_SCHEMA_VERSION
                and isinstance(raw_cache.get("dbs"), dict)
            ):
                cache_entries = dict(raw_cache["dbs"])
            else:
                cache_missing = True
        except FileNotFoundError:
            cache_missing = True
        except Exception:
            cache_missing = True

        valid_stems = {stem for stem, _ in db_paths}
        for stale_key in [k for k in list(cache_entries.keys()) if k not in valid_stems]:
            cache_entries.pop(stale_key, None)
            pruned += 1

        for stem, db_path in db_paths:
            try:
                st = db_path.stat()
                mtime_ns = int(st.st_mtime_ns)
                mtime = float(st.st_mtime)
                size = int(st.st_size)
            except OSError:
                continue
            cached = cache_entries.get(stem)
            if (
                isinstance(cached, dict)
                and cached.get("mtimeNs") == mtime_ns
                and cached.get("size") == size
            ):
                cached_dbs += 1
                continue
            scanned_dbs += 1
            scanned = _scan_conversation_db_for_token_savings(db_path)
            if scanned is None:
                continue
            entry: Dict[str, Any] = {
                "mtimeNs": mtime_ns,
                "mtime": mtime,
                "size": size,
            }
            entry.update(scanned)
            cache_entries[stem] = entry

        dirty = scanned_dbs > 0 or pruned > 0 or cache_missing
        if dirty:
            try:
                _atomic_write_json(
                    cache_path,
                    {
                        "schemaVersion": TOKEN_SAVINGS_CACHE_SCHEMA_VERSION,
                        "dbs": cache_entries,
                    },
                )
            except Exception:
                pass
    finally:
        try:
            lock.release()
        except Exception:
            pass

    entries: List[Dict[str, Any]] = []
    for stem in sorted({stem for stem, _ in db_paths}):
        entry = cache_entries.get(stem)
        if isinstance(entry, dict):
            entries.append(entry)

    def _entry_int(entry: Dict[str, Any], key: str) -> int:
        return _coerce_int_value(
            entry.get(key, 0), 0, min_value=-(1 << 60), max_value=(1 << 60)
        )

    def _entry_float(entry: Dict[str, Any], key: str) -> float:
        raw = entry.get(key, 0.0)
        if isinstance(raw, bool):
            return 0.0
        try:
            val = float(raw)
        except (TypeError, ValueError):
            return 0.0
        return val if math.isfinite(val) else 0.0

    def _summarize_window(window_entries: List[Dict[str, Any]]) -> Dict[str, Any]:
        matched = sum(_entry_int(e, "matchedDrops") for e in window_entries)
        positive = sum(_entry_int(e, "positiveRoiDrops") for e in window_entries)
        total_in = sum(_entry_int(e, "totalInput") for e in window_entries)
        cached_in = sum(_entry_int(e, "cachedInput") for e in window_entries)
        raw_usd = sum(_entry_float(e, "estSavedUsd") for e in window_entries)
        est_usd = round(max(0.0, raw_usd), 2)
        est_cny = round(est_usd * EST_USD_TO_CNY_RATE, 2)
        return {
            "conversations": sum(
                1 for e in window_entries if _entry_int(e, "llmCalls") > 0
            ),
            "compactedConversations": sum(
                1 for e in window_entries if _entry_int(e, "compactions") > 0
            ),
            "compactions": sum(_entry_int(e, "compactions") for e in window_entries),
            "matchedDrops": matched,
            "positiveRoiDrops": positive,
            "positiveRoiPct": round(100.0 * positive / matched, 1) if matched > 0 else 0.0,
            "llmCalls": sum(_entry_int(e, "llmCalls") for e in window_entries),
            "totalInput": total_in,
            "cachedInput": cached_in,
            "uncachedInput": sum(_entry_int(e, "uncachedInput") for e in window_entries),
            "cacheHitPct": round(100.0 * cached_in / total_in, 1) if total_in > 0 else 0.0,
            "grossInputAvoided": sum(
                _entry_int(e, "grossInputAvoided") for e in window_entries
            ),
            "netUncachedEquivSaved": sum(
                _entry_int(e, "netUncachedEquivSaved") for e in window_entries
            ),
            "estSavedUsd": est_usd,
            "estSavedCny": est_cny,
        }

    cutoff_7d = now_ts - 7 * 86400
    cutoff_30d = now_ts - 30 * 86400
    entries_7d = [
        e
        for e in entries
        if _coerce_float_value(e.get("mtime", 0.0), 0.0, min_value=0.0) >= cutoff_7d
    ]
    entries_30d = [
        e
        for e in entries
        if _coerce_float_value(e.get("mtime", 0.0), 0.0, min_value=0.0) >= cutoff_30d
    ]

    summary = {
        "last7d": _summarize_window(entries_7d),
        "last30d": _summarize_window(entries_30d),
        "lifetime": _summarize_window(entries),
        "methodology": "dual_metric_uncached_equiv",
        "usdToCnyRate": EST_USD_TO_CNY_RATE,
    }

    attr_totals: Dict[str, Dict[str, int]] = {
        name: {"calls": 0, "uncached": 0} for name in _TOKEN_SAVINGS_ATTR_BUCKETS
    }
    for entry in entries:
        entry_attr = entry.get("attribution")
        if not isinstance(entry_attr, dict):
            continue
        for name in _TOKEN_SAVINGS_ATTR_BUCKETS:
            bucket = entry_attr.get(name)
            if not isinstance(bucket, dict):
                continue
            attr_totals[name]["calls"] += _coerce_int_value(
                bucket.get("calls", 0), 0, min_value=0
            )
            attr_totals[name]["uncached"] += _coerce_int_value(
                bucket.get("uncached", 0), 0, min_value=0
            )

    events = history_events if history_events is not None else load_history(app_dir)
    if not isinstance(events, list):
        events = []
    guarded = {
        "accountSwitchBlocked": 0,
        "accountSwitchAdvised": 0,
        "modelSwitchBlocked": 0,
        "modelSwitchAdvised": 0,
        "idleBlocked": 0,
        "idleAdvised": 0,
        "totalColdReadsGuarded": 0,
        "estimatedColdReadTokensGuarded": 0,
    }
    account_switch_calls = 0
    account_switch_uncached = 0
    for ev in events:
        if not isinstance(ev, dict):
            continue
        action = str(ev.get("action", "") or "")
        total_in_ev = _coerce_int_value(ev.get("totalInput", 0), 0, min_value=0)
        if action == "switch_blocked":
            guarded["accountSwitchBlocked"] += 1
            guarded["estimatedColdReadTokensGuarded"] += total_in_ev
        elif action == "switch_advised":
            guarded["accountSwitchAdvised"] += 1
            raw_hit = ev.get("cacheHitPct")
            hit_val = _coerce_float_value(
                raw_hit, 50.0, min_value=None, max_value=None
            ) if raw_hit is not None else None
            if hit_val is not None and hit_val < 50.0:
                account_switch_calls += 1
                account_switch_uncached += total_in_ev
        elif action == "model_switch_blocked":
            guarded["modelSwitchBlocked"] += 1
            guarded["estimatedColdReadTokensGuarded"] += total_in_ev
        elif action == "model_switch_advised":
            guarded["modelSwitchAdvised"] += 1
        elif action == "idle_blocked":
            guarded["idleBlocked"] += 1
            guarded["estimatedColdReadTokensGuarded"] += total_in_ev
        elif action == "idle_advised":
            guarded["idleAdvised"] += 1
    guarded["totalColdReadsGuarded"] = (
        guarded["accountSwitchBlocked"]
        + guarded["accountSwitchAdvised"]
        + guarded["modelSwitchBlocked"]
        + guarded["modelSwitchAdvised"]
        + guarded["idleBlocked"]
        + guarded["idleAdvised"]
    )

    raw_buckets: Dict[str, Dict[str, int]] = {
        "newContent": dict(attr_totals["newContent"]),
        "compactionRebuild": dict(attr_totals["compactionRebuild"]),
        "modelSwitch": dict(attr_totals["modelSwitch"]),
        "accountSwitch": {"calls": account_switch_calls, "uncached": account_switch_uncached},
        "idleTtlOrCold": dict(attr_totals["idleTtlOrCold"]),
    }
    total_uncached = sum(b["uncached"] for b in raw_buckets.values())
    buckets: Dict[str, Dict[str, Any]] = {}
    for name in _TOKEN_SAVINGS_ALL_BUCKETS:
        data = raw_buckets[name]
        buckets[name] = {
            "calls": int(data["calls"]),
            "uncached": int(data["uncached"]),
            "sharePct": (
                round(100.0 * data["uncached"] / total_uncached, 1)
                if total_uncached > 0
                else 0.0
            ),
        }

    return {
        "schemaVersion": TOKEN_SAVINGS_CACHE_SCHEMA_VERSION,
        "cacheStats": {
            "scannedDbs": scanned_dbs,
            "cachedDbs": cached_dbs,
            "totalDbs": len(db_paths),
        },
        "tokenSavingsSummary": summary,
        "cacheMissAttribution": {
            "totalUncached": int(total_uncached),
            "buckets": buckets,
            "guardedEvents": guarded,
        },
    }


# ---------------------------------------------------------------------------
# Language & skip-reason rendering (zero-injection user_markdown)
# ---------------------------------------------------------------------------

def antigravity_app_storage_path(
    platform_name: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
    home: Optional[Path] = None,
) -> Path:
    plat = platform_name if platform_name is not None else sys.platform
    env_map = env if env is not None else os.environ
    home_dir = home if home is not None else Path.home()
    if plat == "win32":
        appdata = str(env_map.get("APPDATA") or "").strip()
        base = Path(appdata) if appdata else (home_dir / "AppData" / "Roaming")
        return base / "Antigravity" / "app_storage.json"
    if plat == "darwin":
        return home_dir / "Library" / "Application Support" / "Antigravity" / "app_storage.json"
    xdg = str(env_map.get("XDG_CONFIG_HOME") or "").strip()
    base = Path(xdg) if xdg else (home_dir / ".config")
    return base / "Antigravity" / "app_storage.json"


def antigravity_argv_path(home: Optional[Path] = None) -> Path:
    return (home if home is not None else Path.home()) / ".antigravity" / "argv.json"


def _strip_jsonc_comments(raw: str) -> str:
    """Strip // line comments, /* */ block comments, and trailing commas outside JSON strings."""
    if not raw:
        return ""
    n = len(raw)
    out: List[str] = []
    in_str = False
    escaped = False
    i = 0
    while i < n:
        ch = raw[i]
        if in_str:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
        elif ch == "/" and i + 1 < n and raw[i + 1] == "/":
            i += 2
            while i < n and raw[i] != "\n":
                i += 1
        elif ch == "/" and i + 1 < n and raw[i + 1] == "*":
            i += 2
            while i + 1 < n and not (raw[i] == "*" and raw[i + 1] == "/"):
                i += 1
            i = i + 2 if i + 1 < n else n
        else:
            out.append(ch)
            i += 1

    cleaned = "".join(out)
    m = len(cleaned)
    res: List[str] = []
    in_str = False
    escaped = False
    i = 0
    while i < m:
        ch = cleaned[i]
        if in_str:
            res.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            res.append(ch)
            i += 1
        elif ch == ",":
            j = i + 1
            while j < m and cleaned[j] in " \t\r\n":
                j += 1
            if j < m and cleaned[j] in ("}", "]"):
                i += 1
                continue
            res.append(ch)
            i += 1
        else:
            res.append(ch)
            i += 1
    return "".join(res)


def _normalize_client_locale(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    s = value.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        s = s[1:-1].strip()
    low = s.lower()
    if "@" in low:
        low = low.split("@", 1)[0]
    if "." in low:
        low = low.split(".", 1)[0]
    low = low.strip().replace("_", "-")
    if not low or low in ("auto", "system", "default", "c", "posix"):
        return None
    if low == "zh" or low.startswith("zh-") or low.startswith("chinese"):
        return "zh"
    if low == "en" or low.startswith("en-") or low.startswith("english"):
        return "en"
    if _BCP47_TAG_RE.match(low):
        return "en"
    return None


def detect_antigravity_locale(
    storage_path: Optional[Path] = None,
    argv_path: Optional[Path] = None,
) -> Optional[str]:
    s_path = storage_path if storage_path is not None else antigravity_app_storage_path()
    try:
        if s_path.is_file() and s_path.stat().st_size <= _APP_STORAGE_MAX_BYTES:
            raw = s_path.read_text(encoding="utf-8", errors="replace").lstrip("\ufeff")
            data = json.loads(raw)
            if isinstance(data, dict):
                loc = _normalize_client_locale(data.get("agy.locale"))
                if loc in ("zh", "en"):
                    return loc
    except Exception:
        pass

    a_path = argv_path if argv_path is not None else antigravity_argv_path()
    try:
        if a_path.is_file() and a_path.stat().st_size <= _APP_STORAGE_MAX_BYTES:
            raw = a_path.read_text(encoding="utf-8", errors="replace").lstrip("\ufeff")
            data = json.loads(_strip_jsonc_comments(raw))
            if isinstance(data, dict):
                loc = _normalize_client_locale(data.get("locale"))
                if loc in ("zh", "en"):
                    return loc
    except Exception:
        pass

    return None


def _detect_os_locale() -> Optional[str]:
    for env_key in ("LC_ALL", "LC_MESSAGES", "LANG", "LANGUAGE"):
        raw = os.environ.get(env_key, "")
        if not raw or not raw.strip():
            continue
        if env_key == "LANGUAGE":
            for part in raw.split(":"):
                part = part.strip()
                if not part:
                    continue
                loc = _normalize_client_locale(part)
                if loc in ("zh", "en"):
                    return loc
        else:
            loc = _normalize_client_locale(raw)
            if loc in ("zh", "en"):
                return loc

    if sys.platform == "win32":
        try:
            import ctypes

            lang_id = int(ctypes.windll.kernel32.GetUserDefaultUILanguage())
            primary = lang_id & 0x3FF
            if primary == 0x04:
                return "zh"
            if primary == 0x09:
                return "en"
        except Exception:
            pass

    try:
        import locale as _locale

        sys_loc = _locale.getlocale()[0]
        loc = _normalize_client_locale(sys_loc)
        if loc in ("zh", "en"):
            return loc
    except Exception:
        pass

    return None


def _is_neutral_language_input(text: str) -> bool:
    stripped = (text or "").strip()
    if not stripped:
        return True
    if stripped.startswith("/"):
        return True
    low = stripped.lower()
    if (
        low.startswith(_SYSTEM_INPUT_PREFIXES)
        or "<system_message>" in low
        or "<context_summary>" in low
    ):
        return True
    if len(_LATIN_WORD_RE.findall(stripped)) < 2:
        return True
    return False


def infer_input_language(text: str) -> Optional[str]:
    if text and _CJK_RE.search(text):
        return "zh"
    if _is_neutral_language_input(text):
        return None
    return "en"


def detect_language(
    cfg_lang: str,
    text: str,
    *,
    session_lang: Optional[str] = None,
    title: str = "",
    client_locale: Any = _LANG_UNSET,
    os_locale: Any = _LANG_UNSET,
) -> str:
    raw = str(cfg_lang or "").strip().lower()
    if raw in ("zh", "zh-cn", "cn") or raw.startswith("zh-"):
        return "zh"
    if raw in ("en", "en-us") or raw.startswith("en-"):
        return "en"
    if raw == "client":
        c = (
            detect_antigravity_locale()
            if client_locale is _LANG_UNSET
            else _normalize_client_locale(client_locale)
        )
        if c in ("zh", "en"):
            return c
        o = (
            _detect_os_locale()
            if os_locale is _LANG_UNSET
            else _normalize_client_locale(os_locale)
        )
        if o in ("zh", "en"):
            return o
        return "en"
    if text and _CJK_RE.search(text):
        return "zh"
    if _is_neutral_language_input(text):
        if session_lang in ("zh", "en"):
            return session_lang
        if title and _CJK_RE.search(title):
            return "zh"
        c = (
            detect_antigravity_locale()
            if client_locale is _LANG_UNSET
            else _normalize_client_locale(client_locale)
        )
        if c in ("zh", "en"):
            return c
        return "en"
    return "en"


_SKIP_REASONS_ZH = {
    "not_foreground": "Antigravity 不在前台（未抢焦点）",
    "different_tab": "当前焦点在另一个对话标签页（已防止误压）",
    "user_active": "检测到你正在操作键鼠（已礼让）",
    "modifier_held": "检测到快捷键正在按下（已礼让）",
    "draft_present": "输入框内有未发送草稿（已保护草稿）",
    "clipboard_non_text": "剪贴板为图片/文件，严格草稿检查已跳过以避免改动剪贴板",
    "db_changed": "会话已产生新变动或已完成压缩",
    "superseded_by_user": "用户已发送新消息，排队任务已失效",
    "gate_error": "触发安全校验遇到内部异常",
    "unsupported_os": "当前操作系统暂不支持桌面自动触发",
    "dry_run": "Dry-Run 演练模式（全部 5 道安全闸门均通过，未实际按键）",
    "min_interval": "自动交接间隔未达到最小间隔限制",
    "hourly_limit": "自动交接已达到每小时上限",
    "daily_limit": "自动交接已达到每日上限",
    "chain_depth_limit": "自动交接链已达到最大深度上限",
}

_SKIP_REASONS_EN = {
    "not_foreground": "Antigravity was not the foreground window (refused to steal focus)",
    "different_tab": "A different Antigravity conversation tab was active (prevented wrong-tab compact)",
    "user_active": "Keyboard/mouse activity detected (yielded to user)",
    "modifier_held": "Modifier key or mouse button was held down",
    "draft_present": "Unsent draft text detected in composer (draft preserved)",
    "clipboard_non_text": "Non-text clipboard content (image/file) present; skipped to preserve clipboard",
    "db_changed": "Conversation changed or already compacted before trigger",
    "superseded_by_user": "Superseded by new user input before the trigger ran",
    "gate_error": "Internal gate error while evaluating the trigger",
    "unsupported_os": "Automatic desktop trigger not supported on this OS",
    "dry_run": "Dry-run mode (all 5 safety gates passed; no keystrokes sent)",
    "min_interval": "Auto-handoff minimum interval has not elapsed",
    "hourly_limit": "Auto-handoff hourly limit reached",
    "daily_limit": "Auto-handoff daily limit reached",
    "chain_depth_limit": "Auto-handoff maximum chain depth reached",
}


_SKIP_REASONS_SHORT_ZH = {
    "not_foreground": "窗口不在前台",
    "different_tab": "其他对话标签页",
    "user_active": "用户正在操作",
    "modifier_held": "快捷键按下",
    "draft_present": "输入框有草稿",
    "clipboard_non_text": "非文本剪贴板",
    "db_changed": "会话已变动",
    "superseded_by_user": "已被新消息取代",
    "gate_error": "校验异常",
    "unsupported_os": "不支持当前系统",
    "dry_run": "演练模式",
    "min_interval": "交接间隔不足",
    "hourly_limit": "交接小时上限",
    "daily_limit": "交接每日上限",
    "chain_depth_limit": "交接链深度上限",
}

_SKIP_REASONS_SHORT_EN = {
    "not_foreground": "not foreground",
    "different_tab": "different tab",
    "user_active": "user active",
    "modifier_held": "modifier held",
    "draft_present": "draft present",
    "clipboard_non_text": "non-text clipboard",
    "db_changed": "session changed",
    "superseded_by_user": "superseded by user",
    "gate_error": "gate error",
    "unsupported_os": "unsupported OS",
    "dry_run": "dry-run",
    "min_interval": "min interval",
    "hourly_limit": "hourly limit",
    "daily_limit": "daily limit",
    "chain_depth_limit": "chain depth limit",
}


def render_progress_bar(pct: float, width: int = 10) -> str:
    """Render a compact 10-segment visual context progress bar."""
    try:
        val = float(pct)
    except (TypeError, ValueError, OverflowError):
        val = 0.0
    if math.isnan(val):
        val = 0.0
    elif math.isinf(val):
        val = 100.0 if val > 0 else 0.0
    clamped = max(0.0, min(100.0, val))
    filled = max(0, min(width, int(round((clamped / 100.0) * width))))
    return ("▰" * filled) + ("▱" * (width - filled))


def _build_pre_notice(
    notice_type: str,
    info: Dict[str, Any],
    lang: str,
    style: str = "card",
) -> str:
    norm_style = str(style or "card").strip().lower()
    if norm_style == "off":
        return ""
    if norm_style not in _VALID_NOTICE_STYLES:
        norm_style = "card"

    used_k = f"{info.get('totalInput', 0) / 1000.0:.1f}k"
    cap_k = f"{info.get('ctxCap', DEFAULT_CTX_CAP) // 1000}k"
    pct_val = float(info.get("pct", 0.0))
    pct_i = int(round(pct_val))
    compactions = int(info.get("compactionCount", 0))
    bar = render_progress_bar(pct_val, width=10)
    reason_code = str(info.get("skipReason", "unknown"))
    is_handoff_armed = notice_type == "handoff_limit" and bool(
        info.get("autoHandoffArmed", False)
    )
    ho_mode = str(info.get("autoHandoffMode", "auto")).strip().lower()
    if ho_mode != "ask":
        ho_mode = "auto"
    trigger_pct_i = int(round(float(info.get("triggerPct", 0.0))))
    trigger_tok = int(info.get("triggerTokens", 0))
    if trigger_tok % 1000 == 0:
        trigger_k = f"{trigger_tok / 1000.0:.0f}k"
    else:
        trigger_k = f"{trigger_tok / 1000.0:.1f}k"

    if norm_style == "card":
        if notice_type == "handoff_limit":
            if is_handoff_armed:
                if lang == "zh":
                    if ho_mode == "ask":
                        return (
                            f"> [!NOTE]\n"
                            f"> **Auto-Compact · 交接草案已就绪** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · 已压 `{compactions}` 次  \n"
                            f"> 达到 **{trigger_pct_i}%**（`{trigger_k}`）阈值后将在回合结束自动生成交接草案并请你确认开新会话"
                        )
                    return (
                        f"> [!NOTE]\n"
                        f"> **Auto-Compact · 自动交接已就绪** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · 已压 `{compactions}` 次  \n"
                        f"> 达到 **{trigger_pct_i}%**（`{trigger_k}`）阈值后将在回合结束自动交接并新开会话，无需手动操作"
                    )
                if ho_mode == "ask":
                    return (
                        f"> [!NOTE]\n"
                        f"> **Auto-Compact · Handoff Draft Armed** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · `{compactions}` compactions  \n"
                        f"> Will automatically prepare a handoff draft for your confirmation at **{trigger_pct_i}%** (`{trigger_k}`)"
                    )
                return (
                    f"> [!NOTE]\n"
                    f"> **Auto-Compact · Auto-Handoff Armed** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · `{compactions}` compactions  \n"
                    f"> Auto-handoff will run automatically at **{trigger_pct_i}%** (`{trigger_k}`) to open a fresh conversation — no manual action needed"
                )
            if lang == "zh":
                return (
                    f"> [!IMPORTANT]\n"
                    f"> **Auto-Compact · 已暂停自动压缩** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · 已压 `{compactions}` 次  \n"
                    f"> 已达 `{compactions}` 次自动压缩上限，建议本里程碑后直接 `handoff` 开新会话"
                )
            return (
                f"> [!IMPORTANT]\n"
                f"> **Auto-Compact · Auto-Compact Paused** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · `{compactions}` compactions  \n"
                f"> Reached your {compactions}-compaction limit — start a clean `handoff` conversation after this milestone"
            )

        if lang == "zh":
            reason_text = _SKIP_REASONS_ZH.get(reason_code, reason_code)
            return (
                f"> [!NOTE]\n"
                f"> **Auto-Compact · 安全闸门已拦截** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · {reason_text}  \n"
                f"> 如需压缩请直接输入 `/compact <下一步>`（`0` Token 注入 · 零改动原内容）"
            )
        reason_text = _SKIP_REASONS_EN.get(reason_code, reason_code)
        return (
            f"> [!NOTE]\n"
            f"> **Auto-Compact · Safety Gate Held** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · {reason_text}  \n"
            f"> Run `/compact <next-step>` manually when ready (`0` tokens injected · content untouched)"
        )

    if norm_style == "compact":
        if notice_type == "handoff_limit":
            if is_handoff_armed:
                if lang == "zh":
                    if ho_mode == "ask":
                        return f"> 🟢 **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · 已压 `{compactions}` 次 · 达 **{trigger_pct_i}%** 自动生成交接草案"
                    return f"> 🟢 **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · 已压 `{compactions}` 次 · 达 **{trigger_pct_i}%** 自动交接开新会话"
                if ho_mode == "ask":
                    return f"> 🟢 **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · `{compactions}` compactions · handoff draft armed at **{trigger_pct_i}%**"
                return f"> 🟢 **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · `{compactions}` compactions · auto-handoff armed at **{trigger_pct_i}%**"
            if lang == "zh":
                return f"> 🟣 **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · 已达 `{compactions}` 次上限 · 建议 `handoff`"
            return f"> 🟣 **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · {compactions}-compaction limit · `handoff` recommended"

        if lang == "zh":
            reason_short = _SKIP_REASONS_SHORT_ZH.get(reason_code, reason_code)
            return f"> ⚡ **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · {reason_short} · 手动 `/compact`"
        reason_short = _SKIP_REASONS_SHORT_EN.get(reason_code, reason_code)
        return f"> ⚡ **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · {reason_short} · manual `/compact`"

    # style == "detailed"
    if notice_type == "handoff_limit":
        if is_handoff_armed:
            if lang == "zh":
                if ho_mode == "ask":
                    return (
                        f"**[Auto-Compact] 已达自动压缩上限（累计 {compactions} 次），交接草案已就绪**\n"
                        f"- 当前上下文：`{used_k} / {cap_k}`（**{pct_i}%**）\n"
                        f"- 达到 **{trigger_pct_i}%**（`{trigger_k}`）阈值后将在回合结束自动生成交接文档并请你确认开新会话。"
                    )
                return (
                    f"**[Auto-Compact] 已达自动压缩上限（累计 {compactions} 次），自动交接已就绪**\n"
                    f"- 当前上下文：`{used_k} / {cap_k}`（**{pct_i}%**）\n"
                    f"- 继续工作即可；达到 **{trigger_pct_i}%**（`{trigger_k}`）阈值后将在回合结束自动生成交接文档并新开会话，无需手动操作。"
                )
            if ho_mode == "ask":
                return (
                    f"**[Auto-Compact] Compaction limit reached ({compactions} compactions) — handoff draft armed**\n"
                    f"- Current context: `{used_k} / {cap_k}` (**{pct_i}%**)\n"
                    f"- Once context reaches **{trigger_pct_i}%** (`{trigger_k}`), a handoff draft will be prepared automatically for your confirmation."
                )
            return (
                f"**[Auto-Compact] Compaction limit reached ({compactions} compactions) — auto-handoff armed**\n"
                f"- Current context: `{used_k} / {cap_k}` (**{pct_i}%**)\n"
                f"- Keep working normally; once context reaches **{trigger_pct_i}%** (`{trigger_k}`), auto-handoff will write a handoff and open a fresh conversation automatically."
            )
        if lang == "zh":
            return (
                f"**[Auto-Compact] 已达到你设定的自动压缩上限（累计 {compactions} 次），已自动暂停自动压缩**\n"
                f"- 当前上下文：`{used_k} / {cap_k}`（**{pct_i}%**）\n"
                f"- 连续多次压缩会导致摘要底座膨胀，建议本节点完成后直接 `handoff` 开启新会话。"
            )
        return (
            f"**[Auto-Compact] Auto-compact paused at your {compactions}-compaction limit**\n"
            f"- Current context: `{used_k} / {cap_k}` (**{pct_i}%**)\n"
            f"- Repeated compactions inflate summary overhead; start a clean `handoff` conversation after this milestone."
        )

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


def _build_account_switch_notice(
    tier: str,
    info: Dict[str, Any],
    lang: str,
    style: str = "card",
    blocked: bool = False,
) -> str:
    norm_style = str(style or "card").strip().lower()
    if norm_style == "off":
        return ""
    if norm_style not in _VALID_NOTICE_STYLES:
        norm_style = "card"

    used_k = f"{info.get('totalInput', 0) / 1000.0:.1f}k"
    cap_k = f"{info.get('ctxCap', DEFAULT_CTX_CAP) // 1000}k"
    pct_val = float(info.get("pct", 0.0))
    pct_i = int(round(pct_val))
    compactions = int(info.get("compactionCount", 0))
    bar = render_progress_bar(pct_val, width=10)

    if norm_style == "card":
        if blocked:
            if tier == "handoff" and bool(info.get("autoCompactScheduled", False)):
                if lang == "zh":
                    return (
                        f"> [!WARNING]\n"
                        f"> **Auto-Compact · 已拦下切号高成本冷读（已自动调度桌面 `/compact`）** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · 已压 `{compactions}` 次  \n"
                        f"> 切号后首轮为 `0%` 缓存命中；已拦下本轮高成本冷读并已自动调度桌面 `/compact`；若桌面注入失败或被安全闸门拦住，请手动输入 `/compact` 或 `handoff` 开新会话（**再发一次将直接放行**并取消自动压缩）"
                    )
                return (
                    f"> [!WARNING]\n"
                    f"> **Auto-Compact · Blocked High-Cost Cold Read After Account Switch — Desktop `/compact` Auto-Scheduled** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · `{compactions}` compactions  \n"
                    f"> First call on a switched account has `0%` KV cache hit; high-cost cold read blocked and desktop `/compact` has been automatically scheduled; if desktop injection fails or is held by a safety gate, run `/compact` or `handoff` manually (**resend once to cancel and proceed directly**)"
                )
            if tier == "handoff":
                if lang == "zh":
                    return (
                        f"> [!WARNING]\n"
                        f"> **Auto-Compact · 已拦下切号高成本冷读** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · 已压 `{compactions}` 次  \n"
                        f"> 切号后首轮为 `0%` 缓存命中；当前代价极高，强烈建议 `handoff` 开新会话（或输入 `/compact`；再发一次将直接放行）"
                    )
                return (
                    f"> [!WARNING]\n"
                    f"> **Auto-Compact · Blocked High-Cost Cold Read After Account Switch** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · `{compactions}` compactions  \n"
                    f"> First call on a switched account has `0%` KV cache hit; prefer a clean `handoff` new chat (or `/compact`, or resend once to proceed)"
                )
            if tier == "high" and bool(info.get("autoCompactScheduled", False)):
                if lang == "zh":
                    return (
                        f"> [!IMPORTANT]\n"
                        f"> **Auto-Compact · 已拦下切号冷读确认（已自动调度桌面 `/compact`）** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · 切号后首轮 `0%` 命中  \n"
                        f"> 已拦下本轮冷读并已自动调度桌面 `/compact`；若桌面注入失败或被安全闸门拦住，请手动输入 `/compact <下一步>`（预计 10 轮内收尾请**再发一次直接放行**并取消自动压缩）"
                    )
                return (
                    f"> [!IMPORTANT]\n"
                    f"> **Auto-Compact · Account-Switch Cold-Read Check — Desktop `/compact` Auto-Scheduled** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · `0%` cache hit on first turn  \n"
                    f"> Cold read blocked and desktop `/compact` has been automatically scheduled; if desktop injection fails or is held by a safety gate, run `/compact <next-step>` manually (**resend once to cancel and proceed directly**)"
                )
            if lang == "zh":
                return (
                    f"> [!IMPORTANT]\n"
                    f"> **Auto-Compact · 已拦下切号冷读确认** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · 切号后首轮 `0%` 命中  \n"
                    f"> 预计 10 轮内收尾请**再发一次直接放行**；若还有长任务建议先 `/compact <下一步>` 或 `handoff` 开新会话"
                )
            return (
                f"> [!IMPORTANT]\n"
                f"> **Auto-Compact · Account-Switch Cold-Read Check** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · `0%` cache hit on first turn  \n"
                f"> Finishing soon? **Resend once to proceed**; if 20+ turns remain, run `/compact <next-step>` or start a `handoff` chat"
            )

        # Non-blocking advisory card (low tier in guard mode, or any tier in advise mode)
        if tier == "handoff":
            if lang == "zh":
                return (
                    f"> [!WARNING]\n"
                    f"> **Auto-Compact · 检测到刚切号（高成本冷读）** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · 已压 `{compactions}` 次  \n"
                    f"> 本轮为 `0%` 缓存冷读且上下文已偏高，建议本节点后直接 `handoff` 开新会话（`0` Token 注入）"
                )
            return (
                f"> [!WARNING]\n"
                f"> **Auto-Compact · Account Switch Detected (High Cold Read)** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · `{compactions}` compactions  \n"
                f"> This turn is a `0%` cache cold read at high context — consider a clean `handoff` new chat next (`0` tokens injected)"
            )
        if tier == "high":
            if lang == "zh":
                return (
                    f"> [!IMPORTANT]\n"
                    f"> **Auto-Compact · 检测到刚切号（中高上下文冷读）** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · 本轮 `0%` 命中  \n"
                    f"> 短收尾直接继续即可；若后续还有 20+ 轮，下轮可 `/compact <下一步>`（`0` Token 注入）"
                )
            return (
                f"> [!IMPORTANT]\n"
                f"> **Auto-Compact · Account Switch Detected (Cold Read)** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · `0%` cache hit  \n"
                f"> Direct continuation is fine for short wrap-up; if 20+ turns remain, consider `/compact <next-step>` next (`0` tokens injected)"
            )
        if lang == "zh":
            return (
                f"> [!NOTE]\n"
                f"> **Auto-Compact · 检测到刚切号（已直接放行）** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · 首轮 `0%` 命中  \n"
                f"> 当前上下文不高，直接继续最省额度（此时 `/compact` 仍会冷读且多花摘要输出），下轮起恢复热缓存"
            )
        return (
            f"> [!NOTE]\n"
            f"> **Auto-Compact · Account Switch Detected (Proceeding)** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · `0%` first-turn hit  \n"
            f"> Context is still lean — continuing directly saves quota vs cold `/compact`; warm cache resumes on the next turn"
        )

    if norm_style == "compact":
        if blocked:
            if tier == "handoff" and bool(info.get("autoCompactScheduled", False)):
                if lang == "zh":
                    return f"> 🛡️ **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · 已拦切号高成本冷读 · 已自动调度桌面 /compact（失败时手动 /compact 或 `handoff`；再发一次放行）"
                return f"> 🛡️ **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · blocked high-cost post-switch cold read · desktop /compact automatically scheduled (run /compact or `handoff` manually if held; resend once to proceed)"
            if tier == "handoff":
                if lang == "zh":
                    return f"> 🛡️ **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · 已拦切号高成本冷读 · 建议 `handoff` 或再发一次放行"
                return f"> 🛡️ **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · blocked high-cost post-switch cold read · `handoff` or resend"
            if lang == "zh":
                if tier == "high" and bool(info.get("autoCompactScheduled", False)):
                    return f"> 🛡️ **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · 已拦切号冷读 · 已自动调度桌面 /compact（失败时手动输入；再发一次放行）"
                return f"> 🛡️ **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · 已拦切号冷读 · 短任务再发放行 / 长任务 `/compact`"
            if tier == "high" and bool(info.get("autoCompactScheduled", False)):
                return f"> 🛡️ **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · blocked post-switch cold read · desktop /compact automatically scheduled (run /compact manually if held; resend once to proceed)"
            return f"> 🛡️ **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · blocked post-switch cold read · resend to proceed or `/compact`"
        if tier == "handoff":
            if lang == "zh":
                return f"> 🔄 **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · 切号冷读 · 建议下轮 `handoff`"
            return f"> 🔄 **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · post-switch cold read · `handoff` advised"
        if tier == "high":
            if lang == "zh":
                return f"> 🔄 **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · 切号冷读 · 长任务建议 `/compact`"
            return f"> 🔄 **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · post-switch cold read · `/compact` if long run"
        if lang == "zh":
            return f"> 🔄 **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · 切号首轮冷读 · 直接继续最省额度"
        return f"> 🔄 **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · post-switch cold read · continuing directly is cheapest"

    # style == "detailed"
    if blocked:
        if tier == "handoff" and bool(info.get("autoCompactScheduled", False)):
            if lang == "zh":
                return (
                    f"**[Auto-Compact] 已拦下切号后的高成本 0% 冷读（已自动调度桌面 `/compact`）**\n"
                    f"- 当前上下文：`{used_k} / {cap_k}`（**{pct_i}%**，已压缩 `{compactions}` 次）\n"
                    f"- 已拦下本轮高成本冷读并已自动调度桌面 `/compact`；若桌面注入失败或被安全闸门拦住，请手动输入 `/compact` 或 `handoff` 开新会话；如确认要继续旧会话，**再发一次即可直接放行**并取消自动压缩。"
                )
            return (
                f"**[Auto-Compact] Blocked high-cost 0% cold read after account switch — desktop `/compact` auto-scheduled**\n"
                f"- Current context: `{used_k} / {cap_k}` (**{pct_i}%**, `{compactions}` compactions)\n"
                f"- High-cost cold read blocked and desktop `/compact` has been automatically scheduled; if desktop injection fails or is held by a safety gate, run `/compact` or `handoff` manually, or **resend once to cancel and proceed directly**."
            )
        if tier == "handoff":
            if lang == "zh":
                return (
                    f"**[Auto-Compact] 已拦下切号后的高成本 0% 冷读**\n"
                    f"- 当前上下文：`{used_k} / {cap_k}`（**{pct_i}%**，已压缩 `{compactions}` 次）\n"
                    f"- 跨账号切换会 100% 丢失 KV 缓存；当前强烈建议直接 `handoff` 开新会话，或输入 `/compact`；如确认要继续旧会话，**再次发送即可直接放行**。"
                )
            return (
                f"**[Auto-Compact] Blocked high-cost 0% cold read after account switch**\n"
                f"- Current context: `{used_k} / {cap_k}` (**{pct_i}%**, `{compactions}` compactions)\n"
                f"- Account switches reset KV cache to 0%; start a clean `handoff` chat, run `/compact`, or **resend once to proceed**."
            )
        if tier == "high" and bool(info.get("autoCompactScheduled", False)):
            if lang == "zh":
                return (
                    f"**[Auto-Compact] 已拦下切号后的首轮冷读确认（已自动调度桌面 `/compact`）**\n"
                    f"- 当前上下文：`{used_k} / {cap_k}`（**{pct_i}%**，跨号首轮 `0%` 缓存命中）\n"
                    f"- 已拦下本轮冷读并已自动调度桌面 `/compact`；若桌面注入失败或被安全闸门拦住，请手动输入 `/compact <下一步>`；若预计 10 轮内收尾，**再发一次即可直接放行**并取消自动压缩。"
                )
            return (
                f"**[Auto-Compact] Post-account-switch cold-read confirmation — desktop `/compact` auto-scheduled**\n"
                f"- Current context: `{used_k} / {cap_k}` (**{pct_i}%**, `0%` cache hit on first post-switch call)\n"
                f"- Cold read blocked and desktop `/compact` has been automatically scheduled; if desktop injection fails or is held by a safety gate, run `/compact <next-step>` manually. **Resend once to cancel and proceed directly** if finishing soon."
            )
        if lang == "zh":
            return (
                f"**[Auto-Compact] 已拦下切号后的首轮冷读确认**\n"
                f"- 当前上下文：`{used_k} / {cap_k}`（**{pct_i}%**，跨号首轮 `0%` 缓存命中）\n"
                f"- 如果预计 10 轮内收尾，**再发一次即可直接放行**；如果还有 20+ 轮重任务，建议先 `/compact <下一步>` 或 `handoff` 开新会话。"
            )
        return (
            f"**[Auto-Compact] Post-account-switch cold-read confirmation**\n"
            f"- Current context: `{used_k} / {cap_k}` (**{pct_i}%**, `0%` cache hit on first post-switch call)\n"
            f"- **Resend once to proceed** if finishing soon; otherwise run `/compact <next-step>` or start a `handoff` chat."
        )

    if tier == "handoff":
        if lang == "zh":
            return (
                f"**[Auto-Compact] 检测到刚切换账号（本轮高上下文 0% 冷读）**\n"
                f"- 当前上下文：`{used_k} / {cap_k}`（**{pct_i}%**，已压缩 `{compactions}` 次）\n"
                f"- 建议本节点结束后尽快 `handoff` 开新会话。（零 Token 注入）"
            )
        return (
            f"**[Auto-Compact] Account switch detected (high-context 0% cold read)**\n"
            f"- Current context: `{used_k} / {cap_k}` (**{pct_i}%**, `{compactions}` compactions)\n"
            f"- Consider starting a clean `handoff` conversation after this turn. *(0 tokens injected.)*"
        )
    if tier == "high":
        if lang == "zh":
            return (
                f"**[Auto-Compact] 检测到刚切换账号（本轮中高上下文 0% 冷读）**\n"
                f"- 当前上下文：`{used_k} / {cap_k}`（**{pct_i}%**）\n"
                f"- 短任务直接继续即可；若还有较多轮次，可在本轮结束后 `/compact <下一步>`。（零 Token 注入）"
            )
        return (
            f"**[Auto-Compact] Account switch detected (0% cold read)**\n"
            f"- Current context: `{used_k} / {cap_k}` (**{pct_i}%**)\n"
            f"- Fine to continue for a short wrap-up; if many turns remain, run `/compact <next-step>` next. *(0 tokens injected.)*"
        )
    if lang == "zh":
        return (
            f"**[Auto-Compact] 检测到刚切换账号（已直接放行）**\n"
            f"- 当前上下文：`{used_k} / {cap_k}`（**{pct_i}%**，首轮 `0%` 缓存命中）\n"
            f"- 低中上下文下直接继续最省额度（此时 `/compact` 同样会冷读且额外消耗摘要输出），下一轮即可恢复热缓存。（零 Token 注入）"
        )
    return (
        f"**[Auto-Compact] Account switch detected (proceeding)**\n"
        f"- Current context: `{used_k} / {cap_k}` (**{pct_i}%**, `0%` cache hit on first call)\n"
        f"- Continuing directly is cheapest at lean context (cold `/compact` adds summary output + a second cold read); warm cache resumes next turn. *(0 tokens injected.)*"
    )


def _build_account_switch_plain_block(tier: str, info: Dict[str, Any], lang: str) -> str:
    used_k = f"{info.get('totalInput', 0) / 1000.0:.1f}k"
    cap_k = f"{info.get('ctxCap', DEFAULT_CTX_CAP) // 1000}k"
    pct_i = int(round(float(info.get("pct", 0.0))))
    auto_scheduled = bool(info.get("autoCompactScheduled", False))
    if lang == "zh":
        if tier == "handoff" and auto_scheduled:
            hint = "已自动调度桌面 /compact；若桌面注入失败或被安全闸门拦截，请手动输入 /compact 或 handoff 开新会话，再发一次将直接放行并取消自动压缩"
        elif tier == "handoff":
            hint = "建议 handoff 开新会话或输入 /compact，再发一次将直接放行"
        elif tier == "high" and auto_scheduled:
            hint = "已自动调度桌面 /compact；若桌面注入失败或被安全闸门拦截，请手动输入 /compact，再发一次将直接放行并取消自动压缩"
        else:
            hint = "短任务再发一次直接放行，长任务可先输入 /compact"
        return f"[Auto-Compact] 已拦下切号后高上下文 0% 冷读 ({pct_i}%, {used_k}/{cap_k})：{hint}。"
    if tier == "handoff" and auto_scheduled:
        hint = "desktop /compact automatically scheduled (run /compact or handoff manually if held by a safety gate); resend once to cancel and proceed"
    elif tier == "handoff":
        hint = "handoff or /compact recommended; resend once to proceed"
    elif tier == "high" and auto_scheduled:
        hint = "desktop /compact automatically scheduled (run /compact manually if held by a safety gate); resend once to cancel and proceed"
    else:
        hint = "resend once to proceed or run /compact"
    return f"[Auto-Compact] Blocked post-account-switch 0% cold read ({pct_i}%, {used_k}/{cap_k}): {hint}."


def _idle_minutes_label(info: Dict[str, Any]) -> str:
    try:
        val = float(info.get("idleMinutes", 0.0) or 0.0)
    except (TypeError, ValueError, OverflowError):
        val = 0.0
    if not math.isfinite(val) or val < 0:
        val = 0.0
    rounded = round(val, 1)
    if abs(rounded - round(rounded)) < 1e-9:
        return str(int(round(rounded)))
    return f"{rounded:.1f}"


def build_idle_cold_read_notice(
    tier: str,
    info: Dict[str, Any],
    lang: str,
    style: str = "card",
    blocked: bool = False,
) -> str:
    norm_style = str(style or "card").strip().lower()
    if norm_style == "off":
        return ""
    if norm_style not in _VALID_NOTICE_STYLES:
        norm_style = "card"

    used_k = f"{info.get('totalInput', 0) / 1000.0:.1f}k"
    cap_k = f"{info.get('ctxCap', DEFAULT_CTX_CAP) // 1000}k"
    pct_val = float(info.get("pct", 0.0))
    pct_i = int(round(pct_val))
    compactions = int(info.get("compactionCount", 0))
    minutes = _idle_minutes_label(info)
    bar = render_progress_bar(pct_val, width=10)

    if norm_style == "card":
        if blocked:
            if tier == "handoff" and bool(info.get("autoCompactScheduled", False)):
                if lang == "zh":
                    return (
                        f"> [!WARNING]\n"
                        f"> **Auto-Compact · 已拦下长时间闲置后的高成本冷读（已自动调度桌面 `/compact`）** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · 已闲置 {minutes} 分钟 · 已压 `{compactions}` 次  \n"
                        f"> 闲置后服务端 KV 缓存已过期，本轮为 `0%` 冷读；已拦下本轮高成本冷读并已自动调度桌面 `/compact`；若桌面注入失败或被安全闸门拦住，请手动输入 `/compact` 或 `handoff` 开新会话（**再发一次将直接放行**并取消自动压缩）"
                    )
                return (
                    f"> [!WARNING]\n"
                    f"> **Auto-Compact · Blocked High-Cost Cold Read After Idle — Desktop `/compact` Auto-Scheduled** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · idle {minutes}m · `{compactions}` compactions  \n"
                    f"> Server-side KV cache expired while idle; this turn is a `0%` cold read. High-cost cold read blocked and desktop `/compact` has been automatically scheduled; if desktop injection fails or is held by a safety gate, run `/compact` or `handoff` manually (**resend once to cancel and proceed directly**)"
                )
            if tier == "handoff":
                if lang == "zh":
                    return (
                        f"> [!WARNING]\n"
                        f"> **Auto-Compact · 已拦下长时间闲置后的高成本冷读** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · 已闲置 {minutes} 分钟 · 已压 `{compactions}` 次  \n"
                        f"> 闲置后服务端 KV 缓存已过期，本轮为 `0%` 冷读；建议直接 `handoff` 开新会话或先 `/compact` 避免冷读（**再发一次将直接放行**）"
                    )
                return (
                    f"> [!WARNING]\n"
                    f"> **Auto-Compact · Blocked High-Cost Cold Read After Idle** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · idle {minutes}m · `{compactions}` compactions  \n"
                    f"> Server-side KV cache expired while idle; this turn is a `0%` cold read. Prefer `handoff` for a clean chat or run `/compact` to avoid the cold read (**resend once to proceed**)"
                )
            if tier == "high" and bool(info.get("autoCompactScheduled", False)):
                if lang == "zh":
                    return (
                        f"> [!IMPORTANT]\n"
                        f"> **Auto-Compact · 已拦下长时间闲置后的冷读确认（已自动调度桌面 `/compact`）** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · 已闲置 {minutes} 分钟  \n"
                        f"> 已拦下本轮冷读并已自动调度桌面 `/compact`；若桌面注入失败或被安全闸门拦住，请手动输入 `/compact <下一步>`（预计很快收尾可**再发一次直接放行**并取消自动压缩）"
                    )
                return (
                    f"> [!IMPORTANT]\n"
                    f"> **Auto-Compact · Idle Cold-Read Confirmation — Desktop `/compact` Auto-Scheduled** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · idle {minutes}m  \n"
                    f"> Idle cold read blocked and desktop `/compact` has been automatically scheduled; if desktop injection fails or is held by a safety gate, run `/compact <next-step>` manually (**resend once to cancel and proceed directly**)"
                )
            if lang == "zh":
                return (
                    f"> [!IMPORTANT]\n"
                    f"> **Auto-Compact · 已拦下长时间闲置后的冷读确认** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · 已闲置 {minutes} 分钟  \n"
                    f"> 闲置后 KV 缓存已过期；建议先 `/compact <下一步>` 避免高成本 `0%` 冷读（预计很快收尾可**再发一次直接放行**）"
                )
            return (
                f"> [!IMPORTANT]\n"
                f"> **Auto-Compact · Idle Cold-Read Confirmation** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · idle {minutes}m  \n"
                f"> KV cache expired during idle; run `/compact <next-step>` to avoid a costly `0%` cold read (**resend once to proceed**)"
            )

        if tier == "handoff":
            if lang == "zh":
                return (
                    f"> [!WARNING]\n"
                    f"> **Auto-Compact · 久置冷读提醒（不拦截）** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · 已闲置 {minutes} 分钟 · 已压 `{compactions}` 次  \n"
                    f"> 闲置较久后 KV 缓存可能已过期，建议 `handoff` 开新会话或先 `/compact` 避免高成本 `0%` 冷读（仅提醒，不拦截本轮）"
                )
            return (
                f"> [!WARNING]\n"
                f"> **Auto-Compact · Idle Cold-Read Advisory (Non-Blocking)** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · idle {minutes}m · `{compactions}` compactions  \n"
                f"> KV cache likely expired during idle — `handoff` to a clean chat or run `/compact` to avoid a costly `0%` cold read (advisory only; not blocking this turn)"
            )
        if lang == "zh":
            return (
                f"> [!IMPORTANT]\n"
                f"> **Auto-Compact · 久置冷读提醒（不拦截）** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · 已闲置 {minutes} 分钟  \n"
                f"> 闲置 {minutes} 分钟后 KV 缓存可能已过期，继续前先 `/compact <下一步>` 可避免高成本 `0%` 冷读（仅提示，不拦截本轮）"
            )
        return (
            f"> [!IMPORTANT]\n"
            f"> **Auto-Compact · Idle Cold-Read Advisory (Non-Blocking)** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · idle {minutes}m  \n"
            f"> KV cache likely expired after idle {minutes}m — run `/compact <next-step>` before continuing to avoid a costly `0%` cold read (advisory only; not blocking)"
        )

    if norm_style == "compact":
        if blocked:
            if tier == "handoff" and bool(info.get("autoCompactScheduled", False)):
                if lang == "zh":
                    return f"> **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · 已闲置 {minutes} 分钟 · 已拦久置高成本冷读 · 已自动调度桌面 /compact（失败时手动 /compact 或 `handoff`；再发一次放行）"
                return f"> **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · idle {minutes}m · blocked idle cold read · desktop /compact automatically scheduled (run /compact or `handoff` manually if held; resend once to proceed)"
            if tier == "handoff":
                if lang == "zh":
                    return f"> **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · 已闲置 {minutes} 分钟 · 已拦久置高成本冷读 · `handoff` 或 `/compact` 避免冷读（再发一次放行）"
                return f"> **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · idle {minutes}m · blocked idle cold read · `handoff` or `/compact` avoids cold read (resend once to proceed)"
            if lang == "zh":
                if tier == "high" and bool(info.get("autoCompactScheduled", False)):
                    return f"> **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · 已闲置 {minutes} 分钟 · 已拦久置冷读 · 已自动调度桌面 /compact（失败时手动输入；再发一次放行）"
                return f"> **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · 已闲置 {minutes} 分钟 · 已拦久置冷读 · `/compact` 避免冷读 / 再发一次放行"
            if tier == "high" and bool(info.get("autoCompactScheduled", False)):
                return f"> **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · idle {minutes}m · blocked idle cold read · desktop /compact automatically scheduled (run /compact manually if held; resend once to proceed)"
            return f"> **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · idle {minutes}m · blocked idle cold read · `/compact` avoids cold read / resend once to proceed"
        if tier == "handoff":
            if lang == "zh":
                return f"> **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · 已闲置 {minutes} 分钟 · 久置冷读提醒（不拦截）· 建议 `handoff`"
            return f"> **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · idle {minutes}m · idle cold read advisory (non-blocking) · `handoff` advised"
        if lang == "zh":
            return f"> **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · 已闲置 {minutes} 分钟 · 久置冷读提醒（不拦截）· 建议 `/compact` 避免冷读"
        return f"> **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · idle {minutes}m · idle cold read advisory (non-blocking) · `/compact` avoids cold read"

    # style == "detailed"
    if blocked:
        if tier == "handoff" and bool(info.get("autoCompactScheduled", False)):
            if lang == "zh":
                return (
                    f"**[Auto-Compact] 已拦下长时间闲置后的高成本 0% 冷读（已自动调度桌面 `/compact`）**\n"
                    f"- 当前上下文：`{used_k} / {cap_k}`（**{pct_i}%**，已压缩 `{compactions}` 次）· 已闲置 {minutes} 分钟\n"
                    f"- 已拦下本轮高成本冷读并已自动调度桌面 `/compact`；若桌面注入失败或被安全闸门拦住，请手动输入 `/compact` 或 `handoff` 开新会话；如确认要继续旧会话，**再发一次即可直接放行**并取消自动压缩。"
                )
            return (
                f"**[Auto-Compact] Blocked high-cost 0% cold read after long idle — desktop `/compact` auto-scheduled**\n"
                f"- Current context: `{used_k} / {cap_k}` (**{pct_i}%**, `{compactions}` compactions) · idle {minutes}m\n"
                f"- High-cost cold read blocked and desktop `/compact` has been automatically scheduled; if desktop injection fails or is held by a safety gate, run `/compact` or `handoff` manually, or **resend once to cancel and proceed directly**."
            )
        if tier == "handoff":
            if lang == "zh":
                return (
                    f"**[Auto-Compact] 已拦下长时间闲置后的高成本 0% 冷读**\n"
                    f"- 当前上下文：`{used_k} / {cap_k}`（**{pct_i}%**，已压缩 `{compactions}` 次）· 已闲置 {minutes} 分钟\n"
                    f"- 长时间闲置后服务端 KV 缓存已过期；强烈建议直接 `handoff` 开新会话或先输入 `/compact` 避免冷读；如确认要继续旧会话，**再次发送即可直接放行**。"
                )
            return (
                f"**[Auto-Compact] Blocked high-cost 0% cold read after long idle**\n"
                f"- Current context: `{used_k} / {cap_k}` (**{pct_i}%**, `{compactions}` compactions) · idle {minutes}m\n"
                f"- Server-side KV cache expired while idle; start a clean `handoff` chat or run `/compact` to avoid the cold read, or **resend once to proceed**."
            )
        if tier == "high" and bool(info.get("autoCompactScheduled", False)):
            if lang == "zh":
                return (
                    f"**[Auto-Compact] 已拦下长时间闲置后的冷读确认（已自动调度桌面 `/compact`）**\n"
                    f"- 当前上下文：`{used_k} / {cap_k}`（**{pct_i}%**）· 已闲置 {minutes} 分钟\n"
                    f"- 已拦下本轮冷读并已自动调度桌面 `/compact`；若桌面注入失败或被安全闸门拦住，请手动输入 `/compact <下一步>`，或**再发一次直接放行**并取消自动压缩。"
                )
            return (
                f"**[Auto-Compact] Idle cold-read confirmation — desktop `/compact` auto-scheduled**\n"
                f"- Current context: `{used_k} / {cap_k}` (**{pct_i}%**) · idle {minutes}m\n"
                f"- Idle cold read blocked and desktop `/compact` has been automatically scheduled; if desktop injection fails or is held by a safety gate, run `/compact <next-step>` manually, or **resend once to cancel and proceed directly**."
            )
        if lang == "zh":
            return (
                f"**[Auto-Compact] 已拦下长时间闲置后的冷读确认**\n"
                f"- 当前上下文：`{used_k} / {cap_k}`（**{pct_i}%**）· 已闲置 {minutes} 分钟\n"
                f"- 闲置后 KV 缓存已过期，本轮为 `0%` 冷读；建议先 `/compact <下一步>` 避免高成本冷读，或**再发一次直接放行**。"
            )
        return (
            f"**[Auto-Compact] Idle cold-read confirmation**\n"
            f"- Current context: `{used_k} / {cap_k}` (**{pct_i}%**) · idle {minutes}m\n"
            f"- KV cache expired during idle (`0%` cold read); run `/compact <next-step>` to avoid the cold read, or **resend once to proceed**."
        )

    if tier == "handoff":
        if lang == "zh":
            return (
                f"**[Auto-Compact] 长时间闲置后的高成本冷读提醒（不拦截）**\n"
                f"- 当前上下文：`{used_k} / {cap_k}`（**{pct_i}%**，已压缩 `{compactions}` 次）· 已闲置 {minutes} 分钟\n"
                f"- KV 缓存可能已过期，建议本节点后 `handoff` 开新会话，或先 `/compact` 避免高成本 `0%` 冷读。（仅提醒，不拦截本轮）"
            )
        return (
            f"**[Auto-Compact] Idle cold-read advisory at handoff tier (non-blocking)**\n"
            f"- Current context: `{used_k} / {cap_k}` (**{pct_i}%**, `{compactions}` compactions) · idle {minutes}m\n"
            f"- KV cache likely expired; consider a clean `handoff` chat or run `/compact` to avoid a costly `0%` cold read. *(Advisory only; not blocking.)*"
        )
    if lang == "zh":
        return (
            f"**[Auto-Compact] 长时间闲置后的冷读提醒（不拦截）**\n"
            f"- 当前上下文：`{used_k} / {cap_k}`（**{pct_i}%**）· 已闲置 {minutes} 分钟\n"
            f"- 闲置后 KV 缓存可能已过期，继续前先 `/compact <下一步>` 可避免高成本 `0%` 冷读。（仅提示，不拦截本轮）"
        )
    return (
        f"**[Auto-Compact] Idle cold-read advisory (non-blocking)**\n"
        f"- Current context: `{used_k} / {cap_k}` (**{pct_i}%**) · idle {minutes}m\n"
        f"- KV cache likely expired during idle — run `/compact <next-step>` before continuing to avoid a costly `0%` cold read. *(Advisory only; not blocking.)*"
    )


def _build_idle_cold_plain_block(tier: str, info: Dict[str, Any], lang: str) -> str:
    used_k = f"{info.get('totalInput', 0) / 1000.0:.1f}k"
    cap_k = f"{info.get('ctxCap', DEFAULT_CTX_CAP) // 1000}k"
    pct_i = int(round(float(info.get("pct", 0.0))))
    minutes = _idle_minutes_label(info)
    auto_scheduled = bool(info.get("autoCompactScheduled", False))
    if lang == "zh":
        if tier == "handoff" and auto_scheduled:
            hint = "已自动调度桌面 /compact；若桌面注入失败或被安全闸门拦截，请手动输入 /compact 或 handoff 开新会话，再发一次将直接放行并取消自动压缩"
        elif tier == "handoff":
            hint = "建议 handoff 开新会话或输入 /compact，再发一次将直接放行"
        elif tier == "high" and auto_scheduled:
            hint = "已自动调度桌面 /compact；若桌面注入失败或被安全闸门拦截，请手动输入 /compact，再发一次将直接放行并取消自动压缩"
        else:
            hint = "建议先输入 /compact 避免冷读，再发一次将直接放行"
        return f"[Auto-Compact] 已拦下长时间闲置后的高成本冷读 ({pct_i}%, {used_k}/{cap_k}, 已闲置 {minutes} 分钟)：{hint}。"
    if tier == "handoff" and auto_scheduled:
        hint = "desktop /compact automatically scheduled (run /compact or handoff manually if held by a safety gate); resend once to cancel and proceed"
    elif tier == "handoff":
        hint = "handoff or /compact recommended; resend once to proceed"
    elif tier == "high" and auto_scheduled:
        hint = "desktop /compact automatically scheduled (run /compact manually if held by a safety gate); resend once to cancel and proceed"
    else:
        hint = "run /compact to avoid the cold read, or resend once to proceed"
    return f"[Auto-Compact] Blocked costly cold read after long idle ({pct_i}%, {used_k}/{cap_k}, idle {minutes}m): {hint}."


def build_model_switch_notice(
    tier: str,
    info: Dict[str, Any],
    lang: str,
    style: str = "card",
    blocked: bool = False,
) -> str:
    norm_style = str(style or "card").strip().lower()
    if norm_style == "off":
        return ""
    if norm_style not in _VALID_NOTICE_STYLES:
        norm_style = "card"

    used_k = f"{info.get('totalInput', 0) / 1000.0:.1f}k"
    cap_k = f"{info.get('ctxCap', DEFAULT_CTX_CAP) // 1000}k"
    pct_val = float(info.get("pct", 0.0))
    pct_i = int(round(pct_val))
    compactions = int(info.get("compactionCount", 0))
    from_lbl = format_model_display(info.get("fromModel"))
    to_lbl = format_model_display(info.get("toModel"))
    route = f"{from_lbl} → {to_lbl}"
    bar = render_progress_bar(pct_val, width=10)

    if norm_style == "card":
        if blocked:
            if tier == "handoff":
                if lang == "zh":
                    return (
                        f"> [!WARNING]\n"
                        f"> **Auto-Compact · 已拦下切模型高成本冷读** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · `{route}` · 已压 `{compactions}` 次  \n"
                        f"> 切换模型首轮为 `0%` 冷读；强烈建议直接 `/handoff` 开新短对话（或先 `/compact`）避免高成本冷读（**再发一次将直接放行**）"
                    )
                return (
                    f"> [!WARNING]\n"
                    f"> **Auto-Compact · Blocked High-Cost Model-Switch Cold Read** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · `{route}` · `{compactions}` compactions  \n"
                    f"> Switching models triggers a `0%` cold read; prefer `/handoff` into a fresh chat (or `/compact` first) to avoid burning quota (**resend once to proceed**)"
                )
            if lang == "zh":
                return (
                    f"> [!IMPORTANT]\n"
                    f"> **Auto-Compact · 已拦下切模型冷读确认** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · `{route}`  \n"
                    f"> 切换模型首轮为 `0%` 冷读；建议先 `/handoff` 开新短对话或 `/compact <下一步>`（确认继续请**再发一次直接放行**）"
                )
            return (
                f"> [!IMPORTANT]\n"
                f"> **Auto-Compact · Model-Switch Cold-Read Confirmation** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · `{route}`  \n"
                f"> Switching models triggers a `0%` cold read; start a `/handoff` chat or run `/compact <next-step>` first (**resend once to proceed**)"
            )

        if tier == "handoff":
            if lang == "zh":
                return (
                    f"> [!WARNING]\n"
                    f"> **Auto-Compact · 切模型冷读提醒（不拦截）** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · `{route}` · 已压 `{compactions}` 次  \n"
                    f"> 切换模型将触发 `0%` 冷读，建议尽快 `/handoff` 开新短对话或 `/compact`（仅提醒，不拦截本轮）"
                )
            return (
                f"> [!WARNING]\n"
                f"> **Auto-Compact · Model-Switch Cold-Read Advisory (Non-Blocking)** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · `{route}` · `{compactions}` compactions  \n"
                f"> Switching models triggers a `0%` cold read — consider `/handoff` into a fresh chat or `/compact` (advisory only; not blocking)"
            )
        if lang == "zh":
            return (
                f"> [!IMPORTANT]\n"
                f"> **Auto-Compact · 切模型冷读提醒（不拦截）** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · `{route}`  \n"
                f"> 切换模型将触发 `0%` 冷读，长任务建议先 `/handoff` 或 `/compact <下一步>`（仅提示，不拦截本轮）"
            )
        return (
            f"> [!IMPORTANT]\n"
            f"> **Auto-Compact · Model-Switch Cold-Read Advisory (Non-Blocking)** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · `{route}`  \n"
            f"> Switching models triggers a `0%` cold read — consider `/handoff` or `/compact <next-step>` for longer work (advisory only; not blocking)"
        )

    if norm_style == "compact":
        if blocked:
            if tier == "handoff":
                if lang == "zh":
                    return f"> **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · `{route}` · 已拦切模型高成本冷读 · 建议 `/handoff` 或 `/compact`（再发一次放行）"
                return f"> **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · `{route}` · blocked model-switch cold read · `/handoff` or `/compact` advised (resend once to proceed)"
            if lang == "zh":
                return f"> **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · `{route}` · 已拦切模型冷读 · `/handoff` 或 `/compact` / 再发一次放行"
            return f"> **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · `{route}` · blocked model-switch cold read · `/handoff` or `/compact` / resend once to proceed"
        if tier == "handoff":
            if lang == "zh":
                return f"> **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · `{route}` · 切模型冷读提醒（不拦截）· 建议 `/handoff`"
            return f"> **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · `{route}` · model-switch cold read advisory (non-blocking) · `/handoff` advised"
        if lang == "zh":
            return f"> **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · `{route}` · 切模型冷读提醒（不拦截）· 建议 `/compact` 或 `/handoff`"
        return f"> **Auto-Compact** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · `{route}` · model-switch cold read advisory (non-blocking) · `/compact` or `/handoff` advised"

    # style == "detailed"
    if blocked:
        if tier == "handoff":
            if lang == "zh":
                return (
                    f"**[Auto-Compact] 已拦下切模型后的高成本 0% 冷读**\n"
                    f"- 模型切换：`{route}` · 当前上下文：`{used_k} / {cap_k}`（**{pct_i}%**，已压缩 `{compactions}` 次）\n"
                    f"- 跨模型切换首轮为 `0%` 冷读；强烈建议直接 `/handoff` 开新短对话（或先 `/compact`）避免高成本重读；如确认继续，**再次发送即可直接放行**。"
                )
            return (
                f"**[Auto-Compact] Blocked high-cost 0% cold read on model switch**\n"
                f"- Model switch: `{route}` · Current context: `{used_k} / {cap_k}` (**{pct_i}%**, `{compactions}` compactions)\n"
                f"- Switching models causes a `0%` cold read; start a clean `/handoff` chat (or run `/compact` first), or **resend once to proceed**."
            )
        if lang == "zh":
            return (
                f"**[Auto-Compact] 已拦下切模型后的冷读确认**\n"
                f"- 模型切换：`{route}` · 当前上下文：`{used_k} / {cap_k}`（**{pct_i}%**）\n"
                f"- 切换模型首轮为 `0%` 冷读；建议先 `/handoff` 开新短对话或 `/compact <下一步>`，如确认继续请**再发一次直接放行**。"
            )
        return (
            f"**[Auto-Compact] Model-switch cold-read confirmation**\n"
            f"- Model switch: `{route}` · Current context: `{used_k} / {cap_k}` (**{pct_i}%**)\n"
            f"- Switching models triggers a `0%` cold read; start a `/handoff` chat or run `/compact <next-step>`, or **resend once to proceed**."
        )

    if tier == "handoff":
        if lang == "zh":
            return (
                f"**[Auto-Compact] 切模型后的高成本冷读提醒（不拦截）**\n"
                f"- 模型切换：`{route}` · 当前上下文：`{used_k} / {cap_k}`（**{pct_i}%**，已压缩 `{compactions}` 次）\n"
                f"- 跨模型首轮为 `0%` 冷读，建议尽快 `/handoff` 开新短对话或 `/compact`。（仅提醒，不拦截本轮）"
            )
        return (
            f"**[Auto-Compact] Model-switch cold-read advisory at handoff tier (non-blocking)**\n"
            f"- Model switch: `{route}` · Current context: `{used_k} / {cap_k}` (**{pct_i}%**, `{compactions}` compactions)\n"
            f"- Switching models triggers a `0%` cold read; consider a clean `/handoff` chat or `/compact`. *(Advisory only; not blocking.)*"
        )
    if lang == "zh":
        return (
            f"**[Auto-Compact] 切模型后的冷读提醒（不拦截）**\n"
            f"- 模型切换：`{route}` · 当前上下文：`{used_k} / {cap_k}`（**{pct_i}%**）\n"
            f"- 跨模型首轮为 `0%` 冷读，继续长任务前建议先 `/handoff` 或 `/compact <下一步>`。（仅提示，不拦截本轮）"
        )
    return (
        f"**[Auto-Compact] Model-switch cold-read advisory (non-blocking)**\n"
        f"- Model switch: `{route}` · Current context: `{used_k} / {cap_k}` (**{pct_i}%**)\n"
        f"- Switching models triggers a `0%` cold read; consider `/handoff` or `/compact <next-step>` before longer work. *(Advisory only; not blocking.)*"
    )


def _build_model_switch_plain_block(tier: str, info: Dict[str, Any], lang: str) -> str:
    used_k = f"{info.get('totalInput', 0) / 1000.0:.1f}k"
    cap_k = f"{info.get('ctxCap', DEFAULT_CTX_CAP) // 1000}k"
    pct_i = int(round(float(info.get("pct", 0.0))))
    route = f"{format_model_display(info.get('fromModel'))} -> {format_model_display(info.get('toModel'))}"
    if lang == "zh":
        hint = (
            "建议 /handoff 开新短对话或先 /compact，再发一次将直接放行"
            if tier == "handoff"
            else "建议先 /handoff 或 /compact 避免冷读，再发一次将直接放行"
        )
        return f"[Auto-Compact] 已拦下切模型高成本 0% 冷读 ({route}, {pct_i}%, {used_k}/{cap_k})：{hint}。"
    hint = (
        "/handoff or /compact recommended; resend once to proceed"
        if tier == "handoff"
        else "run /handoff or /compact to avoid the cold read, or resend once to proceed"
    )
    return f"[Auto-Compact] Blocked costly 0% cold read on model switch ({route}, {pct_i}%, {used_k}/{cap_k}): {hint}."


def _build_toast_message(notice_type: str, info: Dict[str, Any], lang: str) -> Tuple[str, str]:
    used_k = f"{info.get('totalInput', 0) / 1000.0:.1f}k"
    cap_k = f"{info.get('ctxCap', DEFAULT_CTX_CAP) // 1000}k"
    pct_i = int(round(float(info.get("pct", 0.0))))
    compactions = int(info.get("compactionCount", 0))

    if notice_type == "triggered":
        conv_title = str(info.get("expectedTitle", "") or "").strip()
        if lang == "zh":
            title = "Auto-Compact · 已触发 /compact"
            body = f"{pct_i}% ({used_k}/{cap_k})" + (f" · {conv_title}" if conv_title else "")
            return title, body
        title = "Auto-Compact · /compact Triggered"
        body = f"{pct_i}% ({used_k}/{cap_k})" + (f" · {conv_title}" if conv_title else "")
        return title, body

    if notice_type == "account_switch_blocked":
        tier = str(info.get("tier", "high"))
        if lang == "zh":
            hint = "建议 handoff 或 /compact（再发一次放行）" if tier == "handoff" else "短任务再发放行 / 长任务 /compact"
            return (
                "Auto-Compact · 已拦下切号冷读",
                f"{pct_i}% ({used_k}/{cap_k}) · 切号首轮 0% 命中 · {hint}",
            )
        hint = "handoff or /compact (resend to proceed)" if tier == "handoff" else "resend to proceed or /compact"
        return (
            "Auto-Compact · Blocked Post-Switch Cold Read",
            f"{pct_i}% ({used_k}/{cap_k}) · 0% cache hit · {hint}",
        )

    if notice_type == "account_switch_advise":
        tier = str(info.get("tier", "low"))
        if lang == "zh":
            hint = "直接继续最省额度" if tier == "low" else ("建议下轮 handoff" if tier == "handoff" else "长任务可考虑 /compact")
            return (
                "Auto-Compact · 检测到刚切号",
                f"{pct_i}% ({used_k}/{cap_k}) · 首轮 0% 冷读 · {hint}",
            )
        hint = "continuing directly is cheapest" if tier == "low" else ("handoff advised" if tier == "handoff" else "/compact if long run")
        return (
            "Auto-Compact · Account Switch Detected",
            f"{pct_i}% ({used_k}/{cap_k}) · 0% cold read · {hint}",
        )

    if notice_type in ("idle_blocked", "idle_advised"):
        tier = str(info.get("tier", "high"))
        minutes = _idle_minutes_label(info)
        blocked = notice_type == "idle_blocked"
        if lang == "zh":
            if blocked:
                hint = (
                    "建议 handoff 或 /compact 避免冷读（再发一次放行）"
                    if tier == "handoff"
                    else "建议 /compact 避免冷读（再发一次放行）"
                )
                return (
                    "Auto-Compact · 已拦下久置冷读",
                    f"{pct_i}% ({used_k}/{cap_k}) · 已闲置 {minutes} 分钟 · {hint}",
                )
            hint = "建议 handoff 开新会话" if tier == "handoff" else "建议 /compact 避免冷读"
            return (
                "Auto-Compact · 久置冷读提醒（不拦截）",
                f"{pct_i}% ({used_k}/{cap_k}) · 已闲置 {minutes} 分钟 · {hint}",
            )
        if blocked:
            hint = "handoff or /compact (resend to proceed)" if tier == "handoff" else "/compact to avoid cold read (resend to proceed)"
            return (
                "Auto-Compact · Blocked Idle Cold Read",
                f"{pct_i}% ({used_k}/{cap_k}) · idle {minutes}m · {hint}",
            )
        hint = "handoff advised" if tier == "handoff" else "/compact avoids cold read"
        return (
            "Auto-Compact · Idle Cold Read Advisory",
            f"{pct_i}% ({used_k}/{cap_k}) · idle {minutes}m · non-blocking · {hint}",
        )

    if notice_type == "auto_handoff":
        ho_mode = str(info.get("mode", "auto"))
        trigger_kind = str(info.get("triggerKind", "compaction_limit"))
        is_headless = trigger_kind == "headless_fallback"
        if lang == "zh":
            if is_headless:
                if ho_mode == "auto":
                    return (
                        "Auto-Compact · 后台无界面兜底自动交接",
                        f"{pct_i}% ({used_k}/{cap_k}) · 后台滞留未压 · 正在生成交接文档（如有未完成任务将自动开新会话）",
                    )
                return (
                    "Auto-Compact · 后台无界面兜底交接草案",
                    f"{pct_i}% ({used_k}/{cap_k}) · 后台滞留未压 · 正在生成交接文档并等待确认",
                )
            if ho_mode == "auto":
                return (
                    "Auto-Compact · 已触发自动交接开新会话",
                    f"{pct_i}% ({used_k}/{cap_k}) · 已压 {compactions} 次 · 正在生成交接文档（如有未完成任务将自动开新会话）",
                )
            return (
                "Auto-Compact · 已触发交接文档生成",
                f"{pct_i}% ({used_k}/{cap_k}) · 已压 {compactions} 次 · 正在生成交接文档并等待确认",
            )
        if is_headless:
            if ho_mode == "auto":
                return (
                    "Auto-Compact · Headless Background Auto-Handoff",
                    f"{pct_i}% ({used_k}/{cap_k}) · Stalled in background · Writing handoff (opening fresh session only if unfinished work remains)",
                )
            return (
                "Auto-Compact · Headless Background Handoff Draft",
                f"{pct_i}% ({used_k}/{cap_k}) · Stalled in background · Writing handoff and waiting for confirmation",
            )
        if ho_mode == "auto":
            return (
                "Auto-Compact · Auto-Handoff Triggered",
                f"{pct_i}% ({used_k}/{cap_k}) · {compactions} compactions · Writing handoff (opening fresh session only if unfinished work remains)",
            )
        return (
            "Auto-Compact · Handoff Draft Triggered",
            f"{pct_i}% ({used_k}/{cap_k}) · {compactions} compactions · Writing handoff and waiting for confirmation",
        )

    if notice_type == "handoff_limit":
        if lang == "zh":
            return (
                "Auto-Compact · 已暂停自动压缩",
                f"{pct_i}% ({used_k}/{cap_k}) · 已达 {compactions} 次上限，建议 handoff 开新会话",
            )
        return (
            "Auto-Compact · Auto-Compact Paused",
            f"{pct_i}% ({used_k}/{cap_k}) · Reached {compactions}-compaction limit; handoff recommended",
        )

    reason_code = str(info.get("skipReason", "unknown"))
    if lang == "zh":
        reason_short = _SKIP_REASONS_SHORT_ZH.get(reason_code, reason_code)
        return (
            "Auto-Compact · 安全闸门已拦截",
            f"{pct_i}% ({used_k}/{cap_k}) · {reason_short} · 可手动输入 /compact",
        )
    reason_short = _SKIP_REASONS_SHORT_EN.get(reason_code, reason_code)
    return (
        "Auto-Compact · Safety Gate Held",
        f"{pct_i}% ({used_k}/{cap_k}) · {reason_short} · Run /compact manually",
    )


def _sanitize_single_line(text: Any, max_len: int) -> str:
    try:
        raw = str(text or "")
    except Exception:
        raw = ""
    cleaned = re.sub(r"[\r\n\t]+", " ", raw)
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:max_len]


def send_desktop_toast(title: str, body: str, locale: Optional[str] = None) -> bool:
    """Fire a non-blocking, zero-dependency native OS toast notification (fail-open)."""
    safe_title = _sanitize_single_line(title or "Auto-Compact", 120) or "Auto-Compact"
    safe_body = _sanitize_single_line(body, 240)
    locale_hint = _sanitize_single_line(locale or "", 32)
    try:
        import shutil
        import subprocess

        if sys.platform == "win32":
            from xml.sax.saxutils import escape as _xml_escape

            ps_exe = shutil.which("powershell.exe") or shutil.which("powershell") or "powershell.exe"
            ps_script = (
                "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null; "
                "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null; "
                "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument; "
                "$xml.LoadXml('<toast><visual><binding template=\"ToastText02\"><text id=\"1\">' + $env:AGY_TOAST_TITLE + '</text><text id=\"2\">' + $env:AGY_TOAST_BODY + '</text></binding></visual></toast>'); "
                "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml); "
                "$appId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe'; "
                "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show($toast)"
            )
            env = dict(os.environ)
            env["AGY_TOAST_TITLE"] = _xml_escape(safe_title)
            env["AGY_TOAST_BODY"] = _xml_escape(safe_body)
            if locale_hint:
                env["AGY_TOAST_LOCALE"] = locale_hint
            CREATE_NO_WINDOW = 0x08000000
            CREATE_NEW_PROCESS_GROUP = 0x00000200
            subprocess.Popen(
                [ps_exe, "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", ps_script],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                env=env,
                creationflags=CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP,
            )
            return True

        if sys.platform == "darwin":
            osascript_bin = shutil.which("osascript")
            if not osascript_bin:
                return False
            subprocess.Popen(
                [
                    osascript_bin,
                    "-e",
                    "on run argv",
                    "-e",
                    "display notification (item 2 of argv) with title (item 1 of argv)",
                    "-e",
                    "end run",
                    "--",
                    safe_title,
                    safe_body,
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                start_new_session=True,
            )
            return True

        notify_bin = shutil.which("notify-send")
        if notify_bin:
            subprocess.Popen(
                [notify_bin, "--", safe_title, safe_body],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                start_new_session=True,
            )
            return True
    except Exception:
        pass
    return False


# ---------------------------------------------------------------------------
# Detached worker launchers
# ---------------------------------------------------------------------------

def _detached_popen_kwargs() -> Dict[str, Any]:
    import subprocess

    kwargs: Dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        CREATE_NO_WINDOW = 0x08000000
        CREATE_NEW_PROCESS_GROUP = 0x00000200
        kwargs["creationflags"] = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    return kwargs


def spawn_trigger_worker(job: Dict[str, Any], worker_script: Optional[Path] = None) -> bool:
    import subprocess

    script = worker_script or (Path(__file__).resolve().parent / "trigger_worker.py")
    if not script.is_file():
        return False

    cmd = [sys.executable, str(script), "--job-json", json.dumps(job, ensure_ascii=True)]
    try:
        subprocess.Popen(cmd, **_detached_popen_kwargs())
        return True
    except Exception:
        return False


def spawn_queue_watcher(
    queue_path: Path,
    lock_path: Path,
    worker_script: Optional[Path] = None,
) -> bool:
    import subprocess

    script = worker_script or (Path(__file__).resolve().parent / "trigger_worker.py")
    if not script.is_file():
        return False

    cmd = [
        sys.executable,
        str(script),
        "--watch-queue",
        str(queue_path),
        "--lock-path",
        str(lock_path),
    ]
    try:
        subprocess.Popen(cmd, **_detached_popen_kwargs())
        return True
    except Exception:
        return False


def _maybe_respawn_queue_watcher(
    app_data_dir: Path,
    now_ts: float,
    launcher=None,
) -> bool:
    """Cheaply respawn a dead background watcher when the shared queue is non-empty."""
    try:
        qpath = queue_file_path(app_data_dir)
        try:
            if qpath.stat().st_size <= 2:
                return False
        except OSError:
            return False
        bg_lock = bg_watcher_lock_path(qpath)
        if is_lock_file_active(bg_lock, BG_WATCHER_LOCK_MAX_AGE, now=now_ts):
            return False
        if launcher is not None:
            launcher(
                {
                    "mode": "watch_queue",
                    "queuePath": str(qpath),
                    "lockPath": str(bg_lock),
                    "enqueuedAt": now_ts,
                }
            )
        else:
            spawn_queue_watcher(qpath, bg_lock)
        return True
    except Exception:
        return False


def _build_desktop_compact_job(
    conversation_id: str,
    app_dir: Path,
    st_path: Path,
    summary: Dict[str, Any],
    metrics: Dict[str, Any],
    eff_cfg: Dict[str, Any],
    total_input: int,
    ctx_cap: int,
    pct: float,
    compactions: int,
    lang_hint: str,
) -> Dict[str, Any]:
    wait_sec = max(0, int(float(eff_cfg.get("waitForFocusSeconds", DEFAULT_CONFIG["waitForFocusSeconds"]))))
    bg_wait_sec = max(
        0,
        min(
            86400,
            int(float(eff_cfg.get("backgroundWaitSeconds", DEFAULT_CONFIG["backgroundWaitSeconds"]))),
        ),
    )
    poll_sec = max(0.2, float(eff_cfg.get("focusPollSeconds", DEFAULT_CONFIG["focusPollSeconds"])))
    raw_cache_hit = metrics.get("cacheHitPct")
    return {
        "conversationId": conversation_id,
        "appDataDir": str(app_dir),
        "statePath": str(st_path),
        "expectedTitle": summary.get("title", ""),
        "expectedGenIdx": metrics.get("lastGenIdx", -1),
        "expectedCompactions": compactions,
        "totalInput": total_input,
        "ctxCap": ctx_cap,
        "pct": round(pct, 1),
        "cacheHitPct": round(float(raw_cache_hit), 1) if raw_cache_hit is not None else None,
        "afkAutoFocus": bool(eff_cfg.get("afkAutoFocus", False)),
        "afkIdleSeconds": int(eff_cfg.get("afkIdleSeconds", 45)),
        "cfg": {
            "settleDelaySeconds": eff_cfg.get(
                "settleDelaySeconds", DEFAULT_CONFIG["settleDelaySeconds"]
            ),
            "waitForFocusSeconds": wait_sec,
            "backgroundWaitSeconds": bg_wait_sec,
            "focusPollSeconds": poll_sec,
            "idleSeconds": eff_cfg.get("idleSeconds", DEFAULT_CONFIG["idleSeconds"]),
            "requireForeground": eff_cfg.get(
                "requireForeground", DEFAULT_CONFIG["requireForeground"]
            ),
            "requireTitleMatch": eff_cfg.get(
                "requireTitleMatch", DEFAULT_CONFIG["requireTitleMatch"]
            ),
            "strictDraftCheck": eff_cfg.get(
                "strictDraftCheck", DEFAULT_CONFIG["strictDraftCheck"]
            ),
            "commandText": eff_cfg.get("commandText", DEFAULT_CONFIG["commandText"]),
            "desktopToast": bool(eff_cfg.get("desktopToast", False)),
            "afkAutoFocus": bool(eff_cfg.get("afkAutoFocus", False)),
            "afkIdleSeconds": int(eff_cfg.get("afkIdleSeconds", 45)),
            "language": lang_hint,
            "dryRun": eff_cfg.get("dryRun", DEFAULT_CONFIG["dryRun"]),
        },
    }


def _schedule_desktop_compact_job(
    job: Dict[str, Any],
    *,
    app_dir: Path,
    st_path: Path,
    conversation_id: str,
    now_ts: float,
    background_queue: bool,
    launcher: Optional[Callable[[Dict[str, Any]], Any]] = None,
    after_enqueue: Optional[Callable[[], None]] = None,
) -> Tuple[bool, bool]:
    """Queue or launch the desktop /compact worker. Returns (scheduled, queued)."""
    job_cfg = job.get("cfg") if isinstance(job.get("cfg"), dict) else {}
    wait_sec = max(0, int(float(job_cfg.get("waitForFocusSeconds", 180))))
    bg_wait_sec = max(0, min(86400, int(float(job_cfg.get("backgroundWaitSeconds", 1800)))))

    def _launch(launch_payload: Dict[str, Any], spawn: Callable[[], bool]) -> bool:
        # Injected test launchers often return None (e.g. list.append); only False/raise means failed.
        try:
            if launcher is not None:
                return launcher(launch_payload) is not False
            return bool(spawn())
        except Exception:
            return False

    if background_queue:
        qpath = queue_file_path(app_dir)
        bg_lock = bg_watcher_lock_path(qpath)
        expires_at = now_ts + float(max(wait_sec, bg_wait_sec))
        try:
            enqueue_background_job(qpath, job, expires_at, now=now_ts)
        except Exception:
            try:
                remove_from_queue(qpath, conversation_id)
            except Exception:
                pass
            return False, False
        if after_enqueue is not None:
            try:
                after_enqueue()
            except Exception:
                pass
        if is_lock_file_active(bg_lock, BG_WATCHER_LOCK_MAX_AGE, now=now_ts):
            return True, True
        launch_payload = dict(
            job,
            mode="watch_queue",
            queuePath=str(qpath),
            lockPath=str(bg_lock),
            enqueuedAt=now_ts,
            expiresAt=expires_at,
        )
        if not _launch(launch_payload, lambda: spawn_queue_watcher(qpath, bg_lock)):
            try:
                remove_from_queue(qpath, conversation_id)
            except Exception:
                pass
            return False, False
        return True, True

    max_lock_age = max(60.0, float(wait_sec) + 30.0)
    if is_worker_lock_active(st_path, conversation_id, max_lock_age, now=now_ts):
        return True, False
    if not _launch(job, lambda: spawn_trigger_worker(job)):
        return False, False
    return True, False


def _build_auto_handoff_reason(mode: str, info: Dict[str, Any], lang: str) -> str:
    """Build the one-shot Stop continuation instruction for opt-in autoHandoff."""
    used_k = f"{info.get('totalInput', 0) / 1000.0:.1f}k"
    cap_k = f"{info.get('ctxCap', DEFAULT_CTX_CAP) // 1000}k"
    pct_i = int(round(float(info.get("pct", 0.0))))
    compactions = int(info.get("compactionCount", 0))
    threshold = int(info.get("effectiveMinCompactions", compactions))
    model_slug = str(info.get("modelSlug", "gemini-4-neon-high") or "gemini-4-neon-high")
    trigger_kind = str(info.get("triggerKind", "compaction_limit"))
    next_depth = max(1, int(info.get("nextDepth", 1)))
    depth_tag = f"handoff-depth-{next_depth}"
    depth_marker = f"[handoff-depth:{next_depth}]"
    stall_min = int(round(float(info.get("stallSeconds", 0.0)) / 60.0))

    if trigger_kind == "headless_fallback":
        if lang == "zh":
            header = (
                f"[Auto-Compact 后台无界面兜底交接触发] 本会话在后台/非聚焦标签页中持续超过 {max(1, stall_min)} 分钟无法执行桌面 `/compact`，"
                f"当前上下文已达 {used_k} / {cap_k}（{pct_i}%，已压 {compactions} 次）。"
            )
        else:
            header = (
                f"[Auto-Compact Headless Background Handoff Triggered] This conversation stalled in a background/unfocused tab for "
                f"{max(1, stall_min)}+ min unable to desktop-compact and has reached {used_k} / {cap_k} ({pct_i}%, {compactions} compactions). "
            )
    else:
        if lang == "zh":
            header = (
                f"[Auto-Compact 自动交接触发] 本会话已完成 {compactions} 次压缩（达到自动交接阈值 {threshold} 次），"
                f"当前上下文 {used_k} / {cap_k}（{pct_i}%）。"
            )
        else:
            header = (
                f"[Auto-Compact Auto-Handoff Triggered] This conversation has {compactions} compactions "
                f"(reached auto-handoff threshold {threshold}) and current context is {used_k} / {cap_k} ({pct_i}%). "
            )

    if mode == "auto":
        if lang == "zh":
            return (
                f"{header}用户已开启 `autoHandoffMode=auto`，请按以下 3 步一次性完成交接并结束当前会话：\n"
                f"1. 如已安装 `handoff` 技能，遵循其规范；在 `~/.agents/handoffs/<project-key>/` 下写入一份精炼且脱敏的交接文档（Meta 行显式标明 `resume: continue` 或 `resume: standby`，并包含目标与完成标准、权威来源、已定决策、已排除路径、已验证进度与未验证项、下一步可验证动作及开场提示词；严禁写入密钥或 PII）。开场提示词必须使用客观中性表述，严禁替用户伪造第一人称停机命令（如“汇报后等我指令”）。\n"
                f"2. **按 `resume` 显式分流：**仅当标记为 `resume: continue`（确实存在用户已获批且未完成的任务需要继续推进）时，才调用 Antigravity 本地接口 `POST http://$ANTIGRAVITY_LS_ADDRESS/product.v1.ConversationService/CreateConversation`"
                f"（请求头：`Content-Type: application/json`、`Connect-Protocol-Version: 1`、`x-antigravity-csrf-token: $ANTIGRAVITY_CSRF_TOKEN`），"
                f"传入 `projectId`（如 `$ANTIGRAVITY_PROJECT_ID` 已设置）、简洁 `title`、`model: \"{model_slug}\"`（若当前账号无权调用该模型，则回退使用当前会话所选模型或 `gemini-4-hydrogen-high`）、`tags: [\"handoff\", \"{depth_tag}\"]` 以及 `prompt: [{{\"text\": \"{depth_marker} <交接开场提示词>\"}}]`"
                f"（提示新对话先核对最新代码与 git 状态，再继续推进未完成任务）；"
                f"创建成功后顺手调用 `GetConversation` 读取 `$ANTIGRAVITY_CONVERSATION_ID`，若父会话 `annotations.pinned == true` 或存在非空 `annotations.conversationGroupId`，则调用 `UpdateConversation` 复制到新会话（旧会话置顶状态保持不变）。"
                f"**若标记为 `resume: standby`（当前任务/里程碑已经完成，或正在等待用户审批/决策），请跳过此步，绝对不要调用 `CreateConversation` 空开会话消耗冷启动额度。**"
                f"若本地 ConversationService 不可用，同样跳过自动建会话并如实说明。\n"
                f"3. 在当前会话中简明回复：交接文档路径、新会话的 `title` 与 `id`（若已创建；若因 `resume: standby` 而未创建请明确说明），并在正文顶层 ```text 代码块中完整打印可直接复制的开场提示词作为兜底，随后停止，不再开展额外任务。"
            )
        return (
            f"{header}The user enabled `autoHandoffMode=auto`. Complete this one-shot handoff in 3 steps, then stop:\n"
            f"1. Follow the `handoff` skill (if installed) and write a concise, sanitized continuation handoff file under `~/.agents/handoffs/<project-key>/` "
            f"(explicitly tag `resume: continue` or `resume: standby` in Meta, with Goal & Done-When, Authoritative Sources, Settled Decisions, Rejected Paths, Verified Progress & Unverified Items, Next Action, and a copyable opener prompt; zero secrets or PII). "
            f"Use neutral, state-driven wording in the opener — never invent fake first-person user stop-orders.\n"
            f"2. **Branch strictly on `resume`:** ONLY when `resume: continue` (genuinely approved, unfinished work remains to execute), open a fresh conversation via Antigravity's local `POST http://$ANTIGRAVITY_LS_ADDRESS/product.v1.ConversationService/CreateConversation` "
            f"(headers: `Content-Type: application/json`, `Connect-Protocol-Version: 1`, `x-antigravity-csrf-token: $ANTIGRAVITY_CSRF_TOKEN`) "
            f"with `projectId` (`$ANTIGRAVITY_PROJECT_ID` when set), concise `title`, `model: \"{model_slug}\"` (if the current account lacks access to that model, fall back to the active session model or `gemini-4-hydrogen-high`), `tags: [\"handoff\", \"{depth_tag}\"]`, and `prompt: [{{\"text\": \"{depth_marker} <copyable opener prompt>\"}}]` "
            f"(instructing the fresh session to rehydrate, verify live repo/git state, and continue the approved unfinished work). "
            f"Immediately after creation, call `GetConversation` on `$ANTIGRAVITY_CONVERSATION_ID` (best-effort) and if the parent has `annotations.pinned == true` or a non-empty `annotations.conversationGroupId`, call `UpdateConversation` on the new conversation to copy those fields (leaving the old conversation's `pinned` state untouched). "
            f"**When `resume: standby` (current task/milestone is complete or waiting for user approval/decisions), write the handoff file and print the copyable opener ONLY — do NOT call `CreateConversation`.** "
            f"If local ConversationService is unavailable, skip automatic creation cleanly and note why.\n"
            f"3. Reply concisely in this conversation with the handoff file path, the new conversation `title` and `id` (if created, or explain why `resume: standby` skipped creation), and the full copyable opener prompt inside a top-level ```text fenced code block as a fallback, then stop cleanly."
        )

    if lang == "zh":
        return (
            f"{header}用户已开启 `autoHandoffMode=ask`，请一次性完成以下 2 步后停止：\n"
            f"1. 遵循 `handoff` 技能规范，在 `~/.agents/handoffs/<project-key>/` 下写入一份精炼且脱敏的交接文档（Meta 行标明 `resume: continue` 或 `resume: standby`，包含目标、已定决策、已排除路径、已验证进度与未验证项、下一步动作及客观中性的开场提示词；严禁包含密钥或 PII，不要替用户伪造第一人称停机指令）。\n"
            f"2. 在当前会话中回复交接文档路径，并在正文顶层 ```text 代码块中完整打印可直接复制的开场提示词；随后询问用户是否需要通过 `ConversationService/CreateConversation`（推荐模型 `{model_slug}`；若无权调用则回退当前会话模型或 `gemini-4-hydrogen-high`）自动开启新会话（在用户明确确认前**不要**自动创建新会话）。"
        )
    return (
        f"{header}The user enabled `autoHandoffMode=ask`. Complete these 2 steps, then stop:\n"
        f"1. Follow the `handoff` skill (if installed) and write a concise, sanitized handoff file under `~/.agents/handoffs/<project-key>/` "
        f"(tag `resume: continue` or `resume: standby` in Meta, with Goal & Done-When, Settled Decisions, Rejected Paths, Verified Progress & Unverified Items, Next Action, and a neutral copyable opener prompt without fake first-person stop-orders; zero secrets or PII).\n"
        f"2. Reply with the handoff file path, print the full copyable opener prompt inside a top-level ```text fenced code block, and ask the user whether to open a fresh conversation via `ConversationService/CreateConversation` (suggested `model: \"{model_slug}\"`; fall back to the active session model or `gemini-4-hydrogen-high` if unavailable). "
        f"Do NOT create the new conversation until the user confirms."
    )


# ---------------------------------------------------------------------------
# Hook evaluators (Stop + PreInvocation)
# ---------------------------------------------------------------------------

def _should_rearm_auto_handoff_latch(
    conv_state: Dict[str, Any],
    *,
    compactions: int,
    total_input: int,
    ctx_cap: int,
    gen_count: int,
    trigger_tok: Optional[int],
    eff_cfg: Dict[str, Any],
    now_ts: float,
) -> bool:
    if not isinstance(conv_state, dict) or not conv_state.get("autoHandoffTriggered", False):
        return False
    if trigger_tok is None or trigger_tok <= 0:
        return False

    # Path A: post-standby compaction or context reset cycle
    if bool(conv_state.get("autoHandoffResetSeen", False)) and total_input >= trigger_tok:
        return True
    raw_comp = conv_state.get("autoHandoffCompactions")
    if (
        isinstance(raw_comp, (int, float))
        and not isinstance(raw_comp, bool)
        and math.isfinite(float(raw_comp))
        and float(raw_comp) >= 0
        and float(raw_comp) == int(raw_comp)
        and compactions > int(raw_comp)
        and total_input >= trigger_tok
    ):
        return True

    # Path B: same-cycle continued growth without /compact
    prev_total = _coerce_int_value(conv_state.get("autoHandoffTotalInput"), 0, min_value=0)
    prev_gen = _coerce_int_value(conv_state.get("autoHandoffGenCount"), 0, min_value=0)
    if prev_total > 0 and prev_gen > 0:
        growth_floor = prev_total + max(1, int(round(0.15 * max(1, int(ctx_cap)))))
        if total_input >= max(trigger_tok, growth_floor) and gen_count >= prev_gen + 6:
            min_gap = max(
                60,
                _coerce_int_value(
                    eff_cfg.get("autoHandoffMinIntervalSeconds", 1800),
                    1800,
                    min_value=0,
                ),
            )
            triggered_at = _coerce_float_value(
                conv_state.get("autoHandoffTriggeredAt", 0.0), 0.0, min_value=0.0
            )
            if (now_ts - triggered_at) >= min_gap:
                return True
    return False


def evaluate_stop_hook(
    payload: Dict[str, Any],
    cfg: Optional[Dict[str, Any]] = None,
    app_data_dir: Optional[Path] = None,
    now: Optional[float] = None,
    launcher=None,
    desktop_probe: Optional[Callable[[], Dict[str, Any]]] = None,
    toast_sender: Optional[Callable[[str, str], bool]] = None,
) -> Dict[str, Any]:
    allow = {"decision": "allow"}
    if not isinstance(payload, dict):
        return allow

    base_cfg = (
        cfg
        if cfg is not None
        else load_config(workspace_dir=resolve_workspace_dir(payload))
    )
    if not base_cfg.get("enabled", True):
        return allow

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

    app_dir = app_data_dir if app_data_dir is not None else resolve_app_data_dir(payload)
    now_ts = float(now if now is not None else time.time())
    if bool(base_cfg.get("backgroundQueue", True)):
        _maybe_respawn_queue_watcher(app_dir, now_ts, launcher=launcher)

    last_input = str(payload.get("lastUserInput") or "")
    if _COMPACT_CMD_RE.match(last_input):
        return allow

    metrics = read_conversation_metrics(
        app_dir,
        conversation_id,
        include_last_call_ts=False,
    )
    if metrics is None:
        return allow

    model_name = str(metrics.get("modelName") or payload.get("modelName") or "")
    eff_cfg = resolve_effective_config_for_model(base_cfg, model_name)

    ctx_cap = max(1, int(metrics["ctxCap"]))
    total_input = int(metrics["totalInput"])
    pct = (total_input / ctx_cap) * 100.0
    compactions = int(metrics["compactionCount"])

    trigger_tok = parse_threshold(eff_cfg.get("trigger"), ctx_cap)
    reset_tok = parse_threshold(eff_cfg.get("resetBelow"), ctx_cap)
    if trigger_tok is None:
        return allow

    st_path = state_file_path(payload, app_dir)
    with _locked_file(st_path):
        all_state = load_state(st_path)
        conv_state = all_state.get(conversation_id)
        if not isinstance(conv_state, dict):
            conv_state = {}
        state_dirty = False

        def _set(key: str, value: Any) -> None:
            nonlocal state_dirty
            if conv_state.get(key) != value:
                conv_state[key] = value
                state_dirty = True

        def _flush() -> None:
            nonlocal state_dirty
            if state_dirty:
                all_state[conversation_id] = conv_state
                try:
                    save_state(st_path, all_state)
                except Exception:
                    pass
                state_dirty = False

        last_comp = int(conv_state.get("compactionCount", -1))
        if (last_comp >= 0 and compactions != last_comp) or (
            reset_tok is not None and total_input < reset_tok
        ):
            if conv_state:
                _set("triggeredInCycle", False)
                _set("triggeredGenIdx", 0)
                _set("pendingSkipNotice", None)
                _set("lastOutcome", "")
                _set("lastOutcomeAt", 0)
                _set("queuedAt", 0)
                _set("bgStallSince", 0.0)
            if conv_state.get("autoHandoffTriggered", False) and (
                (reset_tok is not None and total_input < reset_tok)
                or compactions
                > _coerce_int_value(
                    conv_state.get("autoHandoffCompactions"), compactions, min_value=0
                )
            ):
                _set("autoHandoffResetSeen", True)
            if last_comp >= 0 and compactions != last_comp:
                _set("compactionCount", compactions)
            remove_from_queue(queue_file_path(app_dir), conversation_id)

        summary_cache_stop: Optional[Dict[str, Any]] = None

        def _stop_summary_info() -> Dict[str, Any]:
            nonlocal summary_cache_stop
            if summary_cache_stop is None:
                summary_cache_stop = read_summary_info(app_dir, conversation_id)
            return summary_cache_stop

        prev_lang_raw = conv_state.get("detectedLang")
        prev_lang: Optional[str] = prev_lang_raw if prev_lang_raw in ("zh", "en") else None
        inferred_lang = infer_input_language(last_input)
        if inferred_lang in ("zh", "en") and inferred_lang != prev_lang:
            is_sub_lang = False
            if base_cfg.get("skipSubagents", True):
                is_sub_lang = _stop_summary_info().get("nestingDepth", 0) > 0
            if not is_sub_lang:
                _set("detectedLang", inferred_lang)
                prev_lang = inferred_lang

        max_auto = int(eff_cfg.get("maxAutoCompactions", 4))
        auto_ho_mode = str(eff_cfg.get("autoHandoffMode", "off")).strip().lower()
        if auto_ho_mode not in _VALID_AUTO_HANDOFF_MODES:
            auto_ho_mode = "off"

        gen_count = _coerce_int_value(metrics.get("genCount", 0), 0, min_value=0)
        if _should_rearm_auto_handoff_latch(
            conv_state,
            compactions=compactions,
            total_input=total_input,
            ctx_cap=ctx_cap,
            gen_count=gen_count,
            trigger_tok=trigger_tok,
            eff_cfg=eff_cfg,
            now_ts=now_ts,
        ):
            _set("autoHandoffTriggered", False)
            _set("autoHandoffResetSeen", False)
            _set("handoffNotified", False)

        compaction_ho_eligible = (
            auto_ho_mode in ("ask", "auto")
            and max_auto > 0
            and compactions >= max_auto
            and total_input >= trigger_tok
            and not conv_state.get("autoHandoffTriggered", False)
        )

        headless_stall_sec = _coerce_int_value(
            eff_cfg.get(
                "headlessHandoffStallSeconds",
                DEFAULT_CONFIG["headlessHandoffStallSeconds"],
            ),
            int(DEFAULT_CONFIG["headlessHandoffStallSeconds"]),
            min_value=0,
            max_value=MAX_HEADLESS_STALL_SECONDS,
        )
        headless_min_gen = _coerce_int_value(
            eff_cfg.get(
                "headlessHandoffMinGenCount",
                DEFAULT_CONFIG["headlessHandoffMinGenCount"],
            ),
            int(DEFAULT_CONFIG["headlessHandoffMinGenCount"]),
            min_value=MIN_HEADLESS_MIN_GEN_COUNT,
            max_value=MAX_HEADLESS_MIN_GEN_COUNT,
        )
        headless_tok = parse_threshold(
            eff_cfg.get(
                "headlessHandoffThreshold",
                DEFAULT_CONFIG["headlessHandoffThreshold"],
            ),
            ctx_cap,
        )
        headless_base_eligible = (
            not compaction_ho_eligible
            and bool(eff_cfg.get("headlessHandoffFallback", False))
            and auto_ho_mode in ("ask", "auto")
            and max_auto > 0
            and compactions < max_auto
            and not conv_state.get("autoHandoffTriggered", False)
            and not conv_state.get("triggeredInCycle", False)
            and headless_tok is not None
            and total_input >= headless_tok
            and gen_count >= headless_min_gen
        )

        trigger_kind = ""
        stall_elapsed = 0.0
        if compaction_ho_eligible or headless_base_eligible:
            summary_ho = _stop_summary_info()
            if base_cfg.get("skipSubagents", True) and summary_ho.get("nestingDepth", 0) > 0:
                _flush()
                return allow
            if compaction_ho_eligible:
                trigger_kind = "compaction_limit"
            else:
                probe_fn = desktop_probe if desktop_probe is not None else probe_live_desktop
                try:
                    desktop_raw = probe_fn()
                except Exception:
                    desktop_raw = {"supported": False}
                desktop = (
                    desktop_raw if isinstance(desktop_raw, dict) else {"supported": False}
                )
                desktop_supported = bool(desktop.get("supported", False))
                fg_ok = bool(desktop.get("isAntigravityForeground", False))
                conv_title = str(summary_ho.get("title", "") or "")
                title_ok = titles_match(
                    str(desktop.get("windowTitle", "") or ""), conv_title
                )
                bg_stall_since = _coerce_float_value(
                    conv_state.get("bgStallSince"), 0.0, min_value=0.0
                )
                bg_stall_elapsed = (
                    max(0.0, now_ts - bg_stall_since) if bg_stall_since > 0 else 0.0
                )
                idle_sec = _coerce_float_value(
                    desktop.get("idleSeconds"), 0.0, min_value=0.0
                )
                last_outcome_state = str(conv_state.get("lastOutcome", "") or "")
                headless_should_fire = False

                if desktop_supported and fg_ok and title_ok:
                    if bg_stall_since != 0.0 or "bgStallSince" in conv_state:
                        _set("bgStallSince", 0.0)
                elif desktop_supported and (not fg_ok or not title_ok):
                    if (
                        headless_stall_sec == 0
                        or idle_sec >= float(headless_stall_sec)
                        or (bg_stall_since > 0 and bg_stall_elapsed >= float(headless_stall_sec))
                    ):
                        headless_should_fire = True
                        stall_elapsed = max(bg_stall_elapsed, idle_sec)
                    else:
                        if bg_stall_since <= 0:
                            _set("bgStallSince", now_ts)
                            bg_stall_since = now_ts
                        stall_elapsed = (
                            max(0.0, now_ts - bg_stall_since) if bg_stall_since > 0 else 0.0
                        )
                else:
                    if bg_stall_since > 0 and bg_stall_elapsed >= float(headless_stall_sec):
                        headless_should_fire = True
                        stall_elapsed = bg_stall_elapsed
                    elif headless_stall_sec == 0 and last_outcome_state in (
                        "not_foreground",
                        "different_tab",
                    ):
                        headless_should_fire = True
                        stall_elapsed = 0.0

                if headless_should_fire:
                    trigger_kind = "headless_fallback"

        if trigger_kind:
            if bool(eff_cfg.get("dryRun", False)):
                _set("compactionCount", compactions)
                _set("lastOutcome", "auto_handoff_dry_run")
                _set("lastOutcomeAt", now_ts)
                _set("lastPct", round(pct, 1))
                _flush()
                return allow

            project_key = _resolve_project_key(payload)
            parsed_depth = _extract_handoff_depth_from_payload(payload)
            state_depth = _coerce_int_value(
                conv_state.get("handoffChainDepth", 0), 0, min_value=0, max_value=99
            )
            parsed_depth = max(parsed_depth, state_depth)
            budget_path = handoff_budget_file_path(app_dir)
            lang_hint = detect_language(
                str(eff_cfg.get("language", "auto")),
                last_input,
                session_lang=prev_lang,
                title=str(_stop_summary_info().get("title") or ""),
            )
            budget_allowed = False
            ho_info: Dict[str, Any] = {}

            with _locked_file(budget_path):
                budget_data = _load_pruned_handoff_budget(budget_path, now_ts)
                budget_ok, block_reason, budget_meta = _evaluate_handoff_budget(
                    budget_data,
                    eff_cfg,
                    project_key,
                    now_ts,
                    parsed_depth=parsed_depth,
                )
                if not budget_ok:
                    _set("compactionCount", compactions)
                    _set("lastOutcome", "auto_handoff_budget_blocked")
                    _set("lastOutcomeAt", now_ts)
                    _set("autoHandoffBudgetBlockReason", block_reason)
                    _set("lastPct", round(pct, 1))
                    _set(
                        "pendingSkipNotice",
                        {
                            "skipReason": block_reason,
                            "totalInput": total_input,
                            "ctxCap": ctx_cap,
                            "pct": round(pct, 1),
                            "compactionCount": compactions,
                            "recordedAt": now_ts,
                        },
                    )
                    if trigger_kind == "compaction_limit":
                        _set("handoffLimitReached", True)
                        _flush()
                        if bool(eff_cfg.get("desktopToast", False)):
                            block_info = {
                                "totalInput": total_input,
                                "ctxCap": ctx_cap,
                                "pct": round(pct, 1),
                                "compactionCount": compactions,
                                "mode": auto_ho_mode,
                                "triggerKind": trigger_kind,
                            }
                            _send_critical_toast(
                                app_dir,
                                conversation_id,
                                "handoff_limit",
                                block_info,
                                lang_hint,
                                toast_fn=toast_sender,
                                dry_run=False,
                                now=now_ts,
                            )
                        return allow
                    _flush()
                else:
                    budget_allowed = True
                    model_slug = resolve_conversation_model_slug(
                        metrics.get("modelName") or payload.get("modelName"),
                        "auto",
                    )
                    next_depth = max(1, int(budget_meta.get("nextDepth", 1)))
                    ho_info = {
                        "totalInput": total_input,
                        "ctxCap": ctx_cap,
                        "pct": round(pct, 1),
                        "compactionCount": compactions,
                        "effectiveMinCompactions": max_auto,
                        "mode": auto_ho_mode,
                        "modelSlug": model_slug,
                        "triggerKind": trigger_kind,
                        "nextDepth": next_depth,
                        "stallSeconds": round(stall_elapsed, 1),
                    }
                    prev_conv_snapshot = dict(conv_state)
                    conv_state["autoHandoffTriggered"] = True
                    conv_state["autoHandoffTriggeredAt"] = now_ts
                    conv_state["autoHandoffModeUsed"] = auto_ho_mode
                    conv_state["autoHandoffModelUsed"] = model_slug
                    conv_state["autoHandoffCompactions"] = compactions
                    conv_state["autoHandoffGenCount"] = gen_count
                    conv_state["autoHandoffTotalInput"] = total_input
                    conv_state["autoHandoffResetSeen"] = False
                    conv_state["autoHandoffTriggerKind"] = trigger_kind
                    conv_state["autoHandoffChainDepth"] = next_depth
                    conv_state["autoHandoffBudgetBlockReason"] = ""
                    conv_state["handoffChainDepth"] = max(
                        _coerce_int_value(
                            conv_state.get("handoffChainDepth", 0),
                            0,
                            min_value=0,
                            max_value=99,
                        ),
                        next_depth,
                    )
                    conv_state["bgStallSince"] = 0.0
                    conv_state["handoffLimitReached"] = True
                    conv_state["handoffNotified"] = True
                    conv_state["compactionCount"] = compactions
                    conv_state["lastOutcome"] = "auto_handoff"
                    conv_state["lastOutcomeAt"] = now_ts
                    conv_state["lastPct"] = round(pct, 1)
                    all_state[conversation_id] = conv_state

                    created_claim = False
                    claim_path: Optional[Path] = None
                    if base_cfg.get("deduplicateWithCompactGuard", True):
                        claim_dir = _shared_claim_dir(st_path, app_dir, conversation_id)
                        claim_path = _handoff_claim_path(
                            st_path, conversation_id, compactions, claim_dir=claim_dir
                        )
                        created_claim = _try_claim_handoff(
                            st_path,
                            conversation_id,
                            compactions,
                            "auto-compact",
                            {
                                "action": "auto_handoff",
                                "mode": auto_ho_mode,
                                "triggerKind": trigger_kind,
                                "depth": next_depth,
                            },
                            now_ts,
                            claim_dir=claim_dir,
                        )
                    try:
                        save_state(st_path, all_state, raise_on_error=True)
                    except Exception:
                        if created_claim and claim_path is not None:
                            try:
                                claim_path.unlink(missing_ok=True)
                            except OSError:
                                pass
                        return allow

                    budget_data["events"].append(
                        {
                            "ts": now_ts,
                            "cidPrefix": conversation_id[:12],
                            "projectKey": project_key,
                            "mode": auto_ho_mode,
                            "triggerKind": trigger_kind,
                            "depth": next_depth,
                        }
                    )
                    budget_data["chains"][project_key] = {
                        "depth": next_depth,
                        "lastTs": now_ts,
                        "lastCidPrefix": conversation_id[:12],
                    }
                    try:
                        _atomic_write_json(budget_path, budget_data, raise_on_error=True)
                    except Exception:
                        if created_claim and claim_path is not None:
                            try:
                                claim_path.unlink(missing_ok=True)
                            except OSError:
                                pass
                        all_state[conversation_id] = prev_conv_snapshot
                        try:
                            save_state(st_path, all_state)
                        except Exception:
                            pass
                        return allow
                    state_dirty = False

            if budget_allowed:
                remove_from_queue(queue_file_path(app_dir), conversation_id)
                raw_hit_ho = metrics.get("cacheHitPct")
                _record_history_event(
                    app_dir,
                    {
                        "ts": now_ts,
                        "cidPrefix": conversation_id[:12],
                        "action": "auto_handoff",
                        "tier": (
                            f"{auto_ho_mode}:headless"
                            if trigger_kind == "headless_fallback"
                            else auto_ho_mode
                        ),
                        "pct": round(pct, 1),
                        "totalInput": total_input,
                        "ctxCap": ctx_cap,
                        "cacheHitPct": (
                            round(float(raw_hit_ho), 1) if raw_hit_ho is not None else None
                        ),
                    },
                )
                if bool(eff_cfg.get("desktopToast", False)) and not bool(
                    eff_cfg.get("dryRun", False)
                ):
                    _send_critical_toast(
                        app_dir,
                        conversation_id,
                        "auto_handoff",
                        ho_info,
                        lang_hint,
                        toast_fn=toast_sender,
                        dry_run=False,
                        now=now_ts,
                    )
                return {
                    "decision": "continue",
                    "reason": _build_auto_handoff_reason(auto_ho_mode, ho_info, lang_hint),
                }

        reached_limit = max_auto > 0 and compactions >= max_auto
        if reached_limit:
            _set("handoffLimitReached", True)
            _set("compactionCount", compactions)
        elif conv_state.get("handoffLimitReached") and not conv_state.get("autoHandoffTriggered"):
            _set("handoffLimitReached", False)
            if conv_state.get("handoffNotified"):
                _set("handoffNotified", False)

        if reached_limit:
            _flush()
            return allow

        if total_input < trigger_tok:
            if last_comp >= 0 and last_comp != compactions:
                _set("compactionCount", compactions)
            _flush()
            return allow

        # Anti-bounce guard: require minimum calls after prior compaction before auto-compacting again
        min_calls = int(eff_cfg.get("minCallsSinceCompact", 12))
        if compactions > 0 and min_calls > 0 and int(metrics.get("callsSinceCompact", min_calls)) < min_calls:
            _flush()
            return allow

        # Anti-loop guards: once per compaction cycle + active lock + configurable cooldown
        if conv_state.get("triggeredInCycle", False):
            triggered_gen = int(conv_state.get("triggeredGenIdx", 0) or 0)
            last_gen_idx = int(metrics.get("lastGenIdx", -1))
            if compactions == last_comp and triggered_gen > 0 and last_gen_idx > triggered_gen:
                _set("triggeredInCycle", False)
                _set("triggeredGenIdx", 0)
            else:
                _flush()
                return allow

        wait_sec = max(0, int(float(eff_cfg.get("waitForFocusSeconds", 180))))
        bg_queue_enabled = bool(eff_cfg.get("backgroundQueue", True))
        last_attempt = max(
            float(conv_state.get("lastAttemptAt", 0.0)),
            float(conv_state.get("lastTriggerAttemptAt", 0.0)),
        )
        last_outcome = str(conv_state.get("lastOutcome", ""))
        last_outcome_at = float(conv_state.get("lastOutcomeAt", 0.0))
        queued_at = float(conv_state.get("queuedAt", 0.0) or 0.0)

        # Prevent spawning duplicate workers while a single-job wait-for-focus worker holds a fresh active lock
        if not bg_queue_enabled and (last_outcome in SOFT_SKIP_OUTCOMES or wait_sec > 0):
            max_lock_age = max(60.0, float(wait_sec) + 30.0)
            if is_worker_lock_active(st_path, conversation_id, max_lock_age, now=now_ts):
                _flush()
                return allow

        soft_retry = float(eff_cfg.get("softSkipRetrySeconds", 90))
        soft_blank_queued = (
            last_outcome == ""
            and not bool(conv_state.get("triggeredInCycle", False))
            and queued_at > 0
        )
        if soft_blank_queued and bg_queue_enabled:
            if conversation_id in load_queue(queue_file_path(app_dir)):
                soft_blank_queued = False
        if last_outcome in SOFT_SKIP_OUTCOMES or soft_blank_queued:
            effective_cooldown = min(float(eff_cfg["cooldownSeconds"]), soft_retry)
            ref_ts = max(last_attempt, last_outcome_at) if last_outcome_at <= now_ts else last_attempt
        else:
            effective_cooldown = float(eff_cfg["cooldownSeconds"])
            ref_ts = last_attempt

        if now_ts - ref_ts < effective_cooldown:
            _flush()
            return allow

        summary = _stop_summary_info()
        if base_cfg.get("skipSubagents", True) and summary.get("nestingDepth", 0) > 0:
            _flush()
            return allow

        lang_hint = detect_language(
            str(eff_cfg.get("language", "auto")),
            last_input,
            session_lang=prev_lang,
            title=str(summary.get("title") or ""),
        )
        job = _build_desktop_compact_job(
            conversation_id,
            app_dir,
            st_path,
            summary,
            metrics,
            eff_cfg,
            total_input,
            ctx_cap,
            pct,
            compactions,
            lang_hint,
        )

        if bg_queue_enabled:

            def _after_enqueue() -> None:
                nonlocal state_dirty
                conv_state["compactionCount"] = compactions
                conv_state["lastAttemptAt"] = now_ts
                conv_state["lastTriggerAttemptAt"] = now_ts
                conv_state["queuedAt"] = now_ts
                conv_state["lastPct"] = round(pct, 1)
                all_state[conversation_id] = conv_state
                save_state(st_path, all_state)
                state_dirty = False
                if not bool(eff_cfg.get("dryRun", False)):
                    raw_hit = metrics.get("cacheHitPct")
                    _record_history_event(
                        app_dir,
                        {
                            "ts": now_ts,
                            "cidPrefix": conversation_id[:12],
                            "action": "queued",
                            "tier": "",
                            "pct": round(pct, 1),
                            "totalInput": total_input,
                            "ctxCap": ctx_cap,
                            "cacheHitPct": (
                                round(float(raw_hit), 1) if raw_hit is not None else None
                            ),
                        },
                    )

            _schedule_desktop_compact_job(
                job,
                app_dir=app_dir,
                st_path=st_path,
                conversation_id=conversation_id,
                now_ts=now_ts,
                background_queue=True,
                launcher=launcher,
                after_enqueue=_after_enqueue,
            )
            return allow

        conv_state["compactionCount"] = compactions
        conv_state["lastAttemptAt"] = now_ts
        conv_state["lastTriggerAttemptAt"] = now_ts
        conv_state["lastPct"] = round(pct, 1)
        all_state[conversation_id] = conv_state
        save_state(st_path, all_state)
        state_dirty = False
        _schedule_desktop_compact_job(
            job,
            app_dir=app_dir,
            st_path=st_path,
            conversation_id=conversation_id,
            now_ts=now_ts,
            background_queue=False,
            launcher=launcher,
        )
        return allow


_SIBLING_REAL_ACTIONS = frozenset({
    "guard_blocked",
    "advised",
    "model_switch_blocked",
    "model_switch_advised",
    "idle_blocked",
    "idle_advised",
    "manual_compact",
    "suppressed_by_switch",
    "suppressed_by_model_switch",
})


def _sibling_handled_ts(
    cg_conv: Dict[str, Any],
    ts_key: str,
    action_key: str,
) -> float:
    if not isinstance(cg_conv, dict):
        return 0.0
    action = cg_conv.get(action_key)
    if action == "silent_skipped":
        return 0.0
    if action in _SIBLING_REAL_ACTIONS or action in (None, ""):
        try:
            val = float(cg_conv.get(ts_key, 0.0) or 0.0)
            return val if math.isfinite(val) else 0.0
        except (TypeError, ValueError, OverflowError):
            return 0.0
    return 0.0


def _load_sibling_compact_guard_conv(
    state_path: Path,
    conversation_id: str,
    app_data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    candidates: List[Path] = [state_path.parent / ".compact_guard_state.json"]
    if app_data_dir is not None:
        safe_full = _SAFE_LOCK_PREFIX_RE.sub("_", str(conversation_id or "")) or "conv"
        safe_short = _account_switch_claim_prefix(conversation_id)
        candidates.append(Path(app_data_dir) / f".compact_guard_state_{safe_full}.json")
        if safe_short != safe_full:
            candidates.append(Path(app_data_dir) / f".compact_guard_state_{safe_short}.json")
        candidates.append(Path(app_data_dir) / ".compact_guard_state.json")
    for cg_path in candidates:
        status, cg_all = _read_json_dict_with_status(cg_path)
        if status != "ok" or not isinstance(cg_all, dict):
            continue
        cg_conv = cg_all.get(conversation_id)
        if isinstance(cg_conv, dict):
            return cg_conv
    return {}


def evaluate_pre_hook(
    payload: Dict[str, Any],
    cfg: Optional[Dict[str, Any]] = None,
    app_data_dir: Optional[Path] = None,
    now: Optional[float] = None,
    toast_sender: Optional[Callable[[str, str], bool]] = None,
    ls_log_path: Optional[Path] = None,
    launcher: Optional[Callable[[Dict[str, Any]], Any]] = None,
) -> Dict[str, Any]:
    if not isinstance(payload, dict) or payload.get("invocationNum", 0) != 0:
        return {}

    conversation_id = payload.get("conversationId")
    if not isinstance(conversation_id, str) or not conversation_id.strip():
        return {}
    conversation_id = conversation_id.strip()

    app_dir = app_data_dir if app_data_dir is not None else resolve_app_data_dir(payload)
    sw_cache_path = (app_dir / ".agy_last_account_switch.json") if ls_log_path is None else None
    now_ts = float(now if now is not None else time.time())
    # User ran /compact or sent a new message in this conversation: proactively remove any stale queued job
    dequeued = remove_from_queue(queue_file_path(app_dir), conversation_id)

    cfg = (
        cfg
        if cfg is not None
        else load_config(workspace_dir=resolve_workspace_dir(payload))
    )

    st_path = state_file_path(payload, app_dir)

    def _load_state_snapshot() -> Tuple[Dict[str, Any], Dict[str, Any], bool]:
        with _locked_file(st_path):
            disk = load_state(st_path)
        if not isinstance(disk, dict):
            disk = {}
        raw_state = disk.get(conversation_id)
        has_state = isinstance(raw_state, dict)
        return disk, (dict(raw_state) if has_state else {}), has_state

    all_state, conv_state, has_existing_state = _load_state_snapshot()
    initial_conv_state = dict(conv_state)
    lang_dirty = False

    def _commit_state(conv_snapshot: Dict[str, Any], *, raise_on_error: bool = False) -> None:
        nonlocal lang_dirty
        changed = {
            key: value
            for key, value in conv_snapshot.items()
            if key not in initial_conv_state or initial_conv_state.get(key) != value
        }
        with _locked_file(st_path):
            disk = load_state(st_path)
            if not isinstance(disk, dict):
                disk = {}
            current = disk.get(conversation_id)
            merged = dict(current) if isinstance(current, dict) else {}
            merged.update(changed)
            disk[conversation_id] = merged
            save_state(st_path, disk, raise_on_error=raise_on_error)
        initial_conv_state.update(changed)
        if "detectedLang" in changed:
            lang_dirty = False

    if dequeued:
        conv_state["queuedAt"] = 0
        conv_state["lastOutcome"] = "superseded_by_user"
        conv_state["lastOutcomeAt"] = now_ts
        conv_state["triggeredInCycle"] = False
        try:
            _commit_state(conv_state)
        except Exception:
            pass
        all_state[conversation_id] = conv_state
        has_existing_state = True

    last_input = str(payload.get("lastUserInput") or "")
    early_dirty = False
    parsed_handoff_depth = _extract_handoff_depth_from_payload(payload)
    if parsed_handoff_depth > 0:
        prev_handoff_depth = _coerce_int_value(
            conv_state.get("handoffChainDepth", 0), 0, min_value=0, max_value=99
        )
        if parsed_handoff_depth > prev_handoff_depth:
            conv_state["handoffChainDepth"] = parsed_handoff_depth
            early_dirty = True
    if conv_state.get("bgStallSince"):
        conv_state["bgStallSince"] = 0.0
        early_dirty = True
    if early_dirty:
        try:
            _commit_state(conv_state)
        except Exception:
            pass
        all_state[conversation_id] = conv_state

    if _COMPACT_CMD_RE.match(last_input):
        # User is manually compacting right now; discard any obsolete pre-compact skip notice
        # and mark any pending account switch as handled so the next turn will not re-alert.
        dirty = False
        claim_dir = _shared_claim_dir(st_path, app_dir, conversation_id)
        if conv_state.get("pendingSkipNotice") is not None:
            conv_state["pendingSkipNotice"] = None
            dirty = True
        if conv_state and (
            conv_state.get("accountSwitchLastAction") != "manual_compact"
            or conv_state.get("accountSwitchLastTier", "") != ""
        ):
            conv_state["accountSwitchLastAction"] = "manual_compact"
            conv_state["accountSwitchLastTier"] = ""
            dirty = True
        if cfg.get("enabled", True) and cfg.get("accountSwitchGuard", "guard") != "off":
            sw_compact = detect_latest_account_switch(
                log_path=ls_log_path, now=now_ts, cache_path=sw_cache_path
            )
            if (
                sw_compact is not None
                and float(conv_state.get("accountSwitchHandledTs", 0.0))
                < sw_compact["timestamp"] - 1e-3
            ):
                conv_state["accountSwitchHandledTs"] = sw_compact["timestamp"]
                conv_state["accountSwitchLastAction"] = "manual_compact"
                conv_state["accountSwitchLastTier"] = ""
                mc_metrics = read_conversation_metrics(
                    app_dir,
                    conversation_id,
                    include_calls_since_compact=False,
                    include_last_call_ts=False,
                )
                if mc_metrics is not None:
                    mc_cap = max(1, int(mc_metrics.get("ctxCap", DEFAULT_CTX_CAP)))
                    mc_pct = (int(mc_metrics.get("totalInput", 0)) / mc_cap) * 100.0
                    conv_state["accountSwitchLastPct"] = round(mc_pct, 1)
                if cfg.get("deduplicateWithCompactGuard", True):
                    _try_claim_account_switch(
                        st_path,
                        conversation_id,
                        sw_compact["timestamp"],
                        "auto-compact",
                        {"action": "manual_compact"},
                        now_ts,
                        claim_dir=claim_dir,
                    )
                dirty = True
        if cfg.get("enabled", True):
            ms_mc_metrics = read_conversation_metrics(
                app_dir,
                conversation_id,
                include_calls_since_compact=False,
                include_last_call_ts=False,
            )
            if ms_mc_metrics is not None:
                prev_mc_model = str(ms_mc_metrics.get("modelName") or "").strip()
                next_mc_model = str(payload.get("modelName") or "").strip()
                prev_mc_key = canonical_model_key(prev_mc_model)
                next_mc_key = canonical_model_key(next_mc_model)
                if prev_mc_key and next_mc_key and prev_mc_key != next_mc_key:
                    mc_gen_idx = int(ms_mc_metrics.get("lastGenIdx", 0))
                    mc_ms_key = f"{mc_gen_idx}:{prev_mc_key}->{next_mc_key}"
                    if conv_state.get("modelSwitchHandledKey") != mc_ms_key:
                        conv_state["modelSwitchHandledKey"] = mc_ms_key
                        conv_state["modelSwitchLastAction"] = "manual_compact"
                        conv_state["modelSwitchLastTier"] = ""
                        conv_state["modelSwitchLastFrom"] = prev_mc_model
                        conv_state["modelSwitchLastTo"] = next_mc_model
                        dirty = True
            idle_mc_any = any(
                _coerce_idle_cold_minutes(ov.get("idleColdReadMinutes", 0), 0) > 0
                for ov in (cfg.get("thresholdsByModel") or {}).values()
                if isinstance(ov, dict)
            )
            idle_minutes_global_mc = _coerce_idle_cold_minutes(
                cfg.get("idleColdReadMinutes", 0), 0
            )
            if idle_minutes_global_mc > 0 or idle_mc_any:
                idle_metrics_mc = read_conversation_metrics(
                    app_dir,
                    conversation_id,
                    include_calls_since_compact=False,
                )
                if idle_metrics_mc is not None and idle_metrics_mc.get("lastLlmCallTs") is not None:
                    mc_model = str(
                        idle_metrics_mc.get("modelName")
                        or payload.get("modelName")
                        or ""
                    )
                    eff_mc = resolve_effective_config_for_model(cfg, mc_model)
                    idle_mode_mc = str(
                        eff_mc.get("idleColdReadMode", cfg.get("idleColdReadMode", "advise"))
                    ).strip().lower()
                    if idle_mode_mc not in _VALID_IDLE_COLD_READ_MODES:
                        idle_mode_mc = "advise"
                    idle_minutes_mc = _coerce_idle_cold_minutes(
                        eff_mc.get("idleColdReadMinutes", idle_minutes_global_mc), 0
                    )
                    last_idle_ts = float(idle_metrics_mc["lastLlmCallTs"])
                    if (
                        idle_minutes_mc > 0
                        and idle_mode_mc != "off"
                        and float(conv_state.get("idleColdReadHandledLastCallTs") or 0.0)
                        < last_idle_ts - 1.0
                    ):
                        conv_state["idleColdReadHandledLastCallTs"] = last_idle_ts
                        conv_state["idleColdReadLastAction"] = "manual_compact"
                        conv_state["idleColdReadLastMinutes"] = round(
                            max(0.0, now_ts - last_idle_ts) / 60.0, 1
                        )
                        if cfg.get("deduplicateWithCompactGuard", True):
                            _try_claim_idle_cold(
                                st_path,
                                conversation_id,
                                last_idle_ts,
                                "auto-compact",
                                {"action": "manual_compact"},
                                now_ts,
                                claim_dir=claim_dir,
                            )
                        dirty = True
        if dirty:
            try:
                _commit_state(conv_state)
            except Exception:
                pass
            all_state[conversation_id] = conv_state
        return {}

    summary_cache: Optional[Dict[str, Any]] = None

    def _summary_info() -> Dict[str, Any]:
        nonlocal summary_cache
        if summary_cache is None:
            summary_cache = read_summary_info(app_dir, conversation_id)
        return summary_cache

    def _flush_detected_lang() -> None:
        nonlocal lang_dirty
        if not lang_dirty or not cfg.get("enabled", True):
            return
        if cfg.get("skipSubagents", True) and _summary_info().get("nestingDepth", 0) > 0:
            return
        all_state[conversation_id] = conv_state
        try:
            _commit_state(conv_state)
        except Exception:
            pass

    prev_lang_raw = conv_state.get("detectedLang")
    prev_lang: Optional[str] = prev_lang_raw if prev_lang_raw in ("zh", "en") else None
    inferred_lang = infer_input_language(last_input)
    if inferred_lang in ("zh", "en") and inferred_lang != prev_lang:
        conv_state["detectedLang"] = inferred_lang
        lang_dirty = True
    cfg_lang_norm = str(cfg.get("language", "auto")).strip().lower()
    lang_title = ""
    if (
        cfg_lang_norm == "auto"
        and _is_neutral_language_input(last_input)
        and not (last_input and _CJK_RE.search(last_input))
        and prev_lang is None
    ):
        lang_title = str(_summary_info().get("title") or "")
    lang = detect_language(
        cfg_lang_norm,
        last_input,
        session_lang=prev_lang,
        title=lang_title,
    )
    notice_style = str(cfg.get("noticeStyle", "card")).strip().lower()
    if notice_style not in _VALID_NOTICE_STYLES:
        notice_style = "card"
    desktop_toast = bool(cfg.get("desktopToast", False))
    dry_run_cfg = bool(cfg.get("dryRun", False))

    dedup_cg = bool(cfg.get("deduplicateWithCompactGuard", True))
    cg_conv = (
        _load_sibling_compact_guard_conv(st_path, conversation_id, app_dir)
        if dedup_cg
        else {}
    )
    claim_dir = _shared_claim_dir(st_path, app_dir, conversation_id)

    sw_mode = str(cfg.get("accountSwitchGuard", "guard")).strip().lower()
    if sw_mode not in _VALID_ACCOUNT_SWITCH_MODES:
        sw_mode = "guard"
    idle_mode_cfg = str(cfg.get("idleColdReadMode", "advise")).strip().lower()
    if idle_mode_cfg not in _VALID_IDLE_COLD_READ_MODES:
        idle_mode_cfg = "advise"
    idle_minutes_cfg = _coerce_idle_cold_minutes(cfg.get("idleColdReadMinutes", 0), 0)
    has_model_idle_active = False
    for ov in (cfg.get("thresholdsByModel") or {}).values():
        if not isinstance(ov, dict):
            continue
        ov_min = _coerce_idle_cold_minutes(ov.get("idleColdReadMinutes", idle_minutes_cfg), idle_minutes_cfg)
        ov_mode = str(ov.get("idleColdReadMode", idle_mode_cfg)).strip().lower()
        if ov_mode not in _VALID_IDLE_COLD_READ_MODES:
            ov_mode = idle_mode_cfg
        if ov_min > 0 and ov_mode != "off":
            has_model_idle_active = True
            break
    need_last_call_ts = bool(
        cfg.get("enabled", True)
        and (
            sw_mode != "off"
            or (idle_mode_cfg != "off" and idle_minutes_cfg > 0)
            or has_model_idle_active
        )
    )

    # Always inspect live SQLite so state never lags behind manual /compact or context drops
    live_metrics = read_conversation_metrics(
        app_dir,
        conversation_id,
        include_calls_since_compact=False,
        include_last_call_ts=need_last_call_ts,
    )
    if live_metrics is not None and has_existing_state:
        live_comp = int(live_metrics.get("compactionCount", 0))
        saved_comp = int(conv_state.get("compactionCount", -1))
        if saved_comp >= 0 and live_comp != saved_comp:
            conv_state["compactionCount"] = live_comp
            conv_state["triggeredInCycle"] = False
            conv_state["triggeredGenIdx"] = 0
            conv_state["pendingSkipNotice"] = None
            conv_state["lastOutcome"] = ""
            conv_state["lastOutcomeAt"] = 0
            conv_state["queuedAt"] = 0
            conv_state["bgStallSince"] = 0.0
            try:
                _commit_state(conv_state)
            except Exception:
                pass
            all_state[conversation_id] = conv_state

    def _auto_schedule_desktop_compact(
        eff_cfg: Dict[str, Any],
        *,
        total_in: int,
        ctx_cap: int,
        pct_val: float,
        compactions: int,
        lang_hint: str,
    ) -> bool:
        if live_metrics is None:
            return False
        job = _build_desktop_compact_job(
            conversation_id,
            app_dir,
            st_path,
            _summary_info(),
            live_metrics,
            eff_cfg,
            total_in,
            ctx_cap,
            pct_val,
            compactions,
            lang_hint,
        )
        bg_queue_enabled = bool(eff_cfg.get("backgroundQueue", True))
        scheduled, queued = _schedule_desktop_compact_job(
            job,
            app_dir=app_dir,
            st_path=st_path,
            conversation_id=conversation_id,
            now_ts=now_ts,
            background_queue=bg_queue_enabled,
            launcher=launcher,
        )
        if scheduled:
            conv_state["lastAttemptAt"] = now_ts
            conv_state["lastTriggerAttemptAt"] = now_ts
            conv_state["lastPct"] = round(pct_val, 1)
            if queued:
                conv_state["queuedAt"] = now_ts
        elif bg_queue_enabled:
            conv_state["queuedAt"] = 0
        all_state[conversation_id] = conv_state
        try:
            _commit_state(conv_state)
        except Exception:
            pass
        return scheduled

    # Account-switch cold-read guard (runs before first post-switch LLM call on existing conversations)
    account_switch_fired = False
    if (
        cfg.get("enabled", True)
        and sw_mode != "off"
        and live_metrics is not None
        and int(live_metrics.get("totalInput", 0)) > 0
        and live_metrics.get("lastLlmCallTs") is not None
    ):
        sw = detect_latest_account_switch(
            log_path=ls_log_path, now=now_ts, cache_path=sw_cache_path
        )
        last_call_ts = float(live_metrics["lastLlmCallTs"])
        handled_ts = float(conv_state.get("accountSwitchHandledTs", 0.0))
        if sw is not None and sw["timestamp"] > last_call_ts and handled_ts < sw["timestamp"] - 1e-3:
            is_subagent = False
            if cfg.get("skipSubagents", True):
                is_subagent = _summary_info().get("nestingDepth", 0) > 0
            if not is_subagent:
                account_switch_fired = True
                model_name = str(live_metrics.get("modelName") or payload.get("modelName") or "")
                eff_cfg = resolve_effective_config_for_model(cfg, model_name)
                ctx_cap = max(1, int(live_metrics.get("ctxCap", DEFAULT_CTX_CAP)))
                total_in = int(live_metrics["totalInput"])
                pct_val = (total_in / ctx_cap) * 100.0
                compactions = int(live_metrics.get("compactionCount", 0))

                sibling_switch_ts = _sibling_handled_ts(
                    cg_conv, "accountSwitchHandledTs", "accountSwitchLastAction"
                )
                if dedup_cg and sibling_switch_ts >= sw["timestamp"] - 1e-3:
                    conv_state["accountSwitchHandledTs"] = sw["timestamp"]
                    conv_state["accountSwitchLastAction"] = "deduped_by_sibling"
                    conv_state["accountSwitchLastTier"] = ""
                    conv_state["accountSwitchLastPct"] = round(pct_val, 1)
                    all_state[conversation_id] = conv_state
                    try:
                        _commit_state(conv_state, raise_on_error=True)
                    except Exception:
                        return {}
                    return {}

                guard_tok = parse_threshold(eff_cfg.get("accountSwitchThreshold", "40%"), ctx_cap)
                trigger_tok = parse_threshold(eff_cfg.get("trigger", "55%"), ctx_cap)
                max_auto = int(eff_cfg.get("maxAutoCompactions", 4))

                at_handoff = max_auto > 0 and compactions >= max_auto
                if guard_tok is not None:
                    is_high = total_in >= guard_tok
                    is_very_high = (at_handoff and total_in >= guard_tok) or (
                        trigger_tok is not None and total_in >= max(guard_tok, trigger_tok)
                    )
                else:
                    is_very_high = trigger_tok is not None and total_in >= trigger_tok
                    is_high = is_very_high
                tier = "handoff" if is_very_high else ("high" if is_high else "low")
                should_block = sw_mode == "guard" and is_high

                will_emit = should_block or notice_style != "off"
                if not will_emit:
                    conv_state["compactionCount"] = compactions
                    conv_state["accountSwitchHandledTs"] = sw["timestamp"]
                    conv_state["accountSwitchLastTier"] = tier
                    conv_state["accountSwitchLastAction"] = "silent_skipped"
                    conv_state["accountSwitchLastPct"] = round(pct_val, 1)
                    all_state[conversation_id] = conv_state
                    try:
                        _commit_state(conv_state, raise_on_error=True)
                    except Exception:
                        return {}
                    return {}

                created_claims: List[Path] = []
                if dedup_cg:
                    sw_claim_path = _account_switch_claim_path(
                        st_path, conversation_id, sw["timestamp"], claim_dir=claim_dir
                    )
                    sw_claimed = _try_claim_account_switch(
                        st_path,
                        conversation_id,
                        sw["timestamp"],
                        "auto-compact",
                        {"tier": tier, "blocked": should_block},
                        now_ts,
                        claim_dir=claim_dir,
                    )
                    if not sw_claimed:
                        conv_state["accountSwitchHandledTs"] = sw["timestamp"]
                        conv_state["accountSwitchLastAction"] = "deduped_by_sibling"
                        conv_state["accountSwitchLastTier"] = ""
                        conv_state["accountSwitchLastPct"] = round(pct_val, 1)
                        all_state[conversation_id] = conv_state
                        try:
                            _commit_state(conv_state, raise_on_error=True)
                        except Exception:
                            return {}
                        return {}
                    created_claims.append(sw_claim_path)

                info = {
                    "totalInput": total_in,
                    "ctxCap": ctx_cap,
                    "pct": round(pct_val, 1),
                    "compactionCount": compactions,
                    "tier": tier,
                    "switchAttempt": sw.get("attempt"),
                }

                action_name = "guard_blocked" if should_block else "advised"
                conv_state["compactionCount"] = compactions
                conv_state["accountSwitchHandledTs"] = sw["timestamp"]
                conv_state["accountSwitchLastTier"] = tier
                conv_state["accountSwitchLastAction"] = action_name
                conv_state["accountSwitchLastPct"] = round(pct_val, 1)
                conv_state["lastNotifiedAt"] = int(now_ts)

                last_llm_call_ts = live_metrics.get("lastLlmCallTs")
                if last_llm_call_ts is not None:
                    lct = float(last_llm_call_ts)
                    conv_state["idleColdReadHandledLastCallTs"] = lct
                    conv_state["idleColdReadLastTier"] = tier
                    conv_state["idleColdReadLastAction"] = "suppressed_by_switch"
                    conv_state["idleColdReadLastMinutes"] = round(
                        max(0.0, now_ts - lct) / 60.0, 1
                    )
                    if dedup_cg and will_emit:
                        idle_claim_path = _idle_cold_claim_path(
                            st_path, conversation_id, lct, claim_dir=claim_dir
                        )
                        if _try_claim_idle_cold(
                            st_path,
                            conversation_id,
                            lct,
                            "auto-compact",
                            {
                                "action": "account_switch",
                                "tier": tier,
                                "blocked": should_block,
                                "minutes": conv_state["idleColdReadLastMinutes"],
                            },
                            now_ts,
                            claim_dir=claim_dir,
                        ):
                            created_claims.append(idle_claim_path)

                all_state[conversation_id] = conv_state
                try:
                    _commit_state(conv_state, raise_on_error=True)
                except Exception:
                    # Fail open rather than risk an infinite termination loop on unwritable state
                    for cpath in created_claims:
                        try:
                            cpath.unlink(missing_ok=True)
                        except OSError:
                            pass
                    return {}

                if not bool(cfg.get("dryRun", False)):
                    raw_hit_sw = live_metrics.get("cacheHitPct")
                    _record_history_event(
                        app_dir,
                        {
                            "ts": now_ts,
                            "cidPrefix": conversation_id[:12],
                            "action": "switch_blocked" if should_block else "switch_advised",
                            "tier": tier,
                            "pct": round(pct_val, 1),
                            "totalInput": total_in,
                            "ctxCap": ctx_cap,
                            "cacheHitPct": round(float(raw_hit_sw), 1) if raw_hit_sw is not None else None,
                        },
                    )

                auto_compact_scheduled = False
                if should_block and not at_handoff:
                    auto_compact_scheduled = _auto_schedule_desktop_compact(
                        eff_cfg,
                        total_in=total_in,
                        ctx_cap=ctx_cap,
                        pct_val=pct_val,
                        compactions=compactions,
                        lang_hint=lang,
                    )
                info["autoCompactScheduled"] = bool(auto_compact_scheduled)

                if should_block:
                    if notice_style == "off":
                        return {
                            "injectSteps": [
                                {
                                    "errorMessage": {
                                        "userMessage": _build_account_switch_plain_block(tier, info, lang)
                                    }
                                }
                            ],
                            "terminationBehavior": "terminate",
                        }
                    return {
                        "injectSteps": [
                            {
                                "systemMessage": {
                                    "systemMessage": "",
                                    "metadata": {
                                        "user_markdown": _build_account_switch_notice(
                                            tier, info, lang, style=notice_style, blocked=True
                                        )
                                    },
                                }
                            }
                        ],
                        "terminationBehavior": "terminate",
                    }

                if notice_style != "off":
                    return {
                        "injectSteps": [
                            {
                                "systemMessage": {
                                    "systemMessage": "",
                                    "metadata": {
                                        "user_markdown": _build_account_switch_notice(
                                            tier, info, lang, style=notice_style, blocked=False
                                        )
                                    },
                                }
                            }
                        ]
                    }

    # Model-switch cold-read guard (runs before first LLM call after switching models on a non-trivial thread)
    model_switch_fired = False
    if (
        not account_switch_fired
        and cfg.get("enabled", True)
        and live_metrics is not None
        and int(live_metrics.get("totalInput", 0)) > 0
    ):
        prev_model_raw = str(live_metrics.get("modelName") or "").strip()
        next_model_raw = str(payload.get("modelName") or "").strip()
        prev_model_key = canonical_model_key(prev_model_raw)
        next_model_key = canonical_model_key(next_model_raw)
        if prev_model_key and next_model_key and prev_model_key != next_model_key:
            is_subagent_ms = False
            if cfg.get("skipSubagents", True):
                is_subagent_ms = _summary_info().get("nestingDepth", 0) > 0
            if not is_subagent_ms:
                eff_ms_cfg = resolve_effective_config_for_model(cfg, next_model_raw)
                ms_mode = str(
                    eff_ms_cfg.get("modelSwitchGuard", cfg.get("modelSwitchGuard", "guard"))
                ).strip().lower()
                if ms_mode not in _VALID_MODEL_SWITCH_MODES:
                    ms_mode = "guard"
                ctx_cap_ms = max(1, int(live_metrics.get("ctxCap", DEFAULT_CTX_CAP)))
                total_in_ms = int(live_metrics["totalInput"])
                ms_tok = parse_threshold(
                    eff_ms_cfg.get("modelSwitchThreshold", cfg.get("modelSwitchThreshold", "35%")),
                    ctx_cap_ms,
                )
                last_gen_ms = int(live_metrics.get("lastGenIdx", 0))
                ms_key = f"{last_gen_ms}:{prev_model_key}->{next_model_key}"
                if (
                    ms_mode != "off"
                    and ms_tok is not None
                    and total_in_ms >= ms_tok
                    and conv_state.get("modelSwitchHandledKey") != ms_key
                ):
                    model_switch_fired = True
                    pct_ms = (total_in_ms / ctx_cap_ms) * 100.0
                    comp_ms = int(live_metrics.get("compactionCount", 0))
                    trig_ms = parse_threshold(eff_ms_cfg.get("trigger", "55%"), ctx_cap_ms)
                    max_auto_ms = int(eff_ms_cfg.get("maxAutoCompactions", 4))
                    at_handoff_ms = max_auto_ms > 0 and comp_ms >= max_auto_ms
                    is_very_high_ms = at_handoff_ms or (
                        trig_ms is not None and total_in_ms >= max(ms_tok, trig_ms)
                    )
                    tier_ms = "handoff" if is_very_high_ms else "high"
                    should_block_ms = ms_mode == "guard"
                    will_emit_ms = should_block_ms or notice_style != "off"

                    if not will_emit_ms:
                        conv_state["compactionCount"] = comp_ms
                        conv_state["modelSwitchHandledKey"] = ms_key
                        conv_state["modelSwitchLastTier"] = tier_ms
                        conv_state["modelSwitchLastAction"] = "silent_skipped"
                        conv_state["modelSwitchLastFrom"] = prev_model_raw
                        conv_state["modelSwitchLastTo"] = next_model_raw
                        conv_state["modelSwitchLastPct"] = round(pct_ms, 1)
                        all_state[conversation_id] = conv_state
                        try:
                            _commit_state(conv_state, raise_on_error=True)
                        except Exception:
                            return {}
                        return {}

                    ms_info = {
                        "totalInput": total_in_ms,
                        "ctxCap": ctx_cap_ms,
                        "pct": round(pct_ms, 1),
                        "compactionCount": comp_ms,
                        "tier": tier_ms,
                        "fromModel": prev_model_raw,
                        "toModel": next_model_raw,
                        "mode": ms_mode,
                    }
                    conv_state["compactionCount"] = comp_ms
                    conv_state["modelSwitchHandledKey"] = ms_key
                    conv_state["modelSwitchLastTier"] = tier_ms
                    conv_state["modelSwitchLastAction"] = (
                        "guard_blocked" if should_block_ms else "advised"
                    )
                    conv_state["modelSwitchLastFrom"] = prev_model_raw
                    conv_state["modelSwitchLastTo"] = next_model_raw
                    conv_state["modelSwitchLastPct"] = round(pct_ms, 1)
                    conv_state["lastNotifiedAt"] = int(now_ts)

                    ms_created_claims: List[Path] = []
                    last_llm_call_ms = live_metrics.get("lastLlmCallTs")
                    if last_llm_call_ms is not None:
                        lct_ms = float(last_llm_call_ms)
                        conv_state["idleColdReadHandledLastCallTs"] = lct_ms
                        conv_state["idleColdReadLastTier"] = tier_ms
                        conv_state["idleColdReadLastAction"] = "suppressed_by_model_switch"
                        conv_state["idleColdReadLastMinutes"] = round(
                            max(0.0, now_ts - lct_ms) / 60.0, 1
                        )
                        if dedup_cg and will_emit_ms:
                            idle_claim_ms = _idle_cold_claim_path(
                                st_path, conversation_id, lct_ms, claim_dir=claim_dir
                            )
                            if _try_claim_idle_cold(
                                st_path,
                                conversation_id,
                                lct_ms,
                                "auto-compact",
                                {
                                    "action": "model_switch",
                                    "tier": tier_ms,
                                    "blocked": should_block_ms,
                                    "fromModel": prev_model_key,
                                    "toModel": next_model_key,
                                },
                                now_ts,
                                claim_dir=claim_dir,
                            ):
                                ms_created_claims.append(idle_claim_ms)

                    all_state[conversation_id] = conv_state
                    try:
                        _commit_state(conv_state, raise_on_error=True)
                    except Exception:
                        # Fail open rather than risk an infinite termination loop on unwritable state
                        for cpath in ms_created_claims:
                            try:
                                cpath.unlink(missing_ok=True)
                            except OSError:
                                pass
                        return {}

                    if not bool(cfg.get("dryRun", False)):
                        raw_hit_ms = live_metrics.get("cacheHitPct")
                        _record_history_event(
                            app_dir,
                            {
                                "ts": now_ts,
                                "cidPrefix": conversation_id[:12],
                                "action": (
                                    "model_switch_blocked"
                                    if should_block_ms
                                    else "model_switch_advised"
                                ),
                                "tier": tier_ms,
                                "pct": round(pct_ms, 1),
                                "totalInput": total_in_ms,
                                "ctxCap": ctx_cap_ms,
                                "cacheHitPct": (
                                    round(float(raw_hit_ms), 1)
                                    if raw_hit_ms is not None
                                    else None
                                ),
                            },
                        )

                    if should_block_ms:
                        if notice_style == "off":
                            return {
                                "injectSteps": [
                                    {
                                        "errorMessage": {
                                            "userMessage": _build_model_switch_plain_block(
                                                tier_ms, ms_info, lang
                                            )
                                        }
                                    }
                                ],
                                "terminationBehavior": "terminate",
                            }
                        return {
                            "injectSteps": [
                                {
                                    "systemMessage": {
                                        "systemMessage": "",
                                        "metadata": {
                                            "user_markdown": build_model_switch_notice(
                                                tier_ms,
                                                ms_info,
                                                lang,
                                                style=notice_style,
                                                blocked=True,
                                            )
                                        },
                                    }
                                }
                            ],
                            "terminationBehavior": "terminate",
                        }

                    if notice_style != "off":
                        return {
                            "injectSteps": [
                                {
                                    "systemMessage": {
                                        "systemMessage": "",
                                        "metadata": {
                                            "user_markdown": build_model_switch_notice(
                                                tier_ms,
                                                ms_info,
                                                lang,
                                                style=notice_style,
                                                blocked=False,
                                            )
                                        },
                                    }
                                }
                            ]
                        }

    # Long-idle KV-cache TTL cold-read guard (only if account-switch and model-switch guards did not fire this turn)
    idle_guard_active = (
        not account_switch_fired
        and not model_switch_fired
        and cfg.get("enabled", True)
        and ((idle_mode_cfg != "off" and idle_minutes_cfg > 0) or has_model_idle_active)
        and live_metrics is not None
        and int(live_metrics.get("totalInput", 0)) > 0
        and live_metrics.get("lastLlmCallTs") is not None
    )
    if idle_guard_active and cfg.get("skipSubagents", True):
        if _summary_info().get("nestingDepth", 0) > 0:
            idle_guard_active = False
    if idle_guard_active:
        last_call_ts = float(live_metrics["lastLlmCallTs"])
        handled_idle_ts = float(conv_state.get("idleColdReadHandledLastCallTs") or 0.0)
        if handled_idle_ts < last_call_ts - 1.0:
            model_name = str(live_metrics.get("modelName") or payload.get("modelName") or "")
            eff_cfg = resolve_effective_config_for_model(cfg, model_name)
            idle_mode = str(eff_cfg.get("idleColdReadMode", idle_mode_cfg)).strip().lower()
            if idle_mode not in _VALID_IDLE_COLD_READ_MODES:
                idle_mode = "advise"
            idle_minutes = _coerce_idle_cold_minutes(
                eff_cfg.get("idleColdReadMinutes", idle_minutes_cfg), 0
            )
            ctx_cap = max(1, int(live_metrics.get("ctxCap", DEFAULT_CTX_CAP)))
            total_in = int(live_metrics["totalInput"])
            pct_val = (total_in / ctx_cap) * 100.0
            compactions = int(live_metrics.get("compactionCount", 0))
            elapsed_sec = now_ts - last_call_ts
            idle_tok = parse_threshold(eff_cfg.get("idleColdReadThreshold", "35%"), ctx_cap)
            if (
                idle_mode != "off"
                and idle_minutes > 0
                and elapsed_sec >= idle_minutes * 60.0
                and idle_tok is not None
                and total_in >= idle_tok
            ):
                trigger_tok = parse_threshold(eff_cfg.get("trigger", "55%"), ctx_cap)
                max_auto = int(eff_cfg.get("maxAutoCompactions", 4))
                at_handoff = max_auto > 0 and compactions >= max_auto
                is_very_high = (
                    trigger_tok is not None and total_in >= max(idle_tok, trigger_tok)
                ) or at_handoff
                tier = "handoff" if is_very_high else "high"
                should_block = idle_mode == "guard"
                idle_minutes_elapsed = round(elapsed_sec / 60.0, 1)

                will_emit = should_block or notice_style != "off"
                if not will_emit:
                    conv_state["compactionCount"] = compactions
                    conv_state["idleColdReadHandledLastCallTs"] = last_call_ts
                    conv_state["idleColdReadLastTier"] = tier
                    conv_state["idleColdReadLastAction"] = "silent_skipped"
                    conv_state["idleColdReadLastMinutes"] = idle_minutes_elapsed
                    all_state[conversation_id] = conv_state
                    try:
                        _commit_state(conv_state, raise_on_error=True)
                    except Exception:
                        return {}
                    return {}

                sibling_idle_ts = _sibling_handled_ts(
                    cg_conv, "idleColdReadHandledLastCallTs", "idleColdReadLastAction"
                )
                if dedup_cg and sibling_idle_ts >= last_call_ts - 1.0:
                    conv_state["idleColdReadHandledLastCallTs"] = last_call_ts
                    conv_state["idleColdReadLastAction"] = "deduped_by_sibling"
                    conv_state["idleColdReadLastMinutes"] = idle_minutes_elapsed
                    all_state[conversation_id] = conv_state
                    try:
                        _commit_state(conv_state, raise_on_error=True)
                    except Exception:
                        return {}
                    return {}

                created_claims: List[Path] = []
                if dedup_cg:
                    idle_claim_path = _idle_cold_claim_path(
                        st_path, conversation_id, last_call_ts, claim_dir=claim_dir
                    )
                    if not _try_claim_idle_cold(
                        st_path,
                        conversation_id,
                        last_call_ts,
                        "auto-compact",
                        {
                            "tier": tier,
                            "blocked": should_block,
                            "minutes": idle_minutes_elapsed,
                            "mode": idle_mode,
                        },
                        now_ts,
                        claim_dir=claim_dir,
                    ):
                        conv_state["idleColdReadHandledLastCallTs"] = last_call_ts
                        conv_state["idleColdReadLastAction"] = "deduped_by_sibling"
                        conv_state["idleColdReadLastMinutes"] = idle_minutes_elapsed
                        all_state[conversation_id] = conv_state
                        try:
                            _commit_state(conv_state, raise_on_error=True)
                        except Exception:
                            return {}
                        return {}
                    created_claims.append(idle_claim_path)

                info = {
                    "totalInput": total_in,
                    "ctxCap": ctx_cap,
                    "pct": round(pct_val, 1),
                    "compactionCount": compactions,
                    "tier": tier,
                    "idleMinutes": idle_minutes_elapsed,
                    "mode": idle_mode,
                }
                conv_state["compactionCount"] = compactions
                conv_state["idleColdReadHandledLastCallTs"] = last_call_ts
                conv_state["idleColdReadLastTier"] = tier
                conv_state["idleColdReadLastAction"] = "guard_blocked" if should_block else "advised"
                conv_state["idleColdReadLastMinutes"] = idle_minutes_elapsed
                conv_state["lastNotifiedAt"] = int(now_ts)
                all_state[conversation_id] = conv_state
                try:
                    _commit_state(conv_state, raise_on_error=True)
                except Exception:
                    # Fail open rather than risk an infinite termination loop on unwritable state
                    for cpath in created_claims:
                        try:
                            cpath.unlink(missing_ok=True)
                        except OSError:
                            pass
                    return {}

                if not bool(cfg.get("dryRun", False)):
                    raw_hit_idle = live_metrics.get("cacheHitPct")
                    _record_history_event(
                        app_dir,
                        {
                            "ts": now_ts,
                            "cidPrefix": conversation_id[:12],
                            "action": "idle_blocked" if should_block else "idle_advised",
                            "tier": tier,
                            "pct": round(pct_val, 1),
                            "totalInput": total_in,
                            "ctxCap": ctx_cap,
                            "cacheHitPct": round(float(raw_hit_idle), 1) if raw_hit_idle is not None else None,
                        },
                    )

                auto_compact_scheduled = False
                if should_block and not at_handoff:
                    auto_compact_scheduled = _auto_schedule_desktop_compact(
                        eff_cfg,
                        total_in=total_in,
                        ctx_cap=ctx_cap,
                        pct_val=pct_val,
                        compactions=compactions,
                        lang_hint=lang,
                    )
                info["autoCompactScheduled"] = bool(auto_compact_scheduled)

                if should_block:
                    if notice_style == "off":
                        return {
                            "injectSteps": [
                                {
                                    "errorMessage": {
                                        "userMessage": _build_idle_cold_plain_block(tier, info, lang)
                                    }
                                }
                            ],
                            "terminationBehavior": "terminate",
                        }
                    return {
                        "injectSteps": [
                            {
                                "systemMessage": {
                                    "systemMessage": "",
                                    "metadata": {
                                        "user_markdown": build_idle_cold_read_notice(
                                            tier, info, lang, style=notice_style, blocked=True
                                        )
                                    },
                                }
                            }
                        ],
                        "terminationBehavior": "terminate",
                    }

                if notice_style != "off":
                    return {
                        "injectSteps": [
                            {
                                "systemMessage": {
                                    "systemMessage": "",
                                    "metadata": {
                                        "user_markdown": build_idle_cold_read_notice(
                                            tier, info, lang, style=notice_style, blocked=False
                                        )
                                    },
                                }
                            }
                        ]
                    }

    if not has_existing_state:
        _flush_detected_lang()
        return {}

    if conv_state.get("handoffLimitReached") and not conv_state.get("handoffNotified"):
        cg_notified = cg_conv.get("notified")
        if dedup_cg and isinstance(cg_notified, list) and "handoff" in cg_notified:
            conv_state["handoffNotified"] = True
            all_state[conversation_id] = conv_state
            try:
                _commit_state(conv_state)
            except Exception:
                pass
            return {}

        metrics = live_metrics or {}
        ctx_cap = max(1, int(metrics.get("ctxCap", DEFAULT_CTX_CAP)))
        total_in = int(metrics.get("totalInput", 0))
        compactions_ho = int(metrics.get("compactionCount", conv_state.get("compactionCount", 0)))
        info = {
            "totalInput": total_in,
            "ctxCap": ctx_cap,
            "pct": (total_in / ctx_cap) * 100.0,
            "compactionCount": compactions_ho,
        }
        model_name_ho = str(metrics.get("modelName") or payload.get("modelName") or "")
        eff_cfg_ho = resolve_effective_config_for_model(cfg, model_name_ho)
        auto_ho_mode = str(eff_cfg_ho.get("autoHandoffMode", "off")).strip().lower()
        if auto_ho_mode not in _VALID_AUTO_HANDOFF_MODES:
            auto_ho_mode = "off"
        trigger_tok_ho = parse_threshold(eff_cfg_ho.get("trigger", "55%"), ctx_cap)
        max_auto_ho = _coerce_int_value(eff_cfg_ho.get("maxAutoCompactions", 4), 4, min_value=0)
        budget_block_reason = str(conv_state.get("autoHandoffBudgetBlockReason") or "").strip()
        ho_prev_compactions = conv_state.get("autoHandoffCompactions")
        ho_latch_rearm_ready = bool(conv_state.get("autoHandoffResetSeen", False)) or (
            isinstance(ho_prev_compactions, (int, float))
            and not isinstance(ho_prev_compactions, bool)
            and math.isfinite(float(ho_prev_compactions))
            and float(ho_prev_compactions) >= 0
            and float(ho_prev_compactions) == int(ho_prev_compactions)
            and compactions_ho > int(ho_prev_compactions)
        )
        auto_ho_triggered_eff = bool(conv_state.get("autoHandoffTriggered", False)) and not ho_latch_rearm_ready
        auto_ho_armed = (
            bool(eff_cfg_ho.get("enabled", True))
            and auto_ho_mode in ("auto", "ask")
            and max_auto_ho > 0
            and compactions_ho >= max_auto_ho
            and trigger_tok_ho is not None
            and not auto_ho_triggered_eff
            and not bool(budget_block_reason)
        )
        if auto_ho_armed:
            info.update(
                {
                    "autoHandoffArmed": True,
                    "autoHandoffMode": auto_ho_mode,
                    "triggerTokens": int(trigger_tok_ho),
                    "triggerPct": (trigger_tok_ho / ctx_cap) * 100.0,
                }
            )
        handoff_claim_path: Optional[Path] = None
        if dedup_cg:
            handoff_claim_path = _handoff_claim_path(
                st_path, conversation_id, compactions_ho, claim_dir=claim_dir
            )
            if not _try_claim_handoff(
                st_path,
                conversation_id,
                compactions_ho,
                "auto-compact",
                {"pct": round(float(info.get("pct", 0.0)), 1)},
                now_ts,
                claim_dir=claim_dir,
            ):
                conv_state["handoffNotified"] = True
                all_state[conversation_id] = conv_state
                try:
                    _commit_state(conv_state)
                except Exception:
                    pass
                return {}
        conv_state["handoffNotified"] = True
        conv_state["lastNotifiedAt"] = int(now_ts)
        conv_state["pendingSkipNotice"] = None
        all_state[conversation_id] = conv_state
        try:
            _commit_state(conv_state, raise_on_error=True)
        except Exception:
            if handoff_claim_path is not None:
                try:
                    handoff_claim_path.unlink(missing_ok=True)
                except OSError:
                    pass
            return {}
        if not dry_run_cfg:
            raw_hit_ho = metrics.get("cacheHitPct")
            _record_history_event(
                app_dir,
                {
                    "ts": now_ts,
                    "cidPrefix": conversation_id[:12],
                    "action": "handoff_limit",
                    "tier": "armed" if auto_ho_armed else "handoff",
                    "pct": round(float(info.get("pct", 0.0)), 1),
                    "totalInput": total_in,
                    "ctxCap": ctx_cap,
                    "cacheHitPct": round(float(raw_hit_ho), 1) if raw_hit_ho is not None else None,
                },
            )
        if desktop_toast and not dry_run_cfg and not auto_ho_armed:
            _send_critical_toast(
                app_dir,
                conversation_id,
                "handoff_limit",
                info,
                lang,
                toast_fn=toast_sender,
                dry_run=dry_run_cfg,
                now=now_ts,
            )
        if notice_style == "off":
            return {}
        return {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": "",
                        "metadata": {
                            "user_markdown": _build_pre_notice("handoff_limit", info, lang, style=notice_style)
                        },
                    }
                }
            ]
        }

    pending = conv_state.get("pendingSkipNotice")
    if cfg.get("notifyOnSkip", True) and isinstance(pending, dict):
        # Always consume pending notice (either discard if stale/suppressed or emit with live numbers)
        conv_state["pendingSkipNotice"] = None
        all_state[conversation_id] = conv_state

        # Suppress if Compact Guard already emitted a card on this turn
        last_cg_ts = cg_conv.get("lastNotifiedAt")
        if dedup_cg and isinstance(last_cg_ts, (int, float)) and abs(now_ts - float(last_cg_ts)) <= 5.0:
            try:
                _commit_state(conv_state)
            except Exception:
                pass
            return {}

        # Discard stale notices recorded too long ago
        recorded_at = pending.get("recordedAt")
        max_stale_sec = max(1800.0, float(cfg.get("cooldownSeconds", 900)) * 2.0)
        if isinstance(recorded_at, (int, float)) and (now_ts - float(recorded_at)) > max_stale_sec:
            try:
                _commit_state(conv_state)
            except Exception:
                pass
            return {}

        display_info = dict(pending)
        if live_metrics is not None:
            live_comp = int(live_metrics.get("compactionCount", 0))
            live_total = int(live_metrics.get("totalInput", 0))
            live_cap = max(1, int(live_metrics.get("ctxCap", DEFAULT_CTX_CAP)))
            live_pct = (live_total / live_cap) * 100.0
            pending_comp = pending.get("compactionCount")

            # Discard if a compaction occurred since this skip was recorded
            if isinstance(pending_comp, int) and live_comp != pending_comp:
                conv_state["compactionCount"] = live_comp
                conv_state["triggeredInCycle"] = False
                conv_state["triggeredGenIdx"] = 0
                conv_state["lastOutcome"] = ""
                conv_state["lastOutcomeAt"] = 0
                conv_state["queuedAt"] = 0
                try:
                    _commit_state(conv_state)
                except Exception:
                    pass
                return {}

            # Discard if live context is no longer above the effective trigger threshold
            model_name = str(live_metrics.get("modelName") or payload.get("modelName") or "")
            eff_cfg = resolve_effective_config_for_model(cfg, model_name)
            trigger_tok = parse_threshold(eff_cfg.get("trigger"), live_cap)
            if trigger_tok is not None and live_total < trigger_tok:
                try:
                    _commit_state(conv_state)
                except Exception:
                    pass
                return {}

            # Refresh card display values from live SQLite so numbers are always exact
            display_info["totalInput"] = live_total
            display_info["ctxCap"] = live_cap
            display_info["pct"] = round(live_pct, 1)
            display_info["compactionCount"] = live_comp

        conv_state["lastNotifiedAt"] = int(now_ts)
        try:
            _commit_state(conv_state)
        except Exception:
            pass
        if notice_style == "off":
            return {}
        return {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": "",
                        "metadata": {
                            "user_markdown": _build_pre_notice("skip", display_info, lang, style=notice_style)
                        },
                    }
                }
            ]
        }

    _flush_detected_lang()
    return {}


_pre_hook_impl = evaluate_pre_hook


def evaluate_pre_hook(
    payload: Dict[str, Any],
    cfg: Optional[Dict[str, Any]] = None,
    app_data_dir: Optional[Path] = None,
    now: Optional[float] = None,
    toast_sender: Optional[Callable[[str, str], bool]] = None,
    ls_log_path: Optional[Path] = None,
    launcher: Optional[Callable[[Dict[str, Any]], Any]] = None,
) -> Dict[str, Any]:
    return _pre_hook_impl(
        payload,
        cfg=cfg,
        app_data_dir=app_data_dir,
        now=now,
        toast_sender=toast_sender,
        ls_log_path=ls_log_path,
        launcher=launcher,
    )


evaluate_pre_hook.__wrapped__ = _pre_hook_impl
evaluate_pre_hook.__name__ = "evaluate_pre_hook"
evaluate_pre_hook.__doc__ = _pre_hook_impl.__doc__


# ---------------------------------------------------------------------------
# Read-only desktop probe & diagnostic report (--doctor)
# ---------------------------------------------------------------------------

def probe_live_desktop() -> Dict[str, Any]:
    """Strictly read-only foreground process/title probe; never sends keys or touches clipboard."""
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            u32 = ctypes.WinDLL("user32", use_last_error=True)
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)

            class LASTINPUTINFO(ctypes.Structure):
                _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

            u32.GetForegroundWindow.argtypes = []
            u32.GetForegroundWindow.restype = wintypes.HWND
            u32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
            u32.GetWindowTextLengthW.restype = ctypes.c_int
            u32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
            u32.GetWindowTextW.restype = ctypes.c_int
            u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
            u32.GetWindowThreadProcessId.restype = wintypes.DWORD
            u32.GetLastInputInfo.argtypes = [ctypes.POINTER(LASTINPUTINFO)]
            u32.GetLastInputInfo.restype = wintypes.BOOL

            k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k32.OpenProcess.restype = wintypes.HANDLE
            k32.QueryFullProcessImageNameW.argtypes = [
                wintypes.HANDLE,
                wintypes.DWORD,
                wintypes.LPWSTR,
                ctypes.POINTER(wintypes.DWORD),
            ]
            k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL
            k32.GetTickCount.argtypes = []
            k32.GetTickCount.restype = wintypes.DWORD

            hwnd = int(u32.GetForegroundWindow() or 0)
            title = ""
            proc_name = ""
            if hwnd:
                length = u32.GetWindowTextLengthW(hwnd)
                buf = ctypes.create_unicode_buffer(max(1, length + 2))
                u32.GetWindowTextW(hwnd, buf, length + 1)
                title = buf.value

                pid = wintypes.DWORD(0)
                u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value:
                    hproc = k32.OpenProcess(0x1000, False, pid.value)
                    if hproc:
                        try:
                            pbuf = ctypes.create_unicode_buffer(1024)
                            plen = wintypes.DWORD(1024)
                            if k32.QueryFullProcessImageNameW(hproc, 0, pbuf, ctypes.byref(plen)):
                                proc_name = Path(pbuf.value).name.lower()
                        finally:
                            k32.CloseHandle(hproc)

            lii = LASTINPUTINFO()
            lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
            idle_sec: Optional[float] = None
            if u32.GetLastInputInfo(ctypes.byref(lii)):
                elapsed_ms = (k32.GetTickCount() - lii.dwTime) & 0xFFFFFFFF
                idle_sec = round(elapsed_ms / 1000.0, 2)

            return {
                "supported": True,
                "processName": proc_name,
                "windowTitle": title,
                "isAntigravityForeground": proc_name in ("antigravity.exe", "antigravity"),
                "idleSeconds": idle_sec,
            }
        except Exception as exc:
            return {"supported": True, "error": str(exc)}

    if sys.platform == "darwin":
        try:
            import subprocess

            probe_script = (
                'tell application "System Events"\n'
                'set frontApp to first application process whose frontmost is true\n'
                'set appName to name of frontApp\n'
                'if appName contains "Antigravity" or appName contains "antigravity" then\n'
                '  try\n'
                '    return appName & linefeed & (name of front window of frontApp)\n'
                '  on error\n'
                '    return appName\n'
                '  end try\n'
                'end if\n'
                'return appName\n'
                'end tell'
            )
            proc = subprocess.run(
                ["osascript", "-e", probe_script],
                capture_output=True,
                text=True,
                timeout=4,
                check=False,
            )
            out = proc.stdout.strip() if proc.returncode == 0 else ""
            normalized = out.replace("\r\n", "\n").replace("\r", "\n")
            if "\n" in normalized:
                app_part, win_part = normalized.split("\n", 1)
            elif "\t" in normalized:
                app_part, win_part = normalized.split("\t", 1)
            elif "|||" in normalized:
                app_part, win_part = normalized.split("|||", 1)
            else:
                app_part, win_part = normalized, ""
            app_name = app_part.strip()
            win_title = win_part.strip()
            probe: Dict[str, Any] = {
                "supported": True,
                "processName": app_name,
                "windowTitle": win_title,
                "isAntigravityForeground": "antigravity" in app_name.lower(),
            }
            if proc.returncode != 0:
                probe["accessibilityHint"] = "Grant Accessibility permission to Antigravity/Terminal in System Settings."
            return probe
        except Exception as exc:
            return {"supported": True, "error": str(exc)}

    return {"supported": False, "reason": "unsupported_os"}


def _config_disables_compact_guard(config_path: Path, plugin_name: Optional[str] = None) -> bool:
    if not config_path.is_file():
        return False
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    plugins_cfg = data.get("plugins")
    if not isinstance(plugins_cfg, dict):
        return False
    names = [plugin_name] if plugin_name else ["compact-guard", "antigravity-compact-guard"]
    for name in names:
        entry = plugins_cfg.get(name)
        if isinstance(entry, dict) and entry.get("enabled") is False:
            return True
    return False


def _detect_sibling_compact_guard(plugin_root: Path, app_data_dir: Path) -> bool:
    cfg_check_paths = [Path.home() / ".gemini" / "config" / "config.json"]
    if plugin_root.parent.name == "plugins":
        cfg_check_paths.append(plugin_root.parent.parent / "config.json")
    for cfg_path in cfg_check_paths:
        if _config_disables_compact_guard(cfg_path):
            return False
    candidates = [
        plugin_root.parent / "antigravity-compact-guard" / "plugin.json",
        plugin_root.parent / "compact-guard" / "plugin.json",
        Path.home() / ".gemini" / "config" / "plugins" / "compact-guard" / "plugin.json",
        Path.home() / ".gemini" / "config" / "plugins" / "antigravity-compact-guard" / "plugin.json",
    ]
    parent_dirs: List[Path] = [plugin_root.parent]
    env_root = os.environ.get("PLUGIN_ROOT", "").strip()
    if env_root:
        try:
            env_parent = Path(env_root).expanduser().parent
            if env_parent not in parent_dirs:
                parent_dirs.append(env_parent)
        except Exception:
            pass
    for pdir in parent_dirs:
        candidates.append(pdir / "antigravity-compact-guard" / "plugin.json")
        candidates.append(pdir / "compact-guard" / "plugin.json")
    seen: set = set()
    for p in candidates:
        try:
            key = p.resolve()
        except OSError:
            key = p
        if key in seen:
            continue
        seen.add(key)
        if p.is_file():
            return True
    self_plugin = plugin_root / "plugin.json"
    for pdir in parent_dirs:
        parent_meta = pdir / "plugin.json"
        sibling_meta_files: List[Path] = [parent_meta]
        try:
            sibling_meta_files.extend(pdir.glob("*/plugin.json"))
        except Exception:
            pass
        for meta_path in sibling_meta_files:
            try:
                if meta_path.resolve() == self_plugin.resolve():
                    continue
                if not meta_path.is_file():
                    continue
                data = json.loads(_read_text_with_retry(meta_path))
                if not isinstance(data, dict):
                    continue
                name = str(data.get("name", "")).strip().lower()
                if name in ("compact-guard", "antigravity-compact-guard") or "compact-guard" in name:
                    return True
            except Exception:
                continue
    return False


def _collect_recent_conversations(
    app_data_dir: Path,
    limit: int = 8,
    max_auto_compactions: int = 4,
    cfg: Optional[Dict[str, Any]] = None,
    now_ts: Optional[float] = None,
) -> List[Dict[str, Any]]:
    now = time.time() if now_ts is None else float(now_ts)
    brain_dir = app_data_dir / "brain"
    scan_cap = max(int(limit) * 3, 24)
    by_cid: Dict[str, Tuple[float, Dict[str, Any]]] = {}

    if brain_dir.is_dir():
        try:
            state_files: List[Tuple[float, Path]] = []
            for st_file in brain_dir.glob("*/scratch/.auto_compact_state.json"):
                try:
                    mtime = st_file.stat().st_mtime
                except OSError:
                    mtime = 0.0
                state_files.append((float(mtime), st_file))
            state_files.sort(key=lambda item: item[0], reverse=True)
            for mtime, st_file in state_files[:scan_cap]:
                data = load_state(st_file)
                for cid, conv in data.items():
                    if not isinstance(cid, str) or not isinstance(conv, dict):
                        continue
                    sort_ts = max(
                        mtime,
                        float(conv.get("lastOutcomeAt") or 0.0),
                        float(conv.get("lastAttemptAt") or 0.0),
                    )
                    prev = by_cid.get(cid)
                    if prev is None or sort_ts > prev[0]:
                        by_cid[cid] = (sort_ts, conv)
        except Exception:
            pass

    conv_dir = app_data_dir / "conversations"
    if conv_dir.is_dir():
        db_files: List[Tuple[float, str]] = []
        try:
            with os.scandir(conv_dir) as entries:
                for entry in entries:
                    if not entry.name.endswith(".db"):
                        continue
                    try:
                        if not entry.is_file():
                            continue
                        db_mtime = float(entry.stat().st_mtime)
                    except OSError:
                        continue
                    cid = Path(entry.path).stem
                    if cid:
                        db_files.append((db_mtime, cid))
        except OSError:
            db_files = []
        db_files.sort(key=lambda item: item[0], reverse=True)
        for db_mtime, cid in db_files[:scan_cap]:
            prev = by_cid.get(cid)
            if prev is None:
                by_cid[cid] = (db_mtime, {})
            elif db_mtime > prev[0]:
                by_cid[cid] = (db_mtime, prev[1])

    ranked = sorted(by_cid.items(), key=lambda kv: kv[1][0], reverse=True)
    max_results = max(0, int(limit))
    selected: List[Tuple[str, Dict[str, Any], Optional[Dict[str, Any]]]] = []
    for cid, (_sort_ts, conv) in ranked:
        if len(selected) >= max_results:
            break
        live = read_conversation_metrics(
            app_data_dir,
            cid,
            include_calls_since_compact=False,
            include_last_call_ts=True,
        )
        if live is None and not conv:
            continue
        selected.append((cid, conv, live))

    titles = _read_conversation_titles(app_data_dir, [cid for cid, _, _ in selected])
    results: List[Dict[str, Any]] = []
    for cid, conv, live in selected:
        state_pct = conv.get("lastPct")
        state_comp = int(conv.get("compactionCount", 0))
        last_llm_call_ts: Any = None
        cache_hit_pct: Optional[float] = None
        if live is not None:
            cap = max(1, int(live["ctxCap"]))
            tot = int(live["totalInput"])
            live_pct = round((tot / cap) * 100.0, 1)
            live_comp = int(live.get("compactionCount", state_comp))
            model_name = str(live.get("modelName", ""))
            cache_hit_pct = round(float(live["cacheHitPct"]), 1)
            last_llm_call_ts = live.get("lastLlmCallTs")
        else:
            cap = None
            tot = None
            live_pct = state_pct
            live_comp = state_comp
            model_name = ""

        idle_minutes: Optional[float] = None
        if (
            isinstance(last_llm_call_ts, (int, float))
            and not isinstance(last_llm_call_ts, bool)
        ):
            ts_val = float(last_llm_call_ts)
            if math.isfinite(ts_val) and ts_val > 0:
                idle_minutes = round(max(0.0, (now - ts_val) / 60.0), 1)

        if isinstance(cfg, dict):
            eff_cfg = resolve_effective_config_for_model(cfg, model_name)
            eff_max_comp = int(eff_cfg.get("maxAutoCompactions", max_auto_compactions))
        else:
            eff_cfg = dict(DEFAULT_CONFIG)
            eff_max_comp = int(max_auto_compactions)

        handoff_limit_reached = bool(conv.get("handoffLimitReached", False)) or (
            eff_max_comp > 0 and live_comp >= eff_max_comp
        )

        trigger_tok: Optional[int] = None
        idle_thr_tok: Optional[int] = None
        if cap is not None and tot is not None:
            trigger_tok = parse_threshold(eff_cfg.get("trigger"), cap)
            idle_thr_tok = parse_threshold(eff_cfg.get("idleColdReadThreshold"), cap)
        idle_mode = str(eff_cfg.get("idleColdReadMode", "advise")).strip().lower()
        try:
            idle_min_cfg = int(eff_cfg.get("idleColdReadMinutes", 0) or 0)
        except (TypeError, ValueError):
            idle_min_cfg = 0

        if handoff_limit_reached:
            advice = "handoff"
            advice_reason = "handoff_limit"
        elif tot is not None and trigger_tok is not None and tot >= trigger_tok:
            advice = "compact"
            advice_reason = "above_trigger"
        elif (
            tot is not None
            and idle_mode != "off"
            and idle_min_cfg > 0
            and idle_minutes is not None
            and idle_minutes >= idle_min_cfg
            and idle_thr_tok is not None
            and tot >= idle_thr_tok
        ):
            advice = "compact"
            advice_reason = "idle_cold_read"
        elif tot is not None and cache_hit_pct is not None and cache_hit_pct < 20.0:
            cold_thr = idle_thr_tok if idle_thr_tok is not None else trigger_tok
            if cold_thr is not None and tot >= cold_thr:
                advice = "compact"
                advice_reason = "cold_cache"
            else:
                advice = "ok"
                advice_reason = "ready"
        else:
            advice = "ok"
            advice_reason = "ready"

        results.append(
            {
                "cidPrefix": cid[:12],
                "title": titles.get(cid, ""),
                "pct": live_pct,
                "lastPct": state_pct,
                "totalInput": tot,
                "ctxCap": cap,
                "modelName": model_name,
                "cacheHitPct": cache_hit_pct,
                "compactionCount": live_comp,
                "lastOutcome": str(conv.get("lastOutcome", "")),
                "triggeredInCycle": bool(conv.get("triggeredInCycle", False)),
                "handoffLimitReached": handoff_limit_reached,
                "autoHandoffTriggered": bool(conv.get("autoHandoffTriggered", False)),
                "autoHandoffModeUsed": str(conv.get("autoHandoffModeUsed", "")),
                "accountSwitchLastAction": str(conv.get("accountSwitchLastAction", "")),
                "accountSwitchLastTier": str(conv.get("accountSwitchLastTier", "")),
                "modelSwitchLastAction": str(conv.get("modelSwitchLastAction", "")),
                "modelSwitchLastTier": str(conv.get("modelSwitchLastTier", "")),
                "modelSwitchLastFrom": str(conv.get("modelSwitchLastFrom", "")),
                "modelSwitchLastTo": str(conv.get("modelSwitchLastTo", "")),
                "idleColdReadLastAction": str(conv.get("idleColdReadLastAction", "")),
                "idleColdReadLastTier": str(conv.get("idleColdReadLastTier", "")),
                "idleColdReadLastMinutes": conv.get("idleColdReadLastMinutes"),
                "idleMinutes": idle_minutes,
                "advice": advice,
                "adviceReason": advice_reason,
            }
        )
    return results


def compute_health_warnings(
    cfg: Dict[str, Any],
    *,
    ls_log_found: Optional[bool] = None,
    ctx_cap: int = 512_000,
) -> List[Dict[str, str]]:
    warnings: List[Dict[str, str]] = []
    if not isinstance(cfg, dict):
        return warnings
    cap = max(1, int(ctx_cap))
    check_caps = sorted({cap, 512_000, 200_000})
    trigger_tok = parse_threshold(cfg.get("trigger"), cap)
    reset_tok = parse_threshold(cfg.get("resetBelow"), cap)

    reset_bad = False
    for check_cap in check_caps:
        r_tok = parse_threshold(cfg.get("resetBelow"), check_cap)
        t_tok = parse_threshold(cfg.get("trigger"), check_cap)
        if r_tok is not None and t_tok is not None and r_tok >= t_tok:
            reset_bad = True
            break
    if reset_bad:
        warnings.append(
            {
                "code": "reset_above_trigger",
                "severity": "warn",
                "en": "resetBelow is greater than or equal to trigger; the compaction cycle may reset immediately after compacting.",
                "zh": "resetBelow 大于或等于 trigger，压缩后可能立刻重置循环并反复触发压缩。",
            }
        )

    sw_guard = str(cfg.get("accountSwitchGuard", "guard")).strip().lower()
    sw_tok = parse_threshold(cfg.get("accountSwitchThreshold"), cap)
    switch_above = False
    for check_cap in check_caps:
        c_sw = parse_threshold(cfg.get("accountSwitchThreshold"), check_cap)
        c_tr = parse_threshold(cfg.get("trigger"), check_cap)
        if sw_guard != "off" and c_sw is not None and c_tr is not None and c_sw > c_tr:
            switch_above = True
            break
    if switch_above:
        warnings.append(
            {
                "code": "switch_above_trigger",
                "severity": "warn",
                "en": "accountSwitchThreshold is above trigger; post-switch cold reads will often fall below the guard threshold.",
                "zh": "accountSwitchThreshold 高于 trigger，切号后的冷读常会低于保护阈值而无法触发防护。",
            }
        )

    if sw_guard != "off" and ls_log_found is False:
        warnings.append(
            {
                "code": "ls_log_missing",
                "severity": "warn",
                "en": "accountSwitchGuard is enabled but language_server.log was not found; account-switch detection may rely on cached data only.",
                "zh": "已启用 accountSwitchGuard，但未找到 language_server.log；切号检测可能只能依赖缓存。",
            }
        )

    ms_guard = str(cfg.get("modelSwitchGuard", "guard")).strip().lower()
    if ms_guard not in _VALID_MODEL_SWITCH_MODES:
        ms_guard = "guard"
    ms_above = False
    for check_cap in check_caps:
        c_ms = parse_threshold(cfg.get("modelSwitchThreshold"), check_cap)
        c_tr = parse_threshold(cfg.get("trigger"), check_cap)
        if ms_guard != "off" and c_ms is not None and c_tr is not None and c_ms > c_tr:
            ms_above = True
            break
    if ms_above:
        warnings.append(
            {
                "code": "model_switch_above_trigger",
                "severity": "warn",
                "en": "modelSwitchThreshold is above trigger; cross-model cold reads will often fall below the guard threshold.",
                "zh": "modelSwitchThreshold 高于 trigger，切换模型时的冷读常会低于保护阈值而无法触发防护。",
            }
        )

    enabled_flag = _coerce_bool(cfg.get("enabled", True), True)
    if enabled_flag and trigger_tok is None:
        warnings.append(
            {
                "code": "trigger_off_enabled",
                "severity": "warn",
                "en": "Auto-Compact is enabled but trigger is off; automatic compaction will never trigger.",
                "zh": "Auto-Compact 已启用但 trigger 为 off，自动压缩永远不会触发。",
            }
        )

    idle_minutes = _coerce_idle_cold_minutes(cfg.get("idleColdReadMinutes", 0), 0)
    idle_mode = str(cfg.get("idleColdReadMode", "advise")).strip().lower()
    if idle_mode not in _VALID_IDLE_COLD_READ_MODES:
        idle_mode = "advise"
    if idle_minutes > 0 and idle_mode == "off":
        warnings.append(
            {
                "code": "idle_mode_off_with_minutes",
                "severity": "warn",
                "en": "idleColdReadMinutes is set but idleColdReadMode is off; the long-idle cold-read guard will never fire.",
                "zh": "已设置 idleColdReadMinutes，但 idleColdReadMode 为 off，久置冷读防护不会生效。",
            }
        )
    elif idle_minutes > 0 and idle_mode != "off":
        idle_threshold_off = False
        for check_cap in check_caps:
            if parse_threshold(cfg.get("idleColdReadThreshold", "35%"), check_cap) is None:
                idle_threshold_off = True
                break
        if idle_threshold_off:
            warnings.append(
                {
                    "code": "idle_threshold_off_with_minutes",
                    "severity": "warn",
                    "en": "idleColdReadThreshold resolves to off while idleColdReadMinutes is enabled; the long-idle guard can never trigger.",
                    "zh": "idleColdReadMinutes 已启用，但 idleColdReadThreshold 解析为 off，久置冷读防护无法触发。",
                }
            )
    tbm_raw = cfg.get("thresholdsByModel")
    if isinstance(tbm_raw, dict):
        for pattern, override in tbm_raw.items():
            if not isinstance(pattern, str) or not isinstance(override, dict):
                continue
            pat_label = pattern.strip()
            eff_minutes = _coerce_idle_cold_minutes(
                override.get("idleColdReadMinutes", idle_minutes),
                idle_minutes,
            )
            eff_mode = str(
                override.get("idleColdReadMode", idle_mode)
            ).strip().lower()
            if eff_mode not in _VALID_IDLE_COLD_READ_MODES:
                eff_mode = idle_mode
            if eff_minutes > 0 and eff_mode == "off":
                warnings.append(
                    {
                        "code": "idle_mode_off_with_minutes",
                        "severity": "warn",
                        "en": f"thresholdsByModel['{pat_label}'] sets idleColdReadMinutes but resolves idleColdReadMode to off; the long-idle guard will never fire for this model.",
                        "zh": f"thresholdsByModel['{pat_label}'] 已设置 idleColdReadMinutes，但解析后的 idleColdReadMode 为 off，该模型的久置冷读防护不会生效。",
                    }
                )
            elif eff_minutes > 0 and eff_mode != "off":
                eff_thr_raw = override.get("idleColdReadThreshold", cfg.get("idleColdReadThreshold", "35%"))
                eff_thr_off = any(
                    parse_threshold(eff_thr_raw, check_cap) is None
                    for check_cap in check_caps
                )
                if eff_thr_off:
                    warnings.append(
                        {
                            "code": "idle_threshold_off_with_minutes",
                            "severity": "warn",
                            "en": f"thresholdsByModel['{pat_label}'] enables idleColdReadMinutes but idleColdReadThreshold resolves to off; the long-idle guard can never trigger for this model.",
                            "zh": f"thresholdsByModel['{pat_label}'] 已启用 idleColdReadMinutes，但 idleColdReadThreshold 解析为 off，该模型的久置冷读防护无法触发。",
                        }
                    )
            model_reset_bad = False
            for check_cap in check_caps:
                m_tok = parse_threshold(
                    override.get("trigger", cfg.get("trigger")), check_cap
                )
                r_tok = parse_threshold(
                    override.get("resetBelow", cfg.get("resetBelow")), check_cap
                )
                if m_tok is not None and r_tok is not None and r_tok >= m_tok:
                    model_reset_bad = True
                    break
            if model_reset_bad:
                warnings.append(
                    {
                        "code": "reset_above_trigger",
                        "severity": "warn",
                        "en": f"thresholdsByModel['{pat_label}'] has resetBelow greater than or equal to trigger; the compaction cycle may reset immediately after compacting.",
                        "zh": f"thresholdsByModel['{pat_label}'] 的 resetBelow 大于或等于 trigger，压缩后可能立刻重置循环并反复触发压缩。",
                    }
                )

    if _coerce_bool(cfg.get("backgroundQueue", True), True):
        bg_wait = _coerce_int_value(cfg.get("backgroundWaitSeconds", 1800), 1800)
        focus_wait = _coerce_int_value(cfg.get("waitForFocusSeconds", 180), 180)
        if bg_wait == 0 and focus_wait == 0:
            warnings.append(
                {
                    "code": "queue_wait_zero",
                    "severity": "warn",
                    "en": "backgroundQueue is enabled but both backgroundWaitSeconds and waitForFocusSeconds are 0; queued triggers will expire immediately.",
                    "zh": "backgroundQueue 已启用，但 backgroundWaitSeconds 与 waitForFocusSeconds 均为 0，排队触发会立即过期。",
                }
            )

    ho_mode = str(cfg.get("autoHandoffMode", "off")).strip().lower()
    if ho_mode in ("ask", "auto"):
        max_auto_w = _coerce_int_value(cfg.get("maxAutoCompactions", 4), 4)
        if max_auto_w <= 0:
            warnings.append(
                {
                    "code": "auto_handoff_no_threshold",
                    "severity": "warn",
                    "en": "autoHandoffMode is enabled, but maxAutoCompactions is 0; auto-handoff will never fire.",
                    "zh": "已启用 autoHandoffMode，但 maxAutoCompactions 为 0，自动交接永远不会触发。",
                }
            )
        if trigger_tok is None:
            warnings.append(
                {
                    "code": "auto_handoff_trigger_off",
                    "severity": "warn",
                    "en": "autoHandoffMode is enabled while trigger is off; auto-handoff waits for context to reach trigger and will not fire.",
                    "zh": "已启用 autoHandoffMode，但 trigger 已关闭；自动交接需等待上下文达到 trigger，当前不会触发。",
                }
            )

    headless_enabled = _coerce_bool(cfg.get("headlessHandoffFallback", False), False)
    if headless_enabled:
        if ho_mode == "off":
            warnings.append(
                {
                    "code": "headless_fallback_with_handoff_off",
                    "severity": "warn",
                    "en": "headlessHandoffFallback is enabled while autoHandoffMode is off; background headless fallback will never fire.",
                    "zh": "已启用 headlessHandoffFallback，但 autoHandoffMode 为 off，后台无界面兜底交接不会生效。",
                }
            )
        headless_tok = parse_threshold(cfg.get("headlessHandoffThreshold", "70%"), cap)
        if headless_tok is None:
            warnings.append(
                {
                    "code": "headless_threshold_off",
                    "severity": "warn",
                    "en": "headlessHandoffFallback is enabled but headlessHandoffThreshold resolves to off.",
                    "zh": "已启用 headlessHandoffFallback，但 headlessHandoffThreshold 解析为 off，兜底交接无法触发。",
                }
            )
        elif trigger_tok is not None and headless_tok <= trigger_tok:
            warnings.append(
                {
                    "code": "headless_below_trigger",
                    "severity": "warn",
                    "en": "headlessHandoffThreshold is less than or equal to trigger; raise it above trigger (e.g. 70%) so normal desktop compaction tries first.",
                    "zh": "headlessHandoffThreshold 小于或等于 trigger；建议设为高于 trigger（如 70%）以便优先执行常规桌面压缩。",
                }
            )

    return warnings


def run_doctor(
    workspace_dir: Optional[Path] = None,
    plugin_root: Optional[Path] = None,
    user_cfg_file: Optional[Path] = None,
    app_data_dir: Optional[Path] = None,
    live_probe: bool = True,
    _preloaded: Optional[Tuple[Dict[str, Any], Dict[str, Any]]] = None,
    include_token_savings: bool = True,
) -> Dict[str, Any]:
    import platform

    resolved_plugin_root = plugin_root if plugin_root is not None else Path(__file__).resolve().parent.parent
    resolved_app_dir = app_data_dir if app_data_dir is not None else (Path.home() / ".gemini" / "antigravity")
    if _preloaded is not None:
        pre_cfg, pre_sources = _preloaded
        cfg = dict(pre_cfg) if isinstance(pre_cfg, dict) else dict(DEFAULT_CONFIG)
        sources = dict(pre_sources) if isinstance(pre_sources, dict) else {}
    else:
        cfg, sources = _load_config_with_sources(
            plugin_root=resolved_plugin_root,
            workspace_dir=workspace_dir,
            user_cfg_file=user_cfg_file,
        )
    resolved_512k = {
        k: format_threshold_label(
            cfg.get(k, DEFAULT_CONFIG[k]),
            parse_threshold(cfg.get(k, DEFAULT_CONFIG[k]), 512_000),
            512_000,
        )
        for k in (
            "trigger",
            "resetBelow",
            "accountSwitchThreshold",
            "modelSwitchThreshold",
            "idleColdReadThreshold",
            "headlessHandoffThreshold",
        )
    }
    resolved_200k = {
        k: format_threshold_label(
            cfg.get(k, DEFAULT_CONFIG[k]),
            parse_threshold(cfg.get(k, DEFAULT_CONFIG[k]), 200_000),
            200_000,
        )
        for k in (
            "trigger",
            "resetBelow",
            "accountSwitchThreshold",
            "modelSwitchThreshold",
            "idleColdReadThreshold",
            "headlessHandoffThreshold",
        )
    }
    qpath = queue_file_path(resolved_app_dir)
    bg_lock = bg_watcher_lock_path(qpath)
    raw_queue = load_queue(qpath)
    now_ts = time.time()
    queued_conversations: List[Dict[str, Any]] = []
    queue_titles = _read_conversation_titles(
        resolved_app_dir,
        [
            str(qcid)
            for qcid, entry in raw_queue.items()
            if isinstance(entry, dict) and not str(entry.get("expectedTitle", "")).strip()
        ],
    )
    for qcid, entry in raw_queue.items():
        if not isinstance(entry, dict):
            continue
        exp = float(entry.get("expiresAt", 0.0))
        qcid_str = str(qcid)
        q_title = str(entry.get("expectedTitle", "")).strip() or queue_titles.get(qcid_str, "")
        queued_conversations.append(
            {
                "cidPrefix": qcid_str[:12],
                "title": q_title,
                "pct": entry.get("pct"),
                "enqueuedAt": entry.get("enqueuedAt"),
                "lastSoftReason": str(entry.get("lastSoftReason") or ""),
                "expiresInSeconds": max(0, int(round(exp - now_ts))) if exp > 0 else 0,
            }
        )
    watcher_active = is_lock_file_active(bg_lock, BG_WATCHER_LOCK_MAX_AGE, now=now_ts)
    ls_log = language_server_log_path()
    sw_cache = (
        None
        if os.environ.get("AUTO_COMPACT_LS_LOG_PATH", "").strip()
        else (resolved_app_dir / ".agy_last_account_switch.json")
    )
    latest_sw = detect_latest_account_switch(
        log_path=ls_log, now=now_ts, cache_path=sw_cache, write_cache=False
    )
    history_events = load_history(resolved_app_dir)[:_HISTORY_MAX_ENTRIES]
    if include_token_savings:
        try:
            token_savings = compute_token_savings_and_attribution(
                resolved_app_dir,
                history_events=history_events,
                now=now_ts,
            )
        except Exception:
            token_savings = _empty_token_savings_result()
        token_savings_summary = token_savings.get("tokenSavingsSummary")
        cache_miss_attribution = token_savings.get("cacheMissAttribution")
        token_savings_cache_stats = token_savings.get("cacheStats")
    else:
        token_savings_summary = None
        cache_miss_attribution = None
        token_savings_cache_stats = {"scannedDbs": 0, "cachedDbs": 0, "totalDbs": 0}
    return {
        "version": VERSION,
        "pythonVersion": platform.python_version(),
        "stdoutEncoding": getattr(sys.stdout, "encoding", None) or "unknown",
        "platform": sys.platform,
        "supportedDesktopTrigger": sys.platform in ("win32", "darwin"),
        "noticeStyle": cfg["noticeStyle"],
        "desktopToast": cfg["desktopToast"],
        "backgroundQueue": cfg["backgroundQueue"],
        "backgroundWaitSeconds": cfg["backgroundWaitSeconds"],
        "accountSwitchGuard": cfg["accountSwitchGuard"],
        "accountSwitchStatus": {
            "guardMode": cfg["accountSwitchGuard"],
            "threshold": cfg["accountSwitchThreshold"],
            "resolvedOn512k": resolved_512k["accountSwitchThreshold"],
            "resolvedOn200k": resolved_200k["accountSwitchThreshold"],
            "logPath": str(ls_log),
            "logFound": ls_log.is_file(),
            "lastSwitchTimestamp": latest_sw["timestamp"] if latest_sw else None,
            "lastSwitchAttempt": latest_sw["attempt"] if latest_sw else None,
        },
        "modelSwitchGuard": cfg.get("modelSwitchGuard", DEFAULT_CONFIG["modelSwitchGuard"]),
        "modelSwitchStatus": {
            "mode": cfg.get("modelSwitchGuard", DEFAULT_CONFIG["modelSwitchGuard"]),
            "threshold": cfg.get("modelSwitchThreshold", DEFAULT_CONFIG["modelSwitchThreshold"]),
            "resolvedOn512k": resolved_512k["modelSwitchThreshold"],
            "resolvedOn200k": resolved_200k["modelSwitchThreshold"],
        },
        "idleColdReadStatus": {
            "mode": cfg.get("idleColdReadMode", DEFAULT_CONFIG["idleColdReadMode"]),
            "minutes": cfg.get("idleColdReadMinutes", DEFAULT_CONFIG["idleColdReadMinutes"]),
            "threshold": cfg.get("idleColdReadThreshold", DEFAULT_CONFIG["idleColdReadThreshold"]),
            "resolvedOn512k": resolved_512k["idleColdReadThreshold"],
            "resolvedOn200k": resolved_200k["idleColdReadThreshold"],
        },
        "autoHandoffMode": cfg.get("autoHandoffMode", DEFAULT_CONFIG["autoHandoffMode"]),
        "autoHandoffStatus": {
            "mode": cfg.get("autoHandoffMode", DEFAULT_CONFIG["autoHandoffMode"]),
            "maxPerHour": cfg.get("autoHandoffMaxPerHour", DEFAULT_CONFIG["autoHandoffMaxPerHour"]),
            "maxPerDay": cfg.get("autoHandoffMaxPerDay", DEFAULT_CONFIG["autoHandoffMaxPerDay"]),
            "minIntervalSeconds": cfg.get(
                "autoHandoffMinIntervalSeconds",
                DEFAULT_CONFIG["autoHandoffMinIntervalSeconds"],
            ),
            "maxChainDepth": cfg.get(
                "autoHandoffMaxChainDepth",
                DEFAULT_CONFIG["autoHandoffMaxChainDepth"],
            ),
            "headlessFallback": bool(
                cfg.get("headlessHandoffFallback", DEFAULT_CONFIG["headlessHandoffFallback"])
            ),
            "headlessThreshold": cfg.get(
                "headlessHandoffThreshold",
                DEFAULT_CONFIG["headlessHandoffThreshold"],
            ),
            "headlessResolvedOn512k": resolved_512k["headlessHandoffThreshold"],
            "headlessResolvedOn200k": resolved_200k["headlessHandoffThreshold"],
            "headlessStallSeconds": cfg.get(
                "headlessHandoffStallSeconds",
                DEFAULT_CONFIG["headlessHandoffStallSeconds"],
            ),
            "headlessMinGenCount": cfg.get(
                "headlessHandoffMinGenCount",
                DEFAULT_CONFIG["headlessHandoffMinGenCount"],
            ),
            "budgetStatus": read_auto_handoff_budget_status(resolved_app_dir, now=now_ts),
        },
        "afkAutoFocus": cfg.get("afkAutoFocus", DEFAULT_CONFIG["afkAutoFocus"]),
        "afkIdleSeconds": cfg.get("afkIdleSeconds", DEFAULT_CONFIG["afkIdleSeconds"]),
        "backgroundQueueStatus": {
            "queuePath": str(qpath),
            "watcherLockPath": str(bg_lock),
            "watcherActive": watcher_active,
            "queuedCount": len(queued_conversations),
            "queuedConversations": queued_conversations,
        },
        "configSources": sources,
        "effectiveConfig": cfg,
        "resolvedOn512k": resolved_512k,
        "resolvedOn200k": resolved_200k,
        "siblingCompactGuardDetected": _detect_sibling_compact_guard(resolved_plugin_root, resolved_app_dir),
        "recentHistory": history_events,
        "historySummary": summarize_history(history_events),
        "tokenSavingsSummary": token_savings_summary,
        "cacheMissAttribution": cache_miss_attribution,
        "tokenSavingsCacheStats": token_savings_cache_stats,
        "healthWarnings": compute_health_warnings(
            cfg,
            ls_log_found=ls_log.is_file(),
            ctx_cap=512_000,
        ),
        "liveDesktopProbe": probe_live_desktop() if live_probe else {"skipped": True},
        "recentConversations": _collect_recent_conversations(
            resolved_app_dir,
            limit=8,
            max_auto_compactions=int(cfg.get("maxAutoCompactions", 4)),
            cfg=cfg,
        ),
    }


# ---------------------------------------------------------------------------
# User-friendly CLI configurator (--show / --set key=val / --reset / --doctor)
# ---------------------------------------------------------------------------

def _validate_nested_threshold_value(field_name: str, value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be a percentage, token count, or 'off'")
    if isinstance(value, (int, float)):
        num = float(value)
        if not math.isfinite(num) or num <= 0:
            raise ValueError(f"{field_name} must be positive or 'off'")
        return int(num) if num == int(num) else num
    if isinstance(value, str):
        text = value.strip()
        low = text.lower()
        if low in ("off", "none", "null", "false", "0"):
            return "off"
        match = _THRESH_RE.match(text)
        if not match or float(match.group(1)) <= 0:
            raise ValueError(f"{field_name} must look like '55%', '280k', '512000', or 'off'")
        unit = (match.group(2) or "").lower()
        if unit == "%" and float(match.group(1)) > 100:
            raise ValueError(f"{field_name} percentage must be between 0 and 100")
        return text
    raise ValueError(f"{field_name} must be a percentage, token count, or 'off'")


def _validate_nested_int(field_name: str, value: Any, *, max_value: Optional[int] = None) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a non-negative integer")
    num = float(value)
    if not math.isfinite(num) or num < 0 or num != int(num):
        raise ValueError(f"{field_name} must be a non-negative integer")
    ival = int(num)
    if max_value is not None and ival > max_value:
        raise ValueError(f"{field_name} must be <= {max_value}")
    return ival


def _validate_nested_idle_minutes(field_name: str, value: Any) -> int:
    if isinstance(value, str) and value.strip().lower() in ("off", "false", "none", "null"):
        return 0
    return _validate_nested_int(field_name, value, max_value=1440)


def _coerce_cli_model_overrides(value: Any) -> Dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("thresholdsByModel must be a JSON object")
    cleaned: Dict[str, Any] = {}
    seen_lower: Dict[str, str] = {}
    threshold_keys = (
        "trigger",
        "resetBelow",
        "accountSwitchThreshold",
        "modelSwitchThreshold",
        "idleColdReadThreshold",
        "headlessHandoffThreshold",
    )
    for pattern, override in value.items():
        if not isinstance(pattern, str) or not pattern.strip():
            raise ValueError("thresholdsByModel keys must be non-empty model patterns")
        norm = pattern.strip()
        low = norm.lower()
        if low in seen_lower:
            raise ValueError(
                f"Duplicate model pattern '{norm}' conflicts with '{seen_lower[low]}'"
            )
        seen_lower[low] = norm
        if override is None:
            cleaned[norm] = None
            continue
        if not isinstance(override, dict):
            raise ValueError(f"thresholdsByModel['{pattern}'] must be an object")
        clean_override: Dict[str, Any] = {}
        for raw_key, raw_val in override.items():
            key = _LEGACY_KEY_MAP.get(str(raw_key), str(raw_key))
            if key not in _RESOLVABLE_MODEL_OVERRIDE_KEYS:
                raise ValueError(
                    f"thresholdsByModel['{pattern}'] has unknown key '{raw_key}'. "
                    f"Allowed: {', '.join(_RESOLVABLE_MODEL_OVERRIDE_KEYS)}"
                )
            field_name = f"thresholdsByModel.{norm}.{key}"
            if key in threshold_keys:
                clean_override[key] = _validate_nested_threshold_value(field_name, raw_val)
            elif key == "modelSwitchGuard":
                if not isinstance(raw_val, str) or raw_val.strip().lower() not in _VALID_MODEL_SWITCH_MODES:
                    raise ValueError(
                        f"{field_name} must be one of: {', '.join(_VALID_MODEL_SWITCH_MODES)}"
                    )
                clean_override[key] = raw_val.strip().lower()
            elif key == "idleColdReadMinutes":
                clean_override[key] = _validate_nested_idle_minutes(field_name, raw_val)
            elif key == "idleColdReadMode":
                if not isinstance(raw_val, str) or raw_val.strip().lower() not in _VALID_IDLE_COLD_READ_MODES:
                    raise ValueError(
                        f"{field_name} must be one of: {', '.join(_VALID_IDLE_COLD_READ_MODES)}"
                    )
                clean_override[key] = raw_val.strip().lower()
            elif key == "backgroundWaitSeconds":
                clean_override[key] = _validate_nested_int(field_name, raw_val, max_value=86400)
            else:
                clean_override[key] = _validate_nested_int(field_name, raw_val)
        cleaned[norm] = clean_override
    return cleaned


def _coerce_cli_value(key: str, raw: str) -> Any:
    low = raw.strip().lower()
    if key in (
        "trigger",
        "resetBelow",
        "accountSwitchThreshold",
        "modelSwitchThreshold",
        "idleColdReadThreshold",
        "headlessHandoffThreshold",
    ):
        if low in ("null", "none", "off", "false", "0"):
            return "off"
        match = _THRESH_RE.match(raw)
        if not match or float(match.group(1)) <= 0:
            raise ValueError(f"{key} must look like '55%', '280k', '512000', or 'off'")
        unit = (match.group(2) or "").lower()
        if unit == "%" and float(match.group(1)) > 100:
            raise ValueError(f"{key} percentage must be between 0 and 100")
        return raw.strip()
    if key == "idleColdReadMinutes":
        if low in ("off", "false", "none", "null"):
            return 0
        try:
            num = float(raw.strip())
        except (TypeError, ValueError):
            raise ValueError("idleColdReadMinutes must be an integer between 0 and 1440 or 'off'")
        if not math.isfinite(num) or num != int(num) or num < 0 or num > 1440:
            raise ValueError("idleColdReadMinutes must be an integer between 0 and 1440 or 'off'")
        return int(num)
    if key == "idleColdReadMode":
        if low not in _VALID_IDLE_COLD_READ_MODES:
            raise ValueError(f"idleColdReadMode must be one of: {', '.join(_VALID_IDLE_COLD_READ_MODES)}")
        return low
    if key == "autoHandoffMode":
        if low not in _VALID_AUTO_HANDOFF_MODES:
            raise ValueError(
                f"autoHandoffMode must be one of: {', '.join(_VALID_AUTO_HANDOFF_MODES)}"
            )
        return low
    if key in (
        "enabled",
        "backgroundQueue",
        "requireForeground",
        "requireTitleMatch",
        "strictDraftCheck",
        "skipSubagents",
        "notifyOnSkip",
        "desktopToast",
        "deduplicateWithCompactGuard",
        "headlessHandoffFallback",
        "afkAutoFocus",
        "dryRun",
    ):
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
        raise ValueError(f"{key} must be a boolean (true/false)")
    if key == "backgroundWaitSeconds":
        try:
            num = float(raw.strip())
        except (TypeError, ValueError):
            raise ValueError("backgroundWaitSeconds must be an integer between 0 and 86400")
        if not math.isfinite(num) or num != int(num) or num < 0:
            raise ValueError("backgroundWaitSeconds must be an integer between 0 and 86400")
        return max(0, min(86400, int(num)))
    int_ranges = {
        "autoHandoffMaxPerHour": (0, MAX_AUTO_HANDOFF_PER_HOUR),
        "autoHandoffMaxPerDay": (0, MAX_AUTO_HANDOFF_PER_DAY),
        "autoHandoffMinIntervalSeconds": (0, MAX_AUTO_HANDOFF_MIN_INTERVAL),
        "autoHandoffMaxChainDepth": (0, MAX_AUTO_HANDOFF_CHAIN_DEPTH),
        "headlessHandoffMinGenCount": (MIN_HEADLESS_MIN_GEN_COUNT, MAX_HEADLESS_MIN_GEN_COUNT),
        "headlessHandoffStallSeconds": (0, MAX_HEADLESS_STALL_SECONDS),
        "afkIdleSeconds": (MIN_AFK_IDLE_SECONDS, MAX_AFK_IDLE_SECONDS),
    }
    if key in int_ranges:
        lo, hi = int_ranges[key]
        try:
            num = float(raw.strip())
        except (TypeError, ValueError):
            raise ValueError(f"{key} must be an integer between {lo} and {hi}")
        if not math.isfinite(num) or num != int(num) or num < lo or num > hi:
            raise ValueError(f"{key} must be an integer between {lo} and {hi}")
        return int(num)
    if key in (
        "cooldownSeconds",
        "softSkipRetrySeconds",
        "minCallsSinceCompact",
        "maxAutoCompactions",
        "waitForFocusSeconds",
    ):
        try:
            num = float(raw.strip())
        except (TypeError, ValueError):
            raise ValueError(f"{key} must be a non-negative integer")
        if not math.isfinite(num) or num != int(num) or num < 0:
            raise ValueError(f"{key} must be a non-negative integer")
        return int(num)
    if key in ("settleDelaySeconds", "focusPollSeconds", "idleSeconds"):
        val = float(raw)
        if not math.isfinite(val) or val < 0:
            raise ValueError(f"{key} must be a non-negative finite number")
        return val
    if key == "noticeStyle":
        if low not in _VALID_NOTICE_STYLES:
            raise ValueError(f"noticeStyle must be one of: {', '.join(_VALID_NOTICE_STYLES)}")
        return low
    if key == "accountSwitchGuard":
        if low not in _VALID_ACCOUNT_SWITCH_MODES:
            raise ValueError(f"accountSwitchGuard must be one of: {', '.join(_VALID_ACCOUNT_SWITCH_MODES)}")
        return low
    if key == "modelSwitchGuard":
        if low not in _VALID_MODEL_SWITCH_MODES:
            raise ValueError(f"modelSwitchGuard must be one of: {', '.join(_VALID_MODEL_SWITCH_MODES)}")
        return low
    if key == "thresholdsByModel":
        try:
            parsed = json.loads(raw)
        except Exception as exc:
            raise ValueError(f"thresholdsByModel must be valid JSON ({exc})")
        return _coerce_cli_model_overrides(parsed)
    if key == "language":
        if low not in _VALID_LANGUAGES:
            raise ValueError(f"language must be one of: {', '.join(_VALID_LANGUAGES)}")
        return low
    if key == "commandText":
        if not raw.strip():
            raise ValueError("commandText must be a non-empty string")
        if len(raw) > 128:
            raise ValueError("commandText must be at most 128 characters")
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
            raise ValueError("commandText must not contain control characters")
        return raw
    if raw.strip().isdigit():
        return int(raw.strip())
    return raw.strip()


def _extract_cwd_arg(argv: List[str]) -> Optional[Path]:
    for i, arg in enumerate(argv):
        if arg == "--cwd" and i + 1 < len(argv):
            val = argv[i + 1].strip()
            if val:
                return Path(val)
        elif arg.startswith("--cwd="):
            val = arg.split("=", 1)[1].strip()
            if val:
                return Path(val)
    return None


def run_cli_config(
    argv: List[str],
    user_cfg_file: Optional[Path] = None,
    app_data_dir: Optional[Path] = None,
) -> int:
    ufile = user_cfg_file if user_cfg_file is not None else user_config_path()
    ws_dir = _extract_cwd_arg(argv)

    reset_handoff_target: Optional[str] = None
    for i, arg in enumerate(argv):
        if arg == "--reset-handoff":
            if i + 1 < len(argv) and not argv[i + 1].startswith("--"):
                reset_handoff_target = argv[i + 1].strip()
            else:
                reset_handoff_target = ""
            break
        if arg.startswith("--reset-handoff="):
            reset_handoff_target = arg.split("=", 1)[1].strip()
            break
    if reset_handoff_target is not None:
        if not reset_handoff_target:
            _write_cli_json(
                {"status": "not_found", "matched": [], "reason": "invalid_argument"}
            )
            return 1
        resolved_app_dir = (
            app_data_dir if app_data_dir is not None else resolve_app_data_dir({})
        )
        result = reset_handoff_latch(resolved_app_dir, reset_handoff_target)
        _write_cli_json(result)
        return 0 if result.get("status") == "reset" else 1

    if "--doctor" in argv:
        report = run_doctor(workspace_dir=ws_dir, user_cfg_file=ufile)
        _write_cli_json(report)
        return 0

    if "--reset" in argv:
        try:
            with _locked_file(ufile):
                if ufile.is_file():
                    _unlink_with_retry(ufile)
        except Exception as exc:
            print(f"Failed to reset config file '{ufile}': {exc}", file=sys.stderr)
            return 1
        _write_cli_json(
            {
                "status": "reset",
                "userConfigPath": str(ufile),
                "effective": load_config(workspace_dir=ws_dir, user_cfg_file=ufile),
            }
        )
        return 0

    if "--set" in argv:
        i = 0
        updated: Dict[str, Any] = {}
        while i < len(argv):
            if argv[i] == "--set" and i + 1 < len(argv):
                pair = argv[i + 1]
                if "=" not in pair:
                    print(f"Invalid --set argument (expected key=value): {pair}", file=sys.stderr)
                    return 2
                k, v = pair.split("=", 1)
                k = _LEGACY_KEY_MAP.get(k.strip(), k.strip())
                if k not in DEFAULT_CONFIG:
                    print(f"Unknown config key '{k}'. Valid keys: {', '.join(DEFAULT_CONFIG.keys())}", file=sys.stderr)
                    return 2
                try:
                    coerced = _coerce_cli_value(k, v)
                except Exception as exc:
                    print(f"Invalid value for '{k}': {exc}", file=sys.stderr)
                    return 2
                updated[k] = coerced
                i += 2
            elif argv[i] == "--cwd" and i + 1 < len(argv):
                i += 2
            elif argv[i] == "--set":
                print("Missing key=value argument after --set", file=sys.stderr)
                return 2
            else:
                i += 1
        try:
            with _locked_file(ufile):
                existing: Dict[str, Any] = {}
                if ufile.is_file():
                    status, data = _read_json_dict_with_status(ufile)
                    if status == "io_error":
                        raise OSError(f"Transient read error for config file '{ufile}'")
                    if status == "ok" and isinstance(data, dict):
                        existing = data
                for legacy_key, canonical_key in _LEGACY_KEY_MAP.items():
                    if canonical_key in updated:
                        existing.pop(legacy_key, None)
                for k, val in updated.items():
                    existing[k] = val
                _atomic_write_json(ufile, existing, raise_on_error=True)
        except Exception as exc:
            print(f"Failed to write config file '{ufile}': {exc}", file=sys.stderr)
            return 1
        _write_cli_json(
            {
                "status": "updated",
                "userConfigPath": str(ufile),
                "updated": updated,
                "effective": load_config(workspace_dir=ws_dir, user_cfg_file=ufile),
            }
        )
        return 0

    if "--show" in argv:
        cfg = load_config(workspace_dir=ws_dir, user_cfg_file=ufile)
        preview_512k = {
            k: format_threshold_label(cfg[k], parse_threshold(cfg[k], 512_000), 512_000)
            for k in (
                "trigger",
                "resetBelow",
                "accountSwitchThreshold",
                "modelSwitchThreshold",
                "idleColdReadThreshold",
                "headlessHandoffThreshold",
            )
        }
        preview_200k = {
            k: format_threshold_label(cfg[k], parse_threshold(cfg[k], 200_000), 200_000)
            for k in (
                "trigger",
                "resetBelow",
                "accountSwitchThreshold",
                "modelSwitchThreshold",
                "idleColdReadThreshold",
                "headlessHandoffThreshold",
            )
        }
        _write_cli_json(
            {
                "version": VERSION,
                "userConfigPath": str(ufile),
                "userConfigExists": ufile.is_file(),
                "effective": cfg,
                "resolvedOn512k": preview_512k,
                "resolvedOn200k": preview_200k,
            }
        )
        return 0

    return -1


def main() -> int:
    if len(sys.argv) > 1 and any(
        a in ("--show", "--set", "--reset", "--doctor", "--reset-handoff")
        or a.startswith("--reset-handoff=")
        for a in sys.argv[1:]
    ):
        return run_cli_config(sys.argv[1:])
    mode = sys.argv[1].strip().lower() if len(sys.argv) > 1 else "stop"
    try:
        raw = _read_stdin_utf8()
        payload = json.loads(raw) if raw and raw.strip() else {}
        if mode == "pre":
            result = evaluate_pre_hook(payload)
        else:
            result = evaluate_stop_hook(payload)
        _write_hook_stdout_json(result)
    except Exception:
        fallback = {"decision": "allow"} if mode != "pre" else {}
        _write_hook_stdout_json(fallback)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
