<div align="center">
  <img src="./assets/logo.svg" width="128" height="128" alt="Auto-Compact Logo" />
  <h1>Auto-Compact</h1>
  <p><strong>Google Antigravity 桌面端低风险、失焦等待、五重安全闸门自动 <code>/compact</code> 插件</strong></p>

  <p>
    <a href="./README.md">English</a> ·
    <a href="#工作原理架构图">架构图</a> ·
    <a href="#实测拐点与默认阈值">实测默认阈值</a> ·
    <a href="#五重安全闸门windows--macos-完整对齐">五重安全闸门</a> ·
    <a href="#双插件协同对比">双插件对比</a> ·
    <a href="#一分钟安装">快速安装</a> ·
    <a href="#自定义配置4-层持久优先级">自定义配置</a>
  </p>

  <p>
    <a href="https://github.com/YOIMIYA66/antigravity-auto-compact/actions/workflows/ci.yml"><img src="https://github.com/YOIMIYA66/antigravity-auto-compact/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
    <img src="https://img.shields.io/badge/模型_Token_注入-0_tokens-10B981?style=flat-square" alt="0 Token 注入" />
    <img src="https://img.shields.io/badge/改客户端_%2F_未公开_RPC-绝不触碰-38BDF8?style=flat-square" alt="不改客户端" />
    <img src="https://img.shields.io/badge/平台支持-Windows_%26_macOS_(五重闸门对齐)-8B5CF6?style=flat-square" alt="双平台五重闸门" />
    <img src="https://img.shields.io/badge/运行依赖-仅_Python_3_标准库-6366F1?style=flat-square" alt="零依赖" />
    <img src="https://img.shields.io/badge/License-MIT-F59E0B?style=flat-square" alt="MIT License" />
  </p>
</div>

---

## 为什么做 Auto-Compact？

Google Antigravity 桌面端内置自动压缩要拖到 **`~495k–512k`（`~97%`）** 才触发。**Auto-Compact v1.2** 采用能实现真·自动压缩前提下风险最低的纯本地架构：

1. **绝不修改客户端二进制、绝不注入 Electron DOM、绝不调用未公开内部 RPC、绝不联网**。
2. 借助官方 `Stop` + `PreInvocation` Hook 只读本地 SQLite（`?mode=ro`）。
3. **失焦温和等待窗口（默认 `180s`）**：Agent 干活期间你可以放心切到浏览器、VS Code 或 Codex；独立单实例 Worker 每 `2s` 静默巡检（绝不抢焦点、绝不碰剪贴板），若 SQLite 发现你发了新消息或已手动压缩会**立刻退出**；一旦你切回该标签页且键鼠空闲，立即无感自动 `/compact`。
4. **Windows 与 macOS 五重安全闸门完整对齐**，全部放行后发送官方快捷键 **`Ctrl/Cmd+I` → `/compact ` → `Enter`** —— 服务端视角与你手动输入 `/compact` 回车 **100% 完全一致**。

