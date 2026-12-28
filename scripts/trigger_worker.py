#!/usr/bin/env python3
"""Detached 5-gate safe trigger worker for Antigravity Auto-Compact.

Runs briefly (~2-3s) after a Stop hook returns `{"decision": "allow"}` so the
Antigravity Desktop UI settles into Idle before checking all 5 safety gates:
  1. Live DB re-check (no new turn started and no compaction already happened)
  2. Foreground window process == Antigravity (never steals focus)
  3. Foreground window title matches expected conversation title (never compacts wrong tab)
  4. User idle >= idleSeconds & zero modifier keys or mouse buttons pressed
  5. Composer verified empty with full clipboard preservation (never overwrites drafts
     and never touches non-text clipboard items such as images or files)

Uses Win32 SendInput with KEYEVENTF_UNICODE on Windows so Chinese/CJK IMEs
never mangle `/compact `, and AppleScript via osascript on macOS.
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
from typing import Any, Dict, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import auto_compact as ac  # noqa: E402


# ---------------------------------------------------------------------------
# Pure title-matching helper (unit-tested)
# ---------------------------------------------------------------------------

def _norm_title(s: str) -> str:
    s = (s or "").strip().lower()
    # Strip trailing Antigravity app suffix or ellipsis truncation
    for suffix in (" - antigravity", " — antigravity", " | antigravity"):
        if s.endswith(suffix):
            s = s[: -len(suffix)].strip()
    s = s.rstrip(".… ").strip()
    s = re.sub(r"\s+", " ", s)
    return s


def titles_match(window_title: str, expected_title: str) -> bool:
    """Safely match Antigravity desktop window title against conversation summary title."""
    wt = _norm_title(window_title)
    et = _norm_title(expected_title)
    if not et:
        # Untitled conversation: only match if window title itself is generic Antigravity
        return wt in ("", "antigravity", "new conversation")
    if not wt:
        return False
    if wt == et:
        return True
    # Handle Electron/UI title truncation (e.g. "Colab R1 Train - GridJev ...")
    short, long_s = (wt, et) if len(wt) <= len(et) else (et, wt)
    if len(short) >= 8 and long_s.startswith(short):
        return True
    # Also accept first-16-char prefix equality for titles truncated with differing ellipsis
    if len(wt) >= 16 and len(et) >= 16 and wt[:16] == et[:16]:
        return True
    return False


# ---------------------------------------------------------------------------
# Windows Win32 zero-dependency backend (ctypes only)
# ---------------------------------------------------------------------------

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
    user32.GetAsyncKeyState.restype = wintypes.SHORT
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
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL

    def _win_foreground_info() -> Tuple[int, str, str]:
        hwnd = int(user32.GetForegroundWindow() or 0)
        if not hwnd:
            return 0, "", ""
        length = user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(length + 2)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value

        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        proc_name = ""
        if pid.value:
            hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
            if hproc:
                try:
                    pbuf = ctypes.create_unicode_buffer(1024)
                    plen = wintypes.DWORD(1024)
                    if kernel32.QueryFullProcessImageNameW(hproc, 0, pbuf, ctypes.byref(plen)):
                        proc_name = Path(pbuf.value).name.lower()
                finally:
                    kernel32.CloseHandle(hproc)
        return hwnd, proc_name, title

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
        inp = INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=KEYBDINPUT(vk, 0, flags, 0, 0)))
        user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))

    def _win_send_combo(mod_vk: int, key_vk: int) -> None:
        _win_send_vk(mod_vk, False)
        time.sleep(0.02)
        _win_send_vk(key_vk, False)
        time.sleep(0.02)
        _win_send_vk(key_vk, True)
        time.sleep(0.02)
        _win_send_vk(mod_vk, True)

    def _win_send_unicode_text(text: str) -> None:
        """Send exact Unicode characters via KEYEVENTF_UNICODE (immune to Chinese/CJK IMEs)."""
        for ch in text:
            code = ord(ch)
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

    def _win_clipboard_snapshot() -> Tuple[str, Optional[str]]:
        """Inspect clipboard safely. Returns ('empty'|'text'|'non_text'|'busy', text_or_none)."""
        if not user32.OpenClipboard(0):
            return "busy", None
        try:
            fmt = user32.EnumClipboardFormats(0)
            if fmt == 0:
                return "empty", None
            if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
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

    def _win_clipboard_set_text(text: Optional[str]) -> bool:
        if not user32.OpenClipboard(0):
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

        # Final foreground re-check right before typing
        if int(user32.GetForegroundWindow() or 0) != hwnd:
            return False, "not_foreground"

        cmd_text = str(cfg.get("commandText", "/compact "))
        _win_send_unicode_text(cmd_text)
        time.sleep(0.16)

        if int(user32.GetForegroundWindow() or 0) != hwnd:
            return False, "not_foreground"

        _win_send_vk(VK_RETURN, False)
        time.sleep(0.03)
        _win_send_vk(VK_RETURN, True)
        return True, "triggered"


# ---------------------------------------------------------------------------
# macOS osascript backend (best-effort; requires Accessibility permission)
# ---------------------------------------------------------------------------

def _mac_run_osascript(script: str) -> Tuple[int, str]:
    proc = subprocess.run(
        ["osascript", "-e", script],
        capture_output=True,
        text=True,
        timeout=4,
        check=False,
    )
    return proc.returncode, proc.stdout.strip()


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

    if cfg.get("dryRun", False):
        return False, "dry_run"

    cmd_text = str(cfg.get("commandText", "/compact ")).replace('"', '\\"')
    send_script = f'''
tell application "System Events"
  keystroke "i" using command down
  delay 0.16
  keystroke "{cmd_text}"
  delay 0.16
  key code 36
end tell
'''
    rc3, _ = _mac_run_osascript(send_script)
    return (True, "triggered") if rc3 == 0 else (False, "not_foreground")


# ---------------------------------------------------------------------------
# Worker entrypoint
# ---------------------------------------------------------------------------

def run_job(job: Dict[str, Any]) -> Tuple[bool, str]:
    cfg = job.get("cfg", {})
    settle = float(cfg.get("settleDelaySeconds", 1.5))
    if settle > 0:
        time.sleep(settle)

    # Gate 0: Re-verify live DB hasn't already compacted or advanced
    app_dir = Path(job["appDataDir"])
    cid = job["conversationId"]
    metrics = ac.read_conversation_metrics(app_dir, cid)
    if metrics is None:
        return False, "db_changed"
    if int(metrics["compactionCount"]) != int(job.get("expectedCompactions", -1)):
        return False, "db_changed"
    if int(metrics["lastGenIdx"]) != int(job.get("expectedGenIdx", -1)):
        return False, "db_changed"

    if sys.platform == "win32":
        return execute_windows_gates(job)
    if sys.platform == "darwin":
        return execute_macos_gates(job)
    return False, "unsupported_os"


def record_outcome(job: Dict[str, Any], ok: bool, reason: str) -> None:
    st_path = Path(job["statePath"])
    cid = job["conversationId"]
    all_state = ac.load_state(st_path)
    conv_state = all_state.get(cid)
    if not isinstance(conv_state, dict):
        conv_state = {}

    conv_state["lastOutcome"] = reason
    conv_state["lastOutcomeAt"] = int(time.time())
    if ok:
        conv_state["triggeredInCycle"] = True
        conv_state["pendingSkipNotice"] = None
    else:
        conv_state["triggeredInCycle"] = False
        conv_state["pendingSkipNotice"] = {
            "skipReason": reason,
            "totalInput": job.get("totalInput", 0),
            "ctxCap": job.get("ctxCap", ac.DEFAULT_CTX_CAP),
            "pct": job.get("pct", 0.0),
            "compactionCount": job.get("expectedCompactions", 0),
        }

    all_state[cid] = conv_state
    ac.save_state(st_path, all_state)


def main() -> int:
    parser = argparse.ArgumentParser(description="Auto-Compact 5-gate detached worker")
    parser.add_argument("--job-json", required=True)
    args = parser.parse_args()
    try:
        job = json.loads(args.job_json)
        ok, reason = run_job(job)
        record_outcome(job, ok, reason)
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
