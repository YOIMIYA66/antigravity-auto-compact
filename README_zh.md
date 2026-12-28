<div align="center">
  <img src="./assets/logo.svg" width="128" height="128" alt="Auto-Compact Logo" />
  <h1>Auto-Compact</h1>
  <p><strong>Google Antigravity 桌面端低风险、五重安全闸门自动 <code>/compact</code> 插件</strong></p>

  <p>
    <a href="./README.md">English</a> ·
    <a href="#五重安全闸门">五重安全闸门</a> ·
    <a href="#坦诚的风险边界">风险边界</a> ·
    <a href="#一分钟安装">快速安装</a> ·
    <a href="#自定义配置">自定义配置</a>
  </p>

  <p>
    <img src="https://img.shields.io/badge/模型_Token_注入-0_tokens-10B981?style=flat-square" alt="0 Token 注入" />
    <img src="https://img.shields.io/badge/改客户端_%2F_未公开_RPC-绝不触碰-38BDF8?style=flat-square" alt="不改客户端" />
    <img src="https://img.shields.io/badge/安全防线-5_重实时闸门-8B5CF6?style=flat-square" alt="五重安全闸门" />
    <img src="https://img.shields.io/badge/运行依赖-仅_Python_3_标准库-6366F1?style=flat-square" alt="零依赖" />
    <img src="https://img.shields.io/badge/License-MIT-F59E0B?style=flat-square" alt="MIT License" />
  </p>
</div>

---

## 为什么做 Auto-Compact？

Google Antigravity 桌面端 App 的内置自动压缩要拖到 **`~495k–512k`（`~97%`）** 才触发，而官方 Hook 目前无法在执行循环内直接调用 `/compact`。

**Auto-Compact** 采用**能实现真·自动压缩前提下风险最低的纯本地架构**：
1. **绝不修改客户端二进制、绝不注入 Electron DOM、绝不调用未公开内部 RPC、绝不联网**。
2. 借助官方 `Stop` + `PreInvocation` Hook，以严格只读模式（`?mode=ro`）读取本地会话统计。
3. 当回合彻底结束且上下文达到阈值（默认 **`50%`**，512K 窗口约 `256k`）时，拉起一个 3 秒即退的独立桌面助手，**全部通过 5 重安全闸门后**，才向当前输入框发送官方快捷键 **`Ctrl+I` → `/compact ` → `Enter`** —— 服务端视角与你亲手敲 `/compact` 回车 **100% 完全等价**。

