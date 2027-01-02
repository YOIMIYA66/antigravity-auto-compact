#!/usr/bin/env python3
"""Detached 5-gate safe trigger worker & shared background queue watcher for Antigravity Auto-Compact v1.5.0.

Runs after a Stop hook returns `{"decision": "allow"}` so the Antigravity Desktop
UI settles into Idle. Supports two modes:
  - Shared background queue mode (`--watch-queue`, default): a single lightweight
    singleton watcher monitors a persistent multi-conversation queue for up to
    `backgroundWaitSeconds` (default 1800s), pruning expired or DB-changed items
    and compacting any queued conversation cleanly the instant the user switches
    back to that tab and pauses `idleSeconds`.
  - Single-job wait-for-focus mode (`--job-json`, when `backgroundQueue=false`):
    polls up to `waitForFocusSeconds` guarded by an atomic per-conversation lockfile.

All triggers verify all 5 safety gates:
  1. Live DB re-check (no new turn started and no compaction already happened)
  2. Foreground window process == Antigravity (never steals focus)
  3. Foreground window title matches expected conversation title (never compacts wrong tab)
  4. User idle >= idleSeconds & zero modifier keys or mouse buttons pressed
  5. Composer verified empty with full clipboard preservation (never overwrites drafts
     and never touches non-text clipboard items such as images or files)

Uses Win32 SendInput with KEYEVENTF_UNICODE on Windows so Chinese/CJK IMEs
never mangle `/compact`, and full 5-gate AppleScript/ioreg/pbpaste on macOS.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import auto_compact as ac  # noqa: E402


SOFT_GATE_REASONS = frozenset({
    "not_foreground",
    "different_tab",
    "user_active",
    "modifier_held",
    "draft_present",
    "clipboard_non_text",
    "gate_error",
})

_HID_IDLE_RE = re.compile(r'"HIDIdleTime"\s*=\s*(\d+)')
_MAC_NON_TEXT_HARD_RE = re.compile(
    r"(?:«class\s*(?:pngf|jpeg|tiff|furl|pdf\s*|bmpf|gif\s*|jp2\s*|icns)»"
    r"|\b(?:tiff|pngf|jpeg|furl|pdf|pict|picture|file|image)\b)",
    re.IGNORECASE,
)
_MAC_PLAIN_TEXT_RE = re.compile(
    r"(?:«class\s*(?:utf8|ut16)»|\b(?:unicode text|string|utf8|ut16)\b)",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Pure title-matching & macOS parsing helpers (unit-tested on all OSes)
# ---------------------------------------------------------------------------

_TRUNC_ANTIGRAVITY_SUFFIX_RE = ac._TRUNC_ANTIGRAVITY_SUFFIX_RE
_CJK_WEIGHT_RE = ac._CJK_WEIGHT_RE
_norm_title = ac._norm_title
_has_truncation_ellipsis = ac._has_truncation_ellipsis
_weighted_title_len = ac._weighted_title_len
titles_match = ac.titles_match

_WIN_NON_TEXT_CLIPBOARD_FORMATS = frozenset({2, 6, 8, 12, 14, 15, 17})
_SLASH_COMMAND_RE = re.compile(r"^(/[A-Za-z0-9_-]+)(?:\s+(.*))?$")


def split_slash_command(cmd_text: str) -> Tuple[Optional[str], str]:
    """Split a leading slash command from trailing args; non-slash text returns (None, text)."""
    stripped = str(cmd_text or "").strip()
    m = _SLASH_COMMAND_RE.match(stripped)
    if not m:
        return None, cmd_text
    return m.group(1), (m.group(2) or "").strip()


def parse_ioreg_idle_seconds(stdout: str) -> Optional[float]:
    """Parse macOS `ioreg -c IOHIDSystem` output and return idle time in seconds."""
    if not stdout:
        return None
    m = _HID_IDLE_RE.search(stdout)
    if not m:
        return None
    try:
        return int(m.group(1)) / 1e9
    except (TypeError, ValueError):
        return None


def classify_mac_clipboard_info(info_output: str) -> str:
    """Classify `osascript -e 'clipboard info'` output as 'empty', 'text', or 'non_text'."""
    text = (info_output or "").strip()
    if not text:
        return "empty"
    if _MAC_NON_TEXT_HARD_RE.search(text):
        return "non_text"
    if _MAC_PLAIN_TEXT_RE.search(text):
        return "text"
    return "non_text"


# ---------------------------------------------------------------------------
# Antigravity sendMessageShortcut auto-detection helpers (cross-platform)
# ---------------------------------------------------------------------------

_APP_STORAGE_MAX_BYTES = 2 * 1024 * 1024
_MODENTER_ALIASES = frozenset({
    "modenter",
    "cmdenter",
    "ctrlenter",
    "metaenter",
    "mod+enter",
    "cmd+enter",
    "ctrl+enter",
})


def antigravity_app_storage_path(
    platform_name: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
    home: Optional[Path] = None,
) -> Path:
    """Resolve Antigravity's app_storage.json path for the given platform/environment."""
    plat = sys.platform if platform_name is None else platform_name
    environ = os.environ if env is None else env
    home_dir = Path.home() if home is None else Path(home)
    if plat == "win32":
        appdata = environ.get("APPDATA")
        base = Path(appdata) if appdata else home_dir / "AppData" / "Roaming"
    elif plat == "darwin":
        base = home_dir / "Library" / "Application Support"
    else:
        xdg_config = environ.get("XDG_CONFIG_HOME")
        base = Path(xdg_config) if xdg_config else home_dir / ".config"
    return base / "Antigravity" / "app_storage.json"


def normalize_send_shortcut(value: Any) -> str:
    """Normalize Antigravity's sendMessageShortcut value to 'modEnter' or 'enter'."""
    if not isinstance(value, str):
        return "enter"
    cleaned = value.strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ("'", '"'):
        cleaned = cleaned[1:-1].strip()
    if cleaned.lower() in _MODENTER_ALIASES:
        return "modEnter"
    return "enter"


def detect_antigravity_send_shortcut(storage_path: Optional[Path] = None) -> str:
    """Read Antigravity's app_storage.json and return 'modEnter' or 'enter' (fail-safe)."""
    path = storage_path if storage_path is not None else antigravity_app_storage_path()
    try:
        p = Path(path)
        if not p.is_file():
            return "enter"
        if p.stat().st_size > _APP_STORAGE_MAX_BYTES:
            return "enter"
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return "enter"
    if not isinstance(data, dict):
        return "enter"
    return normalize_send_shortcut(data.get("sendMessageShortcut"))


# ---------------------------------------------------------------------------
# Atomic per-conversation single-worker lockfile
# ---------------------------------------------------------------------------

