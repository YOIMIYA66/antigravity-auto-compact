<div align="center">
  <img src="./assets/logo.svg" width="128" height="128" alt="Auto-Compact Logo" />
  <h1>Auto-Compact</h1>
  <p><strong>Google Antigravity 桌面端低风险、多会话后台队列、五重安全闸门自动 <code>/compact</code> 插件</strong></p>

  <p>
    <a href="./README.md">English</a> ·
    <a href="#工作原理架构图">架构图</a> ·
    <a href="#可视化设置面板mcp-app--v170">可视化设置</a> ·
    <a href="#切号冷读智能保护">切号保护</a> ·
    <a href="#v1100-重点升级">v1.10.0 冷读拦截自动压缩</a> ·
    <a href="#v190-重点升级">v1.9.0 交接锁重武装与省流归因</a> ·
    <a href="#v180-切模型发前-0-token-软拦截与智能交接分流">v1.8.0 切模型守卫</a> ·
    <a href="#实测拐点与默认阈值">实测默认阈值</a> ·
    <a href="#五重安全闸门windows--macos-完整对齐">五重安全闸门</a> ·
    <a href="#双插件协同对比">双插件对比</a> ·
    <a href="#一分钟安装">快速安装</a> ·
    <a href="#自定义配置4-层持久优先级">自定义配置</a>
  </p>

  <p>
    <a href="https://github.com/YOIMIYA66/antigravity-auto-compact/actions/workflows/ci.yml">CI</a> ·
    <code>0 Token 注入</code> ·
    <code>不改客户端</code> ·
    <code>Windows &amp; macOS 双平台五重闸门</code> ·
    <code>Python 3 零依赖</code> ·
    <code>MIT</code>
  </p>
</div>

---

## 为什么做 Auto-Compact？

Google Antigravity 桌面端内置自动压缩要拖到 **`~495k–512k`（`~97%`）** 才触发。**Auto-Compact v1.7** 采用能实现真·自动压缩前提下风险最低的纯本地架构：

1. **绝不修改客户端二进制、绝不注入 Electron DOM、绝不调用未公开内部 RPC、绝不联网**（仅可选开启 `autoHandoffMode=auto` 时调用 Antigravity 官方本地 `CreateConversation` 接口）。
2. 借助官方 `Stop` + `PreInvocation` Hook 只读本地 SQLite（`?mode=ro`）。
3. **持久化多会话后台队列（`backgroundQueue: true`，默认 `1800s` / 30 分钟）**：在会话 A 发完任务后切去会话 B/C 忙 5–20 分钟，单个轻量共享守护进程统一照看所有待压缩会话（绝不抢焦点、绝不碰剪贴板）；若 SQLite 发现你已手动 `/compact` 或发了新消息会**自动移出队列**；等你切回任意待压缩标签页并停手 `idleSeconds` 秒，立即无感自动 `/compact`。
4. **Windows 与 macOS 五重安全闸门完整对齐**，全部放行后发送官方快捷键 **`Ctrl/Cmd+I` → `/compact` → `Enter`（确认斜杠命令芯片）→ `Enter`（发送）** —— 服务端视角与你手动输入 `/compact` 并确认自动补全芯片回车 **100% 完全一致**。
5. **可定制提醒样式（`card` / `compact` / `detailed` / `off`）+ 可选原生桌面 Toast（`desktopToast`）**：默认 `card` 样式采用 Antigravity 原生渲染的 GitHub Alert 卡片（`> [!NOTE]` / `> [!IMPORTANT]`）与 10 格可视化进度条（`▰`/`▱`），`0` Token 模型注入；桌面 Toast 仅对关键事件（自动交接 / 达压缩上限）弹出，并通过共享 `.agy_toast_dedup.json` 去重。
6. **切号冷读智能保护（`accountSwitchGuard`，默认 `"guard"`）**：零隐私风险地追踪本地 `language_server.log`，在 `PreInvocation` 按上下文分三档防护，避免切换 Google 账号后首轮 `0%` KV 缓存冷读的高额消耗。
7. **可选自动交接与无界面兜底（`autoHandoffMode`，默认 `"off"`）**：通过官方 Stop 一次性续行写入脱敏交接文档并开启干净新会话（`"ask"` / `"auto"`），由 Python 全局熔断器硬限制频率与链式深度，并提供可选后台 `headlessHandoffFallback` 与 Windows 专用可选 `afkAutoFocus` / `afkIdleSeconds`。

