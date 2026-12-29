---
name: auto-compact
description: Configure, diagnose, and troubleshoot the Antigravity Auto-Compact plugin (visual MCP App settings panel, --show, --set, --reset, --doctor, multi-conversation background queue, wait-for-focus polling, customizable noticeStyle & desktopToast, account-switch & long-idle cold-read guards, event history & health warnings, workspace/per-model thresholds, macOS Accessibility, and Web/Mobile Remote Control).
---

# Auto-Compact Skill

Manage the **Auto-Compact** plugin via the visual settings panel or `scripts/auto_compact.py` (resolved relative to the plugin directory).

## Visual Settings Panel (MCP App, v1.6.0)
Open the interactive settings panel from:
- Left Sidebar **Plugins** full-page view (`global` entrypoint),
- Side Panel **`+` menu** / **Overview > Plugins** (`aux_pane` entrypoint), or
- The plugin detail page's **Suggested Prompts** chip (`Open Auto-Compact visual settings panel`).

The `open_settings` tool opens `ui://auto-compact/settings.html`. Inside the panel you can configure:
- Master `enabled`, `dryRun`, 4 `noticeStyle` cards with live preview across **4 interactive live preview tiers** (`safety-gate skip`, `account-switch`, `handoff`, and `idle_cold_read`, with live `guard`/`advise` mode switching), `desktopToast` + one-click test toast, and bilingual `中文 / English` UI.
- Multi-conversation `backgroundQueue`, `backgroundWaitSeconds` presets, and live queued tabs management (remove one conversation or clear all).
- Trigger/reset thresholds with live resolved token badges, cooldowns, 5 safety gates, account-switch cold-read guard (`guard` / `advise` / `off`, threshold `40%`), long-idle cold-read guard (`idleColdReadMinutes` / `idleColdReadMode` / `idleColdReadThreshold`), per-model `thresholdsByModel` rows (including per-model `accountSwitchThreshold`, `idleColdReadMinutes`, `idleColdReadMode`, `idleColdReadThreshold`), and live `--doctor` diagnostics (including Switch Guard Mode with resolved 512K threshold, `idleColdReadStatus`, sanitized `recentHistory`, `healthWarnings`, plus per-session `cacheHitPct` and `accountSwitchLastAction` badges such as Switch Blocked / Switch Advised / Sibling Deduped / Manual Compact).

App-only tools (`get_settings`, `save_settings`, `reset_settings`, `test_toast`, `manage_queue`) declare `_meta.ui.visibility: ["app"]`, so they stay hidden from the model in the Antigravity App. Prefer one of these tools or the panel when the user wants to change settings visually. To run with zero MCP processes, `agy mcp disable auto-compact_settings` keeps 100% of hook functionality intact.

## CLI Commands
- Inspect effective config & 512k/200k resolved tokens: `python scripts/auto_compact.py --show [--cwd <workspace>]`
- Update persistent user overrides (`~/.gemini/config/auto-compact.json`, survives updates):
  - `python scripts/auto_compact.py --set trigger=55% --set backgroundWaitSeconds=1800 --set noticeStyle=card`
  - Enable optional native desktop toast: `python scripts/auto_compact.py --set desktopToast=true`
  - Per-model overrides: `python scripts/auto_compact.py --set 'thresholdsByModel={"claude":{"trigger":"50%","waitForFocusSeconds":120,"backgroundWaitSeconds":1800}}'`
  - Long-idle / KV-cache TTL cold-read guard: `python scripts/auto_compact.py --set idleColdReadMinutes=30 --set idleColdReadMode=advise --set idleColdReadThreshold=35%`
- Reset user overrides to defaults: `python scripts/auto_compact.py --reset`
- Run full read-only diagnostics (config layers, notice/toast settings, shared background queue & watcher status, sibling Compact Guard detection, live desktop probe, account-switch status, `idleColdReadStatus`, sanitized `recentHistory` & `historySummary`, actionable `healthWarnings`, and recent conversations with live `cacheHitPct` & `accountSwitchLastAction` telemetry): `python scripts/auto_compact.py --doctor [--cwd <workspace>]`

## Config Layers (lowest to highest priority)
1. Plugin bundled `config.json`
2. Workspace `<workspace>/.agents/auto-compact.json`
3. User persistent `~/.gemini/config/auto-compact.json` (and `$PLUGIN_DATA/config.json`)
4. Environment variables (`AUTO_COMPACT_*`, including `AUTO_COMPACT_TRIGGER`, `AUTO_COMPACT_RESET_BELOW`, `AUTO_COMPACT_ACCOUNT_SWITCH_GUARD`, `AUTO_COMPACT_ACCOUNT_SWITCH_THRESHOLD`, `AUTO_COMPACT_IDLE_COLD_READ_MINUTES`, `AUTO_COMPACT_IDLE_COLD_READ_MODE`, `AUTO_COMPACT_IDLE_COLD_READ_THRESHOLD`, `AUTO_COMPACT_THRESHOLDS_BY_MODEL`, `AUTO_COMPACT_BACKGROUND_QUEUE`, `AUTO_COMPACT_BACKGROUND_WAIT_SEC`, `AUTO_COMPACT_NOTICE_STYLE`, `AUTO_COMPACT_DESKTOP_TOAST`, `AUTO_COMPACT_DEDUPLICATE_COMPACT_GUARD` / `AUTO_COMPACT_DEDUPLICATE_WITH_COMPACT_GUARD`, `AUTO_COMPACT_CONFIG`, `AUTO_COMPACT_QUEUE_PATH`, `AUTO_COMPACT_LS_LOG_PATH`, `AUTO_COMPACT_PYTHON`, `AUTO_COMPACT_UI_HTML`)

