<div align="center">
  <img src="./assets/logo.svg" width="128" height="128" alt="Auto-Compact Logo" />
  <h1>Auto-Compact</h1>
  <p><strong>Low-Risk, Multi-Conversation Background Queue, 5-Gate Automatic <code>/compact</code> Plugin for Google Antigravity Desktop</strong></p>

  <p>
    <a href="./README_zh.md">中文文档</a> ·
    <a href="#architecture">Architecture</a> ·
    <a href="#visual-settings-panel-mcp-app--v170">Visual Settings</a> ·
    <a href="#account-switch-cold-read-guard">Switch Guard</a> ·
    <a href="#whats-new-in-v1100">v1.10.0 Guard Auto-Compact</a> ·
    <a href="#whats-new-in-v190">v1.9.0 Standby Re-Arm &amp; Token-Savings ROI</a> ·
    <a href="#whats-new-in-v180">v1.8.0 Model-Switch Guard</a> ·
    <a href="#empirical-defaults-512k-replay">Empirical Defaults</a> ·
    <a href="#the-5-safety-gates">5 Safety Gates</a> ·
    <a href="#auto-compact-vs-compact-guard">Plugin Matrix</a> ·
    <a href="#quick-install">Quick Install</a> ·
    <a href="#configuration-4-persistent-layers">Configuration</a>
  </p>

  <p>
    <a href="https://github.com/YOIMIYA66/antigravity-auto-compact/actions/workflows/ci.yml">CI</a> ·
    <code>0-Token Injection</code> ·
    <code>No Client Patching</code> ·
    <code>Windows &amp; macOS (5-Gate Parity)</code> ·
    <code>Python 3 Stdlib Only</code> ·
    <code>MIT</code>
  </p>
</div>

---

## Why Auto-Compact?

Google Antigravity Desktop's built-in auto-compaction only fires near **`~495k–512k` (`~97%`)**, and desktop App hooks currently cannot invoke `/compact` natively inside the executor loop.

