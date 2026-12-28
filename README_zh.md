<div align="center">
  <img src="./assets/logo.svg" width="128" height="128" alt="Auto-Compact Logo" />
  <h1>Auto-Compact</h1>
  <p><strong>Google Antigravity 桌面端低风险、五重安全闸门、全自定义自动 <code>/compact</code> 插件</strong></p>

  <p>
    <a href="./README.md">English</a> ·
    <a href="#实测拐点与默认阈值">实测默认阈值</a> ·
    <a href="#五重安全闸门">五重安全闸门</a> ·
    <a href="#一分钟安装">快速安装</a> ·
    <a href="#自定义配置升级不丢配置">自定义配置</a>
  </p>

  <p>
    <img src="https://img.shields.io/badge/模型_Token_注入-0_tokens-10B981?style=flat-square" alt="0 Token 注入" />
    <img src="https://img.shields.io/badge/改客户端_%2F_未公开_RPC-绝不触碰-38BDF8?style=flat-square" alt="不改客户端" />
    <img src="https://img.shields.io/badge/阈值设置-支持自定义_%25_或_Token-8B5CF6?style=flat-square" alt="自定义阈值" />
    <img src="https://img.shields.io/badge/运行依赖-仅_Python_3_标准库-6366F1?style=flat-square" alt="零依赖" />
    <img src="https://img.shields.io/badge/License-MIT-F59E0B?style=flat-square" alt="MIT License" />
  </p>
</div>

---

## 为什么做 Auto-Compact？

Google Antigravity 桌面端内置自动压缩要拖到 **`~495k–512k`（`~97%`）** 才触发。**Auto-Compact** 采用能实现真·自动压缩前提下风险最低的纯本地架构：

1. **绝不修改客户端二进制、绝不注入 Electron DOM、绝不调用未公开内部 RPC、绝不联网**。
2. 借助官方 `Stop` + `PreInvocation` Hook 只读本地 SQLite（`?mode=ro`）。
3. **全参数可自定义、绝不写死**：支持**百分比（`"55%"`）或精确 Token（`"280K"`、`"0.3M"`、`280000`）**，个人配置保存在 `~/.gemini/config/auto-compact.json`，`git pull` 更新插件绝不覆盖。
4. 回合彻底空闲后，通过 **5 道实时安全闸门**才发送官方快捷键 **`Ctrl+I` → `/compact ` → `Enter`** —— 服务端视角与你手动输入 `/compact` 回车 **100% 完全一致**。

> 可与纯提醒姊妹插件 **[Compact Guard](https://github.com/YOIMIYA66/antigravity-compact-guard)** 完美协同（`48%` 提前提醒 → `55%` 自动压缩 → `62%` 红线兜底）。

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

在此基础上，默认叠加两道**防频繁压缩护栏**：`cooldownSeconds: 900`（至少间隔 15 分钟）+ `minCallsSinceCompact: 12`（距上次压缩至少完成 12 次模型调用，防止刚压完贴了个大文件就立刻回弹二次压缩）。所有参数均可在配置文件或 CLI 中随时改！

---

## 五重安全闸门

只要任意一道闸门未通过，Auto-Compact 都会**立即安全放弃，绝不发送任何按键**：

| 安全闸门 | 校验内容 | 未通过时 |
| :--- | :--- | :--- |
| **1. 回合空闲 + 实时 DB 复核** | 官方 `Stop` 必须为 `NO_TOOL_CALL` 且 `fullyIdle=true`；缓冲 `1.5s` 后二次核验 SQLite 未发生新回合/已压缩。 | 静默放弃。 |
| **2. 前台窗口核验（绝不抢焦点）** | 当前前台进程必须是 `Antigravity.exe`（macOS 为 `Antigravity`）。 | 安全跳过，下轮 0-Token 卡片告知。 |
| **3. 当前对话标签页匹配（防误压）** | 比对前台窗口标题与 `conversation_summaries.db` 中本会话标题，**绝不误压其他标签页**。 | 安全跳过（`different_tab`）。 |
| **4. 键鼠空闲与修饰键检查** | 键鼠空闲 `>= 2.5s` 且未按住 `Ctrl`/`Alt`/`Shift`/`Win`/鼠标键。 | 安全跳过（`user_active`）。 |
| **5. 草稿 & 剪贴板保护 + 中文输入法免疫** | 用官方 **`Ctrl+I`** 聚焦，非破坏性确认输入框为空并原样还原文本剪贴板（遇到截图/文件剪贴板直接跳过）；Win32 `KEYEVENTF_UNICODE` 发送，**彻底免疫中文输入法**。 | 完整保护草稿与剪贴板。 |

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

---

## 自定义配置（升级不丢配置）

配置按 3 层优先级生效（高优先级覆盖低优先级）：
1. **环境变量**（如 `AUTO_COMPACT_TRIGGER=280K`、`AUTO_COMPACT_COOLDOWN_SEC=900`）
2. **个人持久配置文件**（`~/.gemini/config/auto-compact.json`，**`git pull` 升级插件不会覆盖**）
3. **插件内置实测默认**（`config.json`）

### 一条命令查看 / 修改 / 重置配置

```bash
# 查看当前生效配置（及 512K 窗口下的换算值）
python ~/.gemini/config/plugins/auto-compact/scripts/auto_compact.py --show

# 自由使用百分比或精确 Token 数修改（自动保存到 ~/.gemini/config/auto-compact.json）
python ~/.gemini/config/plugins/auto-compact/scripts/auto_compact.py --set trigger=280K --set cooldownSeconds=900
python ~/.gemini/config/plugins/auto-compact/scripts/auto_compact.py --set trigger=60% --set minCallsSinceCompact=15 --set maxAutoCompactions=5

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

> **如果你用 Antigravity CLI（`agy` v1.5.15+）**：CLI 端直接用官方原生环境变量 `export AGY_CLI_AUTO_COMPACT_OVERRIDE=280K`（或 `55%`）即可。

---

## 运行测试

```bash
python -m unittest discover -s tests -v
```

---

## 开源协议

[MIT](./LICENSE) © 2026 YOIMIYA66
