<div align="center">
  <img src="./assets/logo.svg" width="128" height="128" alt="Auto-Compact Logo" />
  <h1>Auto-Compact</h1>
  <p><strong>Low-Risk, 5-Gate Automatic <code>/compact</code> Plugin for Google Antigravity Desktop</strong></p>

  <p>
    <a href="./README_zh.md">中文文档</a> ·
    <a href="#the-5-safety-gates">5 Safety Gates</a> ·
    <a href="#honest-risk-boundary">Risk Boundary</a> ·
    <a href="#quick-install">Quick Install</a> ·
    <a href="#configuration">Configuration</a>
  </p>

  <p>
    <img src="https://img.shields.io/badge/Model_Token_Injection-0_tokens-10B981?style=flat-square" alt="0 Token Injection" />
    <img src="https://img.shields.io/badge/Client_Patching_%2F_Undocumented_RPC-None-38BDF8?style=flat-square" alt="No Client Patching" />
    <img src="https://img.shields.io/badge/Safety_Gates-5_Live_Checks-8B5CF6?style=flat-square" alt="5 Safety Gates" />
    <img src="https://img.shields.io/badge/Dependencies-Python_3_Stdlib_Only-6366F1?style=flat-square" alt="Zero Dependencies" />
    <img src="https://img.shields.io/badge/License-MIT-F59E0B?style=flat-square" alt="MIT License" />
  </p>
</div>

---

## Why Auto-Compact?

Google Antigravity Desktop's built-in auto-compaction only fires near **`~495k–512k` (`~97%`)**, and desktop App hooks currently cannot invoke `/compact` natively inside the executor loop.

**Auto-Compact** bridges that gap using the **lowest-risk local architecture possible**:
1. **Zero client binary patching, zero Electron DOM injection, zero undocumented internal RPCs, zero network calls.**
2. **Official `Stop` + `PreInvocation` lifecycle hooks** read your local conversation SQLite strictly read-only (`?mode=ro`).
3. When a turn completes cleanly at your threshold (default **`50%`**, `~256k` on a 512K window), a short-lived detached OS helper passes **5 strict desktop safety gates** before sending Antigravity's official **`Ctrl+I` → `/compact ` → `Enter`** sequence — completely identical to typing `/compact` by hand.