**Auto-Compact v1.7** bridges that gap using the **lowest-risk local architecture possible**:
1. **Zero client binary patching, zero Electron DOM injection, zero undocumented internal RPCs, zero network calls** (opt-in `autoHandoffMode=auto` only calls Antigravity's official local `CreateConversation` API).
2. **Official `Stop` + `PreInvocation` lifecycle hooks** read local SQLite strictly read-only (`?mode=ro`).
3. **Persistent Multi-Conversation Background Queue (`backgroundQueue: true`, `backgroundWaitSeconds: 1800`)**: send a prompt in Conversation A, switch to Conversation B or C for 5–20 minutes, and come back later — a single lightweight shared watcher tracks all queued conversations without stealing focus or touching your clipboard, auto-prunes stale entries if SQLite advances or you send a new message, and compacts each queued conversation cleanly the instant you switch back to its tab and pause `idleSeconds`.
4. **Full 5-gate parity on both Windows and macOS** before sending Antigravity's official **`Ctrl/Cmd+I` → `/compact` → `Enter` (accept slash-command chip) → `Enter` (submit)** sequence — identical to typing `/compact` and accepting the autocomplete chip by hand.
5. **Customizable Notice Styles (`card` / `compact` / `detailed` / `off`) + Optional Native Desktop Toast (`desktopToast`)**: crisp 2-line native GitHub Alert Callout cards (`> [!NOTE]` / `> [!IMPORTANT]`) with a 10-segment visual progress bar (`▰`/`▱`), zero model token injection (`0` tokens), and critical-only OS toast notifications (auto-handoff / compaction limit) with shared `.agy_toast_dedup.json` duplicate suppression.
6. **Account-Switch Cold-Read Guard (`accountSwitchGuard`, default `"guard"`)**: zero-privacy local `language_server.log` tail detection with a 3-tier `PreInvocation` strategy that protects you from high-cost `0%` KV-cache cold reads after switching Google accounts.
7. **Opt-In Auto-Handoff & Headless Fallback (`autoHandoffMode`, default `"off"`)**: one-shot `Stop` continuation to write a sanitized handoff doc and start a clean conversation (`"ask"` / `"auto"`), guarded by Python-enforced global circuit breakers, plus an optional background `headlessHandoffFallback` and opt-in Windows-only `afkAutoFocus` / `afkIdleSeconds`.

> Pairs seamlessly with our 100% zero-automation reminder plugin **[Compact Guard](https://github.com/YOIMIYA66/antigravity-compact-guard)** (`48%` early heads-up → `55%` safe auto-compact → `62%` redline fallback, with automatic cross-plugin card deduplication!).

---

## Architecture

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./assets/architecture-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="./assets/architecture-light.svg" />
  <img src="./assets/architecture-light.svg" alt="Auto-Compact v1.6 Background Queue and 5-Gate Pipeline" width="100%" />
</picture>

---

## Visual Settings Panel (MCP App) — v1.7.0

Auto-Compact v1.7.0 ships a zero-external-dependency **Antigravity MCP App** visual settings panel. Open it from:
1. **Left Sidebar → Plugins** (full-page `global` entrypoint),
2. **Side Panel `+` menu → Overview → Plugins** (`aux_pane` entrypoint), or
3. The plugin detail page's **Suggested Prompts** chip (**Open Auto-Compact visual settings panel**).

Everything is configurable in one place:
- Master `enabled` switch, `dryRun` simulation, 4 `noticeStyle` cards (`card` / `compact` / `detailed` / `off`) with **live preview** across **4 interactive live preview tiers** (`safety-gate skip`, `account-switch`, `handoff`, and `idle_cold_read`, with live `guard`/`advise` mode switching), critical-only `desktopToast` (auto-handoff / compaction limit, shared `.agy_toast_dedup.json`) with a one-click **Send Test Toast** button, and a bilingual `中文 / English` UI.
- Multi-conversation `backgroundQueue`, `backgroundWaitSeconds` presets, a **live queue panel** to remove or clear queued conversations, and opt-in **AFK Auto-Focus** controls (`afkAutoFocus`, `afkIdleSeconds`, Windows-only).
- Trigger/reset thresholds with live resolved token badges (`≈ 282K / 512K`), cooldowns, and all 5 safety gates.
- Account-switch cold-read guard controls (`guard` / `advise` / `off`, threshold `40%`, dimmed threshold block with an explanatory note when off), long-idle KV-cache TTL cold-read guard controls (`idleColdReadMinutes`, `idleColdReadMode`, `idleColdReadThreshold`), opt-in **Auto-Handoff & Fresh Conversation** controls (`autoHandoffMode` `off` / `ask` / `auto`, global **circuit breakers** disclosure for hourly/daily/interval/chain-depth caps, and opt-in **headless background fallback** with live resolved threshold badge), and editable per-model `thresholdsByModel` rules (including per-model `accountSwitchThreshold`, `idleColdReadMinutes`, `idleColdReadMode`, and `idleColdReadThreshold`).
- Live `--doctor` diagnostics: desktop probe, Switch Guard Mode with resolved 512K threshold, `idleColdReadStatus`, `autoHandoffStatus` (mode, headless fallback, 24h budget ledger) and `afkAutoFocus` telemetry, config layers, sibling Compact Guard detection, the sanitized 20-event `recentHistory` ring buffer, actionable `healthWarnings`, and recent conversations showing live `cacheHitPct` and switch-action telemetry (`guard_blocked` / `advised` / `deduped_by_sibling` / `manual_compact`).

The panel runs as a local stdio MCP server (`mcp_config.json` → `scripts/mcp_launcher.mjs` → `scripts/settings_mcp.py`; Python 3 stdlib only, Node.js built-ins only). App-only tools (`get_settings`, `save_settings`, `reset_settings`, `test_toast`, `manage_queue`, `reset_handoff_latch`) declare `_meta.ui.visibility: ["app"]`, so they stay hidden from the model inside the Antigravity App. The UI is a single self-contained HTML file (`assets/settings-ui.html`) with zero external scripts, fonts, or CDN links.

**Zero-MCP option**: hooks and the trigger worker are 100% unchanged and never depend on the MCP server. If you prefer zero extra MCP processes, run `agy mcp disable auto-compact_settings` — every hook feature keeps working, and CLI `--set` / `--doctor` remain available.

---

## Account-Switch Cold-Read Guard

Switching Google accounts resets the KV cache to `0%`, making the first turn a high-cost cold read. Auto-Compact detects this locally with **zero privacy impact**: it only tail-reads non-sensitive `[auth-login] ... done` timestamps from `language_server.log` (no credentials, no PII, no network) and compares them with the conversation's last LLM call timestamp in read-only SQLite.

In `PreInvocation`, the guard applies a **3-tier strategy**:
- **`< 40%`**: allow through and inject a zero-token advisory card (continuing directly is cheapest).
- **`40%–55%`**: `guard` mode performs a one-shot soft-block before burning quota (resend once to proceed); `advise` mode shows a non-blocking advisory card only.
- **`>= 55%` or `>= 4` compactions**: handoff-tier soft-block advising a fresh chat or `/compact`.

`/compact` input is always exempt and marks the pending switch as handled. Any model rule in `thresholdsByModel` can override `accountSwitchThreshold` (e.g. `{"claude":{"accountSwitchThreshold":"30%"}}`). After a language-server restart or log rotation, the last switch timestamp survives via a **72h cache** (`~/.gemini/antigravity/.agy_last_account_switch.json`). Coordination with Compact Guard is **race-free** via an atomic `O_EXCL` claim file per conversation/switch timestamp, so only one plugin emits the card.

Live `cacheHitPct` and switch telemetry (`guard_blocked`, `advised`, `deduped_by_sibling`, `manual_compact`) are surfaced per conversation in `--doctor` and the Visual Settings Panel.

---

## What's New in v1.10.0

- **Automatic Desktop `/compact` Scheduling After Cold-Read Blocks (Zero New Config Keys)**: When `PreInvocation` performs a 0-token soft-block for long idle (`idle_blocked`) or account switch (`switch_blocked`) and the conversation still has compaction budget remaining (`compactions < maxAutoCompactions`, or `maxAutoCompactions == 0`) — including when context is already at or above `trigger` — Auto-Compact now automatically schedules the existing 5-gate desktop `/compact` injector (`strictDraftCheck`, `requireTitleMatch`, `requireForeground`, `idleSeconds`, `settleDelaySeconds`, `afkAutoFocus`) instead of requiring manual `/compact` typing.
- **Safe Rollback, Cancellation & Preserved Human-Decision Boundaries**: If worker/watcher launch fails (or a safety gate later holds), queued jobs roll back cleanly and the notice falls back to manual `/compact` instructions; resending your message once immediately cancels any queued job and proceeds. Reaching `maxAutoCompactions` (`at_handoff`), cross-model switches (`model_switch_blocked`), and non-blocking advisories never auto-schedule desktop `/compact` so human decision boundaries stay intact.
- **Bilingual Notice Parity Across All Styles**: Updated `card`, `compact`, `detailed`, and `noticeStyle: "off"` plain-block notices in English and Chinese to clearly report when desktop `/compact` has been auto-scheduled vs when manual `/compact` is needed.

---

## What's New in v1.9.0

- **Standby-Latch Re-Arm Fix**: After `autoHandoff` fires, the conversation latch is no longer permanent. When the user follows `resume: standby` and keeps working in the same conversation, the latch re-arms cleanly through two guarded paths while preserving same-turn anti-loop safety: **Path A** re-arms after a new `/compact` cycle or a drop below `resetBelow` followed by climbing back to `trigger`; **Path B** re-arms on same-cycle continued growth of `+15%` context above the prior handoff watermark plus at least 6 new generations and `autoHandoffMinIntervalSeconds` elapsed. Legacy persisted states containing only `{autoHandoffTriggered: true}` stay latched, global circuit breakers still apply, `PreInvocation` armed notices reflect re-arming, and `reset_handoff_latch` clears the new latch fields (`autoHandoffCompactions`, `autoHandoffGenCount`, `autoHandoffTotalInput`, `autoHandoffResetSeen`).
- **Incremental Token-Savings ROI & 5-Category Cache-Miss Attribution**: New read-only, zero-dependency SQLite analytics engine (`compute_token_savings_and_attribution()`) backed by a shared incremental cache (`.agy_token_savings_cache.json`, `schemaVersion: 1`, mtime/size validated, locked and atomically written). It computes `last7d` / `last30d` / `lifetime` windows with a **dual metric** (`grossInputAvoided` context payload avoided and `netUncachedEquivSaved` uncached-equivalent net savings with KV-cache discount and compaction call cost), `positiveRoiPct`, and 5 honest cache-miss root causes (`newContent`, `compactionRebuild`, `modelSwitch`, `accountSwitch`, `idleTtlOrCold`) plus `guardedEvents` cold-read telemetry. It is **never called in hooks**, so hook latency is unchanged.
- **Diagnostics, Settings MCP & UI**: `--doctor` exposes `tokenSavingsSummary`, `cacheMissAttribution`, and `tokenSavingsCacheStats`; the Visual Settings Panel Diagnostics tab adds a **Compaction ROI & Estimated Token Savings** card with a `7D` / `30D` / `All` selector and a **Cache-Miss Attribution (5 Root Causes)** breakdown with share bars; Copy Diagnostics includes compact ROI/attribution fields; `includeDoctor: false` fast saves skip all DB scanning.

---

## What's New in v1.8.0

- **Pre-Call 0-Token Model-Switch Cold-Read Guard (`modelSwitchGuard`, default `"guard"`; `modelSwitchThreshold`, default `"35%"`)**: Compares the last executed model in read-only SQLite `gen_metadata` against the incoming target model slug in `PreInvocation` `payload["modelName"]` via `canonical_model_key()` (normalizing display names like `Gemini Neon (High)` and slugs like `gemini-4-neon-high` with zero false positives). When switching models mid-thread (e.g. from Gemini to Claude after quota exhaustion) at or above `modelSwitchThreshold`, `"guard"` performs a one-shot 0-token pre-call soft-block (`terminationBehavior: "terminate"`) advising `/handoff` or `/compact` (resend once to proceed; `/compact` and subagents are always exempt).
- **Target-Model `thresholdsByModel` Overrides**: `modelSwitchGuard` and `modelSwitchThreshold` resolve against the **incoming target model**, so rules like `{"claude": {"modelSwitchGuard": "guard", "modelSwitchThreshold": "20%", "idleColdReadMinutes": 5}}` enforce tighter protection whenever switching into costlier models.
- **Smart `resume: continue | standby` Auto-Handoff Instructions**: Built-in `Stop`-hook handoff instructions now explicitly tag `resume: continue` (auto-open fresh conversation via `CreateConversation` when approved unfinished work remains) vs `resume: standby` (stop at Save + top-level ```` ```text ```` opener without wasting cold-start tokens on idle sessions) and forbid fabricating first-person user stop-orders in openers.
- **Hands-Free Closed Loop Preset Upgrade & UI Parity**: Settings MCP + Visual Settings Panel add the Model-Switch Guard card, per-model switch controls, a 5th live preview tier (`Model-Switch Guard`), Diagnostics probe/badges, and upgrade the one-click **Hands-Free Closed Loop** preset to `idleColdReadMinutes: 30`, `modelSwitchGuard: "guard"`, and default `claude` rule (`20%` switch threshold + `5m` idle TTL).

---

## What's New in v1.7.0

- **v1.7.3 Patch**: When `autoHandoffMode` (`"auto"` / `"ask"`) is armed with a valid `trigger` (and not budget-blocked), reaching `maxAutoCompactions` below `trigger` now shows a non-alarming `> [!NOTE]` armed notice (stating the threshold at which auto-handoff will run automatically) with `tier="armed"` in history and **suppresses the desktop Toast** instead of firing the legacy `"Auto-Compact Paused"` warning.
- **v1.7.2 Polish**: Two-stage `/compact` slash-command chip acceptance fix; Wave 1 reliability fixes (AFK minimized restore, `different_tab` stall timer, resettable handoff latch via the new `reset_handoff_latch` MCP tool, and telemetry parity); Wave 2 Settings UI polish — draft-only one-click **Hands-Free Closed Loop** (`全自动闭环`) and **Conservative** (`保守仅提醒`) preset chips, full auto-handoff budget visibility (`eventsLastHour / maxPerHour`, cooldown remaining, `activeChains`), fast saves/queue actions (`includeDoctor: false`) with lazy Diagnostics refresh, clean-queue 10s passive refresh, localized queue `lastSoftReason` pills, per-conversation **Reset latch** buttons, the 6 missing outcome translations, `suppressed_by_switch` idle-badge parity, and clearer "Reset user overrides" copy.
- **v1.7.1 Patch**: Hidden tab panels in the sidebar Settings MCP App UI no longer intercept clicks (`pointer-events: none` on inactive panels), and Antigravity Plugins page README badges are compacted into a single-line metadata bar.
- **Opt-In Auto-Handoff & Fresh Conversation (`autoHandoffMode`: `"off"` default / `"ask"` / `"auto"`)**:
  - **Default `"off"` (Zero Token Injection preserved)**: out of the box, Auto-Compact still injects `0` model tokens and shows a read-only handoff advisory card when `maxAutoCompactions` is reached.
  - **Empirically calibrated inflection (`4` compactions)**: post-compaction baselines stay lean through compactions `#1–#4`, then inflate at `#5+` alongside multi-hop summary drift. When enabled, once compactions reach the inflection point and context hits `trigger` on a clean turn end (`NO_TOOL_CALL`, `fullyIdle`, `continuationActive == false`, non-subagent, non-`dryRun`), the `Stop` hook fires a **single-shot** official `{"decision": "continue", "reason": "..."}` (persisted atomically before returning, failing closed to `allow` on state/budget write errors so it can never loop):
    - `"ask"`: writes a concise, sanitized handoff doc under `~/.agents/handoffs/<project-key>/`, prints the copyable opener prompt, and asks before creating a new conversation.
    - `"auto"`: writes the handoff doc and calls Antigravity's official local `CreateConversation` API only when genuinely approved and unfinished work remains (verified lowercase model slug; completed milestones stop cleanly without spawning a new conversation).
  - **Global Python-Enforced Circuit Breakers (`.auto_compact_handoff_budget.json`)**: prevents runaway cross-conversation chains with locked global caps across all conversations — `autoHandoffMaxPerHour` (default `3`, `0..100`), `autoHandoffMaxPerDay` (default `12`, `0..500`), `autoHandoffMinIntervalSeconds` (default `600`, `0..86400`), and `autoHandoffMaxChainDepth` (default `3`, `0..20`, tracked per project with 6h inactivity reset plus `[handoff-depth:N]` tag parsing).
  - **Opt-In Headless Background Fallback (`headlessHandoffFallback`: `false` default; `headlessHandoffThreshold`: `"70%"`; `headlessHandoffMinGenCount`: `6` (`1..200`); `headlessHandoffStallSeconds`: `300` (`0..86400`))**: closes the background-tab loop gap (e.g. a fresh conversation spawned by `CreateConversation` while Desktop UI stays on another tab) without stealing OS window focus — using live desktop probe telemetry, if a conversation stalls unable to desktop-compact for the configured stall window, has enough generations, and reaches the fallback threshold, it fires headless auto-handoff through the exact same global circuit breakers.
- **Critical-Only Desktop Toast with Shared Dedup**: `desktopToast` now fires only for critical events (`auto_handoff`, `handoff_limit`), with duplicate suppression on the shared `.agy_toast_dedup.json` consumed by sibling Compact Guard — quiet during routine triggers, queueing, and safety-gate skips.
- **Opt-In Windows AFK Auto-Focus (`afkAutoFocus`: `false` default; `afkIdleSeconds`: `45`, `15..3600`)**:
  - Windows-only opt-in. Only activates when keyboard/mouse idle `>= afkIdleSeconds`, the screen is unlocked, no modifier is held, and Antigravity's window title already matches the queued tab; it restores the previous foreground window immediately afterward.
- **Diagnostics & Settings Panel**: `--doctor`, the Visual Settings Panel, and `settings_mcp` snapshots expose `autoHandoffStatus` (including live 24h `budgetStatus`), `afkAutoFocus` / `afkIdleSeconds`, resolved `headlessHandoffThreshold` on 512K/200K/1M, `auto_handoff` history events, and health warnings (`auto_handoff_no_threshold`, `auto_handoff_trigger_off`, `headless_fallback_with_handoff_off`, `headless_threshold_off`, `headless_below_trigger`).
- **v1.6.1 Hardening Highlights**:
  - Log-rotation & 72h account-switch cache TTL correctness, including canonicalized scan cache invalidation.
  - Windows Gate 5 non-text clipboard safety and post-Gate-5 active-title re-check before sending keystrokes.
  - Queue watcher resilience (gate exceptions, adaptive poll backoff for active users, dead-watcher respawn from `Stop`, stale lock handling).
  - Settings MCP hardening: ownership-checked locked config save/reset, locked `clear_queue`, `PLUGIN_ROOT` fallback, protocol allowlist, `lowerLayerModelKeys`, and `commandText` control-character validation; node launcher `windowsHide: true`.
  - CI hygiene gates: version/key parity, LF endings, I18N key parity, README anchors/links, and inline JS syntax checks.

---

## What's New in v1.6.0

- **Long-Idle / KV-Cache TTL Cold-Read Guard (`idleColdReadMinutes`, `idleColdReadMode`, `idleColdReadThreshold`)**: Opt-in (`0` = off by default) `PreInvocation` protection when returning to a high-context session after a long pause (per-model overridable via `thresholdsByModel`, e.g., `5m` for Claude), with 4 notice styles, `/compact` exemption, and atomic `.agy_idle_cold_*.claim` coordination with Compact Guard.
- **Event History Ring Buffer & Doctor Health Warnings**: Strictly sanitized 20-event local telemetry ring buffer (`.auto_compact_history.json`) with ROI summary chips (`autoCompacts`, `coldReadsGuarded`, `handoffs`) and 5 actionable `healthWarnings` surfaced directly in `--doctor` and Diagnostics.
- **Visual Settings Panel v1.6.0 Interactive Upgrades**: Multi-window (`200K | 512K | 1M`) ruler scale toggle, 3-step Account-Switch visual explainer strip, 4-tier live draft-interpolated notice previews (including `idle_cold_read`), dirty-tab dots, per-conversation `Warm`/`Cold` cache health & `Queued` badges, one-click Copy Diagnostics, host-aware Open Config (`toggle-aux-pane`), and fast `save_settings(includeDoctor=False)` option.
- **Built on v1.5.1 Foundations**:
  - Lazy-loaded hook hot path, read-only `--doctor`, hardened Gate 3/Gate 5 Windows & macOS safety, ownership-checked queue locks, WCAG AA contrast & custom host theme sync, and CI inline JS syntax checks.
- **Persistent Multi-Conversation Background Queue (`backgroundQueue: true`, `backgroundWaitSeconds: 1800`)**: Instead of timing out after 180s when you work across multiple tabs, a single shared background watcher (heartbeat-refreshed atomic lockfile) monitors all queued conversations for up to 30 minutes (configurable up to `86400s`, per-model overridable). Switching to Tab B compacts B while keeping A queued; switching back to Tab A later compacts A; once empty, the watcher exits cleanly. Any manual `/compact` or new prompt immediately prunes that conversation from the queue. Set `backgroundQueue: false` anytime for v1.2 single-job mode.
- **Customizable Notice Styles (`noticeStyle`: `card` | `compact` | `detailed` | `off`)**:
  - `card` *(default)*: 2-line native GitHub Alert Callout (`> [!NOTE]` / `> [!IMPORTANT]`) with a 10-segment progress bar (`▰▰▰▰▰▰▱▱▱▱`) that renders natively with colored borders and badges in Antigravity chat.
  - `compact`: 1-line `>` blockquote pill for ultra-minimal or CLI TUI workflows.
  - `detailed`: classic multi-line explanatory format.
  - `off`: suppresses inline `metadata.user_markdown` cards completely.
- **Optional Native Desktop Toast (`desktopToast: false`)**: Non-blocking, fail-open, zero-dependency OS notifications (Windows WinRT Toast, macOS `osascript`, Linux `notify-send`) for **critical events only** (auto-handoff and compaction-limit pause) with shared `.agy_toast_dedup.json` duplicate suppression — stays quiet during routine triggers, background queueing, and safety-gate skips, even when `noticeStyle: "off"`.
- **Enhanced `--doctor` Diagnostics**: Reports `noticeStyle`, `desktopToast`, `backgroundQueue`, `backgroundWaitSeconds`, `accountSwitchStatus`, `idleColdReadStatus`, live queued conversations, shared background watcher status, the sanitized 20-event `recentHistory` ring buffer, and actionable `healthWarnings`.

---

## Empirical Defaults (512K Replay)

Shipped defaults were calibrated via counterfactual replay across **47 real 512K development sessions (15,799 model calls, 141 compactions, 500 cold cache misses)** to hit the exact Pareto knee — **not too frequent, not too late**:

| Candidate Threshold | % of 512K | Compactions (47 sessions) | Median Calls / Cycle | Est. Active Min / Cycle | Input Cost vs 480k | Trade-off |
| :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| `200k` | `39%` | `359` | `39.0` | `~14m` | `-34.9%` | Too frequent; interrupts flow |
| `240k` | `47%` | `281` | `51.0` | `~19m` | `-31.0%` | Great for early **reminder** (`Compact Guard`) |
| **`280k` (Default)** | **`55%`** | **`226`** | **`60.0`** | **`~22m+`** | **`-25.8%`** | **Pareto knee: 20% fewer compacts than 240k before 300k cost jump** |
| `300k` | `59%` | `208` | `62.5` | `~23m` | `-21.7%` | Cost jumps sharply for tiny frequency gain |
| `480k` | `94%` | `115` | `107.0` | `~39m` | `0.0%` | High cache-miss & wall-hit bleed |

To further prevent back-to-back bounce compactions (e.g., pasting a huge file right after compacting), defaults also enforce **`cooldownSeconds: 900` (15 min)** and **`minCallsSinceCompact: 12`**. Every parameter is customizable!

---

## The 5 Safety Gates

Auto-Compact refuses to send a single keystroke unless **all 5 gates pass** (monitoring queued tabs gently up to `backgroundWaitSeconds` without stealing focus):

| Gate | Windows Implementation | macOS Implementation | If It Fails |
| :--- | :--- | :--- | :--- |
| **1. Idle Turn & Live DB Re-Check** | `Stop` (`NO_TOOL_CALL` + `fullyIdle`) + live SQLite re-check every poll | Identical | Aborts immediately (`db_changed`). |
| **2. Foreground Window Check** | `GetForegroundWindow` + `QueryFullProcessImageNameW` (`antigravity.exe`) | `System Events` frontmost app (`Antigravity`) | Never steals focus; stays queued up to `1800s`, then 0-token card. |
| **3. Active Tab Title Match** | Foreground window title vs `conversation_summaries.db` | Front window title vs `conversation_summaries.db` | Never compacts the wrong tab (`different_tab`). |
| **4. User Idle & Modifier Check** | `GetLastInputInfo` (`>= 2.5s`) + `GetAsyncKeyState` (zero modifiers/mouse) | `ioreg -c IOHIDSystem` (`HIDIdleTime >= 2.5s`) | Yields cleanly while you type/click (`user_active`). |
| **5. Draft & Clipboard Guard + IME** | `Ctrl+I`, non-destructive `Ctrl+A`/`C` sentinel + text restore; `KEYEVENTF_UNICODE` | `Cmd+I`, `clipboard info` check + `pbpaste`/`pbcopy` sentinel + restore | Preserves unsent drafts & non-text clipboards (images/files). |

> **Web & Mobile Remote Control**: Because desktop keystroke automation requires the local Antigravity Desktop window to be foreground/unlocked, when you steer a session remotely from Web or Mobile while the host desktop is minimized/locked, Auto-Compact safely yields and renders a clean 0-token inline card on your next turn (auto-deduplicated if Compact Guard is also installed).

---

## Auto-Compact vs Compact Guard

| Capability | **Auto-Compact** (This Plugin) | **Compact Guard** ([Sister Plugin](https://github.com/YOIMIYA66/antigravity-compact-guard)) |
| :--- | :---: | :---: |
| **Model Token Injection** | `0` tokens | `0` tokens |
| **Risk Profile** | Ultra-low (official hooks + OS keystrokes) | Zero (pure read-only advisory) |
| **Automatic `/compact` Execution** | Yes (Shared Queue + 5 gates, Win & macOS) | No (manual `/compact`) |
| **Notice Styles & Desktop Toast** | `card` / `compact` / `detailed` / `off` + OS Toast | Inline alert cards across all tiers |
| **Web / Mobile Remote Control** | Yields safely + inline skip cards | Full inline cards across all tiers |
| **Cold-Cache-Miss Diagnostic (`>=180K`)** | Pair with Compact Guard | Built-in (`coldMissEnabled`) |
| **Dual-Plugin Deduplication** | Auto-syncs with Compact Guard | Auto-syncs with Auto-Compact |
| **Recommended Paired Setup** | `trigger: 55%`, `backgroundWait: 1800s` | `sweetSpot: 48%`, `hardCeiling: 62%` |

---

## Quick Install

### Windows (PowerShell)

```powershell
git clone https://github.com/YOIMIYA66/antigravity-auto-compact.git "$env:USERPROFILE\.gemini\config\plugins\auto-compact"
```

### macOS

```bash
git clone https://github.com/YOIMIYA66/antigravity-auto-compact.git ~/.gemini/config/plugins/auto-compact
```
*(Grant Accessibility permission to your terminal/Antigravity host in **System Settings → Privacy & Security → Accessibility** so `System Events` can inspect front window title and send `Cmd+I`.)*

---

## Configuration (4 Persistent Layers)

Settings resolve in order (highest priority wins):
1. **Environment variables** (`AUTO_COMPACT_*` — e.g. `AUTO_COMPACT_TRIGGER=280K`, `AUTO_COMPACT_BACKGROUND_QUEUE=true`, `AUTO_COMPACT_BACKGROUND_WAIT_SEC=1800`, `AUTO_COMPACT_NOTICE_STYLE=card`, `AUTO_COMPACT_DESKTOP_TOAST=false`)
2. **User persistent config** (`~/.gemini/config/auto-compact.json` — **survives `git pull`!**)
3. **Workspace config** (`<repo>/.agents/auto-compact.json` — shareable per-project overrides)
4. **Bundled empirical defaults** (`config.json`)

Per-model overrides in `thresholdsByModel` apply on top using longest case-insensitive substring match against the active model name (supports all 11 keys: `trigger`, `resetBelow`, `accountSwitchThreshold`, `cooldownSeconds`, `minCallsSinceCompact`, `maxAutoCompactions`, `waitForFocusSeconds`, `backgroundWaitSeconds`, `idleColdReadMinutes`, `idleColdReadMode`, and `idleColdReadThreshold`).

Supported `AUTO_COMPACT_*` environment variables:
- **Config paths & runtime**: `AUTO_COMPACT_CONFIG`, `AUTO_COMPACT_QUEUE_PATH`, `AUTO_COMPACT_LS_LOG_PATH`, `AUTO_COMPACT_PYTHON`, `AUTO_COMPACT_UI_HTML`
- **Thresholds & model rules**: `AUTO_COMPACT_TRIGGER` / `AUTO_COMPACT_TRIGGER_PCT`, `AUTO_COMPACT_RESET_BELOW` / `AUTO_COMPACT_RESET_BELOW_PCT`, `AUTO_COMPACT_ACCOUNT_SWITCH_THRESHOLD`, `AUTO_COMPACT_IDLE_COLD_READ_THRESHOLD`, `AUTO_COMPACT_HEADLESS_HANDOFF_THRESHOLD`, `AUTO_COMPACT_THRESHOLDS_BY_MODEL`
- **Cold-read guards**: `AUTO_COMPACT_ACCOUNT_SWITCH_GUARD`, `AUTO_COMPACT_IDLE_COLD_READ_MINUTES`, `AUTO_COMPACT_IDLE_COLD_READ_MODE`
- **Auto-handoff, headless fallback & AFK**: `AUTO_COMPACT_AUTO_HANDOFF_MODE`, `AUTO_COMPACT_AUTO_HANDOFF_MAX_PER_HOUR`, `AUTO_COMPACT_AUTO_HANDOFF_MAX_PER_DAY`, `AUTO_COMPACT_AUTO_HANDOFF_MIN_INTERVAL_SEC`, `AUTO_COMPACT_AUTO_HANDOFF_MAX_CHAIN_DEPTH`, `AUTO_COMPACT_HEADLESS_HANDOFF_FALLBACK`, `AUTO_COMPACT_HEADLESS_HANDOFF_STALL_SEC` (alias `AUTO_COMPACT_HEADLESS_HANDOFF_MIN_STALL_SEC`), `AUTO_COMPACT_HEADLESS_HANDOFF_MIN_GEN_COUNT`, `AUTO_COMPACT_AFK_AUTO_FOCUS`, `AUTO_COMPACT_AFK_IDLE_SECONDS`
- **Queue, timing & cooldowns**: `AUTO_COMPACT_COOLDOWN_SEC`, `AUTO_COMPACT_SOFT_RETRY_SEC`, `AUTO_COMPACT_MIN_CALLS`, `AUTO_COMPACT_MAX_COMPACTIONS`, `AUTO_COMPACT_WAIT_FOR_FOCUS_SEC`, `AUTO_COMPACT_BACKGROUND_WAIT_SEC`, `AUTO_COMPACT_SETTLE_SEC`, `AUTO_COMPACT_FOCUS_POLL_SEC`, `AUTO_COMPACT_IDLE_SEC`
- **Switches & notices**: `AUTO_COMPACT_ENABLED`, `AUTO_COMPACT_DRY_RUN`, `AUTO_COMPACT_REQUIRE_FOREGROUND`, `AUTO_COMPACT_REQUIRE_TITLE_MATCH`, `AUTO_COMPACT_STRICT_DRAFT_CHECK`, `AUTO_COMPACT_SKIP_SUBAGENTS`, `AUTO_COMPACT_NOTIFY_ON_SKIP`, `AUTO_COMPACT_DEDUPLICATE_COMPACT_GUARD` (alias `AUTO_COMPACT_DEDUPLICATE_WITH_COMPACT_GUARD`), `AUTO_COMPACT_BACKGROUND_QUEUE`, `AUTO_COMPACT_DESKTOP_TOAST`, `AUTO_COMPACT_NOTICE_STYLE`, `AUTO_COMPACT_COMMAND_TEXT`, `AUTO_COMPACT_LANG` (`"auto"` default: session-sticky conversation detection with Antigravity client-locale fallback; `"client"`: strictly follow Antigravity UI locale; `"zh"`; `"en"`)

### One-Command CLI Customization & Diagnostics

```bash
# Run full diagnostics (config layers, shared background queue status, live probe, cacheHitPct, account-switch telemetry, idleColdReadStatus, recentHistory & healthWarnings)
python ~/.gemini/config/plugins/auto-compact/scripts/auto_compact.py --doctor

# View effective config and resolved token counts on 512K
python ~/.gemini/config/plugins/auto-compact/scripts/auto_compact.py --show

# Customize thresholds, background queue window, notice style, and native toast
python ~/.gemini/config/plugins/auto-compact/scripts/auto_compact.py --set trigger=280K --set backgroundWaitSeconds=1800 --set noticeStyle=card --set desktopToast=true
python ~/.gemini/config/plugins/auto-compact/scripts/auto_compact.py --set 'thresholdsByModel={"claude":{"trigger":"62%","cooldownSeconds":1200,"backgroundWaitSeconds":1800}}'
python ~/.gemini/config/plugins/auto-compact/scripts/auto_compact.py --set idleColdReadMinutes=30 --set idleColdReadMode=advise --set idleColdReadThreshold=35%

# Opt-in auto-handoff, headless background fallback, and Windows AFK auto-focus
python ~/.gemini/config/plugins/auto-compact/scripts/auto_compact.py --set autoHandoffMode=ask --set headlessHandoffFallback=true --set afkAutoFocus=true --set afkIdleSeconds=45

# Test all 5 safety gates without sending keystrokes (Dry-Run)
python ~/.gemini/config/plugins/auto-compact/scripts/auto_compact.py --set dryRun=true

# Reset to empirical defaults
python ~/.gemini/config/plugins/auto-compact/scripts/auto_compact.py --reset
```

### Default `config.json`

```json
{
  "enabled": true,
  "trigger": "55%",
  "resetBelow": "25%",
  "cooldownSeconds": 900,
  "softSkipRetrySeconds": 90,
  "minCallsSinceCompact": 12,
  "maxAutoCompactions": 4,
  "settleDelaySeconds": 1.5,
  "waitForFocusSeconds": 180,
  "backgroundQueue": true,
  "backgroundWaitSeconds": 1800,
  "focusPollSeconds": 2.0,
  "idleSeconds": 2.5,
  "requireForeground": true,
  "requireTitleMatch": true,
  "strictDraftCheck": true,
  "skipSubagents": true,
  "commandText": "/compact",
  "notifyOnSkip": true,
  "noticeStyle": "card",
  "desktopToast": false,
  "deduplicateWithCompactGuard": true,
  "accountSwitchGuard": "guard",
  "accountSwitchThreshold": "40%",
  "idleColdReadMinutes": 0,
  "idleColdReadMode": "advise",
  "idleColdReadThreshold": "35%",
  "autoHandoffMode": "off",
  "autoHandoffMaxPerHour": 3,
  "autoHandoffMaxPerDay": 12,
  "autoHandoffMinIntervalSeconds": 600,
  "autoHandoffMaxChainDepth": 3,
  "headlessHandoffFallback": false,
  "headlessHandoffThreshold": "70%",
  "headlessHandoffMinGenCount": 6,
  "headlessHandoffStallSeconds": 300,
  "afkAutoFocus": false,
  "afkIdleSeconds": 45,
  "dryRun": false,
  "language": "auto",
  "thresholdsByModel": {}
}
```

> **Using Antigravity CLI (`agy` v1.5.15+)?** Use Google's official native env var instead: `export AGY_CLI_AUTO_COMPACT_OVERRIDE=280K` (or `55%`).

---

## Running Tests

```bash
python -m unittest discover -s tests -v
```

---

## License

[MIT](./LICENSE) © 2026 YOIMIYA66
