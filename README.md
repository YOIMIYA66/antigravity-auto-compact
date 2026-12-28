<div align="center">
  <img src="./assets/logo.svg" width="128" height="128" alt="Auto-Compact Logo" />
  <h1>Auto-Compact</h1>
  <p><strong>Low-Risk, Wait-for-Focus, 5-Gate Automatic <code>/compact</code> Plugin for Google Antigravity Desktop</strong></p>

  <p>
    <a href="./README_zh.md">中文文档</a> ·
    <a href="#architecture">Architecture</a> ·
    <a href="#empirical-defaults-512k-replay">Empirical Defaults</a> ·
    <a href="#the-5-safety-gates">5 Safety Gates</a> ·
    <a href="#auto-compact-vs-compact-guard">Plugin Matrix</a> ·
    <a href="#quick-install">Quick Install</a> ·
    <a href="#configuration-4-persistent-layers">Configuration</a>
  </p>

  <p>
    <a href="https://github.com/YOIMIYA66/antigravity-auto-compact/actions/workflows/ci.yml"><img src="https://github.com/YOIMIYA66/antigravity-auto-compact/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
    <img src="https://img.shields.io/badge/Model_Token_Injection-0_tokens-10B981?style=flat-square" alt="0 Token Injection" />
    <img src="https://img.shields.io/badge/Client_Patching_%2F_Undocumented_RPC-None-38BDF8?style=flat-square" alt="No Client Patching" />
    <img src="https://img.shields.io/badge/Platforms-Windows_%26_macOS_(5--Gate_Parity)-8B5CF6?style=flat-square" alt="Win & macOS Parity" />
    <img src="https://img.shields.io/badge/Dependencies-Python_3_Stdlib_Only-6366F1?style=flat-square" alt="Zero Dependencies" />
    <img src="https://img.shields.io/badge/License-MIT-F59E0B?style=flat-square" alt="MIT License" />
  </p>
</div>

---

## Why Auto-Compact?

Google Antigravity Desktop's built-in auto-compaction only fires near **`~495k–512k` (`~97%`)**, and desktop App hooks currently cannot invoke `/compact` natively inside the executor loop.

**Auto-Compact v1.2** bridges that gap using the **lowest-risk local architecture possible**:
1. **Zero client binary patching, zero Electron DOM injection, zero undocumented internal RPCs, zero network calls.**
2. **Official `Stop` + `PreInvocation` lifecycle hooks** read local SQLite strictly read-only (`?mode=ro`).
3. **Wait-for-Focus Window (`180s` default)**: if the agent finishes while you are in Chrome, VS Code, or another app, the single-instance detached worker gently polls every `2s` without stealing focus or touching your clipboard — aborting immediately if SQLite shows a new turn or manual `/compact`, and triggering cleanly the moment you return to that Antigravity tab.
4. **Full 5-gate parity on both Windows and macOS** before sending Antigravity's official **`Ctrl/Cmd+I` → `/compact ` → `Enter`** sequence — identical to typing `/compact` by hand.