> 如果你想要 **完全零自动按键、纯行内卡片提醒** 的版本，请搭配使用姊妹插件 **[Compact Guard](https://github.com/YOIMIYA66/antigravity-compact-guard)**（两者可完美共存）。

---

## 五重安全闸门

只要以下任意一道闸门未通过，Auto-Compact 就会**立即安全放弃，绝不发送任何按键**：

| 安全闸门 | 校验内容 | 未通过时的行为 |
| :--- | :--- | :--- |
| **1. 回合空闲 + 实时 DB 复核** | 仅在官方 `Stop` Hook 的 `NO_TOOL_CALL` + `fullyIdle=true` 触发；等待 `1.5s` 让 UI 进入空闲后再次复核 SQLite，避免与新回合或手动压缩撞车。 | 静默放弃。 |
| **2. 前台窗口核验（绝不抢焦点）** | 核验系统当前前台进程必须是 `Antigravity.exe`（macOS 为 `Antigravity`）。你正在用浏览器、VS Code 或微信时**绝不抢窗口焦点**。 | 安全跳过，下轮用 0-Token 卡片告知原因。 |
| **3. 当前对话标签页匹配（防误压）** | 比对前台 Antigravity 窗口标题与 `conversation_summaries.db` 中该 `conversationId` 的真实标题。**就算你在 Antigravity 里切到了别的对话标签页，也绝不会压错会话！** | 安全跳过（`different_tab`）。 |
| **4. 键鼠空闲与修饰键检查** | 校验键鼠已空闲 `>= 2.5s`（Win32 `GetLastInputInfo`），且无 `Ctrl`/`Alt`/`Shift`/`Win` 或鼠标按键按下。 | 安全跳过（`user_active`）。 |
| **5. 无损草稿 & 剪贴板保护 + 中文输入法免疫** | 用官方 **`Ctrl+I`**（非 `Ctrl+L`，避免引用选中文本）聚焦输入框，非破坏性检查输入框是否完全为空并原样还原文本剪贴板；**如果剪贴板里是截图或文件，直接安全跳过绝不覆盖！** 发送文本采用 Win32 `KEYEVENTF_UNICODE`，**完全免疫中文输入法（绝不会把 `/compact` 打成顿号或拼音）**。 | 保护草稿/剪贴板不动（`draft_present` / `clipboard_non_text`）。 |

额外防刷屏与防老化机制：
- **单周期只触发 1 次**：触发后锁定当前周期，直到上下文经 `/compact` 回落至 `< 25%` 才解锁（叠加 `600s` 冷却）。
- **老化自动停机**：单会话累计压缩达到 **`4` 次**后自动暂停自动压缩，下轮用 0-Token 卡片提醒你做 `handoff` 开新会话，避免底座越压越胖。
- **自动跳过子 Agent**：自动忽略 `nesting_depth > 0` 的子 Agent 线程。

---

## 坦诚的风险边界

- **封号 / 合规风险 ≈ 0**：不改客户端、不碰未公开接口、不刷高频请求；在谷歌服务端看来就是你每 30–60 分钟手动敲了一次 `/compact`。
- **本地 UX 低风险（透明告知）**：
  - 本质是本地 OS 级安全辅助按键（Windows 纯 `ctypes` Win32 API，零依赖；macOS 走 `osascript`，需系统辅助功能权限）。
  - 如果 AI 干活期间你把 Antigravity 切到了后台，第 2 道闸门会为了不抢焦点而主动礼让跳过，下轮再给提醒。
  - 由于包含本地桌面输入合成，此类插件不会通过谷歌官方插件市场审核，因此通过 **GitHub 开源**分发。
- **强烈建议先试 `dryRun: true`**：把 `config.json` 中 `"dryRun"` 改成 `true`，即可实机验证全部 5 道闸门而不发送任何按键。

> **如果你用 Antigravity CLI（`agy` v1.5.15+）：**
> CLI 端无需任何桌面辅助，直接配置官方原生环境变量即可：
> ```bash
> export AGY_CLI_AUTO_COMPACT_OVERRIDE=240K   # 也支持百分比，如 48%
> ```

---

## 一分钟安装

### 环境要求

- **Google Antigravity 桌面端 App**（Windows 10/11 原生完整支持；macOS 需开启辅助功能权限）
- 系统 `PATH` 中有 **Python 3.8+**（`python`、`python3` 或 `py -3` 均可；**零第三方依赖**）

### Windows (PowerShell)

```powershell
git clone https://github.com/YOIMIYA66/antigravity-auto-compact.git "$env:USERPROFILE\.gemini\config\plugins\auto-compact"
```

### macOS

```bash
git clone https://github.com/YOIMIYA66/antigravity-auto-compact.git ~/.gemini/config/plugins/auto-compact
```

安装后可在 Antigravity 的 **Plugins → Installed → Auto-Compact** 中随时一键开关。

---

## 自定义配置

编辑插件目录下的 `config.json`（也支持 `AUTO_COMPACT_*` 环境变量覆盖）：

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

| 配置项 | 默认值 | 说明 |
| :--- | :---: | :--- |
| `triggerPct` | `50` | 触发自动压缩的上下文占比（512K 窗口下约 `256k`）。 |
| `resetBelowPct` | `25` | 压缩回落到此比例以下后自动重置周期锁。 |
| `cooldownSeconds` | `600` | 触发后最短冷却时间（前台/键鼠等软跳过则 `60s` 后可重试）。 |
| `maxAutoCompactions` | `4` | 单会话自动压缩上限，达到后自动停用并提醒 `handoff`。 |
| `settleDelaySeconds` | `1.5` | `Stop` 结束后等待 UI 进入空闲状态的缓冲秒数。 |
| `idleSeconds` | `2.5` | 要求用户键鼠空闲至少该秒数才执行。 |
| `requireForeground` | `true` | 仅当 Antigravity 在前台时才触发（绝不抢焦点）。 |
| `requireTitleMatch` | `true` | 仅当当前激活标签页标题匹配本会话时才触发（防压错会话）。 |
| `strictDraftCheck` | `true` | 严格检查输入框为空，遇到图片/文件剪贴板直接跳过。 |
| `dryRun` | `false` | 演练模式：跑完 5 道闸门并记录日志，但不发真实按键。 |
| `language` | `"auto"` | `"auto"` 自动识别中英文，也可固定 `"zh"` 或 `"en"`。 |

---

## 运行测试

```bash
python -m unittest discover -s tests -v
```

---

## 开源协议

[MIT](./LICENSE) © 2026 YOIMIYA66