> 可与纯提醒姊妹插件 **[Compact Guard](https://github.com/YOIMIYA66/antigravity-compact-guard)** 完美协同（`48%` 提前提醒 → `55%` 自动压缩 → `62%` 红线兜底，双插件自动去重不叠卡片）。

---

## 工作原理架构图

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./assets/architecture-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="./assets/architecture-light.svg" />
  <img src="./assets/architecture-light.svg" alt="Auto-Compact v1.2 失焦等待与五重安全闸门架构图" width="100%" />
</picture>

---

## v1.2.0 重点升级

- **失焦等待窗口（`waitForFocusSeconds: 180`）+ 单会话原子锁**：彻底解决 Agent 干活时切去其他窗口导致的 `not_foreground` 漏触发；原子锁文件（`O_CREAT | O_EXCL` + 死进程锁自动回收）确保不会叠加重复轮询进程。
- **彻底修复 Windows 中文代码页（`cp936`）导致内联卡片丢失的问题（桌面端 / 网页端 / 手机端全端生效）**：Hook 输入严格 UTF-8 解码，输出严格采用 ASCII 转义 JSON（`ensure_ascii=True`），彻底消除 Go `protojson` 报错丢弃卡片。
- **macOS 五重安全闸门完整对齐**：新增 `ioreg -c IOHIDSystem`（`HIDIdleTime`）键鼠空闲检测，以及 `osascript` `clipboard info` + `pbpaste`/`pbcopy` 非破坏性草稿检测与文本剪贴板原样还原（遇截图/文件剪贴板自动安全跳过）。
- **4 层配置 + 按模型差异化阈值（`thresholdsByModel`）**：新增项目级 `.agents/auto-compact.json` 与按模型子串匹配阈值/冷却参数。
- **双插件智能去重**：与 **[Compact Guard](https://github.com/YOIMIYA66/antigravity-compact-guard)** 同装时自动协同，同一轮绝不堆叠两张卡片。
- **内置 Skill 与 `--doctor` 一键体检**：支持对话中直接查看/调整配置，并提供 `--doctor` 只读探测当前前台窗口、标题匹配与历史触发/跳过日志。

---

## 实测拐点与默认阈值

默认配置基于 **47 个真实 512K 开发会话（15,799 次模型调用、141 次压缩、500 次冷读）** 的反事实回放校准，专门解决「**不要压太频繁，也不要不压**」的平衡点：

| 候选阈值 | 512K 占比 | 47 会话总压缩次数 | 单周期中位调用数 | 预估单周期活跃时长 | 相对 480k 省输入 | 评价 |
| :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| `200k` | `39%` | `359` | `39.0` | `~14m` | `-34.9%` | 偏频繁，容易打断心流 |
| `240k` | `47%` | `281` | `51.0` | `~19m` | `-31.0%` | 适合作为提前**提醒**（`Compact Guard`） |
| **`280k`（默认）** | **`55%`** | **`226`** | **`60.0`** | **`~22m+`** | **`-25.8%`** | **帕累托拐点：比 240k 少压 20%，又避开 300k 后陡增成本** |
| `300k` | `59%` | `208` | `62.5` | `~23m` | `-21.7%` | 频率几乎没降，成本开始陡升 |
| `480k` | `94%` | `115` | `107.0` | `~39m` | `0.0%` | 满窗冷读重创额度 |

在此基础上，默认叠加两道**防频繁压缩护栏**：`cooldownSeconds: 900`（至少间隔 15 分钟）+ `minCallsSinceCompact: 12`（距上次压缩至少完成 12 次模型调用）。所有参数均可随时自定义！

---

## 五重安全闸门（Windows & macOS 完整对齐）

只要任意一道闸门未通过，Auto-Compact 都会**绝不发送任何按键**（在 `waitForFocusSeconds` 窗口内温和等待，超时后安全退出）：

| 安全闸门 | Windows 实现 | macOS 实现 | 未通过时 |
| :--- | :--- | :--- | :--- |
| **1. 回合空闲 + 实时 DB 复核** | `Stop`（`NO_TOOL_CALL` + `fullyIdle`）+ 每轮轮询实时复核 SQLite | 完全一致 | 立即中止（`db_changed`）。 |
| **2. 前台窗口核验（绝不抢焦点）** | `GetForegroundWindow` + `QueryFullProcessImageNameW`（`antigravity.exe`） | `System Events` 前台进程（`Antigravity`） | 绝不抢焦点；最多等 `180s`，超时后下轮 0-Token 卡片告知。 |
| **3. 当前对话标签页匹配（防误压）** | 比对前台窗口标题与 `conversation_summaries.db` | 比对前台窗口标题与 `conversation_summaries.db` | 绝不误压其他标签页（`different_tab`）。 |
| **4. 键鼠空闲与修饰键检查** | `GetLastInputInfo`（`>= 2.5s`）+ `GetAsyncKeyState`（无修饰键/鼠标按下） | `ioreg -c IOHIDSystem`（`HIDIdleTime >= 2.5s`） | 礼让用户操作（`user_active`）。 |
| **5. 草稿 & 剪贴板保护 + 中文输入法免疫** | `Ctrl+I` + 非破坏性 `Ctrl+A`/`C` 哨兵校验并还原文本剪贴板；`KEYEVENTF_UNICODE` | `Cmd+I` + `clipboard info` 检测 + `pbpaste`/`pbcopy` 哨兵校验并还原 | 完整保护草稿与截图/文件剪贴板。 |

> **关于网页端 / 手机端 Remote Control**：由于桌面端按键自动化需要本机 Antigravity 桌面窗口处于前台且未锁屏，当你通过网页端或手机端远程操控、而电脑桌面处于最小化/锁屏状态时，Auto-Compact 会安全礼让并在下轮弹出 0-Token 提醒卡片（若同时安装了 Compact Guard 则自动去重）。

---

## 双插件协同对比

| 能力维度 | **Auto-Compact**（本插件） | **Compact Guard**（[姊妹插件](https://github.com/YOIMIYA66/antigravity-compact-guard)） |
| :--- | :---: | :---: |
| **模型侧 Token 注入** | `0` tokens | `0` tokens |
| **风控与合规等级** | 极低风险（官方 Hook + 本地系统按键） | 零风险（纯官方只读提醒） |
| **自动执行 `/compact`** | 支持（失焦等待 + 五重闸门，Win & macOS） | 仅提醒，由你手动执行 |
| **网页端 / 手机端 Remote Control** | 桌面最小化时安全礼让 + 跳过提醒卡片 | 全档位完整同步内联提醒卡片 |
| **高上下文冷读诊断（`>=180K`）** | 搭配 Compact Guard | 内置（`coldMissEnabled`） |
| **双插件卡片去重** | 自动识别 Compact Guard 状态 | 自动识别 Auto-Compact 状态 |
| **推荐协同配置** | `trigger: 55%`、`waitForFocus: 180s` | `sweetSpot: 48%`、`hardCeiling: 62%` |

---

## 一分钟安装

### Windows (PowerShell)

```powershell
git clone https://github.com/YOIMIYA66/antigravity-auto-compact.git "$env:USERPROFILE\.gemini\config\plugins\auto-compact"
```

### macOS

```bash
git clone https://github.com/YOIMIYA66/antigravity-auto-compact.git ~/.gemini/config/plugins/auto-compact
```
*（macOS 请在 **系统设置 → 隐私与安全性 → 辅助功能** 中授权终端/Antigravity 宿主，以便 `System Events` 读取前台标题并发送 `Cmd+I`。）*

---

## 自定义配置（4 层持久优先级）

配置按 4 层优先级生效（高优先级覆盖低优先级）：
1. **环境变量**（如 `AUTO_COMPACT_TRIGGER=280K`、`AUTO_COMPACT_WAIT_FOR_FOCUS_SEC=180`）
2. **个人持久配置文件**（`~/.gemini/config/auto-compact.json`，**`git pull` 升级插件不会覆盖**）
3. **项目级配置文件**（`<项目根目录>/.agents/auto-compact.json`）
4. **插件内置实测默认**（`config.json`）

`thresholdsByModel` 会在上述基础上按当前模型名（不区分大小写、最长子串优先）进行模型级覆盖。

### 一条命令体检 / 查看 / 修改 / 重置配置

```bash
# 一键全面体检（配置层级、前台窗口实时探测、近期触发/跳过记录）
python ~/.gemini/config/plugins/auto-compact/scripts/auto_compact.py --doctor

# 查看当前生效配置（及 512K 窗口下的换算值）
python ~/.gemini/config/plugins/auto-compact/scripts/auto_compact.py --show

# 自由使用百分比或具体 Token 数修改（自动保存到 ~/.gemini/config/auto-compact.json）
python ~/.gemini/config/plugins/auto-compact/scripts/auto_compact.py --set trigger=280K --set waitForFocusSeconds=180 --set cooldownSeconds=900
python ~/.gemini/config/plugins/auto-compact/scripts/auto_compact.py --set 'thresholdsByModel={"claude":{"trigger":"62%","cooldownSeconds":1200}}'

# 演练模式：跑完 5 道安全闸门但不发真实按键
python ~/.gemini/config/plugins/auto-compact/scripts/auto_compact.py --set dryRun=true

# 一键恢复实测默认
python ~/.gemini/config/plugins/auto-compact/scripts/auto_compact.py --reset
```

### 默认 `config.json`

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

> **如果你用 Antigravity CLI（`agy` v1.5.15+）**：CLI 端直接用官方原生环境变量 `export AGY_CLI_AUTO_COMPACT_OVERRIDE=280K`（或 `55%`）即可。

---

## 运行测试

```bash
python -m unittest discover -s tests -v
```

---

## 开源协议

[MIT](./LICENSE) © 2026 YOIMIYA66