> Pairs seamlessly with our 100% zero-automation reminder plugin **[Compact Guard](https://github.com/YOIMIYA66/antigravity-compact-guard)** (`48%` early heads-up → `55%` safe auto-compact → `62%` redline fallback, with automatic cross-plugin card deduplication!).

---

## Architecture

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./assets/architecture-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="./assets/architecture-light.svg" />
  <img src="./assets/architecture-light.svg" alt="Auto-Compact v1.2 Wait-for-Focus and 5-Gate Pipeline" width="100%" />
</picture>

---

## What's New in v1.2.0

- **Deferred "Wait-for-Focus" Window (`waitForFocusSeconds: 180`, `focusPollSeconds: 2.0`) + Atomic Lockfile**: Eliminates `not_foreground` misses when you switch windows while the agent runs. Uses an atomic per-conversation worker lockfile (`O_CREAT | O_EXCL` + stale-PID reclamation) so concurrent `Stop` events never stack duplicate pollers.
- **Cross-Locale & Remote Control (Web / Mobile) Fix**: Hook stdin is decoded strictly as UTF-8 bytes and hook stdout emits pure ASCII-escaped JSON (`ensure_ascii=True`), eliminating Windows `cp936`/CJK `protojson` UTF-8 rejections so zero-injection skip/handoff cards render reliably across **Desktop App, Web Remote Control, and Antigravity Mobile**.
- **Full 5-Gate Parity on macOS**: Added `ioreg -c IOHIDSystem` (`HIDIdleTime`) idle verification plus non-destructive clipboard-safe draft checking via `osascript` `clipboard info` + `pbpaste`/`pbcopy` (preserving text clipboards and safely skipping images/files).
- **4-Layer Configuration & Per-Model Overrides (`thresholdsByModel`)**: Supports workspace-level `.agents/auto-compact.json` plus per-model substring overrides (e.g., separate triggers/cooldowns for `"claude"` vs `"gemini"`).
- **Dual-Plugin Deduplication**: Automatically coordinates with **[Compact Guard](https://github.com/YOIMIYA66/antigravity-compact-guard)** so duplicate `handoff` or same-turn skip cards are suppressed cleanly.
- **Bundled Skill (`skills/auto-compact/SKILL.md`) & `--doctor` CLI**: Out-of-the-box chat prompts plus one-command diagnostics including read-only live foreground window/title probing and recent outcome history.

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

Auto-Compact refuses to send a single keystroke unless **all 5 gates pass** (polling gently up to `waitForFocusSeconds` before timing out):

| Gate | Windows Implementation | macOS Implementation | If It Fails |
| :--- | :--- | :--- | :--- |
| **1. Idle Turn & Live DB Re-Check** | `Stop` (`NO_TOOL_CALL` + `fullyIdle`) + live SQLite re-check every poll | Identical | Aborts immediately (`db_changed`). |
| **2. Foreground Window Check** | `GetForegroundWindow` + `QueryFullProcessImageNameW` (`antigravity.exe`) | `System Events` frontmost app (`Antigravity`) | Never steals focus; waits up to `180s`, then 0-token card. |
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
| **Automatic `/compact` Execution** | Yes (Wait-for-Focus + 5 gates, Win & macOS) | No (manual `/compact`) |
| **Web / Mobile Remote Control** | Yields safely + inline skip cards | Full inline cards across all tiers |
| **Cold-Cache-Miss Diagnostic (`>=180K`)** | Pair with Compact Guard | Built-in (`coldMissEnabled`) |
| **Dual-Plugin Deduplication** | Auto-syncs with Compact Guard | Auto-syncs with Auto-Compact |
| **Recommended Paired Setup** | `trigger: 55%`, `waitForFocus: 180s` | `sweetSpot: 48%`, `hardCeiling: 62%` |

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
1. **Environment variables** (`AUTO_COMPACT_TRIGGER=280K`, `AUTO_COMPACT_WAIT_FOR_FOCUS_SEC=180`, etc.)
2. **User persistent config** (`~/.gemini/config/auto-compact.json` — **survives `git pull`!**)
3. **Workspace config** (`<repo>/.agents/auto-compact.json` — shareable per-project overrides)
4. **Bundled empirical defaults** (`config.json`)

Per-model overrides in `thresholdsByModel` apply on top using longest case-insensitive substring match against the active model name.

### One-Command CLI Customization & Diagnostics

```bash
# Run full diagnostics (config layers, live foreground/title probe, recent outcomes)
python ~/.gemini/config/plugins/auto-compact/scripts/auto_compact.py --doctor

# View effective config and resolved token counts on 512K
python ~/.gemini/config/plugins/auto-compact/scripts/auto_compact.py --show

# Customize with % OR exact tokens (persisted to ~/.gemini/config/auto-compact.json)
python ~/.gemini/config/plugins/auto-compact/scripts/auto_compact.py --set trigger=280K --set waitForFocusSeconds=180 --set cooldownSeconds=900
python ~/.gemini/config/plugins/auto-compact/scripts/auto_compact.py --set 'thresholdsByModel={"claude":{"trigger":"62%","cooldownSeconds":1200}}'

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
  "idleSeconds": 2.5,
  "waitForFocusSeconds": 180,
  "focusPollSeconds": 2.0,
  "requireForeground": true,
  "requireTitleMatch": true,
  "strictDraftCheck": true,
  "skipSubagents": true,
  "commandText": "/compact ",
  "notifyOnSkip": true,
  "deduplicateWithCompactGuard": true,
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
