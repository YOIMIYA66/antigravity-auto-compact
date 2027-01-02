#!/usr/bin/env python3
"""Auto-Compact v1.10.0 visual settings panel MCP App server (stdlib only).

Implements:
- MCP 2025-03-26 stdio JSON-RPC (newline-delimited UTF-8)
- MCP Apps SEP-1865 (`2026-01-26`) UI resource `ui://auto-compact/settings.html`
- Antigravity UI entrypoints (`aux_pane` + `global`) on `open_settings`
- App-only tools hidden from the model via `_meta.ui.visibility: ["app"]`

Reuses config loading, threshold parsing, queue management, toast delivery and
diagnostics from `scripts/auto_compact.py` without duplicating any core logic.
"""

from __future__ import annotations

import json
import math
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import auto_compact as ac  # noqa: E402

SERVER_NAME = "auto-compact-settings"
VERSION = "1.10.0"
PROTOCOL_VERSION = "2025-03-26"
_SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26")
UI_PROTOCOL_VERSION = "2026-01-26"
APP_URI = "ui://auto-compact/settings.html"
APP_MIME = "text/html;profile=mcp-app"

_VALID_LANGUAGES = tuple(
    getattr(ac, "_VALID_LANGUAGES", ("auto", "client", "zh", "en"))
)
_MAX_BG_WAIT = 86400

_BOOL_KEYS = frozenset({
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
})
_INT_KEYS = frozenset({
    "cooldownSeconds",
    "softSkipRetrySeconds",
    "minCallsSinceCompact",
    "maxAutoCompactions",
    "waitForFocusSeconds",
    "backgroundWaitSeconds",
    "autoHandoffMaxPerHour",
    "autoHandoffMaxPerDay",
    "autoHandoffMinIntervalSeconds",
    "autoHandoffMaxChainDepth",
    "headlessHandoffMinGenCount",
    "headlessHandoffStallSeconds",
    "afkIdleSeconds",
})
_INT_RANGES = {
    "backgroundWaitSeconds": (0, _MAX_BG_WAIT),
    "autoHandoffMaxPerHour": (0, int(getattr(ac, "MAX_AUTO_HANDOFF_PER_HOUR", 100))),
    "autoHandoffMaxPerDay": (0, int(getattr(ac, "MAX_AUTO_HANDOFF_PER_DAY", 500))),
    "autoHandoffMinIntervalSeconds": (0, int(getattr(ac, "MAX_AUTO_HANDOFF_MIN_INTERVAL", 86400))),
    "autoHandoffMaxChainDepth": (0, int(getattr(ac, "MAX_AUTO_HANDOFF_CHAIN_DEPTH", 20))),
    "headlessHandoffMinGenCount": (
        int(getattr(ac, "MIN_HEADLESS_MIN_GEN_COUNT", 1)),
        int(getattr(ac, "MAX_HEADLESS_MIN_GEN_COUNT", 200)),
    ),
    "headlessHandoffStallSeconds": (0, int(getattr(ac, "MAX_HEADLESS_STALL_SECONDS", 86400))),
    "afkIdleSeconds": (
        int(getattr(ac, "MIN_AFK_IDLE_SECONDS", 15)),
        int(getattr(ac, "MAX_AFK_IDLE_SECONDS", 3600)),
    ),
}
_FLOAT_KEYS = frozenset({
    "settleDelaySeconds",
    "focusPollSeconds",
    "idleSeconds",
})
_THRESHOLD_KEYS = frozenset({
    "trigger",
    "resetBelow",
    "accountSwitchThreshold",
    "modelSwitchThreshold",
    "idleColdReadThreshold",
    "headlessHandoffThreshold",
})
_MAX_IDLE_COLD_READ_MINUTES = 1440
_RESOLVABLE_OVERRIDE_KEYS = tuple(
    getattr(
        ac,
        "_RESOLVABLE_MODEL_OVERRIDE_KEYS",
        ac._MODEL_OVERRIDE_KEYS + (
            "modelSwitchGuard",
            "modelSwitchThreshold",
            "idleColdReadMinutes",
            "idleColdReadMode",
            "idleColdReadThreshold",
        ),
    )
)
_VALID_MODEL_SWITCH_MODES = tuple(
    getattr(ac, "VALID_MODEL_SWITCH_MODES", ("guard", "advise", "off"))
)
_VALID_IDLE_COLD_READ_MODES = tuple(
    getattr(ac, "VALID_IDLE_COLD_READ_MODES", ("advise", "guard", "off"))
)
_VALID_AUTO_HANDOFF_MODES = tuple(
    getattr(ac, "VALID_AUTO_HANDOFF_MODES", ("off", "ask", "auto"))
)
_THRESHOLD_RESOLVE_KEYS = (
    "trigger",
    "resetBelow",
    "accountSwitchThreshold",
    "modelSwitchThreshold",
    "idleColdReadThreshold",
    "headlessHandoffThreshold",
)


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------