def acquire_worker_lock(
    lock_path: Path,
    max_age_seconds: float,
    *,
    now_wall: Callable[[], float] = time.time,
    pid_checker: Optional[Callable[[int], bool]] = None,
) -> bool:
    """Atomically acquire per-conversation lockfile, reclaiming stale locks cleanly."""
    checker = pid_checker if pid_checker is not None else ac.is_pid_alive
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"pid": os.getpid(), "startedAt": float(now_wall())}).encode("utf-8")

    for _attempt in range(2):
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                os.write(fd, payload)
            finally:
                os.close(fd)
            return True
        except FileExistsError:
            now_ts = float(now_wall())
            stale = True
            try:
                existing = json.loads(lock_path.read_text(encoding="utf-8"))
                if isinstance(existing, dict):
                    existing_pid = existing.get("pid")
                    started_at = float(existing.get("startedAt", 0.0))
                    age = now_ts - started_at
                    if (
                        isinstance(existing_pid, int)
                        and existing_pid > 0
                        and age < max_age_seconds
                        and checker(existing_pid)
                    ):
                        stale = False
                else:
                    try:
                        stale = (now_ts - lock_path.stat().st_mtime) >= 5.0
                    except OSError:
                        stale = True
            except Exception:
                # Empty/partially-written lockfile right after O_EXCL create: require age >= 5s
                try:
                    stale = (now_ts - lock_path.stat().st_mtime) >= 5.0
                except OSError:
                    stale = True

            if not stale:
                return False

            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                return False
        except OSError:
            return False

    return False


def release_worker_lock(lock_path: Path) -> None:
    try:
        if lock_path.is_file():
            try:
                existing = json.loads(lock_path.read_text(encoding="utf-8"))
                if isinstance(existing, dict) and existing.get("pid") not in (None, os.getpid()):
                    return
            except Exception:
                pass
            lock_path.unlink(missing_ok=True)
    except OSError:
        pass


def refresh_worker_lock(
    lock_path: Path,
    *,
    now_wall: Callable[[], float] = time.time,
) -> None:
    """Refresh lockfile heartbeat timestamp so long-running queue watches stay fresh."""
    try:
        if lock_path.is_file():
            existing = json.loads(lock_path.read_text(encoding="utf-8"))
            if isinstance(existing, dict) and existing.get("pid") not in (None, os.getpid()):
                return
        ac._atomic_write_json(lock_path, {"pid": os.getpid(), "startedAt": float(now_wall())})
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Windows Win32 zero-dependency backend (ctypes only)
# ---------------------------------------------------------------------------

def _job_afk_auto_focus_enabled(job: Dict[str, Any]) -> bool:
    if not isinstance(job, dict):
        return False
    if "afkAutoFocus" in job:
        return bool(job.get("afkAutoFocus"))
    cfg = job.get("cfg")
    if isinstance(cfg, dict):
        return bool(cfg.get("afkAutoFocus", False))
    return False