> Looking for a **100% zero-automation, pure reminder-only** companion? Check out our sister plugin **[Compact Guard](https://github.com/YOIMIYA66/antigravity-compact-guard)** (the two work great together!).

---

## The 5 Safety Gates

Auto-Compact refuses to send a single keystroke unless **every single gate passes**:

| Gate | What It Verifies | What Happens If It Fails |
| :--- | :--- | :--- |
| **1. Idle Turn & Live DB Re-Check** | Official `Stop` hook only triggers on `NO_TOOL_CALL` + `fullyIdle == true`; after a `1.5s` settle delay, re-verifies SQLite (`gen_metadata` + compaction count) so it never races a new turn or manual `/compact`. | Aborts silently. |
| **2. Foreground Window Check** | Verifies the active OS foreground process is literally `Antigravity` (`GetForegroundWindow` on Windows / `System Events` on macOS). **Never steals window focus.** | Aborts safely; shows a 0-token inline notice next turn. |
| **3. Active Conversation Tab Match** | Compares the foreground Antigravity window title against `conversation_summaries.db`'s title for this exact `conversationId`. **Never compacts the wrong tab.** | Aborts safely (`different_tab`). |
| **4. User Idle & Key-State Check** | Verifies `>= 2.5s` since last keyboard/mouse input (`GetLastInputInfo`) and zero modifier keys (`Ctrl`/`Alt`/`Shift`/`Win`) or mouse buttons pressed. | Aborts safely (`user_active`). |
| **5. Non-Destructive Draft & Clipboard Guard** | Focuses composer via official **`Ctrl+I`** (not `Ctrl+L`, which quotes selections) and verifies the composer is **100% empty** while preserving text clipboard — and **immediately aborts without touching clipboard** if clipboard holds an image or file! Uses `KEYEVENTF_UNICODE` on Windows so **Chinese/CJK IMEs never mangle `/compact `**. | Preserves draft/clipboard untouched (`draft_present` / `clipboard_non_text`). |

Additional anti-loop guardrails:
- **Once per compaction cycle**: Won't trigger again until `/compact` actually reduces context below `25%` (plus `600s` cooldown).
- **Session-aging auto-pause**: Automatically pauses auto-compact once a conversation reaches **`4` compactions**, showing a 0-token `user_markdown` card recommending a clean `handoff` + fresh thread instead of compounding summary bloat.
- **Skips subagents automatically**: Ignores child threads (`nesting_depth > 0`).

---

## Architecture

```mermaid
flowchart LR
    A["Turn Finishes<br/>(Official Stop Hook · NO_TOOL_CALL)"] --> B["Read-Only SQLite Check<br/>&gt;= 50% · Top-Level · &lt; 4 Compactions"]
    B -- Not Eligible --> Z["Return {decision: allow}"]
    B -- Eligible --> C["Spawn Short-Lived Worker<br/>Return allow Immediately"]
    C --> D["Wait 1.5s &amp; Run 5 Safety Gates<br/>DB · Foreground · Tab Title · Idle · Empty Draft"]
    D -- Any Gate Fails --> E["Abort Safely &amp; Log Skip Reason<br/>Show 0-Token Card Next Turn"]
    D -- All 5 Pass --> F["Send Ctrl+I → /compact → Enter<br/>(Win32 KEYEVENTF_UNICODE · IME-Safe)"]
```

---

## Honest Risk Boundary

- **Account-ban / ToS risk — Negligible (`≈ 0`)**: Does not patch Antigravity, does not intercept traffic, does not call undocumented RPCs, and only triggers `/compact` at most once per 30–60 minute conversation cycle via normal desktop input — indistinguishable from pressing `/compact` yourself.
- **Local UX risk — Low & Transparent**:
  - Uses local OS input synthesis (`SendInput` on Windows, `osascript` on macOS — macOS requires granting Accessibility permission).
  - If you alt-tab away while the agent works, Gate 2 deliberately refuses to steal focus and leaves a 0-token explanation card instead.
  - Because it uses OS input synthesis, this plugin is distributed via **GitHub** (not the official Antigravity Marketplace).
- **Try `dryRun: true` first!** Set `"dryRun": true` in `config.json` to test all 5 safety gates on your machine without sending any keystrokes.

> **Using Antigravity CLI (`agy` v1.5.15+)?**
> You don't need OS automation at all on CLI — set Google's official native env var:
> ```bash
> export AGY_CLI_AUTO_COMPACT_OVERRIDE=240K   # or 48%
> ```

---

## Quick Install

### Prerequisites

- **Google Antigravity Desktop App** (Windows 10/11 primary; macOS best-effort with Accessibility enabled)
- **Python 3.8+** on `PATH` (`python`, `python3`, or `py -3`; zero third-party packages required)

### Windows (PowerShell)

```powershell
git clone https://github.com/YOIMIYA66/antigravity-auto-compact.git "$env:USERPROFILE\.gemini\config\plugins\auto-compact"
```

### macOS

```bash
git clone https://github.com/YOIMIYA66/antigravity-auto-compact.git ~/.gemini/config/plugins/auto-compact
```

Open **Plugins → Installed → Auto-Compact** in Antigravity to toggle it on or off anytime.

---

## Configuration

Edit `config.json` in the plugin directory (or override via `AUTO_COMPACT_*` environment variables):

```json
{
  "enabled": true,
  "triggerPct": 50,
  "resetBelowPct": 25,
  "cooldownSeconds": 600,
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

| Field | Default | Description |
| :--- | :---: | :--- |
| `triggerPct` | `50` | Context usage % that triggers auto-compact (`~256k` on 512K window). |
| `resetBelowPct` | `25` | Resets cycle lock after `/compact` brings context below this %. |
| `cooldownSeconds` | `600` | Minimum cooldown between cycles (`60s` retry cooldown on soft foreground/idle skips). |
| `maxAutoCompactions` | `4` | Auto-pauses after N compactions and suggests a fresh `handoff` thread. |
| `settleDelaySeconds` | `1.5` | Wait after `Stop` hook so UI cleanly transitions to Idle. |
| `idleSeconds` | `2.5` | Required keyboard/mouse idle time before touching composer. |
| `requireForeground` | `true` | Only trigger if Antigravity Desktop is the foreground window. |
| `requireTitleMatch` | `true` | Only trigger if foreground window title matches this conversationId. |
| `strictDraftCheck` | `true` | Verify composer is empty without touching non-text clipboard items. |
| `dryRun` | `false` | Run all 5 gates and log outcome without sending keystrokes. |
| `language` | `"auto"` | `"auto"` (matches prompt language), `"en"`, or `"zh"`. |

---

## Running Tests

```bash
python -m unittest discover -s tests -v
```

---

## License

[MIT](./LICENSE) © 2026 YOIMIYA66