def _is_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _validate_bool(key: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{key} must be a boolean")
    return value


def _validate_int(
    key: str,
    value: Any,
    max_value: Optional[int] = None,
    min_value: int = 0,
) -> int:
    if not _is_number(value):
        raise ValueError(f"{key} must be a non-negative number")
    num = float(value)
    if num < 0:
        raise ValueError(f"{key} must be non-negative")
    if num != int(num):
        raise ValueError(f"{key} must be an integer")
    result = int(num)
    if result < min_value:
        raise ValueError(f"{key} must be >= {min_value}")
    if max_value is not None and result > max_value:
        raise ValueError(f"{key} must be <= {max_value}")
    return result


def _validate_float(key: str, value: Any) -> float:
    if not _is_number(value):
        raise ValueError(f"{key} must be a non-negative number")
    num = float(value)
    if num < 0:
        raise ValueError(f"{key} must be non-negative")
    return num


def _validate_idle_minutes(key: str, value: Any) -> int:
    if isinstance(value, str) and value.strip().lower() == "off":
        return 0
    return _validate_int(key, value, max_value=_MAX_IDLE_COLD_READ_MINUTES)


def _validate_threshold(key: str, value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{key} must be a percentage, token count, or 'off'")
    if _is_number(value):
        num = float(value)
        if num == 0:
            return "off"
        if num < 0:
            raise ValueError(f"{key} must be positive or 'off'")
        return int(num) if num == int(num) else num
    if isinstance(value, str):
        text = value.strip()
        low = text.lower()
        if low in ("off", "none", "null", "false", "0"):
            return "off"
        match = ac._THRESH_RE.match(text)
        if not match or float(match.group(1)) <= 0:
            raise ValueError(f"{key} must look like '55%', '280k', '512000', or 'off'")
        unit = (match.group(2) or "").lower()
        if unit == "%" and float(match.group(1)) > 100:
            raise ValueError(f"{key} percentage must be between 0 and 100")
        return text
    raise ValueError(f"{key} must be a percentage, token count, or 'off'")


def _validate_model_overrides(value: Any) -> Dict[str, Optional[Dict[str, Any]]]:
    if not isinstance(value, dict):
        raise ValueError("thresholdsByModel must be an object")
    cleaned: Dict[str, Optional[Dict[str, Any]]] = {}
    seen_lower: Dict[str, str] = {}
    for pattern, override in value.items():
        if not isinstance(pattern, str) or not pattern.strip():
            raise ValueError("thresholdsByModel keys must be non-empty model patterns")
        norm = pattern.strip()
        low = norm.lower()
        if low in seen_lower:
            raise ValueError(
                f"Duplicate model pattern '{norm}' conflicts with '{seen_lower[low]}' (matching is case-insensitive)"
            )
        seen_lower[low] = norm
        if override is None:
            cleaned[norm] = None
            continue
        if not isinstance(override, dict):
            raise ValueError(f"thresholdsByModel['{pattern}'] must be an object")
        clean_override: Dict[str, Any] = {}
        for raw_key, raw_val in override.items():
            key = ac._LEGACY_KEY_MAP.get(str(raw_key), str(raw_key))
            if key not in _RESOLVABLE_OVERRIDE_KEYS:
                raise ValueError(
                    f"thresholdsByModel['{pattern}'] has unknown key '{raw_key}'. "
                    f"Allowed: {', '.join(_RESOLVABLE_OVERRIDE_KEYS)}"
                )
            field_name = f"thresholdsByModel.{norm}.{key}"
            if key in _THRESHOLD_KEYS:
                clean_override[key] = _validate_threshold(field_name, raw_val)
            elif key == "modelSwitchGuard":
                if not isinstance(raw_val, str) or raw_val.strip().lower() not in _VALID_MODEL_SWITCH_MODES:
                    raise ValueError(
                        f"{field_name} must be one of: {', '.join(_VALID_MODEL_SWITCH_MODES)}"
                    )
                clean_override[key] = raw_val.strip().lower()
            elif key == "idleColdReadMinutes":
                clean_override[key] = _validate_idle_minutes(field_name, raw_val)
            elif key == "idleColdReadMode":
                if not isinstance(raw_val, str) or raw_val.strip().lower() not in _VALID_IDLE_COLD_READ_MODES:
                    raise ValueError(
                        f"{field_name} must be one of: {', '.join(_VALID_IDLE_COLD_READ_MODES)}"
                    )
                clean_override[key] = raw_val.strip().lower()
            elif key == "backgroundWaitSeconds":
                clean_override[key] = _validate_int(field_name, raw_val, max_value=_MAX_BG_WAIT)
            else:
                clean_override[key] = _validate_int(field_name, raw_val)
        cleaned[norm] = clean_override
    return cleaned


def _validate_config_value(key: str, value: Any) -> Any:
    if key in _BOOL_KEYS:
        return _validate_bool(key, value)
    if key in _INT_KEYS:
        bounds = _INT_RANGES.get(key)
        if bounds is not None:
            return _validate_int(key, value, max_value=bounds[1], min_value=bounds[0])
        return _validate_int(key, value)
    if key in _FLOAT_KEYS:
        return _validate_float(key, value)
    if key in _THRESHOLD_KEYS:
        return _validate_threshold(key, value)
    if key == "noticeStyle":
        if not isinstance(value, str) or value.strip().lower() not in ac._VALID_NOTICE_STYLES:
            raise ValueError(f"noticeStyle must be one of: {', '.join(ac._VALID_NOTICE_STYLES)}")
        return value.strip().lower()
    if key == "accountSwitchGuard":
        if not isinstance(value, str) or value.strip().lower() not in ac._VALID_ACCOUNT_SWITCH_MODES:
            raise ValueError(f"accountSwitchGuard must be one of: {', '.join(ac._VALID_ACCOUNT_SWITCH_MODES)}")
        return value.strip().lower()
    if key == "modelSwitchGuard":
        if not isinstance(value, str) or value.strip().lower() not in _VALID_MODEL_SWITCH_MODES:
            raise ValueError(f"modelSwitchGuard must be one of: {', '.join(_VALID_MODEL_SWITCH_MODES)}")
        return value.strip().lower()
    if key == "idleColdReadMinutes":
        return _validate_idle_minutes(key, value)
    if key == "idleColdReadMode":
        if not isinstance(value, str) or value.strip().lower() not in _VALID_IDLE_COLD_READ_MODES:
            raise ValueError(f"idleColdReadMode must be one of: {', '.join(_VALID_IDLE_COLD_READ_MODES)}")
        return value.strip().lower()
    if key == "autoHandoffMode":
        if not isinstance(value, str) or value.strip().lower() not in _VALID_AUTO_HANDOFF_MODES:
            raise ValueError(f"autoHandoffMode must be one of: {', '.join(_VALID_AUTO_HANDOFF_MODES)}")
        return value.strip().lower()
    if key == "language":
        if not isinstance(value, str) or value.strip().lower() not in _VALID_LANGUAGES:
            raise ValueError(f"language must be one of: {', '.join(_VALID_LANGUAGES)}")
        return value.strip().lower()
    if key == "commandText":
        if not isinstance(value, str) or not value.strip():
            raise ValueError("commandText must be a non-empty string")
        if len(value) > 128:
            raise ValueError("commandText must be at most 128 characters")
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
            raise ValueError("commandText must not contain control characters")
        return value
    if key == "thresholdsByModel":
        return _validate_model_overrides(value)
    raise ValueError(f"Unknown config key '{key}'")


def _validate_updates(updates: Any) -> Dict[str, Any]:
    if updates is None:
        return {}
    if not isinstance(updates, dict):
        raise ValueError("updates must be an object")
    cleaned: Dict[str, Any] = {}
    for raw_key, raw_val in updates.items():
        key = ac._LEGACY_KEY_MAP.get(str(raw_key), str(raw_key))
        if key not in ac.DEFAULT_CONFIG:
            raise ValueError(
                f"Unknown config key '{raw_key}'. Valid keys: {', '.join(ac.DEFAULT_CONFIG.keys())}"
            )
        cleaned[key] = _validate_config_value(key, raw_val)
    return cleaned


def _validate_remove_keys(remove_keys: Any) -> List[str]:
    if remove_keys is None:
        return []
    if not isinstance(remove_keys, list):
        raise ValueError("removeKeys must be an array of config keys")
    cleaned: List[str] = []
    for raw_key in remove_keys:
        if not isinstance(raw_key, str):
            raise ValueError("removeKeys entries must be strings")
        key = ac._LEGACY_KEY_MAP.get(raw_key.strip(), raw_key.strip())
        if key not in ac.DEFAULT_CONFIG:
            raise ValueError(f"Unknown config key in removeKeys: '{raw_key}'")
        if key not in cleaned:
            cleaned.append(key)
    return cleaned


# ---------------------------------------------------------------------------
# Config file + state snapshot
# ---------------------------------------------------------------------------

def _read_user_config(ufile: Path, strict: bool = False) -> Dict[str, Any]:
    if not ufile.is_file():
        return {}
    try:
        data = json.loads(ufile.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
        if strict:
            raise ValueError(f"User config file '{ufile}' must contain a JSON object; fix or reset it before saving")
        return {}
    except ValueError:
        if strict:
            raise
        return {}
    except Exception as exc:
        if strict:
            raise ValueError(f"User config file '{ufile}' contains invalid JSON ({exc}); fix or reset it before saving") from exc
        return {}


def _workspace_from_args(args: Dict[str, Any]) -> Optional[Path]:
    cwd = args.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        return Path(cwd.strip()).expanduser()
    return None


def _resolve_threshold_map(cfg: Dict[str, Any], cap: int) -> Dict[str, Dict[str, Any]]:
    resolved: Dict[str, Dict[str, Any]] = {}
    for key in _THRESHOLD_RESOLVE_KEYS:
        raw = cfg.get(key)
        tokens = ac.parse_threshold(raw, cap)
        resolved[key] = {
            "raw": raw,
            "tokens": tokens,
            "label": ac.format_threshold_label(raw, tokens, cap),
            "pct": int(round((tokens / cap) * 100.0)) if tokens else None,
        }
    return resolved


def build_idle_cold_read_previews(
    sample_info: Optional[Dict[str, Any]] = None,
    blocked: bool = True,
) -> Dict[str, Dict[str, str]]:
    idle_info = {
        "totalInput": 200_000,
        "ctxCap": 512_000,
        "pct": 39.1,
        "compactionCount": 1,
        "idleMinutes": 25.0,
        "cacheHitPct": 0.0,
    }
    if isinstance(sample_info, dict):
        idle_info.update(sample_info)
    previews: Dict[str, Dict[str, str]] = {"zh": {}, "en": {}}
    for lang in ("zh", "en"):
        for style in ac._VALID_NOTICE_STYLES:
            previews[lang][style] = ac.build_idle_cold_read_notice(
                "high", idle_info, lang, style=style, blocked=blocked
            )
    return previews


def build_account_switch_previews(
    sample_info: Optional[Dict[str, Any]] = None,
    blocked: bool = True,
) -> Dict[str, Dict[str, str]]:
    preview_info = {
        "totalInput": 282_000,
        "ctxCap": 512_000,
        "pct": 55.1,
        "compactionCount": 1,
        "skipReason": "not_foreground",
    }
    if isinstance(sample_info, dict):
        preview_info.update(sample_info)
    previews: Dict[str, Dict[str, str]] = {"zh": {}, "en": {}}
    for lang in ("zh", "en"):
        for style in ac._VALID_NOTICE_STYLES:
            previews[lang][style] = ac._build_account_switch_notice(
                "high", preview_info, lang, style=style, blocked=blocked
            )
    return previews


def build_model_switch_previews(
    sample_info: Optional[Dict[str, Any]] = None,
    blocked: bool = True,
) -> Dict[str, Dict[str, str]]:
    preview_info = {
        "totalInput": 180_000,
        "ctxCap": 512_000,
        "pct": 35.2,
        "compactionCount": 1,
        "fromModel": "Gemini Neon (High)",
        "toModel": "Claude Sonnet 5.5 (Medium)",
    }
    if isinstance(sample_info, dict):
        preview_info.update(sample_info)
    previews: Dict[str, Dict[str, str]] = {"zh": {}, "en": {}}
    for lang in ("zh", "en"):
        for style in ac._VALID_NOTICE_STYLES:
            previews[lang][style] = ac.build_model_switch_notice(
                "high", preview_info, lang, style=style, blocked=blocked
            )
    return previews


def build_handoff_previews(
    max_auto_compactions: Any = None,
    sample_info: Optional[Dict[str, Any]] = None,
) -> Dict[str, Dict[str, str]]:
    default_limit = int(ac.DEFAULT_CONFIG.get("maxAutoCompactions", 4))
    try:
        limit = int(max_auto_compactions)
    except (TypeError, ValueError):
        limit = default_limit
    if limit <= 0:
        limit = default_limit
    handoff_info = {
        "totalInput": 282_000,
        "ctxCap": 512_000,
        "pct": 55.1,
        "compactionCount": limit,
    }
    if isinstance(sample_info, dict):
        handoff_info.update(sample_info)
    previews: Dict[str, Dict[str, str]] = {"zh": {}, "en": {}}
    for lang in ("zh", "en"):
        for style in ac._VALID_NOTICE_STYLES:
            previews[lang][style] = ac._build_pre_notice(
                "handoff_limit", handoff_info, lang, style=style
            )
    return previews


def build_notice_previews(
    sample_info: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    preview_info = {
        "totalInput": 282_000,
        "ctxCap": 512_000,
        "pct": 55.1,
        "compactionCount": 1,
        "skipReason": "not_foreground",
    }
    if isinstance(sample_info, dict):
        preview_info.update(sample_info)
    notice_previews: Dict[str, Any] = {"zh": {}, "en": {}}
    idle_previews = build_idle_cold_read_previews()
    for lang in ("zh", "en"):
        for style in ac._VALID_NOTICE_STYLES:
            notice_previews[lang][style] = ac._build_pre_notice(
                "skip", preview_info, lang, style=style
            )
        notice_previews[lang]["idle_cold_read"] = idle_previews[lang]
    notice_previews["idle_cold_read"] = idle_previews
    return notice_previews


def build_state_snapshot(
    cwd: Optional[Any] = None,
    include_doctor: bool = True,
) -> Dict[str, Any]:
    plugin_root = SCRIPT_DIR.parent
    workspace_dir: Optional[Path] = None
    if isinstance(cwd, Path):
        workspace_dir = cwd
    elif isinstance(cwd, str) and cwd.strip():
        workspace_dir = Path(cwd.strip())

    ufile = ac.user_config_path()
    cfg, sources = ac._load_config_with_sources(
        plugin_root=plugin_root,
        workspace_dir=workspace_dir,
        user_cfg_file=ufile,
    )
    user_config = _read_user_config(ufile)
    lower_layer_model_keys = ac.collect_lower_layer_model_keys(cwd=workspace_dir)

    resolved_512k = _resolve_threshold_map(cfg, 512_000)
    resolved_200k = _resolve_threshold_map(cfg, 200_000)
    resolved_1m = _resolve_threshold_map(cfg, 1_000_000)

    doctor = ac.run_doctor(
        workspace_dir=workspace_dir,
        plugin_root=plugin_root,
        user_cfg_file=ufile,
        live_probe=bool(include_doctor),
        _preloaded=(cfg, sources),
        include_token_savings=bool(include_doctor),
    )
    if "liveProbe" not in doctor:
        doctor["liveProbe"] = doctor.get("liveDesktopProbe")

    default_model_switch_status = {
        "mode": cfg.get("modelSwitchGuard", ac.DEFAULT_CONFIG["modelSwitchGuard"]),
        "threshold": cfg.get("modelSwitchThreshold", ac.DEFAULT_CONFIG["modelSwitchThreshold"]),
        "resolvedOn512k": resolved_512k["modelSwitchThreshold"]["label"],
        "resolvedOn200k": resolved_200k["modelSwitchThreshold"]["label"],
    }
    default_idle_status = {
        "mode": cfg.get("idleColdReadMode", ac.DEFAULT_CONFIG["idleColdReadMode"]),
        "minutes": cfg.get("idleColdReadMinutes", ac.DEFAULT_CONFIG["idleColdReadMinutes"]),
        "threshold": cfg.get("idleColdReadThreshold", ac.DEFAULT_CONFIG["idleColdReadThreshold"]),
        "resolvedOn512k": resolved_512k["idleColdReadThreshold"]["label"],
        "resolvedOn200k": resolved_200k["idleColdReadThreshold"]["label"],
    }
    recent_history = doctor.get("recentHistory")
    if not isinstance(recent_history, list):
        recent_history = []
    history_summary = doctor.get("historySummary")
    if not isinstance(history_summary, dict):
        history_summary = ac.summarize_history(recent_history)
    health_warnings = doctor.get("healthWarnings")
    if not isinstance(health_warnings, list):
        health_warnings = ac.compute_health_warnings(cfg, ctx_cap=512_000)
    model_switch_status = doctor.get("modelSwitchStatus")
    if not isinstance(model_switch_status, dict):
        model_switch_status = default_model_switch_status
    idle_cold_read_status = doctor.get("idleColdReadStatus")
    if not isinstance(idle_cold_read_status, dict):
        idle_cold_read_status = default_idle_status
    default_auto_handoff_status = {
        "mode": cfg.get("autoHandoffMode", ac.DEFAULT_CONFIG["autoHandoffMode"]),
        "maxPerHour": cfg.get("autoHandoffMaxPerHour", ac.DEFAULT_CONFIG["autoHandoffMaxPerHour"]),
        "maxPerDay": cfg.get("autoHandoffMaxPerDay", ac.DEFAULT_CONFIG["autoHandoffMaxPerDay"]),
        "minIntervalSeconds": cfg.get(
            "autoHandoffMinIntervalSeconds",
            ac.DEFAULT_CONFIG["autoHandoffMinIntervalSeconds"],
        ),
        "maxChainDepth": cfg.get(
            "autoHandoffMaxChainDepth",
            ac.DEFAULT_CONFIG["autoHandoffMaxChainDepth"],
        ),
        "headlessFallback": bool(
            cfg.get("headlessHandoffFallback", ac.DEFAULT_CONFIG["headlessHandoffFallback"])
        ),
        "headlessThreshold": cfg.get(
            "headlessHandoffThreshold",
            ac.DEFAULT_CONFIG["headlessHandoffThreshold"],
        ),
        "headlessResolvedOn512k": resolved_512k["headlessHandoffThreshold"]["label"],
        "headlessResolvedOn200k": resolved_200k["headlessHandoffThreshold"]["label"],
        "headlessStallSeconds": cfg.get(
            "headlessHandoffStallSeconds",
            ac.DEFAULT_CONFIG["headlessHandoffStallSeconds"],
        ),
        "headlessMinGenCount": cfg.get(
            "headlessHandoffMinGenCount",
            ac.DEFAULT_CONFIG["headlessHandoffMinGenCount"],
        ),
        "budgetStatus": {},
    }
    auto_handoff_status = doctor.get("autoHandoffStatus")
    if not isinstance(auto_handoff_status, dict):
        auto_handoff_status = default_auto_handoff_status
    afk_auto_focus = doctor.get("afkAutoFocus")
    if not isinstance(afk_auto_focus, bool):
        afk_auto_focus = bool(
            cfg.get("afkAutoFocus", ac.DEFAULT_CONFIG["afkAutoFocus"])
        )
    afk_idle_seconds = doctor.get("afkIdleSeconds")
    if not isinstance(afk_idle_seconds, int) or isinstance(afk_idle_seconds, bool):
        afk_idle_seconds = cfg.get("afkIdleSeconds", ac.DEFAULT_CONFIG["afkIdleSeconds"])
    if include_doctor:
        token_savings_summary = doctor.get("tokenSavingsSummary")
        if not isinstance(token_savings_summary, dict):
            token_savings_summary = None
        cache_miss_attribution = doctor.get("cacheMissAttribution")
        if not isinstance(cache_miss_attribution, dict):
            cache_miss_attribution = None
    else:
        token_savings_summary = None
        cache_miss_attribution = None
    doctor["recentHistory"] = recent_history
    doctor["historySummary"] = history_summary
    doctor["healthWarnings"] = health_warnings
    doctor["modelSwitchStatus"] = model_switch_status
    doctor["idleColdReadStatus"] = idle_cold_read_status
    doctor["autoHandoffStatus"] = auto_handoff_status
    doctor["afkAutoFocus"] = afk_auto_focus
    doctor["afkIdleSeconds"] = afk_idle_seconds

    try:
        queue_path = ac.queue_file_path(Path.home() / ".gemini" / "antigravity")
        raw_queue = ac.load_queue(queue_path)
        bg_status = doctor.get("backgroundQueueStatus") or {}
        queued_items = bg_status.get("queuedConversations") or []
        raw_items = [
            (str(qcid), entry)
            for qcid, entry in raw_queue.items()
            if isinstance(entry, dict)
        ]
        used_qcids = set()
        for item in queued_items:
            prefix = str(item.get("cidPrefix", ""))
            if not prefix:
                continue
            item_title = item.get("title")
            item_enqueued = item.get("enqueuedAt")
            best_qcid = None
            for qcid, entry in raw_items:
                if qcid in used_qcids or qcid[:12] != prefix:
                    continue
                if entry.get("enqueuedAt") == item_enqueued and entry.get("expectedTitle") == item_title:
                    best_qcid = qcid
                    break
                if best_qcid is None:
                    best_qcid = qcid
            if best_qcid is not None:
                used_qcids.add(best_qcid)
                item["conversationId"] = best_qcid
                if not item.get("lastSoftReason"):
                    matched_entry = raw_queue.get(best_qcid)
                    if isinstance(matched_entry, dict):
                        item["lastSoftReason"] = str(matched_entry.get("lastSoftReason") or "")
    except Exception:
        pass

    notice_previews = build_notice_previews()
    idle_cold_read_previews = notice_previews["idle_cold_read"]
    idle_cold_read_advise_previews = build_idle_cold_read_previews(blocked=False)
    account_switch_previews = build_account_switch_previews(blocked=True)
    account_switch_advise_previews = build_account_switch_previews(blocked=False)
    model_switch_previews = build_model_switch_previews(blocked=True)
    model_switch_advise_previews = build_model_switch_previews(blocked=False)
    handoff_previews = build_handoff_previews(
        cfg.get("maxAutoCompactions", ac.DEFAULT_CONFIG.get("maxAutoCompactions", 4))
    )

    return {
        "version": VERSION,
        "cwd": str(workspace_dir) if workspace_dir is not None else None,
        "effectiveConfig": cfg,
        "defaults": dict(ac.DEFAULT_CONFIG),
        "userConfig": user_config,
        "userConfigPath": str(ufile),
        "sources": sources,
        "envOverrides": list(sources.get("envOverrides") or []),
        "resolvedAt512k": resolved_512k,
        "resolvedAt200k": resolved_200k,
        "resolvedAt1M": resolved_1m,
        "validNoticeStyles": list(ac._VALID_NOTICE_STYLES),
        "validLanguages": list(_VALID_LANGUAGES),
        "detectedClientLanguage": ac.detect_antigravity_locale(),
        "validAccountSwitchModes": list(ac._VALID_ACCOUNT_SWITCH_MODES),
        "validModelSwitchModes": list(_VALID_MODEL_SWITCH_MODES),
        "validIdleColdReadModes": list(_VALID_IDLE_COLD_READ_MODES),
        "validAutoHandoffModes": list(_VALID_AUTO_HANDOFF_MODES),
        "modelOverrideKeys": list(_RESOLVABLE_OVERRIDE_KEYS),
        "resolvableModelOverrideKeys": list(_RESOLVABLE_OVERRIDE_KEYS),
        "lowerLayerModelKeys": lower_layer_model_keys,
        "doctor": doctor,
        "modelSwitchStatus": model_switch_status,
        "idleColdReadStatus": idle_cold_read_status,
        "autoHandoffStatus": auto_handoff_status,
        "afkAutoFocus": afk_auto_focus,
        "afkIdleSeconds": afk_idle_seconds,
        "recentHistory": recent_history,
        "historySummary": history_summary,
        "tokenSavingsSummary": token_savings_summary,
        "cacheMissAttribution": cache_miss_attribution,
        "healthWarnings": health_warnings,
        "noticePreviews": notice_previews,
        "idleColdReadPreviews": idle_cold_read_previews,
        "idleColdReadAdvisePreviews": idle_cold_read_advise_previews,
        "accountSwitchPreviews": account_switch_previews,
        "accountSwitchAdvisePreviews": account_switch_advise_previews,
        "modelSwitchPreviews": model_switch_previews,
        "modelSwitchAdvisePreviews": model_switch_advise_previews,
        "handoffPreviews": handoff_previews,
    }


def _snapshot_summary(snap: Dict[str, Any]) -> str:
    cfg = snap.get("effectiveConfig", {})
    resolved = snap.get("resolvedAt512k", {})
    trigger_label = resolved.get("trigger", {}).get("label", cfg.get("trigger"))
    reset_label = resolved.get("resetBelow", {}).get("label", cfg.get("resetBelow"))
    savings_line = ""
    savings_summary = snap.get("tokenSavingsSummary")
    if isinstance(savings_summary, dict):
        lifetime = savings_summary.get("lifetime")
        if isinstance(lifetime, dict):
            lifetime_compactions = ac._coerce_int_value(
                lifetime.get("compactions", 0), 0, min_value=0
            )
            lifetime_net_saved = ac._coerce_int_value(
                lifetime.get("netUncachedEquivSaved", 0),
                0,
                min_value=-(1 << 60),
                max_value=1 << 60,
            )
            savings_line = (
                f" Lifetime token savings: {lifetime_compactions} compactions, "
                f"est. net saved {lifetime_net_saved} uncached-equiv tokens."
            )
    return (
        f"Auto-Compact v{snap.get('version', VERSION)} settings: "
        f"enabled={cfg.get('enabled')}, dryRun={cfg.get('dryRun')}, "
        f"trigger={trigger_label}, resetBelow={reset_label}, "
        f"noticeStyle={cfg.get('noticeStyle')}, desktopToast={cfg.get('desktopToast')}, "
        f"accountSwitchGuard={cfg.get('accountSwitchGuard')} ({cfg.get('accountSwitchThreshold')}), "
        f"modelSwitchGuard={cfg.get('modelSwitchGuard')} ({cfg.get('modelSwitchThreshold')}), "
        f"idleColdRead={cfg.get('idleColdReadMode')} ({cfg.get('idleColdReadMinutes')}m, {cfg.get('idleColdReadThreshold')}), "
        f"autoHandoff={cfg.get('autoHandoffMode')} "
        f"(headless={cfg.get('headlessHandoffFallback')}@{cfg.get('headlessHandoffThreshold')}, "
        f"budget={cfg.get('autoHandoffMaxPerHour')}/h,{cfg.get('autoHandoffMaxPerDay')}/d, "
        f"depth<={cfg.get('autoHandoffMaxChainDepth')}), "
        f"afkAutoFocus={cfg.get('afkAutoFocus')} ({cfg.get('afkIdleSeconds')}s), "
        f"backgroundQueue={cfg.get('backgroundQueue')} "
        f"(wait={cfg.get('backgroundWaitSeconds')}s)."
        f"{savings_line}"
    )


# ---------------------------------------------------------------------------
# Tool definitions
# ---------------------------------------------------------------------------

APP_ONLY_META = {"ui": {"visibility": ["app"]}}


def _tool_def(
    name: str,
    title: str,
    description: str,
    input_schema: Dict[str, Any],
    meta: Dict[str, Any],
) -> Dict[str, Any]:
    return {
        "name": name,
        "title": title,
        "description": description,
        "inputSchema": input_schema,
        "_meta": meta,
    }


_CWD_PROP = {
    "type": "string",
    "description": "Optional workspace directory path for reading workspace-level overrides.",
}

OPEN_SETTINGS_TOOL = _tool_def(
    "open_settings",
    "Auto-Compact Settings",
    f"Open the Auto-Compact v{VERSION} visual settings panel (master switch, live notice style preview, desktop toast test, background queue, thresholds, 5 safety gates, opt-in auto-handoff & headless fallback, AFK auto-focus, per-model overrides, and --doctor diagnostics).",
    {
        "type": "object",
        "properties": {"cwd": _CWD_PROP},
        "additionalProperties": False,
    },
    {
        "ui": {"resourceUri": APP_URI},
        "com.google.antigravity/ui": {
            "entrypoints": [
                {
                    "type": "aux_pane",
                    "title": "Auto-Compact Settings",
                    "tabKey": "resourceUri",
                    "hideFloatingComposer": True,
                },
                {"type": "global", "title": "Auto-Compact Settings"},
            ]
        },
    },
)

GET_SETTINGS_TOOL = _tool_def(
    "get_settings",
    "Get Auto-Compact Settings",
    "Return a fresh full Auto-Compact state snapshot (effective config, defaults, user config, sources, resolved thresholds, doctor diagnostics, and notice previews).",
    {
        "type": "object",
        "properties": {
            "includeDoctor": {
                "type": "boolean",
                "description": "When false, skip the slow live desktop probe for fast passive refreshes (default true).",
            },
            "cwd": _CWD_PROP,
        },
        "additionalProperties": False,
    },
    APP_ONLY_META,
)

SAVE_SETTINGS_TOOL = _tool_def(
    "save_settings",
    "Save Auto-Compact Settings",
    "Validate and atomically persist updated Auto-Compact keys into the user config file.",
    {
        "type": "object",
        "properties": {
            "updates": {
                "type": "object",
                "description": "Top-level config keys from DEFAULT_CONFIG to persist.",
            },
            "thresholdsByModel": {
                "type": "object",
                "description": "Complete per-model override map (model pattern -> override keys).",
            },
            "removeKeys": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Top-level keys to remove from the user config file.",
            },
            "includeDoctor": {
                "type": "boolean",
                "description": "When false, skip the slow live desktop probe and return fast save confirmation.",
            },
            "cwd": _CWD_PROP,
        },
        "additionalProperties": False,
    },
    APP_ONLY_META,
)

RESET_SETTINGS_TOOL = _tool_def(
    "reset_settings",
    "Reset Auto-Compact Settings",
    "Delete the user persistent config file so Auto-Compact returns to bundled defaults.",
    {
        "type": "object",
        "properties": {"cwd": _CWD_PROP},
        "additionalProperties": False,
    },
    APP_ONLY_META,
)

TEST_TOAST_TOOL = _tool_def(
    "test_toast",
    "Send Auto-Compact Test Toast",
    "Send a live preview desktop toast respecting the configured language (zh or en).",
    {
        "type": "object",
        "properties": {
            "language": {
                "type": "string",
                "enum": list(_VALID_LANGUAGES),
                "description": "Optional language override for the preview toast.",
            },
            "locale": {
                "type": "string",
                "description": "Optional UI locale hint (e.g. zh-CN) used when language resolves to auto or client.",
            },
            "cwd": _CWD_PROP,
        },
        "additionalProperties": False,
    },
    APP_ONLY_META,
)

MANAGE_QUEUE_TOOL = _tool_def(
    "manage_queue",
    "Manage Auto-Compact Queue",
    "Manage the persistent background queue: remove one conversation or clear all queued conversations.",
    {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["remove", "clear"]},
            "conversationId": {"type": "string"},
            "includeDoctor": {
                "type": "boolean",
                "description": "When false, skip the slow live desktop probe for faster queue updates.",
            },
            "cwd": _CWD_PROP,
        },
        "required": ["action"],
        "additionalProperties": False,
    },
    APP_ONLY_META,
)

RESET_HANDOFF_LATCH_TOOL = _tool_def(
    "reset_handoff_latch",
    "Reset Auto-Compact Handoff Latch",
    "Clear persisted auto-handoff/handoff-limit latch flags (and pending handoff claim files) for one conversation so auto-handoff can arm again.",
    {
        "type": "object",
        "properties": {
            "conversationId": {
                "type": "string",
                "description": "Full conversation ID or unique ID prefix (e.g. the 12-char cidPrefix).",
            },
            "cwd": _CWD_PROP,
        },
        "required": ["conversationId"],
        "additionalProperties": False,
    },
    APP_ONLY_META,
)

TOOLS = [
    OPEN_SETTINGS_TOOL,
    GET_SETTINGS_TOOL,
    SAVE_SETTINGS_TOOL,
    RESET_SETTINGS_TOOL,
    TEST_TOAST_TOOL,
    MANAGE_QUEUE_TOOL,
    RESET_HANDOFF_LATCH_TOOL,
]

RESOURCE_DEF = {
    "uri": APP_URI,
    "name": "Auto-Compact Settings UI",
    "description": f"Interactive visual settings panel for Auto-Compact v{VERSION}.",
    "mimeType": APP_MIME,
    "_meta": {"ui": {"prefersBorder": False}},
}


# ---------------------------------------------------------------------------
# Tool handlers
# ---------------------------------------------------------------------------

def _tool_result(text: str, structured: Dict[str, Any], is_error: bool = False) -> Dict[str, Any]:
    result: Dict[str, Any] = {
        "content": [{"type": "text", "text": text}],
        "structuredContent": structured,
    }
    if is_error:
        result["isError"] = True
    return result


def _tool_error(message: str) -> Dict[str, Any]:
    return _tool_result(f"Error: {message}", {"ok": False, "error": message}, is_error=True)


def _validate_include_doctor(args: Dict[str, Any]) -> bool:
    raw = args.get("includeDoctor", True)
    if not isinstance(raw, bool):
        raise ValueError("includeDoctor must be a boolean")
    return raw


def _handle_save_settings(args: Dict[str, Any]) -> Dict[str, Any]:
    workspace_dir = _workspace_from_args(args)
    include_doctor = _validate_include_doctor(args)
    updates = _validate_updates(args.get("updates", {}))
    if args.get("thresholdsByModel") is not None:
        updates["thresholdsByModel"] = _validate_model_overrides(args["thresholdsByModel"])
    remove_keys = _validate_remove_keys(args.get("removeKeys"))

    ufile = ac.user_config_path()
    with ac._locked_file(ufile):
        existing = _read_user_config(ufile, strict=True)
        affected_keys = set(remove_keys) | set(updates.keys())
        for legacy_key, canonical_key in ac._LEGACY_KEY_MAP.items():
            if canonical_key in affected_keys:
                existing.pop(legacy_key, None)
        for key in remove_keys:
            existing.pop(key, None)
        for key, value in updates.items():
            existing[key] = value
        ac._atomic_write_json(ufile, existing, raise_on_error=True)

    updated_keys = list(updates.keys())
    snapshot = build_state_snapshot(workspace_dir, include_doctor=include_doctor)
    text = (
        f"Saved Auto-Compact settings: {len(updated_keys)} updated "
        f"({', '.join(updated_keys) if updated_keys else 'none'}), "
        f"{len(remove_keys)} removed "
        f"({', '.join(remove_keys) if remove_keys else 'none'})."
    )
    return _tool_result(
        text,
        {
            "ok": True,
            "updatedKeys": updated_keys,
            "removedKeys": remove_keys,
            "state": snapshot,
        },
    )


def _handle_reset_settings(args: Dict[str, Any]) -> Dict[str, Any]:
    workspace_dir = _workspace_from_args(args)
    ufile = ac.user_config_path()
    with ac._locked_file(ufile):
        existed = ufile.is_file()
        if existed:
            ac._unlink_with_retry(ufile)
    snapshot = build_state_snapshot(workspace_dir)
    return _tool_result(
        "Reset Auto-Compact user settings to bundled defaults."
        if existed
        else "No user settings file existed; already at bundled defaults.",
        {
            "ok": True,
            "removedUserConfig": existed,
            "state": snapshot,
        },
    )


def _resolve_toast_language(cfg: Dict[str, Any], args: Dict[str, Any]) -> str:
    explicit = args.get("language")
    if explicit is not None:
        lang_cfg = str(explicit).strip().lower()
        if lang_cfg not in _VALID_LANGUAGES:
            raise ValueError(f"language must be one of: {', '.join(_VALID_LANGUAGES)}")
    else:
        raw_cfg = str(cfg.get("language", "auto")).strip().lower()
        lang_cfg = raw_cfg if raw_cfg in _VALID_LANGUAGES else "auto"
    if lang_cfg == "zh":
        return "zh"
    if lang_cfg == "en":
        return "en"

    explicit_locale = args.get("locale")
    explicit_norm: Optional[str] = None
    if isinstance(explicit_locale, str) and explicit_locale.strip():
        explicit_norm = ac._normalize_client_locale(explicit_locale)

    if lang_cfg == "client":
        client_loc = ac.detect_antigravity_locale()
        if client_loc in ("zh", "en"):
            return client_loc
        if explicit_norm in ("zh", "en"):
            return explicit_norm
        os_loc = ac._detect_os_locale()
        return os_loc if os_loc in ("zh", "en") else "en"

    if explicit_norm in ("zh", "en"):
        return explicit_norm
    client_loc = ac.detect_antigravity_locale()
    if client_loc in ("zh", "en"):
        return client_loc
    os_loc = ac._detect_os_locale()
    return os_loc if os_loc in ("zh", "en") else "en"


def _handle_test_toast(args: Dict[str, Any]) -> Dict[str, Any]:
    workspace_dir = _workspace_from_args(args)
    cfg = ac.load_config(workspace_dir=workspace_dir)
    lang = _resolve_toast_language(cfg, args)
    trigger_label = ac.format_threshold_label(
        cfg.get("trigger"), ac.parse_threshold(cfg.get("trigger"), 512_000), 512_000
    )
    if lang == "zh":
        title = "Auto-Compact · 测试通知"
        body = f"桌面通知工作正常 · 触发阈值 {trigger_label}"
    else:
        title = "Auto-Compact · Test Toast"
        body = f"Desktop notifications are working · trigger {trigger_label}"
    locale_arg = args.get("locale")
    if isinstance(locale_arg, str) and locale_arg.strip():
        sent = bool(ac.send_desktop_toast(title, body, locale=locale_arg.strip()))
    else:
        sent = bool(ac.send_desktop_toast(title, body))
    return _tool_result(
        f"Desktop toast {'sent' if sent else 'not sent'} ({lang}): {title} — {body}",
        {"ok": True, "sent": sent, "title": title, "body": body, "language": lang},
    )


def _handle_manage_queue(args: Dict[str, Any]) -> Dict[str, Any]:
    workspace_dir = _workspace_from_args(args)
    include_doctor = _validate_include_doctor(args)
    action = args.get("action")
    qpath = ac.queue_file_path(Path.home() / ".gemini" / "antigravity")
    if action == "remove":
        cid = args.get("conversationId")
        if not isinstance(cid, str) or not cid.strip():
            raise ValueError("conversationId is required for action 'remove'")
        removed = 1 if ac.remove_from_queue(qpath, cid.strip()) else 0
    elif action == "clear":
        removed = ac.clear_queue(qpath)
    else:
        raise ValueError("action must be 'remove' or 'clear'")

    snapshot = build_state_snapshot(workspace_dir, include_doctor=include_doctor)
    return _tool_result(
        f"Background queue {action}: removed {removed} conversation(s).",
        {"ok": True, "removedCount": removed, "state": snapshot},
    )


def _handle_reset_handoff_latch(args: Dict[str, Any]) -> Dict[str, Any]:
    cid = args.get("conversationId")
    if not isinstance(cid, str) or not cid.strip():
        raise ValueError("conversationId is required for reset_handoff_latch")
    app_data_dir = Path.home() / ".gemini" / "antigravity"
    result = ac.reset_handoff_latch(app_data_dir, cid.strip())
    status = str(result.get("status") or "not_found")
    matched = result.get("matched") or []
    if status == "reset":
        text = f"Reset auto-handoff latch for {len(matched)} conversation(s): {', '.join(matched)}."
    else:
        text = f"No persisted auto-handoff latch found for conversation '{cid.strip()}'."
    return _tool_result(
        text,
        {
            "ok": True,
            "status": status,
            "matched": matched,
            "stateFiles": result.get("stateFiles") or [],
            "removedClaims": result.get("removedClaims") or [],
            "clearedKeys": result.get("clearedKeys") or [],
        },
    )


def _dispatch_tool(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    try:
        if name == "open_settings":
            snap = build_state_snapshot(_workspace_from_args(args))
            return _tool_result(_snapshot_summary(snap), snap)
        if name == "get_settings":
            workspace_dir = _workspace_from_args(args)
            include_doctor = _validate_include_doctor(args)
            snap = build_state_snapshot(workspace_dir, include_doctor=include_doctor)
            return _tool_result(_snapshot_summary(snap), snap)
        if name == "save_settings":
            return _handle_save_settings(args)
        if name == "reset_settings":
            return _handle_reset_settings(args)
        if name == "test_toast":
            return _handle_test_toast(args)
        if name == "manage_queue":
            return _handle_manage_queue(args)
        if name == "reset_handoff_latch":
            return _handle_reset_handoff_latch(args)
        return _tool_error(f"Unknown tool: {name}")
    except Exception as exc:
        return _tool_error(str(exc))


# ---------------------------------------------------------------------------
# UI resource loading + JSON-RPC dispatch
# ---------------------------------------------------------------------------

def _load_ui_html() -> str:
    candidates: List[Path] = []
    env_html = os.environ.get("AUTO_COMPACT_UI_HTML")
    if env_html and env_html.strip():
        candidates.append(Path(env_html.strip()).expanduser())
    env_root = os.environ.get("PLUGIN_ROOT")
    if env_root and env_root.strip():
        candidates.append(Path(env_root.strip()).expanduser() / "assets" / "settings-ui.html")
    candidates.append(SCRIPT_DIR.parent / "assets" / "settings-ui.html")
    for path in candidates:
        try:
            if path.is_file():
                return path.read_text(encoding="utf-8")
        except Exception:
            continue
    raise FileNotFoundError("Auto-Compact Settings UI asset not found")


def _ok_response(req_id: Any, result: Dict[str, Any]) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _error_response(req_id: Any, code: int, message: str) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def handle_request(msg: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(msg, dict):
        return _error_response(None, -32600, "Invalid Request")
    if "id" not in msg or msg.get("id") is None:
        return None
    req_id = msg.get("id")
    method = msg.get("method")
    params = msg.get("params")
    if params is None:
        params = {}
    if not isinstance(method, str):
        return _error_response(req_id, -32600, "Invalid Request: missing method")

    try:
        if method == "initialize":
            pv = params.get("protocolVersion") if isinstance(params, dict) else None
            if isinstance(pv, str):
                pv = pv.strip()
            if not isinstance(pv, str) or pv not in _SUPPORTED_PROTOCOL_VERSIONS:
                pv = PROTOCOL_VERSION
            return _ok_response(
                req_id,
                {
                    "protocolVersion": pv,
                    "capabilities": {"tools": {}, "resources": {}},
                    "serverInfo": {"name": SERVER_NAME, "version": VERSION},
                },
            )
        if method == "ping":
            return _ok_response(req_id, {})
        if method == "tools/list":
            return _ok_response(req_id, {"tools": TOOLS})
        if method == "tools/call":
            if not isinstance(params, dict):
                return _error_response(req_id, -32602, "Invalid params")
            name = params.get("name")
            args = params.get("arguments")
            if args is None:
                args = {}
            if not isinstance(args, dict):
                return _error_response(req_id, -32602, "arguments must be an object")
            known = {tool["name"] for tool in TOOLS}
            if name not in known:
                return _error_response(req_id, -32602, f"Unknown tool: {name}")
            return _ok_response(req_id, _dispatch_tool(str(name), args))
        if method == "resources/list":
            return _ok_response(req_id, {"resources": [RESOURCE_DEF]})
        if method == "resources/templates/list":
            return _ok_response(req_id, {"resourceTemplates": []})
        if method == "resources/read":
            if not isinstance(params, dict):
                return _error_response(req_id, -32602, "Invalid params")
            uri = params.get("uri")
            if uri != APP_URI:
                return _error_response(req_id, -32002, f"Unknown resource: {uri}")
            try:
                html = _load_ui_html()
            except FileNotFoundError as exc:
                return _error_response(req_id, -32002, str(exc))
            return _ok_response(
                req_id,
                {
                    "contents": [
                        {
                            "uri": APP_URI,
                            "mimeType": APP_MIME,
                            "text": html,
                            "_meta": {"ui": {"prefersBorder": False}},
                        }
                    ]
                },
            )
        return _error_response(req_id, -32601, f"Method not found: {method}")
    except Exception as exc:
        return _error_response(req_id, -32603, f"Internal error: {exc}")


def _write_response(stdout: Any, response: Dict[str, Any]) -> None:
    payload = (json.dumps(response, ensure_ascii=False) + "\n").encode("utf-8")
    stdout.write(payload)
    stdout.flush()


def main() -> int:
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    for raw_line in stdin:
        line = raw_line.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception as exc:
            _write_response(stdout, _error_response(None, -32700, f"Parse error: {exc}"))
            continue
        try:
            response = handle_request(msg)
        except Exception as exc:
            sys.stderr.write(f"[settings_mcp] internal error: {exc}\n")
            sys.stderr.flush()
            req_id = msg.get("id") if isinstance(msg, dict) else None
            response = _error_response(req_id, -32603, f"Internal error: {exc}")
        if response is not None:
            _write_response(stdout, response)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