if sys.platform == "win32":
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002

    INPUT_KEYBOARD = 1
    KEYEVENTF_KEYUP = 0x0002
    KEYEVENTF_UNICODE = 0x0004

    VK_LBUTTON = 0x01
    VK_RBUTTON = 0x02
    VK_RETURN = 0x0D
    VK_SHIFT = 0x10
    VK_CONTROL = 0x11
    VK_MENU = 0x12
    VK_RIGHT = 0x27
    VK_LWIN = 0x5B
    VK_RWIN = 0x5C
    VK_A = 0x41
    VK_C = 0x43
    VK_I = 0x49
    SW_RESTORE = 9

    ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32

    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wintypes.LONG),
            ("dy", wintypes.LONG),
            ("mouseData", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [
            ("uMsg", wintypes.DWORD),
            ("wParamL", wintypes.WORD),
            ("wParamH", wintypes.WORD),
        ]

    class _INPUT_UNION(ctypes.Union):
        _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT), ("hi", HARDWAREINPUT)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", wintypes.DWORD), ("union", _INPUT_UNION)]

    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetLastInputInfo.argtypes = [ctypes.POINTER(LASTINPUTINFO)]
    user32.GetLastInputInfo.restype = wintypes.BOOL
    user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    user32.GetAsyncKeyState.restype = ctypes.c_short
    if hasattr(user32, "MapVirtualKeyW"):
        user32.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
        user32.MapVirtualKeyW.restype = wintypes.UINT
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.EnumClipboardFormats.argtypes = [wintypes.UINT]
    user32.EnumClipboardFormats.restype = wintypes.UINT
    user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
    user32.SendInput.restype = wintypes.UINT
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    user32.AttachThreadInput.restype = wintypes.BOOL
    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.BringWindowToTop.restype = wintypes.BOOL
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL

    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.GetTickCount.argtypes = []
    kernel32.GetTickCount.restype = wintypes.DWORD
    kernel32.GetCurrentThreadId.argtypes = []
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL

    def _win_window_title(hwnd: int) -> str:
        try:
            length = user32.GetWindowTextLengthW(hwnd)
            buf = ctypes.create_unicode_buffer(max(1, length + 2))
            user32.GetWindowTextW(hwnd, buf, length + 1)
            return buf.value
        except Exception:
            return ""

    def _win_process_name_for_hwnd(hwnd: int) -> str:
        try:
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if not pid.value:
                return ""
            hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
            if not hproc:
                return ""
            try:
                pbuf = ctypes.create_unicode_buffer(1024)
                plen = wintypes.DWORD(1024)
                if kernel32.QueryFullProcessImageNameW(hproc, 0, pbuf, ctypes.byref(plen)):
                    return Path(pbuf.value).name.lower()
                return ""
            finally:
                kernel32.CloseHandle(hproc)
        except Exception:
            return ""

    def _win_foreground_info() -> Tuple[int, str, str]:
        hwnd = int(user32.GetForegroundWindow() or 0)
        if not hwnd:
            return 0, "", ""
        return hwnd, _win_process_name_for_hwnd(hwnd), _win_window_title(hwnd)

    def _win_idle_seconds() -> float:
        lii = LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if not user32.GetLastInputInfo(ctypes.byref(lii)):
            return 0.0
        tick = kernel32.GetTickCount()
        elapsed_ms = (tick - lii.dwTime) & 0xFFFFFFFF
        return elapsed_ms / 1000.0

    def _win_any_modifier_held() -> bool:
        for vk in (VK_CONTROL, VK_MENU, VK_SHIFT, VK_LWIN, VK_RWIN, VK_LBUTTON, VK_RBUTTON):
            if user32.GetAsyncKeyState(vk) & 0x8000:
                return True
        return False

    def _win_send_vk(vk: int, key_up: bool = False) -> None:
        flags = KEYEVENTF_KEYUP if key_up else 0
        scan = 0
        try:
            map_vk = getattr(user32, "MapVirtualKeyW", None)
            if map_vk is not None:
                scan = int(map_vk(int(vk), 0) or 0)
        except Exception:
            scan = 0
        inp = INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=KEYBDINPUT(vk, scan, flags, 0, 0)))
        user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))

    def _win_send_combo(mod_vk: int, key_vk: int) -> None:
        _win_send_vk(mod_vk, False)
        time.sleep(0.02)
        _win_send_vk(key_vk, False)
        time.sleep(0.02)
        _win_send_vk(key_vk, True)
        time.sleep(0.02)
        _win_send_vk(mod_vk, True)

    def _win_send_submit(send_shortcut: str) -> None:
        if normalize_send_shortcut(send_shortcut) == "modEnter":
            _win_send_combo(VK_CONTROL, VK_RETURN)
            return
        _win_send_vk(VK_RETURN, False)
        time.sleep(0.03)
        _win_send_vk(VK_RETURN, True)

    def _win_send_unicode_text(text: str) -> None:
        """Send exact Unicode characters via KEYEVENTF_UNICODE (immune to Chinese/CJK IMEs)."""
        import struct

        encoded = str(text).encode("utf-16-le")
        units = struct.unpack(f"<{len(encoded) // 2}H", encoded) if encoded else ()
        for code in units:
            down = INPUT(
                type=INPUT_KEYBOARD,
                union=_INPUT_UNION(ki=KEYBDINPUT(0, code, KEYEVENTF_UNICODE, 0, 0)),
            )
            up = INPUT(
                type=INPUT_KEYBOARD,
                union=_INPUT_UNION(ki=KEYBDINPUT(0, code, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, 0, 0)),
            )
            arr = (INPUT * 2)(down, up)
            user32.SendInput(2, arr, ctypes.sizeof(INPUT))
            time.sleep(0.012)

    def _win_open_clipboard(retries: int = 5, delay: float = 0.015) -> bool:
        for attempt in range(retries):
            if user32.OpenClipboard(0):
                return True
            if attempt + 1 < retries:
                time.sleep(delay)
        return False

    def _win_clipboard_snapshot() -> Tuple[str, Optional[str]]:
        """Inspect clipboard safely. Returns ('empty'|'text'|'non_text'|'busy', text_or_none)."""
        if not _win_open_clipboard():
            return "busy", None
        try:
            fmt = user32.EnumClipboardFormats(0)
            if fmt == 0:
                return "empty", None
            formats: list[int] = []
            while fmt:
                if fmt in _WIN_NON_TEXT_CLIPBOARD_FORMATS:
                    return "non_text", None
                formats.append(fmt)
                nxt = user32.EnumClipboardFormats(fmt)
                if not nxt or nxt in formats:
                    break
                fmt = nxt
            if CF_UNICODETEXT not in formats:
                return "non_text", None
            hdata = user32.GetClipboardData(CF_UNICODETEXT)
            if not hdata:
                return "empty", None
            ptr = kernel32.GlobalLock(hdata)
            if not ptr:
                return "busy", None
            try:
                text = ctypes.wstring_at(ptr)
            finally:
                kernel32.GlobalUnlock(hdata)
            return "text", text
        finally:
            user32.CloseClipboard()

    def _win_clipboard_set_text(
        text: Optional[str],
        *,
        retries: int = 10,
        delay: float = 0.025,
    ) -> bool:
        if not _win_open_clipboard(retries=retries, delay=delay):
            return False
        try:
            user32.EmptyClipboard()
            if text is None:
                return True
            encoded = (text + "\x00").encode("utf-16-le")
            hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(encoded))
            if not hmem:
                return False
            ptr = kernel32.GlobalLock(hmem)
            if not ptr:
                kernel32.GlobalFree(hmem)
                return False
            try:
                ctypes.memmove(ptr, encoded, len(encoded))
            finally:
                kernel32.GlobalUnlock(hmem)
            if not user32.SetClipboardData(CF_UNICODETEXT, hmem):
                kernel32.GlobalFree(hmem)
                return False
            return True
        finally:
            user32.CloseClipboard()

    def _win_check_composer_empty(expected_hwnd: int) -> Tuple[bool, str]:
        """Focus composer via Ctrl+I and non-destructively verify it is empty."""
        kind, saved_text = _win_clipboard_snapshot()
        if kind == "non_text":
            return False, "clipboard_non_text"
        if kind == "busy":
            return False, "user_active"

        sentinel = f"__AGY_AC_SENTINEL_{os.getpid()}_{int(time.time() * 1000)}__"
        if not _win_clipboard_set_text(sentinel):
            return False, "user_active"

        try:
            if int(user32.GetForegroundWindow() or 0) != expected_hwnd:
                return False, "not_foreground"

            # Official Antigravity focus-composer shortcut (Ctrl+I does NOT quote selection)
            _win_send_combo(VK_CONTROL, VK_I)
            time.sleep(0.16)

            if int(user32.GetForegroundWindow() or 0) != expected_hwnd:
                return False, "not_foreground"

            # Select all + Copy; if composer is empty, clipboard remains sentinel
            _win_send_combo(VK_CONTROL, VK_A)
            time.sleep(0.08)
            _win_send_combo(VK_CONTROL, VK_C)
            time.sleep(0.14)

            _ck, current = _win_clipboard_snapshot()
            if _ck == "busy":
                return False, "user_active"
            if _ck == "non_text":
                # Ctrl+A/C copied an image/attachment from the composer: treat as non-empty draft
                _win_send_vk(VK_RIGHT, False)
                _win_send_vk(VK_RIGHT, True)
                return False, "draft_present"
            if current is not None and current != sentinel and current.strip() != "":
                # Deselect cleanly without deleting any draft character
                _win_send_vk(VK_RIGHT, False)
                _win_send_vk(VK_RIGHT, True)
                return False, "draft_present"
            return True, "ok"
        finally:
            _win_clipboard_set_text(saved_text if kind == "text" else None)

    def execute_windows_gates(job: Dict[str, Any]) -> Tuple[bool, str]:
        cfg = job["cfg"]
        hwnd, proc_name, win_title = _win_foreground_info()
        if cfg.get("requireForeground", True):
            if not hwnd or proc_name not in ("antigravity.exe", "antigravity"):
                return False, "not_foreground"

        if cfg.get("requireTitleMatch", True):
            if not titles_match(win_title, job.get("expectedTitle", "")):
                return False, "different_tab"

        if _win_any_modifier_held():
            return False, "modifier_held"

        if _win_idle_seconds() < float(cfg.get("idleSeconds", 2.5)):
            return False, "user_active"

        if cfg.get("dryRun", False):
            return False, "dry_run"

        if cfg.get("strictDraftCheck", True):
            ok, reason = _win_check_composer_empty(hwnd)
            if not ok:
                return False, reason
        else:
            _win_send_combo(VK_CONTROL, VK_I)
            time.sleep(0.16)

        def _win_title_still_matches() -> bool:
            if not cfg.get("requireTitleMatch", True):
                return True
            _cur_hwnd, _cur_proc, cur_title = _win_foreground_info()
            return titles_match(cur_title, job.get("expectedTitle", ""))

        def _win_recheck_gates() -> Optional[str]:
            if _win_any_modifier_held():
                return "modifier_held"
            if int(user32.GetForegroundWindow() or 0) != hwnd:
                return "not_foreground"
            if not _win_title_still_matches():
                return "different_tab"
            return None

        # Final foreground, modifier & title re-check right before typing
        pre_reason = _win_recheck_gates()
        if pre_reason:
            return False, pre_reason

        send_shortcut = detect_antigravity_send_shortcut()
        cmd_text = str(cfg.get("commandText", "/compact"))
        slash_cmd, trailing_args = split_slash_command(cmd_text)

        if slash_cmd is not None:
            # Type only the slash command (no trailing space) so the `/` popup stays open.
            _win_send_unicode_text(slash_cmd)
            time.sleep(0.35)
            reason = _win_recheck_gates()
            if reason:
                return False, reason

            # VK_RETURN #1 accepts the highlighted slash command into a structured chip.
            _win_send_vk(VK_RETURN, False)
            time.sleep(0.03)
            _win_send_vk(VK_RETURN, True)
            time.sleep(0.25)

            if trailing_args:
                reason = _win_recheck_gates()
                if reason:
                    return False, reason
                _win_send_unicode_text(trailing_args)
                time.sleep(0.16)

            reason = _win_recheck_gates()
            if reason:
                return False, reason

            # Submit the composer (Ctrl+Enter when sendMessageShortcut == modEnter).
            _win_send_submit(send_shortcut)
            return True, "triggered"

        _win_send_unicode_text(cmd_text)
        time.sleep(0.16)
        reason = _win_recheck_gates()
        if reason:
            return False, reason
        _win_send_submit(send_shortcut)
        return True, "triggered"

    def _win_enum_antigravity_windows(include_minimized: bool = False) -> List[Tuple[int, str]]:
        """Enumerate visible Antigravity windows (optionally including minimized ones)."""
        results: List[Tuple[int, str]] = []
        try:
            @WNDENUMPROC
            def _cb(hwnd: int, _lparam: int) -> bool:
                try:
                    if not hwnd:
                        return True
                    if not user32.IsWindow(hwnd):
                        return True
                    if not user32.IsWindowVisible(hwnd):
                        return True
                    if not include_minimized and user32.IsIconic(hwnd):
                        return True
                    if _is_antigravity_proc(_win_process_name_for_hwnd(int(hwnd))):
                        results.append((int(hwnd), _win_window_title(int(hwnd))))
                except Exception:
                    pass
                return True

            user32.EnumWindows(_cb, 0)
        except Exception:
            pass
        return results

    def _win_find_matching_antigravity_window(
        expected_title: str, include_minimized: bool = False
    ) -> int:
        for hwnd, title in _win_enum_antigravity_windows(include_minimized=include_minimized):
            if titles_match(title, expected_title):
                return int(hwnd)
        return 0

    def _win_thread_id(hwnd: int) -> int:
        if not hwnd:
            return 0
        try:
            pid = wintypes.DWORD(0)
            return int(user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)) or 0)
        except Exception:
            return 0

    def _win_focus_window(hwnd: int) -> bool:
        if not hwnd:
            return False
        try:
            if user32.SetForegroundWindow(hwnd):
                return True
        except Exception:
            pass
        try:
            cur_tid = int(kernel32.GetCurrentThreadId() or 0)
            fg_hwnd = int(user32.GetForegroundWindow() or 0)
            fg_tid = _win_thread_id(fg_hwnd)
            target_tid = _win_thread_id(hwnd)
            attached: List[int] = []
            for tid in (fg_tid, target_tid):
                if tid and cur_tid and tid != cur_tid and tid not in attached:
                    if user32.AttachThreadInput(cur_tid, tid, True):
                        attached.append(tid)
            try:
                if user32.SetForegroundWindow(hwnd):
                    return True
                try:
                    user32.BringWindowToTop(hwnd)
                except Exception:
                    pass
                return int(user32.GetForegroundWindow() or 0) == int(hwnd)
            finally:
                for tid in attached:
                    try:
                        user32.AttachThreadInput(cur_tid, tid, False)
                    except Exception:
                        pass
        except Exception:
            return False

    def _win_restore_foreground(prev_hwnd: int) -> None:
        if not prev_hwnd:
            return
        try:
            if user32.IsWindow(prev_hwnd):
                user32.SetForegroundWindow(prev_hwnd)
        except Exception:
            pass

    def _win_try_afk_auto_focus(
        job: Dict[str, Any],
        *,
        gate_runner: Optional[Callable[[Dict[str, Any]], Tuple[bool, str]]] = None,
        sleeper: Optional[Callable[[float], None]] = None,
    ) -> Tuple[bool, str]:
        """Briefly focus a matching Antigravity window when AFK, run gates, then restore focus."""
        if not _job_afk_auto_focus_enabled(job):
            return False, "not_foreground"
        job_cfg = job.get("cfg") if isinstance(job.get("cfg"), dict) else {}
        afk_idle_sec = float(
            ac._coerce_int_value(
                job.get("afkIdleSeconds", job_cfg.get("afkIdleSeconds", 45)),
                45,
                min_value=ac.MIN_AFK_IDLE_SECONDS,
                max_value=ac.MAX_AFK_IDLE_SECONDS,
            )
        )
        idle_sec = ac._coerce_float_value(_win_idle_seconds(), 0.0, min_value=0.0)
        if idle_sec < afk_idle_sec:
            return False, "not_foreground"
        if _win_any_modifier_held():
            return False, "not_foreground"
        prev_hwnd, prev_proc, _prev_title = _win_foreground_info()
        prev_hwnd = int(prev_hwnd or 0)
        if not prev_hwnd:
            return False, "not_foreground"
        prev_proc_low = (prev_proc or "").strip().lower()
        if prev_proc_low in ("lockapp.exe", "logonui.exe") or prev_proc_low.endswith(".scr"):
            return False, "not_foreground"
        agy_hwnd = _win_find_matching_antigravity_window(
            str(job.get("expectedTitle", "")), include_minimized=True
        )
        if not agy_hwnd:
            return False, "different_tab"
        sleep_fn = sleeper if sleeper is not None else time.sleep
        if user32.IsIconic(agy_hwnd):
            user32.ShowWindow(agy_hwnd, SW_RESTORE)
            sleep_fn(0.15)
        if not _win_focus_window(agy_hwnd):
            return False, "not_foreground"
        runner = gate_runner if gate_runner is not None else execute_windows_gates
        try:
            sleep_fn(0.15)
            return runner(job)
        finally:
            _win_restore_foreground(prev_hwnd)


