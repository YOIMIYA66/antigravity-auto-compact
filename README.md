<div align="center">
  <img src="./assets/logo.svg" width="128" height="128" alt="Auto-Compact Logo" />
  <h1>Auto-Compact</h1>
  <p><strong>Low-Risk, 5-Gate, Fully Customizable Automatic <code>/compact</code> Plugin for Google Antigravity Desktop</strong></p>

  <p>
    <a href="./README_zh.md">中文文档</a> ·
    <a href="#empirical-defaults-512k-replay">Empirical Defaults</a> ·
    <a href="#the-5-safety-gates">5 Safety Gates</a> ·
    <a href="#quick-install">Quick Install</a> ·
    <a href="#configuration-3-persistent-layers">Configuration</a>
  </p>

  <p>
    <img src="https://img.shields.io/badge/Model_Token_Injection-0_tokens-10B981?style=flat-square" alt="0 Token Injection" />
    <img src="https://img.shields.io/badge/Client_Patching_%2F_Undocumented_RPC-None-38BDF8?style=flat-square" alt="No Client Patching" />
    <img src="https://img.shields.io/badge/Thresholds-Custom_%25_or_Tokens-8B5CF6?style=flat-square" alt="Custom Thresholds" />
    <img src="https://img.shields.io/badge/Dependencies-Python_3_Stdlib_Only-6366F1?style=flat-square" alt="Zero Dependencies" />
    <img src="https://img.shields.io/badge/License-MIT-F59E0B?style=flat-square" alt="MIT License" />
  </p>
</div>

---

## Why Auto-Compact?

Google Antigravity Desktop's built-in auto-compaction only fires near **`~495k–512k` (`~97%`)**, and desktop App hooks currently cannot invoke `/compact` natively inside the executor loop.

**Auto-Compact** bridges that gap using the **lowest-risk local architecture possible**:
1. **Zero client binary patching, zero Electron DOM injection, zero undocumented internal RPCs, zero network calls.**
2. **Official `Stop` + `PreInvocation` lifecycle hooks** read local SQLite strictly read-only (`?mode=ro`).
3. **Zero hardcoded thresholds**: every trigger, cooldown, call-floor, and cap is user-customizable via percentage (`"55%"`) OR exact tokens (`"280K"`, `"0.3M"`, `280000`), persisted in `~/.gemini/config/auto-compact.json` so `git pull` never overwrites your preferences.
4. When a turn ends cleanly past your threshold, a short-lived detached helper passes **5 live desktop safety gates** before sending Antigravity's official **`Ctrl+I` → `/compact ` → `Enter`** sequence — identical to typing `/compact` by hand.

> Pairs seamlessly with our 100% zero-automation reminder plugin **[Compact Guard](https://github.com/YOIMIYA66/antigravity-compact-guard)** (`48%` early heads-up → `55%` safe auto-compact → `62%` redline fallback!).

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

Auto-Compact refuses to send a single keystroke unless **all 5 gates pass**:

| Gate | What It Verifies | If It Fails |
| :--- | :--- | :--- |
| **1. Idle Turn & Live DB Re-Check** | Official `Stop` hook requires `NO_TOOL_CALL` + `fullyIdle == true`; after `settleDelaySeconds`, re-verifies SQLite (`gen_metadata` + compaction count). | Aborts silently. |
| **2. Foreground Window Check** | Active OS foreground process must be `Antigravity` (`GetForegroundWindow` / `System Events`). **Never steals window focus.** | Aborts safely; 0-token card next turn. |
| **3. Active Conversation Tab Match** | Foreground Antigravity window title must match `conversation_summaries.db` for this exact `conversationId`. **Never compacts the wrong tab.** | Aborts safely (`different_tab`). |
| **4. User Idle & Key-State Check** | `>= idleSeconds` since last keyboard/mouse input (`GetLastInputInfo`) and zero modifier keys or mouse buttons pressed. | Aborts safely (`user_active`). |
| **5. Draft & Clipboard Guard + IME Immunity** | Focuses composer via official **`Ctrl+I`**, verifies composer is **100% empty** while restoring text clipboard (aborts without touching non-text image/file clipboards), and types via Win32 `KEYEVENTF_UNICODE` (**immune to Chinese/CJK IMEs**). | Preserves draft & clipboard untouched. |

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

---

## Configuration (3 Persistent Layers)

Settings resolve in order (highest priority wins):
1. **Environment variables** (`AUTO_COMPACT_TRIGGER=280K`, `AUTO_COMPACT_COOLDOWN_SEC=900`, etc.)
2. **User persistent config** (`~/.gemini/config/auto-compact.json` — **survives `git pull`!**)
3. **Bundled empirical defaults** (`config.json`)

### One-Command CLI Customization

```bash
# View effective config and resolved token counts on 512K
python ~/.gemini/config/plugins/auto-compact/scripts/auto_compact.py --show

# Customize with % OR exact tokens (persisted to ~/.gemini/config/auto-compact.json)
python ~/.gemini/config/plugins/auto-compact/scripts/auto_compact.py --set trigger=280K --set cooldownSeconds=900
python ~/.gemini/config/plugins/auto-compact/scripts/auto_compact.py --set trigger=60% --set minCallsSinceCompact=15 --set maxAutoCompactions=5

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
  "requireForeground": true,
  "requireTitleMatch": true,
  "strictDraftCheck": true,
  "skipSubagents": true,
  "commandText": "/compact ",
  "notifyOnSkip": true,
  "dryRun": false,
  "language": "auto"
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