`thresholdsByModel` matches the active model name by case-insensitive substring (longest match wins) and overrides `trigger`, `resetBelow`, `accountSwitchThreshold`, `idleColdReadMinutes`, `idleColdReadMode`, `idleColdReadThreshold`, `cooldownSeconds`, `minCallsSinceCompact`, `maxAutoCompactions`, `waitForFocusSeconds`, and `backgroundWaitSeconds`.

## Background Queue, Notice Styles & Platform Behavior
- **Persistent Multi-Conversation Background Queue (`backgroundQueue`, default `true`; `backgroundWaitSeconds`, default `1800s`)**: When you switch across Conversations A/B/C while agents run, one lightweight singleton watcher monitors all queued conversations (heartbeat-refreshed lock, zero focus stealing, auto-pruned if SQLite advances or you run `/compact` or send a new message) and compacts any queued conversation cleanly as soon as you switch back to its tab and pause `idleSeconds`. Set `backgroundQueue=false` to fall back to single-job `waitForFocusSeconds` mode (`180s` default; `0` for single-attempt).
- **Notice Styles (`noticeStyle`, default `"card"`) & Optional Native Toast (`desktopToast`, default `false`)**:
  - `card`: 2-line native GitHub Alert Callout (`> [!NOTE]` / `> [!IMPORTANT]`) with a 10-segment visual progress bar (`▰`/`▱`).
  - `compact`: ultra-minimal 1-line `>` pill (ideal for CLI TUI or minimalists).
  - `detailed`: classic multi-line explanatory notice.
  - `off`: suppresses inline `metadata.user_markdown` injection (still fires `desktopToast` if enabled).
  - `desktopToast`: non-blocking, zero-dependency OS toast (Windows WinRT / macOS `osascript` / Linux `notify-send`) on trigger, skip, or handoff limit.
- **macOS**: Full 5-gate parity (idle via `ioreg`, clipboard/draft safety via `osascript`/`pbpaste`). Requires **System Settings -> Privacy & Security -> Accessibility** permission for Antigravity/Terminal.
- **Account-Switch Cold-Read Guard (`accountSwitchGuard`, default `"guard"`; `accountSwitchThreshold`, default `"40%"`; per-model `thresholdsByModel.<pattern>.accountSwitchThreshold`)**: Tail-reads non-sensitive `[auth-login] ... done` timestamps from `language_server.log` (zero credentials/PII) and compares against the conversation's last LLM call timestamp in read-only SQLite. Tactics are 3-tier in `PreInvocation`:
  - **`< 40%` (low tier)**: allow through immediately and inject a zero-token advisory card noting that continuing directly is cheapest.
  - **`40%–55%` (high tier)**: `"guard"` mode performs a one-shot pre-call soft-block (`terminationBehavior: "terminate"`) to avoid a high-cost `0%` cold read (resending once proceeds immediately); `"advise"` mode shows a non-blocking advisory card only.
  - **`>= 55%` or `>= 4` compactions (handoff tier)**: soft-block with handoff guidance (start a fresh chat or `/compact`); still one-shot, resending once proceeds.
  - `/compact` inputs are always exempt (never blocked) and mark the pending switch as handled. Set `accountSwitchGuard=advise` for advisory-only, or `off` to disable entirely.
  - **72h restart cache fallback**: if `language_server.log` is rotated, empty, or temporarily missing after an app restart, the last switch timestamp is restored from `~/.gemini/antigravity/.agy_last_account_switch.json` (72h TTL, 24h future-skew tolerance).
  - **Race-free dual-plugin coordination with Compact Guard**: both plugins contend for an atomic `O_EXCL` claim file (`.agy_account_switch_<cid>_<switchTs>.claim`, 24h stale cleanup) so only one emits the card; losers record `accountSwitchLastAction: "deduped_by_sibling"` instead of duplicating notices.
  - **Window title matching**: separator-delimited prefix matching (`" - "`, `" — "`, `" | "`) plus short-title/truncation handling fixes Short/CJK conversation titles that previously failed Gate 3 title match.
- **Long-Idle / KV-Cache TTL Cold-Read Guard (`idleColdReadMinutes`, default `0` = off; `idleColdReadMode`, default `"advise"`; `idleColdReadThreshold`, default `"35%"`; per-model overridable via `thresholdsByModel`, e.g., `5` minutes for Claude)**: When returning to a high-context conversation after a long idle pause, `PreInvocation` injects an advisory card or performs a one-shot soft-block (resending once proceeds) at/above the idle cold-read threshold; `/compact` input is always exempt, and coordination with Compact Guard uses atomic `.agy_idle_cold_*.claim` files (losers record `deduped_by_sibling`). Set `idleColdReadMinutes=0` (or `idleColdReadMode=off`) to disable entirely.
- **Web / Mobile Remote Control**: Desktop focus gate holds safely without interrupting local work; a zero-token inline skip card appears on the next turn (automatically deduplicated with sibling Compact Guard when `deduplicateWithCompactGuard: true`).