# ---------------------------------------------------------------------------
# macOS 5-gate osascript + ioreg + pbpaste backend (requires Accessibility)
# ---------------------------------------------------------------------------

def _mac_run_osascript(script: str) -> Tuple[int, str]:
    try:
        proc = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=4,
            check=False,
        )
        return proc.returncode, proc.stdout.strip()
    except (subprocess.TimeoutExpired, OSError):
        return -1, ""


def _mac_idle_seconds() -> float:
    try:
        proc = subprocess.run(
            ["ioreg", "-c", "IOHIDSystem"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if proc.returncode != 0:
            return 0.0
        parsed = parse_ioreg_idle_seconds(proc.stdout)
        return parsed if parsed is not None else 0.0
    except Exception:
        return 0.0


def _mac_pbpaste() -> Tuple[int, str]:
    try:
        proc = subprocess.run(
            ["pbpaste"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        return proc.returncode, proc.stdout
    except (subprocess.TimeoutExpired, OSError):
        return 1, ""


def _mac_pbcopy(text: str) -> bool:
    try:
        proc = subprocess.run(
            ["pbcopy"],
            input=text,
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        return proc.returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


def _mac_check_composer_empty() -> Tuple[bool, str]:
    """Focus composer via Cmd+I and non-destructively verify it is empty on macOS."""
    rc_info, info_out = _mac_run_osascript("clipboard info")
    if rc_info != 0:
        return False, "user_active"

    kind = classify_mac_clipboard_info(info_out)
    if kind == "non_text":
        return False, "clipboard_non_text"

    saved_text = ""
    if kind == "text":
        rc_paste, saved_text = _mac_pbpaste()
        if rc_paste != 0:
            return False, "user_active"

    sentinel = f"__AGY_AC_SENTINEL_{os.getpid()}_{int(time.time() * 1000)}__"
    if not _mac_pbcopy(sentinel):
        return False, "user_active"

    try:
        check_script = """
tell application "System Events"
  keystroke "i" using command down
  delay 0.16
  keystroke "a" using command down
  delay 0.08
  keystroke "c" using command down
  delay 0.14
end tell
"""
        rc_copy, _ = _mac_run_osascript(check_script)
        if rc_copy != 0:
            return False, "not_foreground"

        rc_cur, current = _mac_pbpaste()
        if rc_cur != 0:
            return False, "user_active"
        if current != sentinel and current.strip() != "":
            # Deselect cleanly without deleting any draft character (Right Arrow)
            _mac_run_osascript('tell application "System Events" to key code 124')
            return False, "draft_present"
        return True, "ok"
    finally:
        _mac_pbcopy(saved_text if kind == "text" else "")


def _mac_submit_key_expr(send_shortcut: str) -> str:
    if normalize_send_shortcut(send_shortcut) == "modEnter":
        return "key code 36 using command down"
    return "key code 36"


def _mac_inject_command_text(
    cmd_text: str,
    *,
    focus_composer: bool,
    send_shortcut: Optional[str] = None,
) -> Tuple[bool, str]:
    """Inject commandText via pbcopy + Cmd+V while preserving the user's clipboard."""
    rc_info, info_out = _mac_run_osascript("clipboard info")
    if rc_info != 0:
        return False, "user_active"
    kind = classify_mac_clipboard_info(info_out)
    if kind == "non_text":
        return False, "clipboard_non_text"

    saved_text = ""
    if kind == "text":
        rc_paste, saved_text = _mac_pbpaste()
        if rc_paste != 0:
            return False, "user_active"

    shortcut = (
        detect_antigravity_send_shortcut()
        if send_shortcut is None
        else normalize_send_shortcut(send_shortcut)
    )
    submit_expr = _mac_submit_key_expr(shortcut)

    slash_cmd, trailing_args = split_slash_command(str(cmd_text))
    try:
        if slash_cmd is not None:
            # Paste only the slash command (no trailing space) so the `/` popup stays open,
            # then press Return to accept the highlighted command into a structured chip.
            if not _mac_pbcopy(slash_cmd):
                return False, "user_active"
            lines = ['tell application "System Events"']
            if focus_composer:
                lines.append('  keystroke "i" using command down')
                lines.append("  delay 0.16")
            lines.append('  keystroke "v" using command down')
            lines.append("  delay 0.35")
            lines.append("  key code 36")
            lines.append("  delay 0.25")
            lines.append("end tell")
            rc1, _ = _mac_run_osascript("\n".join(lines))
            if rc1 != 0:
                return False, "not_foreground"

            if trailing_args:
                if not _mac_pbcopy(trailing_args):
                    return False, "user_active"
                rc2, _ = _mac_run_osascript(
                    'tell application "System Events"\n'
                    '  keystroke "v" using command down\n'
                    "  delay 0.16\n"
                    "end tell"
                )
                if rc2 != 0:
                    return False, "not_foreground"

            rc3, _ = _mac_run_osascript(f'tell application "System Events" to {submit_expr}')
            return (True, "triggered") if rc3 == 0 else (False, "not_foreground")

        if not _mac_pbcopy(str(cmd_text)):
            return False, "user_active"
        lines = ['tell application "System Events"']
        if focus_composer:
            lines.append('  keystroke "i" using command down')
            lines.append("  delay 0.16")
        lines.append('  keystroke "v" using command down')
        lines.append("  delay 0.16")
        lines.append(f"  {submit_expr}")
        lines.append("end tell")
        rc3, _ = _mac_run_osascript("\n".join(lines))
        return (True, "triggered") if rc3 == 0 else (False, "not_foreground")
    finally:
        _mac_pbcopy(saved_text if kind == "text" else "")


def execute_macos_gates(job: Dict[str, Any]) -> Tuple[bool, str]:
    cfg = job["cfg"]
    rc, app_name = _mac_run_osascript(
        'tell application "System Events" to get name of first application process whose frontmost is true'
    )
    if cfg.get("requireForeground", True):
        if rc != 0 or "antigravity" not in app_name.lower():
            return False, "not_foreground"

    rc2, win_title = _mac_run_osascript(
        'tell application "System Events" to tell (first application process whose frontmost is true) to get name of front window'
    )
    if cfg.get("requireTitleMatch", True):
        if rc2 != 0 or not titles_match(win_title, job.get("expectedTitle", "")):
            return False, "different_tab"

    if _mac_idle_seconds() < float(cfg.get("idleSeconds", 2.5)):
        return False, "user_active"

    if cfg.get("dryRun", False):
        return False, "dry_run"

    strict_draft = bool(cfg.get("strictDraftCheck", True))
    if strict_draft:
        ok, reason = _mac_check_composer_empty()
        if not ok:
            return False, reason

    # Re-verify Antigravity app and conversation title are still foreground right before typing
    if cfg.get("requireForeground", True):
        rc_recheck, app_now = _mac_run_osascript(
            'tell application "System Events" to get name of first application process whose frontmost is true'
        )
        if rc_recheck != 0 or "antigravity" not in app_now.lower():
            return False, "not_foreground"
    if cfg.get("requireTitleMatch", True):
        rc_title_recheck, title_now = _mac_run_osascript(
            'tell application "System Events" to tell (first application process whose frontmost is true) to get name of front window'
        )
        if rc_title_recheck != 0 or not titles_match(title_now, job.get("expectedTitle", "")):
            return False, "different_tab"

    cmd_text = str(cfg.get("commandText", "/compact"))
    ok3, reason3 = _mac_inject_command_text(cmd_text, focus_composer=not strict_draft)
    return (True, "triggered") if ok3 else (False, reason3)


# ---------------------------------------------------------------------------
# Worker entrypoint (single-job mode + shared multi-conversation queue watcher)
# ---------------------------------------------------------------------------

def _is_antigravity_proc(proc_name: str) -> bool:
    low = (proc_name or "").strip().lower()
    return low in ("antigravity.exe", "antigravity") or low.startswith("antigravity")


def _probe_foreground() -> Tuple[str, str]:
    """Read-only foreground (process_name, window_title) probe (1 call per tick)."""
    if sys.platform == "win32":
        try:
            _hwnd, proc_name, win_title = _win_foreground_info()
            return proc_name, win_title
        except Exception:
            return "", ""
    if sys.platform == "darwin":
        try:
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
            rc, out = _mac_run_osascript(probe_script)
            if rc != 0:
                return "", ""
            normalized = out.replace("\r\n", "\n").replace("\r", "\n")
            if "\n" in normalized:
                app_part, win_part = normalized.split("\n", 1)
            elif "\t" in normalized:
                app_part, win_part = normalized.split("\t", 1)
            elif "|||" in normalized:
                app_part, win_part = normalized.split("|||", 1)
            else:
                app_part, win_part = normalized, ""
            return app_part.strip().lower(), win_part.strip()
        except Exception:
            return "", ""
    return "", ""


def _probe_idle_seconds() -> Optional[float]:
    if sys.platform == "win32":
        try:
            return float(_win_idle_seconds())
        except Exception:
            return None
    if sys.platform == "darwin":
        try:
            return float(_mac_idle_seconds())
        except Exception:
            return None
    return None


def _db_matches_expected(app_dir: Path, cid: str, job: Dict[str, Any]) -> bool:
    metrics = ac.read_conversation_metrics(
        app_dir,
        cid,
        include_calls_since_compact=False,
        include_last_call_ts=False,
    )
    if metrics is None:
        return False
    expected_compactions = ac._coerce_int_value(
        job.get("expectedCompactions", -1), -1, min_value=-1
    )
    expected_gen_idx = ac._coerce_int_value(job.get("expectedGenIdx", -1), -1, min_value=-1)
    if int(metrics["compactionCount"]) != expected_compactions:
        return False
    if int(metrics["lastGenIdx"]) != expected_gen_idx:
        return False
    return True


def _run_gate_safely(
    runner: Callable[[Dict[str, Any]], Tuple[bool, str]],
    job: Dict[str, Any],
) -> Tuple[bool, str]:
    try:
        return runner(job)
    except Exception:
        return False, "gate_error"


def _run_afk_auto_focus_safely(
    job: Dict[str, Any],
    *,
    runner: Optional[Callable[[Dict[str, Any]], Tuple[bool, str]]],
    sleeper: Callable[[float], None],
) -> Tuple[bool, str]:
    if sys.platform != "win32":
        return False, "unsupported_os"
    try:
        afk_fn = globals().get("_win_try_afk_auto_focus")
        if afk_fn is None:
            return False, "unsupported_os"
        return afk_fn(job, gate_runner=runner, sleeper=sleeper)
    except Exception:
        return False, "gate_error"


def run_job(
    job: Dict[str, Any],
    *,
    clock: Callable[[], float] = time.monotonic,
    sleeper: Callable[[float], None] = time.sleep,
    gate_runner: Optional[Callable[[Dict[str, Any]], Tuple[bool, str]]] = None,
    toast_sender: Optional[Callable[[str, str], bool]] = None,
    lock_enabled: bool = True,
    now_wall: Callable[[], float] = time.time,
    pid_checker: Optional[Callable[[int], bool]] = None,
) -> Tuple[bool, str]:
    cfg = job.get("cfg") if isinstance(job.get("cfg"), dict) else {}
    settle = ac._coerce_float_value(cfg.get("settleDelaySeconds", 1.5), 1.5, min_value=0.0)
    wait_sec = max(0.0, ac._coerce_float_value(cfg.get("waitForFocusSeconds", 0), 0.0))
    poll_sec = ac._coerce_float_value(
        cfg.get("focusPollSeconds", 2.0), 2.0, min_value=0.2, max_value=30.0
    )

    app_dir = Path(job["appDataDir"])
    cid = job["conversationId"]
    state_path_str = job.get("statePath")
    lock_path: Optional[Path] = None

    if lock_enabled and state_path_str and cid:
        lock_path = ac.worker_lock_path(Path(state_path_str), cid)
        max_lock_age = max(60.0, wait_sec + 30.0)
        if not acquire_worker_lock(
            lock_path,
            max_lock_age,
            now_wall=now_wall,
            pid_checker=pid_checker,
        ):
            return False, "already_waiting"

    try:
        if settle > 0:
            sleeper(settle)

        if gate_runner is not None:
            runner: Optional[Callable[[Dict[str, Any]], Tuple[bool, str]]] = gate_runner
        elif sys.platform == "win32":
            runner = execute_windows_gates
        elif sys.platform == "darwin":
            runner = execute_macos_gates
        else:
            runner = None

        deadline = float(clock()) + wait_sec
        last_reason = "not_foreground"
        draft_hits = 0
        draft_backoff_until = 0.0

        while True:
            # Gate 0: Re-verify live DB hasn't already compacted or advanced
            if not _db_matches_expected(app_dir, cid, job):
                return False, "db_changed"

            if runner is None:
                return False, "unsupported_os"

            now_mono = float(clock())
            if now_mono < draft_backoff_until:
                remaining = deadline - now_mono
                if remaining <= 0:
                    return False, "draft_present"
                sleeper(min(remaining, max(0.01, draft_backoff_until - now_mono)))
                continue

            ok, reason = _run_gate_safely(runner, job)
            if ok:
                return ok, reason
            if reason not in SOFT_GATE_REASONS:
                return ok, reason

            last_reason = reason
            if reason == "draft_present":
                draft_hits += 1
                backoff = min(120.0, 30.0 * (2 ** (draft_hits - 1)))
                draft_backoff_until = float(clock()) + backoff
            remaining = deadline - float(clock())
            if remaining <= 0:
                return False, last_reason
            if reason == "draft_present":
                sleeper(min(remaining, max(0.01, draft_backoff_until - float(clock()))))
            else:
                sleeper(min(poll_sec, remaining))
    finally:
        if lock_path is not None:
            release_worker_lock(lock_path)


def run_queue_watcher(
    queue_path: Path,
    lock_path: Path,
    *,
    clock: Callable[[], float] = time.monotonic,
    now_wall: Callable[[], float] = time.time,
    sleeper: Callable[[float], None] = time.sleep,
    foreground_probe: Optional[Callable[[], Tuple[str, str]]] = None,
    gate_runner: Optional[Callable[[Dict[str, Any]], Tuple[bool, str]]] = None,
    toast_sender: Optional[Callable[[str, str], bool]] = None,
    lock_enabled: bool = True,
    pid_checker: Optional[Callable[[int], bool]] = None,
) -> Dict[str, str]:
    """Run singleton shared watcher over a persistent multi-conversation background queue."""
    outcomes: Dict[str, str] = {}

    if gate_runner is not None:
        runner: Optional[Callable[[Dict[str, Any]], Tuple[bool, str]]] = gate_runner
    elif sys.platform == "win32":
        runner = execute_windows_gates
    elif sys.platform == "darwin":
        runner = execute_macos_gates
    else:
        runner = None

    probe_fn = foreground_probe if foreground_probe is not None else _probe_foreground
    last_reasons: Dict[str, str] = {}
    last_db_check: Dict[str, float] = {}
    draft_hits: Dict[str, int] = {}
    draft_backoff_until: Dict[str, float] = {}
    last_heartbeat_mono = float(clock())
    db_recheck_interval = 10.0

    def _clear_cid_state(cid: str) -> None:
        last_reasons.pop(cid, None)
        last_db_check.pop(cid, None)
        draft_hits.pop(cid, None)
        draft_backoff_until.pop(cid, None)

    def _set_reason(cid: str, reason: str) -> None:
        prev_reason = last_reasons.get(cid)
        if prev_reason == reason:
            return
        last_reasons[cid] = reason
        try:
            ac.update_queue_job_soft_reason(queue_path, cid, reason)
        except Exception:
            pass

    while True:
        if lock_enabled:
            if not acquire_worker_lock(
                lock_path,
                ac.BG_WATCHER_LOCK_MAX_AGE,
                now_wall=now_wall,
                pid_checker=pid_checker,
            ):
                return outcomes

        try:
            while True:
                now_mono = float(clock())
                now_ts = float(now_wall())
                if lock_enabled and (now_mono - last_heartbeat_mono) >= 20.0:
                    refresh_worker_lock(lock_path, now_wall=now_wall)
                    last_heartbeat_mono = now_mono

                # 1. Reload queue; if empty -> release lock and exit cleanly
                queue_status, queue = ac._read_json_dict_with_status(queue_path)
                if queue_status == "io_error":
                    sleeper(0.5)
                    continue
                if queue_status != "ok" or not isinstance(queue, dict):
                    queue = {}
                if not queue:
                    break

                pending_jobs: Dict[str, Dict[str, Any]] = {}
                for cid, job in list(queue.items()):
                    if not isinstance(job, dict):
                        ac.remove_from_queue(queue_path, cid)
                        _clear_cid_state(cid)
                        continue
                    expires_at = ac._coerce_float_value(job.get("expiresAt", 0.0), 0.0)
                    if expires_at > 0 and now_ts >= expires_at:
                        ac.remove_from_queue(queue_path, cid)
                        final_reason = last_reasons.pop(cid, None) or str(
                            job.get("lastSoftReason") or "not_foreground"
                        )
                        _clear_cid_state(cid)
                        record_outcome(job, False, final_reason)
                        outcomes[cid] = final_reason
                        continue
                    pending_jobs[cid] = job

                if not pending_jobs:
                    continue

                # 2. Probe foreground ONCE per tick before touching SQLite
                try:
                    proc_name, win_title = probe_fn()
                except Exception:
                    proc_name, win_title = "", ""

                active_jobs: Dict[str, Dict[str, Any]] = {}
                for cid, job in list(pending_jobs.items()):
                    job_cfg = job.get("cfg") if isinstance(job.get("cfg"), dict) else {}
                    require_fg = bool(job_cfg.get("requireForeground", True))
                    require_title = bool(job_cfg.get("requireTitleMatch", True))
                    fg_ok = (not require_fg) or _is_antigravity_proc(proc_name)
                    title_ok = (not require_title) or titles_match(
                        win_title, str(job.get("expectedTitle", ""))
                    )
                    if not (fg_ok and title_ok):
                        if require_fg and not fg_ok:
                            _set_reason(cid, "not_foreground")
                        elif require_title and not title_ok:
                            _set_reason(cid, "different_tab")
                        prev_check = last_db_check.get(cid)
                        if prev_check is None or (now_mono - prev_check) >= db_recheck_interval:
                            last_db_check[cid] = now_mono
                            app_dir_str = job.get("appDataDir")
                            if not app_dir_str or not _db_matches_expected(
                                Path(app_dir_str), cid, job
                            ):
                                ac.remove_from_queue(queue_path, cid)
                                _clear_cid_state(cid)
                                record_outcome(job, False, "db_changed")
                                outcomes[cid] = "db_changed"
                                continue
                        active_jobs[cid] = job
                        continue

                    last_db_check[cid] = now_mono
                    active_jobs[cid] = job

                if not active_jobs:
                    continue

                # 3. Execute 5 gates only for foreground-matched active jobs
                triggered_or_removed = False
                for cid, job in list(active_jobs.items()):
                    job_cfg = job.get("cfg") if isinstance(job.get("cfg"), dict) else {}
                    require_fg = bool(job_cfg.get("requireForeground", True))
                    require_title = bool(job_cfg.get("requireTitleMatch", True))
                    fg_missing = require_fg and not _is_antigravity_proc(proc_name)
                    afk_try = (
                        fg_missing
                        and _job_afk_auto_focus_enabled(job)
                        and sys.platform == "win32"
                    )

                    if fg_missing and not afk_try:
                        _set_reason(cid, "not_foreground")
                        continue

                    if (
                        not afk_try
                        and require_title
                        and not titles_match(win_title, str(job.get("expectedTitle", "")))
                    ):
                        _set_reason(cid, "different_tab")
                        continue

                    # Honor per-job settleDelaySeconds before firing gates
                    enqueued_at = ac._coerce_float_value(job.get("enqueuedAt", 0.0), 0.0)
                    settle = ac._coerce_float_value(
                        job_cfg.get("settleDelaySeconds", 1.5), 1.5, min_value=0.0
                    )
                    if enqueued_at > 0 and settle > 0 and (now_ts - enqueued_at) < settle:
                        continue

                    # Skip repeated strict draft probes during document backoff
                    if float(clock()) < draft_backoff_until.get(cid, 0.0):
                        _set_reason(cid, "draft_present")
                        continue

                    # Always re-verify live DB right before triggering
                    app_dir_str = job.get("appDataDir")
                    if not app_dir_str or not _db_matches_expected(Path(app_dir_str), cid, job):
                        ac.remove_from_queue(queue_path, cid)
                        _clear_cid_state(cid)
                        record_outcome(job, False, "db_changed")
                        outcomes[cid] = "db_changed"
                        active_jobs.pop(cid, None)
                        triggered_or_removed = True
                        continue

                    if afk_try:
                        ok, reason = _run_afk_auto_focus_safely(
                            job, runner=runner, sleeper=sleeper
                        )
                    elif runner is None:
                        ok, reason = False, "unsupported_os"
                    else:
                        ok, reason = _run_gate_safely(runner, job)

                    if ok:
                        ac.remove_from_queue(queue_path, cid)
                        _clear_cid_state(cid)
                        record_outcome(job, True, "triggered")
                        outcomes[cid] = "triggered"
                        active_jobs.pop(cid, None)
                        triggered_or_removed = True
                        # Only trigger one conversation per tick; remaining queued tabs continue next tick
                        break
                    if reason not in SOFT_GATE_REASONS:
                        ac.remove_from_queue(queue_path, cid)
                        _clear_cid_state(cid)
                        record_outcome(job, False, reason)
                        outcomes[cid] = reason
                        active_jobs.pop(cid, None)
                        triggered_or_removed = True
                        continue

                    # Soft gate failure (user_active, draft_present, etc.): stay queued & retry next tick
                    if reason == "draft_present":
                        hits = draft_hits.get(cid, 0) + 1
                        draft_hits[cid] = hits
                        backoff = min(120.0, 30.0 * (2 ** (hits - 1)))
                        draft_backoff_until[cid] = float(clock()) + backoff
                        _set_reason(cid, "draft_present")
                    else:
                        _set_reason(cid, reason)

                if triggered_or_removed and not active_jobs:
                    # Re-check queue immediately without unnecessary extra sleep
                    continue

                poll_candidates = [
                    ac._coerce_float_value(
                        (j.get("cfg") if isinstance(j.get("cfg"), dict) else {}).get(
                            "focusPollSeconds", 2.0
                        ),
                        2.0,
                        min_value=0.2,
                        max_value=30.0,
                    )
                    for j in active_jobs.values()
                ]
                poll_sec = min(poll_candidates) if poll_candidates else 2.0
                if any(last_reasons.get(cid) == "user_active" for cid in active_jobs):
                    current_idle = _probe_idle_seconds()
                    if current_idle is not None:
                        for cid, j in active_jobs.items():
                            if last_reasons.get(cid) != "user_active":
                                continue
                            j_cfg = j.get("cfg") if isinstance(j.get("cfg"), dict) else {}
                            idle_required = ac._coerce_float_value(
                                j_cfg.get("idleSeconds", 2.5), 2.5, min_value=0.0
                            )
                            idle_wait = max(0.25, idle_required - float(current_idle) + 0.05)
                            if idle_wait < poll_sec:
                                poll_sec = idle_wait
                now_for_settle = float(now_wall())
                for j in active_jobs.values():
                    enq = ac._coerce_float_value(j.get("enqueuedAt", 0.0), 0.0)
                    j_cfg = j.get("cfg") if isinstance(j.get("cfg"), dict) else {}
                    st = ac._coerce_float_value(
                        j_cfg.get("settleDelaySeconds", 1.5), 1.5, min_value=0.0
                    )
                    if enq > 0 and st > 0:
                        rem_settle = enq + st - now_for_settle
                        if 0 < rem_settle < poll_sec:
                            poll_sec = max(0.01, rem_settle)
                sleeper(poll_sec)
        finally:
            if lock_enabled:
                release_worker_lock(lock_path)

        # Exit-vs-enqueue race: re-check after releasing lock to avoid stranding a concurrent job
        recheck_status, recheck_queue = ac._read_json_dict_with_status(queue_path)
        if recheck_status == "io_error":
            continue
        if recheck_status == "ok" and recheck_queue:
            continue
        break

    return outcomes


def record_outcome(job: Dict[str, Any], ok: bool, reason: str) -> None:
    if reason == "already_waiting":
        return

    st_path_str = job.get("statePath")
    cid = job.get("conversationId")
    if not isinstance(st_path_str, str) or not st_path_str or not cid:
        return
    st_path = Path(st_path_str)
    cid = str(cid)
    with ac._locked_file(st_path):
        all_state = ac.load_state(st_path)
        conv_state = all_state.get(cid)
        if not isinstance(conv_state, dict):
            conv_state = {}

        now_i = int(time.time())
        conv_state["lastOutcome"] = reason
        conv_state["lastOutcomeAt"] = now_i
        if ok or reason in ("user_active", "draft_present", "db_changed", "triggered"):
            conv_state["bgStallSince"] = 0.0
        if ok or reason == "db_changed":
            conv_state["triggeredInCycle"] = bool(ok)
            conv_state["pendingSkipNotice"] = None
            if ok:
                try:
                    conv_state["triggeredGenIdx"] = int(job.get("expectedGenIdx", 0) or 0)
                except (TypeError, ValueError, OverflowError):
                    conv_state["triggeredGenIdx"] = 0
        else:
            conv_state["triggeredInCycle"] = False
            conv_state["pendingSkipNotice"] = {
                "skipReason": reason,
                "totalInput": job.get("totalInput", 0),
                "ctxCap": job.get("ctxCap", ac.DEFAULT_CTX_CAP),
                "pct": job.get("pct", 0.0),
                "compactionCount": job.get("expectedCompactions", 0),
                "recordedAt": now_i,
            }

        all_state[cid] = conv_state
        ac.save_state(st_path, all_state)

    if ok:
        app_dir_str = job.get("appDataDir")
        cfg = job.get("cfg", {}) if isinstance(job.get("cfg"), dict) else {}
        if app_dir_str and not bool(cfg.get("dryRun", False)):
            try:
                ac._record_history_event(
                    Path(app_dir_str),
                    {
                        "ts": time.time(),
                        "cidPrefix": str(cid)[:12],
                        "action": "auto_compact",
                        "tier": "",
                        "pct": job.get("pct", 0.0),
                        "totalInput": job.get("totalInput", 0),
                        "ctxCap": job.get("ctxCap", ac.DEFAULT_CTX_CAP),
                        "cacheHitPct": job.get("cacheHitPct"),
                    },
                )
            except Exception:
                pass


def main() -> int:
    parser = argparse.ArgumentParser(description="Auto-Compact 5-gate detached worker")
    parser.add_argument("--job-json", default=None)
    parser.add_argument("--watch-queue", default=None)
    parser.add_argument("--lock-path", default=None)
    args = parser.parse_args()
    try:
        if args.watch_queue:
            qpath = Path(args.watch_queue)
            lpath = Path(args.lock_path) if args.lock_path else ac.bg_watcher_lock_path(qpath)
            run_queue_watcher(qpath, lpath)
        elif args.job_json:
            job = json.loads(args.job_json)
            ok, reason = run_job(job)
            if reason != "already_waiting":
                record_outcome(job, ok, reason)
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