> 可与纯提醒姊妹插件 **[Compact Guard](https://github.com/YOIMIYA66/antigravity-compact-guard)** 完美协同（`48%` 提前提醒 → `55%` 自动压缩 → `62%` 红线兜底，双插件自动去重不叠卡片）。

---

## 工作原理架构图

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./assets/architecture-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="./assets/architecture-light.svg" />
  <img src="./assets/architecture-light.svg" alt="Auto-Compact v1.6 多会话后台队列与五重安全闸门架构图" width="100%" />
</picture>

---

## 可视化设置面板（MCP App） — v1.7.0

Auto-Compact v1.7.0 内置零外部依赖的 **Antigravity MCP App** 可视化设置面板，可通过以下入口打开：
1. **左侧边栏 → 插件（Plugins）** 全页视图（`global` 入口）；
2. **侧边面板 `+` 菜单 → 概览（Overview）→ 插件**（`aux_pane` 入口）；
3. 插件详情页的 **Suggested Prompts** 快捷提示（**Open Auto-Compact visual settings panel**）。

所有配置均可视化完成：
- 总开关 `enabled`、`dryRun` 演练模式、4 种 `noticeStyle`（`card` / `compact` / `detailed` / `off`）带**实时预览**（支持 **4 个交互式实时预览档位**：`safety-gate skip`、`account-switch`、`handoff` 与 `idle_cold_read`，并随 `guard`/`advise` 模式实时切换）、仅关键事件触发的 `desktopToast`（自动交接 / 压缩上限，共享 `.agy_toast_dedup.json` 去重）与一键**发送测试通知**按钮，支持 `中文 / English` 双语界面。
- 多会话 `backgroundQueue`、`backgroundWaitSeconds` 快捷预设、**实时队列面板**（可移除单个会话或一键清空），以及可选 **AFK 自动聚焦**控制（`afkAutoFocus`、`afkIdleSeconds`，仅 Windows）。
- 触发/重置阈值（实时显示 `≈ 282K / 512K` 换算徽章）、冷却时间与五重安全闸门。
- 切号冷读保护控制（`guard` / `advise` / `off`、阈值 `40%`，关闭时阈值区块自动变淡并提示软拦截失效）、长时闲置 KV 缓存 TTL 冷读守卫控制（`idleColdReadMinutes`、`idleColdReadMode`、`idleColdReadThreshold`）、可选 **自动交接与新开会话**控制（`autoHandoffMode` `off` / `ask` / `auto`、可折叠的全局**安全熔断器**面板及每小时/每日/最小间隔/最大链式深度上限、可选**后台无界面兜底交接**与实时阈值徽章），以及可视化的按模型 `thresholdsByModel` 规则编辑（支持按模型覆盖 `accountSwitchThreshold`、`idleColdReadMinutes`、`idleColdReadMode` 与 `idleColdReadThreshold`）。
- 实时 `--doctor` 诊断：桌面探测、带 512K 解析阈值的切号保护模式、`idleColdReadStatus`、`autoHandoffStatus`（模式、兜底交接、24h 预算账本）与 `afkAutoFocus` 遥测、配置层级、Compact Guard 检测、脱敏的 20 条 `recentHistory` 环形记录、可操作的 `healthWarnings`，以及近期会话的实时 `cacheHitPct` 与切号动作遥测（`guard_blocked` / `advised` / `deduped_by_sibling` / `manual_compact`）。

面板以本地 stdio MCP 服务运行（`mcp_config.json` → `scripts/mcp_launcher.mjs` → `scripts/settings_mcp.py`，仅用 Python 3 标准库与 Node.js 内置模块）。仅应用可见的工具（`get_settings`、`save_settings`、`reset_settings`、`test_toast`、`manage_queue`、`reset_handoff_latch`）声明了 `_meta.ui.visibility: ["app"]`，在 Antigravity App 中对模型隐藏。设置界面为单文件自包含 HTML（`assets/settings-ui.html`），不含任何外部脚本、字体或 CDN 链接。

**零 MCP 进程方案**：Hook 与触发器 Worker 完全未改动，也不依赖 MCP 服务。如果你不希望常驻额外 MCP 进程，可执行 `agy mcp disable auto-compact_settings`，所有 Hook 功能仍然 100% 正常工作，CLI `--set` / `--doctor` 同样可用。

---

## 切号冷读智能保护

切换 Google 账号会让 KV 缓存归零，首轮对话变成高成本冷读。Auto-Compact 采用**零隐私风险**的本地检测：仅尾读 `language_server.log` 中不含敏感信息的 `[auth-login] ... done` 时间戳（不读取凭据、无 PII、不联网），并与只读 SQLite 中该会话最近一次模型调用时间对比。

在 `PreInvocation` 中按上下文分三档处理：
- **`< 40%`**：直接放行，并注入一张 0-Token 提示卡片（直接继续最省额度）。
- **`40%–55%`**：`guard` 模式执行一次预调用软拦截，避免消耗高成本冷读（再发一次立即放行）；`advise` 模式仅展示不阻塞的提示卡片。
- **`>= 55%` 或已压缩 `>= 4` 次**：交接档软拦截，建议 `handoff` 开新会话或 `/compact`。

`/compact` 输入永远豁免，并会将该次切号标记为已处理。`thresholdsByModel` 中任意模型规则均可覆盖 `accountSwitchThreshold`（例如 `{"claude":{"accountSwitchThreshold":"30%"}}`）。语言服务重启或日志轮转后，最近切号时间可通过 **72 小时缓存**（`~/.gemini/antigravity/.agy_last_account_switch.json`）恢复。与 Compact Guard 的协同通过按「会话 + 切号时间戳」的原子 `O_EXCL` claim 文件实现**无竞态去重**，保证同一轮只会有一个插件出卡片。

`--doctor` 与可视化设置面板会展示每个会话的实时 `cacheHitPct`，以及 `accountSwitchStatus`（切号保护模式 + 512K 解析阈值）和 `accountSwitchLastAction` 遥测（`guard_blocked` / `advised` / `deduped_by_sibling` / `manual_compact`）。

---

## v1.10.0 重点升级

- **冷读守卫拦停后自动触发桌面 `/compact`（零新增配置项）**：当 `PreInvocation` 因长时闲置（`idle_blocked`）或切号（`switch_blocked`）执行 0-Token 软拦截，且当前会话仍有压缩额度（`compactions < maxAutoCompactions` 或 `maxAutoCompactions == 0`，包含上下文已达/超过 `trigger` 的情形）时，插件在拦停冷读的同时直接自动调度现有五重安全闸门桌面 `/compact` 注入器（完整复用 `strictDraftCheck`、`requireTitleMatch`、`requireForeground`、`idleSeconds`、`settleDelaySeconds`、`afkAutoFocus`），告别反复手动敲 `/compact`。
- **安全回滚、即时取消与人工拍板边界保留**：若桌面触发器启动失败（或后续被安全闸门拦截），自动回滚队列并退回提示手动输入 `/compact`；直接再发一次原消息会立即取消排队任务并放行。已达 `maxAutoCompactions` 上限（`at_handoff`）、切模型拦截（`model_switch_blocked`）以及非拦截提醒绝不自动触发桌面 `/compact`，完整保留人工拍板边界。
- **全样式双语文案对齐**：`card`、`compact`、`detailed` 与 `noticeStyle: "off"` 纯文本拦截提示均已区分「已自动调度桌面 `/compact`」与「退回手动输入」中英文说明。

---

## v1.9.0 重点升级

- **Standby 交接锁自动重武装修复**：`autoHandoff` 触发后不再永久锁死。当助手遵循 `resume: standby` 仅保存交接文档、用户继续在同一会话工作时，通过两条受控路径安全重武装并保留同回合防循环保护：**路径 A** 在出现新一次 `/compact` 或上下文跌破 `resetBelow` 后重新爬升回 `trigger` 时重武装；**路径 B** 在未手动 `/compact` 的同周期内上下文较上次交接水位再增长 `+15%`、且新增至少 6 次模型生成并超过 `autoHandoffMinIntervalSeconds` 时重武装。仅含 `{autoHandoffTriggered: true}` 的旧版状态保持锁定，全局熔断器继续生效，`PreInvocation` 就绪提醒同步反映重武装，`reset_handoff_latch` 也会清理新增字段（`autoHandoffCompactions`、`autoHandoffGenCount`、`autoHandoffTotalInput`、`autoHandoffResetSeen`）。
- **增量式 Token 节省 ROI 与 5 类缓存未命中归因**：新增零依赖只读 SQLite 分析引擎（`compute_token_savings_and_attribution()`）及共享增量缓存（`.agy_token_savings_cache.json`，`schemaVersion: 1`，按 mtime/size 校验、加锁并原子写入）。提供 `last7d` / `last30d` / `lifetime` 三个时间窗口、**双口径指标**（`grossInputAvoided` 规避上下文载荷毛收益与 `netUncachedEquivSaved` 计入 KV 缓存折扣及压缩调用成本后的未缓存等价净节省）、`positiveRoiPct`，以及 5 类诚实归因（`newContent`、`compactionRebuild`、`modelSwitch`、`accountSwitch`、`idleTtlOrCold`）与 `guardedEvents` 冷读防护遥测。该引擎**绝不在 Hook 路径调用**，触发延迟保持不变。
- **诊断、设置 MCP 与可视化面板**：`--doctor` 暴露 `tokenSavingsSummary`、`cacheMissAttribution` 与 `tokenSavingsCacheStats`；可视化设置面板「实时诊断」页新增带 `7D` / `30D` / `全部` 切换的**压缩收益与预估节省 Token** 卡片，以及带占比条的**缓存未命中归因（5 大根因）**列表；「复制诊断信息」包含精简 ROI 与归因字段；`includeDoctor: false` 快速保存不扫描任何数据库。

---

## v1.8.0 切模型发前 0-Token 软拦截与智能交接分流

- **切模型发前 0-Token 冷读守卫（`modelSwitchGuard` 默认 `"guard"`；`modelSwitchThreshold` 默认 `"35%"`）**：在 `PreInvocation` 阶段对比只读 SQLite `gen_metadata` 中上一轮实际执行的模型与 `payload["modelName"]` 传入的本轮目标模型 slug，通过 `canonical_model_key()` 统一归一化展示名（如 `Gemini Neon (High)`）与 slug（如 `gemini-4-neon-high`），确保同模型绝不误报；在长对话中途切换模型（例如 Gemini 没额度后切到 Claude）且上下文达到阈值时，在发往新模型前执行一次性 0-Token 软拦截（`terminationBehavior: "terminate"`），提示先 `/handoff` 开新短对话或 `/compact`（原话重发一次直接放行，`/compact` 与子代理永远豁免）。
- **按目标模型精准覆盖（`thresholdsByModel`）**：`modelSwitchGuard` 与 `modelSwitchThreshold` 按**即将切入的目标模型**匹配规则，可针对高单价模型单独压低阈值（例如 `{"claude": {"modelSwitchGuard": "guard", "modelSwitchThreshold": "20%", "idleColdReadMinutes": 5}}`）。
- **智能 `resume: continue | standby` 自动交接分流**：内置 `Stop` Hook 自动交接指令新增显式 `resume: continue`（有已获批未完成任务时自动调 `CreateConversation` 无缝续跑）与 `resume: standby`（任务收尾或等待拍板时只保存交接并打印顶层 ```` ```text ```` 开场词，绝不空开窗口浪费冷启动额度），并禁止开场词替用户伪造第一人称停机指令。
- **「全自动闭环」预设升级与面板对齐**：设置面板新增切模型冷读防护卡片、按模型切模型控制、第 5 档实时预览（`切模型冷读`）与诊断徽章，并将一键**全自动闭环**预设升级为 `idleColdReadMinutes: 30`、`modelSwitchGuard: "guard"` 及默认 `claude` 规则（`20%` 切模型阈值 + `5` 分钟久置 TTL）。

---

## v1.7.0 自动交接与新开会话（可选开启）

- **v1.7.3 修复**：当开启 `autoHandoffMode`（`"auto"` / `"ask"`）且 `trigger` 有效、未被熔断拦截时，达到 `maxAutoCompactions` 上限但上下文尚未到达 `trigger` 阈值阶段不再弹出误导性的「已暂停自动压缩」桌面 Toast，而是显示温和的 `> [!NOTE]`「自动交接已就绪 / 交接草案已就绪」预告卡片（历史记录标记 `tier="armed"`），明确提示到达触发阈值后会自动交接开新会话。
- **v1.7.2 优化**：修复 `/compact` 斜杠命令芯片两阶段确认；Wave 1 可靠性修复（AFK 最小化恢复、`different_tab` 滞留计时、新增 `reset_handoff_latch` MCP 工具可重置交接锁、遥测对齐）；Wave 2 设置面板优化——仅改草稿的一键**全自动闭环**与**保守仅提醒**预设芯片、完整自动交接预算展示（`eventsLastHour / maxPerHour`、冷却剩余、`activeChains`）、通过 `includeDoctor: false` 实现快速保存/队列操作与诊断懒刷新、队列空闲无改动时 10 秒轻量被动刷新、队列行本地化 `lastSoftReason` 胶囊、会话级**重置交接锁**按钮、补全 6 项结果翻译、`suppressed_by_switch` 久置徽章对齐，以及更清晰的「重置用户覆盖」文案。
- **v1.7.1 修复**：侧边栏设置 MCP App 界面中已隐藏的标签面板不再拦截点击（非活动面板 `pointer-events: none`），并压缩 Antigravity 插件页 README 徽章为单行元数据条。
- **可选自动交接（`autoHandoffMode`：默认 `"off"` / `"ask"` / `"auto"`）**：
  - **默认 `"off"`（保持零模型 Token 注入）**：开箱即用，达到 `maxAutoCompactions` 时仍只展示只读交接建议卡片，每轮注入 `0` Token。
  - **实测拐点（`4` 次压缩）**：压缩 `#1–#4` 后摘要底座保持精简，`#5+` 开始膨胀并伴随多跳摘要漂移。开启后在达到拐点且上下文再次触达 `trigger` 的干净回合末尾（`NO_TOOL_CALL`、`fullyIdle`、`continuationActive == false`、非子代理、非 `dryRun`），`Stop` Hook 触发**一次性**官方 `{"decision": "continue", "reason": "..."}`（返回前原子持久化；状态/预算写入失败时 fail-closed 回退为 `allow`，绝不死循环）：
    - `"ask"`：写入脱敏交接文档到 `~/.agents/handoffs/<project-key>/` 并打印可复制开场词，创建新会话前先询问。
    - `"auto"`：写入交接文档，并仅在确实获得批准且仍有未完成工作时调用 Antigravity 官方本地 `CreateConversation` 接口（校验小写模型 slug）；在已完成里程碑或审批节点会保存交接并干净停止，不强行开新会话。
  - **Python 全局熔断器（`.auto_compact_handoff_budget.json`）**：跨所有会话硬性限制自动交接频率与链式深度——`autoHandoffMaxPerHour`（默认 `3`，`0..100`）、`autoHandoffMaxPerDay`（默认 `12`，`0..500`）、`autoHandoffMinIntervalSeconds`（默认 `600`，`0..86400`）、`autoHandoffMaxChainDepth`（默认 `3`，`0..20`，按项目追踪，6 小时无活动重置并解析 `[handoff-depth:N]` 标签）。
- **可选后台无界面兜底交接（`headlessHandoffFallback` 默认 `false`；`headlessHandoffThreshold` 默认 `"70%"`；`headlessHandoffMinGenCount` 默认 `6`（`1..200`）；`headlessHandoffStallSeconds` 默认 `300`（`0..86400`））**：基于实时桌面探测遥测，在不抢占 OS 窗口焦点的前提下补齐后台标签页闭环（例如 `CreateConversation` 新建但桌面 UI 仍停在另一标签页的会话）——当会话滞留无法执行桌面压缩达到设定时长、模型调用轮次足够且上下文达到兜底阈值时，通过同一套全局熔断器触发无界面自动交接。
- **仅关键事件桌面 Toast 与共享去重**：`desktopToast` 现在只对关键事件（`auto_handoff`、`handoff_limit`）弹出，并与姊妹插件 Compact Guard 共用 `.agy_toast_dedup.json` 去重——常规触发、排队与安全闸门跳过时保持安静。
- **可选 Windows AFK 自动聚焦（`afkAutoFocus` 默认 `false`；`afkIdleSeconds` 默认 `45`，`15..3600`）**：仅 Windows 可选开启。仅当键鼠空闲 `>= afkIdleSeconds`、屏幕已解锁、未按住修饰键，且 Antigravity 窗口标题已与排队标签页匹配时才会激活；激活后立即恢复此前的前台窗口。
- **诊断与设置面板**：`--doctor`、可视化设置面板与 `settings_mcp` 快照均暴露 `autoHandoffStatus`（含 24h `budgetStatus`）、`afkAutoFocus` / `afkIdleSeconds`、512K/200K/1M 下的 `headlessHandoffThreshold` 解析值、`auto_handoff` 历史事件，以及健康告警（`auto_handoff_no_threshold`、`auto_handoff_trigger_off`、`headless_fallback_with_handoff_off`、`headless_threshold_off`、`headless_below_trigger`）。
- **v1.6.1 加固要点**：
  - 日志轮转与 72h 切号缓存 TTL 正确性，包括规范化扫描缓存失效。
  - Windows Gate 5 非文本剪贴板保护，以及发送按键前对 Gate 5 后活动窗口标题的复核。
  - 队列 Watcher 韧性（闸门异常、活跃用户自适应轮询退避、`Stop` 自动重启失活 Watcher、陈旧锁处理）。
  - 设置 MCP 加固：带所有权检查的文件锁保存/重置、加锁 `clear_queue`、`PLUGIN_ROOT` 回退、协议白名单、`lowerLayerModelKeys`、`commandText` 控制字符校验；Node 启动器 `windowsHide: true`。
  - CI 卫生门禁：版本/键一致性、LF 行尾、I18N 键一致性、README 锚点/链接与内联 JS 语法检查。

---

## v1.6.0 重点升级

- **长时闲置 / KV 缓存 TTL 冷读守卫（`idleColdReadMinutes` / `idleColdReadMode` / `idleColdReadThreshold`）**：默认关闭（`0` 分钟，零侵入），开启后在离开高上下文会话超过设定分钟数返回时提前提醒或单次软拦截，支持按模型覆盖（例如给 Claude 设为 `5` 分钟）、`/compact` 永久豁免以及与 Compact Guard 的 `.agy_idle_cold_*.claim` 原子互斥协同。
- **轻量化事件历史统计 & `--doctor` 健康告警**：内置严格脱敏的 20 条本地事件环形记录（`.auto_compact_history.json`）与收益统计条（自动压缩/冷读保护/交接次数），并在 `--doctor` 与诊断页展示 5 项可操作配置健康告警（`healthWarnings`）。
- **可视化设置面板 v1.6.0 交互升级**：上下文标尺支持 `200K | 512K | 1M` 多窗口实时切换、切号守卫 3 档流程可视化条、4 档草稿实时联动预览（含 `idle_cold_read`）、标签页未保存点提示、最近会话 `Warm`/`Cold` 缓存健康与 `Queued` 排队徽章、一键复制脱敏诊断报告、一键在侧边栏打开配置文件，以及快速保存选项。
- **延续 v1.5.1 基建**：Hook 懒加载提速、严格只读 `--doctor`、Windows/macOS 五重安全门加固、队列所有权文件锁、WCAG AA 对比度与自定义主题同步、CI 内联 JS 语法校验。
- **持久化多会话后台队列（`backgroundQueue: true`，`backgroundWaitSeconds: 1800`）**：彻底解决多标签页并行开发时超过 180 秒失焦窗口导致漏压缩的问题。单实例共享 Watcher（带心跳续期原子锁）统一守护全部排队会话（支持 `0..86400s` 及按模型覆盖）：切到 B 标签页时先压缩 B、同时保留 A 排队；稍后切回 A 时再无缝压缩 A；队列清空后守护进程自动退出。手动 `/compact` 或发送新消息会立刻清理该会话的排队记录。将 `backgroundQueue` 设为 `false` 可随时回退 v1.2 单任务模式。
- **4 种可定制提醒卡片样式（`noticeStyle`: `card` | `compact` | `detailed` | `off`）**：
  - `card` *（默认）*：两行式原生 GitHub Alert 卡片（`> [!NOTE]` / `> [!IMPORTANT]`）+ 10 格进度条（`▰▰▰▰▰▰▱▱▱▱`），在 Antigravity 聊天窗口自带彩色左边框与徽章。
  - `compact`：单行 `>` 胶囊提示，适合极简风格或 CLI TUI 用户。
  - `detailed`：经典多行完整说明格式。
  - `off`：静默关闭内联卡片注入。
- **可选系统原生桌面 Toast（`desktopToast: false`）**：零依赖、非阻塞、失败不报错的系统通知（Windows WinRT Toast / macOS `osascript` / Linux `notify-send`），仅对关键事件（自动交接与压缩上限暂停）弹出，并通过共享 `.agy_toast_dedup.json` 自动去重；常规触发、后台排队与安全闸门拦截保持安静（即使 `noticeStyle: "off"` 也可单独启用）。
- **`--doctor` 体检增强**：展示 `noticeStyle`、`desktopToast`、`backgroundQueue`、`backgroundWaitSeconds`、`accountSwitchStatus`、`idleColdReadStatus`、当前排队中的后台会话列表、共享 Watcher 是否在线、脱敏的 20 条 `recentHistory` 环形记录以及可操作的 `healthWarnings`。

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

只要任意一道闸门未通过，Auto-Compact 都会**绝不发送任何按键**（在 `backgroundWaitSeconds` 队列窗口内静默守候，超时后安全退出）：

| 安全闸门 | Windows 实现 | macOS 实现 | 未通过时 |
| :--- | :--- | :--- | :--- |
| **1. 回合空闲 + 实时 DB 复核** | `Stop`（`NO_TOOL_CALL` + `fullyIdle`）+ 每轮轮询实时复核 SQLite | 完全一致 | 立即移出队列中止（`db_changed`）。 |
| **2. 前台窗口核验（绝不抢焦点）** | `GetForegroundWindow` + `QueryFullProcessImageNameW`（`antigravity.exe`） | `System Events` 前台进程（`Antigravity`） | 绝不抢焦点；后台排队最长 `1800s`，超时后下轮 0-Token 卡片告知。 |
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
| **自动执行 `/compact`** | 支持（多会话队列 + 五重闸门，Win & macOS） | 仅提醒，由你手动执行 |
| **提醒样式与系统 Toast** | `card` / `compact` / `detailed` / `off` + 原生 Toast | 全档位内联提醒卡片 |
| **网页端 / 手机端 Remote Control** | 桌面最小化时安全礼让 + 跳过提醒卡片 | 全档位完整同步内联提醒卡片 |
| **高上下文冷读诊断（`>=180K`）** | 搭配 Compact Guard | 内置（`coldMissEnabled`） |
| **双插件卡片去重** | 自动识别 Compact Guard 状态 | 自动识别 Auto-Compact 状态 |
| **推荐协同配置** | `trigger: 55%`、`backgroundWait: 1800s` | `sweetSpot: 48%`、`hardCeiling: 62%` |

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
1. **环境变量**（`AUTO_COMPACT_*`，如 `AUTO_COMPACT_TRIGGER=280K`、`AUTO_COMPACT_BACKGROUND_QUEUE=true`、`AUTO_COMPACT_BACKGROUND_WAIT_SEC=1800`、`AUTO_COMPACT_NOTICE_STYLE=card`、`AUTO_COMPACT_DESKTOP_TOAST=false`）
2. **个人持久配置文件**（`~/.gemini/config/auto-compact.json`，**`git pull` 升级插件不会覆盖**）
3. **项目级配置文件**（`<项目根目录>/.agents/auto-compact.json`）
4. **插件内置实测默认**（`config.json`）

`thresholdsByModel` 会在上述基础上按当前模型名（不区分大小写、最长子串优先）进行模型级覆盖（支持全部 11 个键：`trigger`、`resetBelow`、`accountSwitchThreshold`、`cooldownSeconds`、`minCallsSinceCompact`、`maxAutoCompactions`、`waitForFocusSeconds`、`backgroundWaitSeconds`、`idleColdReadMinutes`、`idleColdReadMode` 与 `idleColdReadThreshold`）。

支持的 `AUTO_COMPACT_*` 环境变量：
- **配置路径与运行时**：`AUTO_COMPACT_CONFIG`、`AUTO_COMPACT_QUEUE_PATH`、`AUTO_COMPACT_LS_LOG_PATH`、`AUTO_COMPACT_PYTHON`、`AUTO_COMPACT_UI_HTML`
- **阈值与模型规则**：`AUTO_COMPACT_TRIGGER` / `AUTO_COMPACT_TRIGGER_PCT`、`AUTO_COMPACT_RESET_BELOW` / `AUTO_COMPACT_RESET_BELOW_PCT`、`AUTO_COMPACT_ACCOUNT_SWITCH_THRESHOLD`、`AUTO_COMPACT_IDLE_COLD_READ_THRESHOLD`、`AUTO_COMPACT_HEADLESS_HANDOFF_THRESHOLD`、`AUTO_COMPACT_THRESHOLDS_BY_MODEL`
- **冷读守卫**：`AUTO_COMPACT_ACCOUNT_SWITCH_GUARD`、`AUTO_COMPACT_IDLE_COLD_READ_MINUTES`、`AUTO_COMPACT_IDLE_COLD_READ_MODE`
- **自动交接、兜底交接与 AFK**：`AUTO_COMPACT_AUTO_HANDOFF_MODE`、`AUTO_COMPACT_AUTO_HANDOFF_MAX_PER_HOUR`、`AUTO_COMPACT_AUTO_HANDOFF_MAX_PER_DAY`、`AUTO_COMPACT_AUTO_HANDOFF_MIN_INTERVAL_SEC`、`AUTO_COMPACT_AUTO_HANDOFF_MAX_CHAIN_DEPTH`、`AUTO_COMPACT_HEADLESS_HANDOFF_FALLBACK`、`AUTO_COMPACT_HEADLESS_HANDOFF_STALL_SEC`（别名 `AUTO_COMPACT_HEADLESS_HANDOFF_MIN_STALL_SEC`）、`AUTO_COMPACT_HEADLESS_HANDOFF_MIN_GEN_COUNT`、`AUTO_COMPACT_AFK_AUTO_FOCUS`、`AUTO_COMPACT_AFK_IDLE_SECONDS`
- **队列、计时与冷却**：`AUTO_COMPACT_COOLDOWN_SEC`、`AUTO_COMPACT_SOFT_RETRY_SEC`、`AUTO_COMPACT_MIN_CALLS`、`AUTO_COMPACT_MAX_COMPACTIONS`、`AUTO_COMPACT_WAIT_FOR_FOCUS_SEC`、`AUTO_COMPACT_BACKGROUND_WAIT_SEC`、`AUTO_COMPACT_SETTLE_SEC`、`AUTO_COMPACT_FOCUS_POLL_SEC`、`AUTO_COMPACT_IDLE_SEC`
- **开关与提醒**：`AUTO_COMPACT_ENABLED`、`AUTO_COMPACT_DRY_RUN`、`AUTO_COMPACT_REQUIRE_FOREGROUND`、`AUTO_COMPACT_REQUIRE_TITLE_MATCH`、`AUTO_COMPACT_STRICT_DRAFT_CHECK`、`AUTO_COMPACT_SKIP_SUBAGENTS`、`AUTO_COMPACT_NOTIFY_ON_SKIP`、`AUTO_COMPACT_DEDUPLICATE_COMPACT_GUARD`（别名 `AUTO_COMPACT_DEDUPLICATE_WITH_COMPACT_GUARD`）、`AUTO_COMPACT_BACKGROUND_QUEUE`、`AUTO_COMPACT_DESKTOP_TOAST`、`AUTO_COMPACT_NOTICE_STYLE`、`AUTO_COMPACT_COMMAND_TEXT`、`AUTO_COMPACT_LANG`（`"auto"` 默认：会话级记忆跟随对话并在系统/短指令回合回退 Antigravity 客户端语言；`"client"`：严格同步 Antigravity 界面语言；`"zh"`；`"en"`）

### 一条命令体检 / 查看 / 修改 / 重置配置

```bash
# 一键全面体检（配置层级、共享后台队列状态、前台窗口实时探测、cacheHitPct、切号遥测、idleColdReadStatus、recentHistory 与 healthWarnings）
python ~/.gemini/config/plugins/auto-compact/scripts/auto_compact.py --doctor

# 查看当前生效配置（及 512K 窗口下的换算值）
python ~/.gemini/config/plugins/auto-compact/scripts/auto_compact.py --show

# 自定义阈值、后台队列时长、卡片样式与原生桌面 Toast（自动持久化）
python ~/.gemini/config/plugins/auto-compact/scripts/auto_compact.py --set trigger=280K --set backgroundWaitSeconds=1800 --set noticeStyle=card --set desktopToast=true
python ~/.gemini/config/plugins/auto-compact/scripts/auto_compact.py --set 'thresholdsByModel={"claude":{"trigger":"62%","cooldownSeconds":1200,"backgroundWaitSeconds":1800}}'
python ~/.gemini/config/plugins/auto-compact/scripts/auto_compact.py --set idleColdReadMinutes=30 --set idleColdReadMode=advise --set idleColdReadThreshold=35%

# 可选自动交接、后台无界面兜底与 Windows AFK 自动聚焦
python ~/.gemini/config/plugins/auto-compact/scripts/auto_compact.py --set autoHandoffMode=ask --set headlessHandoffFallback=true --set afkAutoFocus=true --set afkIdleSeconds=45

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

> **如果你用 Antigravity CLI（`agy` v1.5.15+）**：CLI 端直接用官方原生环境变量 `export AGY_CLI_AUTO_COMPACT_OVERRIDE=280K`（或 `55%`）即可。

---

## 运行测试

```bash
python -m unittest discover -s tests -v
```

---

## 开源协议

[MIT](./LICENSE) © 2026 YOIMIYA66
