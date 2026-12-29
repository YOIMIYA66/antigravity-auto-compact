---
name: auto-compact
description: Configure, diagnose, and troubleshoot the Antigravity Auto-Compact plugin (--show, --set, --reset, --doctor, multi-conversation background queue, wait-for-focus polling, customizable noticeStyle & desktopToast, workspace/per-model thresholds, macOS Accessibility, and Web/Mobile Remote Control).
---

# Auto-Compact Skill

Manage the **Auto-Compact** plugin via `scripts/auto_compact.py` (resolved relative to the plugin directory).

## CLI Commands
- Inspect effective config & 512k/200k resolved tokens: `python scripts/auto_compact.py --show [--cwd <workspace>]`
- Update persistent user overrides (`~/.gemini/config/auto-compact.json`, survives updates):
  - `python scripts/auto_compact.py --set trigger=55% --set backgroundWaitSeconds=1800 --set noticeStyle=card`
  - Enable optional native desktop toast: `python scripts/auto_compact.py --set desktopToast=true`
  - Per-model overrides: `python scripts/auto_compact.py --set 'thresholdsByModel={"claude":{"trigger":"50%","waitForFocusSeconds":120,"backgroundWaitSeconds":1800}}'`
- Reset user overrides to defaults: `python scripts/auto_compact.py --reset`
- Run full read-only diagnostics (config layers, notice/toast settings, shared background queue & watcher status, sibling Compact Guard detection, live desktop probe, recent conversations): `python scripts/auto_compact.py --doctor [--cwd <workspace>]`

## Config Layers (lowest to highest priority)
1. Plugin bundled `config.json`
2. Workspace `<workspace>/.agents/auto-compact.json`
3. User persistent `~/.gemini/config/auto-compact.json` (and `$PLUGIN_DATA/config.json`)
4. Environment variables (`AUTO_COMPACT_*`, including `AUTO_COMPACT_BACKGROUND_QUEUE`, `AUTO_COMPACT_BACKGROUND_WAIT_SEC`, `AUTO_COMPACT_NOTICE_STYLE`, `AUTO_COMPACT_DESKTOP_TOAST`)

`thresholdsByModel` matches the active model name by case-insensitive substring (longest match wins) and overrides `trigger`, `resetBelow`, `cooldownSeconds`, `minCallsSinceCompact`, `maxAutoCompactions`, `waitForFocusSeconds`, and `backgroundWaitSeconds`.

## Background Queue, Notice Styles & Platform Behavior
- **Persistent Multi-Conversation Background Queue (`backgroundQueue`, default `true`; `backgroundWaitSeconds`, default `1800s`)**: When you switch across Conversations A/B/C while agents run, one lightweight singleton watcher monitors all queued conversations (heartbeat-refreshed lock, zero focus stealing, auto-pruned if SQLite advances or you run `/compact` or send a new message) and compacts any queued conversation cleanly as soon as you switch back to its tab and pause `idleSeconds`. Set `backgroundQueue=false` to fall back to single-job `waitForFocusSeconds` mode (`180s` default; `0` for single-attempt).
- **Notice Styles (`noticeStyle`, default `"card"`) & Optional Native Toast (`desktopToast`, default `false`)**:
  - `card`: 2-line native GitHub Alert Callout (`> [!NOTE]` / `> [!IMPORTANT]`) with a 10-segment visual progress bar (`▰`/`▱`).
  - `compact`: ultra-minimal 1-line `>` pill (ideal for CLI TUI or minimalists).
  - `detailed`: classic multi-line explanatory notice.
  - `off`: suppresses inline `metadata.user_markdown` injection (still fires `desktopToast` if enabled).
  - `desktopToast`: non-blocking, zero-dependency OS toast (Windows WinRT / macOS `osascript` / Linux `notify-send`) on trigger, skip, or handoff limit.
- **macOS**: Full 5-gate parity (idle via `ioreg`, clipboard/draft safety via `osascript`/`pbpaste`). Requires **System Settings -> Privacy & Security -> Accessibility** permission for Antigravity/Terminal.
- **Web / Mobile Remote Control**: Desktop focus gate holds safely without interrupting local work; a zero-token inline skip card appears on the next turn (automatically deduplicated with sibling Compact Guard when `deduplicateWithCompactGuard: true`).
