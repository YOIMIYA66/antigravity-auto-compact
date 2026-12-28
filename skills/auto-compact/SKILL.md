---
name: auto-compact
description: Configure, diagnose, and troubleshoot the Antigravity Auto-Compact plugin (--show, --set, --reset, --doctor, wait-for-focus polling, workspace/per-model thresholds, macOS Accessibility, and Web/Mobile Remote Control).
---

# Auto-Compact Skill

Manage the **Auto-Compact** plugin via `scripts/auto_compact.py` (resolved relative to the plugin directory).

## CLI Commands
- Inspect effective config & 512k/200k resolved tokens: `python scripts/auto_compact.py --show [--cwd <workspace>]`
- Update persistent user overrides (`~/.gemini/config/auto-compact.json`, survives updates):
  - `python scripts/auto_compact.py --set trigger=55% --set waitForFocusSeconds=180`
  - Per-model overrides: `python scripts/auto-compact.py --set 'thresholdsByModel={"claude":{"trigger":"50%","waitForFocusSeconds":120}}'`
- Reset user overrides to defaults: `python scripts/auto-compact.py --reset`
- Run full read-only diagnostics (config layers, sibling Compact Guard detection, live desktop probe, recent conversations): `python scripts/auto_compact.py --doctor [--cwd <workspace>]`

## Config Layers (lowest to highest priority)
1. Plugin bundled `config.json`
2. Workspace `<workspace>/.agents/auto-compact.json`
3. User persistent `~/.gemini/config/auto-compact.json` (and `$PLUGIN_DATA/config.json`)
4. Environment variables (`AUTO_COMPACT_*`)

`thresholdsByModel` matches the active model name by case-insensitive substring (longest match wins) and overrides `trigger`, `resetBelow`, `cooldownSeconds`, `minCallsSinceCompact`, `maxAutoCompactions`, and `waitForFocusSeconds`.

## Wait-for-Focus & Platform Behavior
- **Wait-for-focus (`waitForFocusSeconds`, default `180s`, `focusPollSeconds` `2.0s`)**: When Antigravity is unfocused, on another tab, or user is typing, a single lock-guarded worker waits silently without stealing focus or touching the clipboard, aborts immediately if the DB changes, and fires once all 5 gates turn green. Set `waitForFocusSeconds=0` for single-attempt behavior.
- **macOS**: Full 5-gate parity (idle via `ioreg`, clipboard/draft safety via `osascript`/`pbpaste`). Requires **System Settings -> Privacy & Security -> Accessibility** permission for Antigravity/Terminal.
- **Web / Mobile Remote Control**: Desktop focus gate holds safely without interrupting local work; a zero-token inline skip card appears on the next turn (automatically deduplicated with sibling Compact Guard when `deduplicateWithCompactGuard: true`).
