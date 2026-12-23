---
version: 1.0
name: verifytool-apple-design
description: >-
  通用核对工具 v3 的 Apple 浅色设计规范。以 Apple Action Blue (#0066cc)、
  Parchment (#f5f5f7) 与 SF Pro 字体栈为品牌底座，针对 Windows 桌面财务核对工具
  做了紧凑字阶、数据表格与模态浮层的桌面适配；全系统仅一个可交互强调色。
source: VoltAgent/awesome-design-md apple/DESIGN.md（MIT），叠加本项目桌面适配层
colors:
  primary: "#0066cc"
  primary-focus: "#0071e3"
  primary-pressed: "#0055b3"
  primary-on-dark: "#2997ff"
  ink: "#1d1d1f"
  ink-muted-80: "#333333"
  ink-muted-48: "#7a7a7a"
  canvas: "#ffffff"
  canvas-parchment: "#f5f5f7"
  surface-pearl: "#fafafc"
  surface-tile-1: "#272729"
  surface-tile-2: "#2a2a2c"
  surface-tile-3: "#252527"
  surface-black: "#000000"
  surface-chip-translucent: "#d2d2d7"
  divider-soft: "#f0f0f0"
  hairline: "#e0e0e0"
  on-primary: "#ffffff"
  status-ok: "#116b33"
  status-ok-bg: "#e7f6ec"
  status-diff: "#b3261e"
  status-diff-bg: "#fdecea"
  status-pending: "#5a3bb5"
  status-pending-bg: "#f1ecfd"
  status-suspect: "#8a4b00"
  status-suspect-bg: "#fdf3e2"
  status-unmatched: "#4b5563"
  status-unmatched-bg: "#eef0f4"
  status-warn: "#7a4a00"
  status-warn-bg: "#fff6e5"
  status-info: "#0b4a9c"
  status-info-bg: "#eaf3ff"
  switch-on: "#34c759"
rounded:
  xs: 5px
  sm: 8px
  md: 11px
  lg: 18px
  pill: 9999px
  full: 9999px
spacing:
  xxs: 4px
  row: 6px
  xs: 8px
  sm: 12px
  md: 16px
  lg: 24px
  xl: 32px
  xxl: 48px
typography:
  display:
    fontFamily: "SF Pro Display, SF Pro Text, -apple-system, BlinkMacSystemFont, 'Segoe UI', 'Microsoft YaHei UI', 'PingFang SC', sans-serif"
  text:
    fontFamily: "SF Pro Text, -apple-system, BlinkMacSystemFont, 'Segoe UI', 'Microsoft YaHei UI', 'PingFang SC', sans-serif"
  mono:
    fontFamily: "ui-monospace, 'SF Mono', 'Cascadia Mono', Consolas, monospace"
---

# 通用核对工具 v3 — Apple 设计规范

> 本文件是本项目 UI 的唯一设计规范（项目根 `DESIGN.md`）。
> 上游视觉语言来自 Apple 的 light-dominant 产品界面：Action Blue 单一交互强调色、
> Parchment 分组底色、Hairline 分隔、SF Pro 字体栈、极低阴影。任何新增/修改界面必须
> 先对照本文的 token、组件状态与 Do's/Don'ts；修改配色后必须通过
> `node scripts/check_contrast.mjs`（全部文字配对 ≥ 4.5:1）。

---

## 1. 视觉主题与氛围

**关键词**：安静、精确、克制、桌面工具感、纸面层级。

- 以白色卡片（Canvas `#ffffff`）承载内容，Parchment（`#f5f5f7`）作为分组画布与
  工具栏底色；层级主要靠**表面色差 + 1px Hairline**，而不是阴影或装饰渐变。
- 交互信号只有一个：Action Blue `#0066cc`。链接、主按钮、焦点环、进度条、选中态
  统一使用它；状态色仅表达业务语义，不是第二品牌色。
- 字体保持 SF Pro 气质：标题用 600 字重与紧凑字距，正文 400，**全系统禁用 500**
  （字重阶梯为 300 / 400 / 600 / 700）。
- 数字是财务工具的主角：金额、账号、统计数、计数统一 `font-variant-numeric: tabular-nums`。
- 桌面信息密度高于 Apple 官网：保留 32px 紧凑控件与 44px 设置行，表格以 12px 精细字阶
  呈现，内容不拥挤、不压缩行高到不可读。
- 不使用装饰性渐变、不使用插画；只有应用图标/状态图标等必要矢量图形。

**来源与适用范围**：本项目沿用 Apple 的浅色主世界（light-dominant），不引入 Apple
官网的深色产品 tile 作为主背景；`#272729` 仅用于 toast 等深色浮层。

---

## 2. 语义色板

所有颜色只能通过 `frontend/src/styles.css` 的 `:root` 变量使用，**禁止在组件内写死 hex**。

### 2.1 品牌与交互色

| Token | 变量 | 值 | 用途 |
|---|---|---|---|
| Action Blue | `--color-primary` / `--accent` / `--accent-fill` | `#0066cc` | 主按钮、链接、选中态、进度条、品牌标记 |
| Focus Blue | `--color-primary-focus` / `--accent-focus` | `#0071e3` | `:focus-visible` 2px 焦点环、输入聚焦描边 |
| Pressed Blue | `--color-primary-pressed` / `--accent-fill-hover` | `#0055b3` | 主按钮 hover/pressed 的深一档（Apple 以 active scale 为主） |
| Sky Link Blue | `--color-primary-on-dark` | `#2997ff` | 仅深色表面（toast/tile）上的链接文字 |
| Accent Tint | `--accent-tint` | `rgba(0,102,204,.08)` | 选中背景、次级强调底 |

### 2.2 表面与文字

| Token | 变量 | 值 | 用途 |
|---|---|---|---|
| Canvas | `--color-canvas` / `--bg-cell` | `#ffffff` | 卡片、表格、sheet、inspector 表面 |
| Parchment | `--color-parchment` / `--bg-grouped` | `#f5f5f7` | 页面画布、分组底、表格容器底、分段轨道 |
| Pearl | `--color-pearl` / `--surface-pearl` | `#fafafc` | 次级胶囊按钮、表头底、输入底 |
| Hairline | `--color-hairline` / `--separator` | `#e0e0e0` | 卡片/表格/控件 1px 边框与分隔 |
| Divider Soft | `--color-divider-soft` / `--separator-soft` | `#f0f0f0` | 次级按钮柔和外环、轻分隔 |
| Chip Translucent | `--color-chip-translucent` / `--separator-strong` | `#d2d2d7` | 强分隔、输入描边、开关关态 |
| Ink | `--color-ink` / `--label` | `#1d1d1f` | 标题、正文、品牌标题 |
| Ink Muted 80 | `--color-ink-muted-80` / `--label-2` | `#333333` | 次级正文、表格说明、helper |
| Muted Placeholder | `--label-3` | `#6e6e73` | 占位符、弱提示（桌面补充档，仍通过 4.5:1） |
| Ink Muted 48 | `--color-ink-muted-48` | `#7a7a7a` | 禁用态/法律细字（不用于正文） |
| Tile 1 | `--color-tile-1` / `--toast-bg` | `#272729` | 深色 toast / 深色 tile 底 |
| Tile 2 | `--color-tile-2` | `#2a2a2c` | 深色次级表面 |
| Tile 3 | `--color-tile-3` | `#252527` | 深色底部表面 |
| Black | `--color-black` | `#000000` | 仅纯黑画布/媒体底，不作文字色 |
| On Primary | `--color-white` / `--on-primary` | `#ffffff` | Action Blue 上的文字、深色表面文字 |

半透明填充（Apple 中性系统灰衍生）：

| Token | 值 | 用途 |
|---|---|---|
| `--fill` | `rgba(210,210,215,.64)` | 悬停/激活的中性填充 |
| `--fill-2` | `rgba(210,210,215,.40)` | 次要控件底、标签底 |
| `--fill-3` | `rgba(210,210,215,.24)` | 极轻底、日志框、空态底 |

### 2.3 业务语义色（项目扩展，非交互强调色）

Apple 规范未覆盖表单/校验/业务状态；以下 token 为项目扩展，保留通过 WCAG ≥4.5:1
的现有数值，只用于状态徽章、行底色、提示条与字段标签：

| 语义 | 文字 token / 值 | 背景 token / 值 | 极浅底 token / 值 |
|---|---|---|---|
| 一致 ok | `--ok-text` `#116b33` | `--ok-bg` `#e7f6ec` | — |
| 差异 diff | `--diff-text` `#b3261e` | `--diff-bg` `#fdecea` | `--diff-tint` `#fffafa` |
| 待确认 pending | `--pending-text` `#5a3bb5` | `--pending-bg` `#f1ecfd` | `--pending-tint` `#faf9ff` |
| 疑似 suspect | `--suspect-text` `#8a4b00` | `--suspect-bg` `#fdf3e2` | `--suspect-tint` `#fffdf7` |
| 未匹配 unmatched | `--unmatched-text` `#4b5563` | `--unmatched-bg` `#eef0f4` | `--unmatched-tint` `#fafafb` |
| 警告 warn | `--warn-text` `#7a4a00` | `--warn-bg` `#fff6e5` | — |
| 信息 info | `--info-text` `#0b4a9c` | `--info-bg` `#eaf3ff` | — |

来源标签（字段来源，非强调色）：

| 来源 | 文字 / 背景 token | 值 |
|---|---|---|
| rule 规则 | `--src-rule-text` / `--src-rule-bg` | `#1e4a7a` / `#e8eef7` |
| text 文本层 | `--src-text-text` / `--src-text-bg` | `#2f5266` / `#e8eef2` |
| ocr 本地 OCR | `--src-ocr-text` / `--src-ocr-bg` | `#82500a` / `#fdf1dc` |

> 开关 on 态使用 Apple 平台系统绿 `#34c759`（`--switch-on`），这是 Apple 平台控件例外；
> 业务按钮/链接/焦点仍然只用 Action Blue。

---

## 3. 字体层级

### 3.1 字体栈

- Display：`--font-display: "SF Pro Display", "SF Pro Text", -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei UI", "PingFang SC", sans-serif`
- Body / UI：`--font: "SF Pro Text", -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei UI", "PingFang SC", sans-serif`
- Mono：`--mono: ui-monospace, "SF Mono", "Cascadia Mono", Consolas, monospace`

Windows 上 SF Pro 自动回退到 Segoe UI / Microsoft YaHei UI；本项目不引入外部字体加载。
禁止新增第三方图标字体，图标继续使用 `components/ui.tsx` 内联 SVG（24 viewBox、stroke 1.6、圆角端点）。

### 3.2 字阶（Apple canonical → 本项目桌面映射）

| 项目角色 | Apple 对应 token | 字号/行高 | 字重 | 字距 | 使用位置 |
|---|---|---|---|---|---|
| 品牌标题 | caption-strong | 14px / 1.29 | 600 | 0 | 工具栏产品名（配 12px 版本号与“本地 OCR”标签） |
| 栏目标题 | body-strong | 17px / 1.24 | 600 | -0.374px | `.section-title`（与 12px 步骤标签同行，说明第二行） |
| 弹层/抽屉/空态标题 | body-strong | 17px / 1.24 | 600 | -0.374px | inspector/sheet/empty-title |
| 摘要指标数 | headline | 20px / 1.1 | 600 | 0 | `.sum-metric-value`（tabular-nums） |
| 卡片统计数 | tagline | 21px / 1.19 | 600 | 0 | `.stat-num`（tabular-nums） |
| 正文 / 控件 | caption / button-utility | 14px / 1.43 | 400 | -0.224px | body、按钮、输入、设置行 |
| 强调标签 | caption-strong | 14px / 1.29 | 600 | -0.224px | 表单标签、字段名 |
| 表格 / 辅助 | fine-print / nav-link | 12px / 1.33 | 400/600 | -0.12px | 结果表、说明、徽章、来源标签 |
| 微标签 | micro-legal | 10px / 1.3 | 400/600 | -0.08px | diff 圆点、low-flag、kind 标签 |
| 等宽 | — | 12px / 1.33 | 400 | 0 | 日志、ID、原始值 |

### 3.3 排版原则

- **字重只用 300 / 400 / 600 / 700**；删除所有 500（强调用 600，普通用 400）。
- **负字距只用于 ≥17px 标题**；12px/10px 小字不加负字距。
- 标题 600、正文 400、按钮文字 400（主按钮可按需 600 作为桌面可读性补充，仍不得用 500）。
- 所有金额/计数/账号列/统计数字使用 `font-variant-numeric: tabular-nums`。
- 表格与辅助字号最小 12px；10px 仅用于非关键微标签（不得承载正文）。

---

## 4. 组件状态

### 4.1 按钮（Apple 两套语法 + 桌面尺寸）

- `.btn.primary`：Action Blue 底、白字、**pill 圆角 9999px**、高度 32px（桌面紧凑适配）、
  padding `0 16px`、14px/400；hover 深一档 `--accent-fill-hover`；active `transform: scale(0.95)`；
  focus-visible `2px solid var(--accent-focus)`；disabled opacity .42。
- `.btn.tinted`（Secondary Pearl Capsule）：`--surface-pearl` 底、`--label-2` 文字、
  1px `--separator-soft` 边框（桌面紧凑适配，替代 3px 外环）、
  圆角 `--radius-md` 11px、14px/400；hover 提升到白色 + `--separator-strong` 描边；active scale(0.95)。
- `.btn.plain`（Text Link）：透明底、Action Blue 文字、无下划线；hover `--fill-3`；
  padding 0 8px；圆角 8px。
- `.btn.destructive`：仅用于破坏性动作，使用 `--diff-text` 底 + 白字、pill 或 md 圆角；
  不得与 Action Blue 主按钮并排争夺注意力。
- `.btn.icon` / `.icon-btn`：圆形（`--radius-full`）、半透明中性底
  （`--surface-chip-translucent`/`--fill-2`）、ink 图标；28–32px 桌面紧凑尺寸。
- 所有按钮 active 统一 `scale(0.95)`（Apple 全系统微交互）。

### 4.2 结果摘要指标条（替代分段控件）

- `.summary-bar`：Parchment 分组底、圆角 11px、padding `8px 12px`、gap 8px、flex-wrap、无阴影；
  内含四项指标、问题筛选 chip 与右侧合计金额，窄屏自动换行（桌面通常约 49px 单行）。
- `.sum-metric`：min-height 28px、padding `4px 8px`、圆角 8px、透明底；可点击项为 button，
  用 `aria-pressed` 表示当前表格视图；hover `--fill-3`，选中态为白色 Canvas + 1px Hairline；
  不使用投影。数字 20px/600 Display tabular-nums，标签/单位/细分小字 12px `--label-2`；
  “对不上 > 0”用 `--diff-text`，“一致 > 0”用 `--ok-text`，“文件2 另有”为不可点击中性项。
- `.filter-chip`：高 28px、pill 圆角、12px/400；选中为 `--accent-tint` + `--accent` 边框 +
  `--accent-text`，仅在“对不上”视图显示，并直接排在摘要条内。
- 原 `.segmented/.seg-btn/.seg-count` 轨道已移除，不再新增第二套分类切换控件。

### 4.3 开关（Apple 平台控件例外）

- 40×24px 胶囊、白圆钮 20px、关态 `--color-chip-translucent` `#d2d2d7`、
  开态 `--switch-on` `#34c759`；圆钮过渡 `--ease-sheet`；焦点 2px Focus Blue。

### 4.4 输入与下拉

- `.input` / `.select`：高度 32px（桌面适配）、圆角 `--radius-sm` 8px、
  背景 Canvas/Pearl、1px `--separator-strong` 描边、14px 文字、placeholder `--label-3`。
- focus：`outline: 2px solid var(--accent-focus); outline-offset: 1px`（或 border + 2px 焦点环），
  不再使用旧 `rgba(0,122,255,…)` 阴影。
- 禁用：opacity .42；错误态使用 `--diff-text` 边框与说明文字。

### 4.5 卡片与容器

- 卡片（`.intake-card` / `.mapping-card` / `.run-log-card` / `.result-card` / `.empty-card`）：
  Canvas `#ffffff` + 1px Hairline + 圆角 `--radius-lg` 18px + **无投影**；padding 统一 12px；
  卡片内部区块间距 8px，步骤间距 16px。
- 分组容器（`.set-group`）：Parchment 底、圆角 `--radius-lg` 18px；行高度 ≥44px（触控/设置适配）。
- 步骤1 文件卡：空态约 140px、单文件约 189px（头行 + 单行拖拽/粘贴区 + 文件 chip + 统计行），
  保留拖拽区、chips、统计与错误重试；拖拽区 `.intake-drop` 高度约 40px、浅灰 Parchment 填充、
  **无虚线边框**、圆角 11px，hover/dragover 用 `--accent-tint` / 边框 Action Blue 提示；
  统计区 padding-top 8px。
- 步骤2 双卡：`.step2-grid` 左右 1 : 1 等高拉伸（`repeat(2, minmax(0, 1fr))`，gap 16px，
  1232 内容宽下各约 608px）；左侧字段映射卡、右侧运行日志卡，`≤900px` 折单列。
- 映射卡：列头 + 三行紧凑映射始终展开（行高约 45px，`80px + 2×1fr` 栅格、gap 16px、
  padding `6px 0`）；每行仅保留下拉框，不显示来源/置信度/证据文字，下拉占满列宽。
  未选文件或列未加载时下拉禁用并显示 `—`；有文件后恢复 `（未映射）` + 列选项。
  操作按钮行（padding-top 8px）与运行状态条（margin-top 8px）留在映射卡底部。
- 运行日志卡：与映射卡同款白底/Hairline/18px 圆角/12px padding/8px gap/无投影；卡片头为
  “运行日志 + 数量徽章”，内容为始终展开的 `.logbox`（浅灰分组底、11px 圆角、可滚动、
  长路径 `overflow-wrap:anywhere`）；空日志显示“暂无日志”，不再折叠或隐藏。
- 步骤3 空态：紧凑横向引导条（约 63px 高，36px 图标 + 14/600 标题 + 12px 说明），不再使用大空态卡。

### 4.6 表格与数据展示

- 容器：Canvas 底 + 1px Hairline + 圆角 `--radius-md` 11px；保留 9 列 `min-width: 1080px`、
  自适应最大高度 `clamp(200px, calc(100vh - 600px), 460px)`（1360×900 约 300px 上限、大窗至 460px）
  与窄窗横向滚动；状态列与“文件1 行”前两列在横向滚动时 sticky 左侧固定。
- 表头：`--table-head-bg`（Pearl `#fafafc`）、sticky、12px/600、`--label-2`、底部 Hairline、
  padding `6px 10px`（约 30px 高）；数字列表头与单元格统一右对齐（`.num`），表头显示实际映射列名。
- 单元格：12px、padding `6px 10px`（行高约 35px）、底部 Hairline；行 hover `--fill-3`；
  金额/计数右对齐并 `tabular-nums`；原因列最多 2 行（完整内容放 `title`）。
- 状态行底色/状态徽章/筛选 chip 继续使用 2.3 语义色；同一状态概念保持同一组 token。
- 来源标签（`.src-tag`）：10px/600、5px 圆角、来源色 token。
- 低置信/差异标记：10px/600 微标签，不得使用 500 字重。
- 表格行采用 roving tabindex：仅当前行可 Tab 聚焦，↑/↓/Home/End 移动，Enter/Space 打开明细。
- 行可点击提示：步骤3 说明注明“点击任意结果行查看字段明细”；每行原因列右侧显示中性 chevron，
  hover/聚焦时变为 `--accent-text`，行 `title` 为“点击查看详情”，sr-only caption 说明可点击/Enter；
  结果行仍点击打开右侧 `DetailInspector`。

### 4.7 Sheet / Inspector / Toast

- Sheet 模态：Canvas 底、圆角 18px、1px Hairline、`--shadow-overlay`；标题 17/600；
  设置分组/行沿用 Apple 设置列表节奏（grouped 灰底 + 白行 + Hairline 分隔 + 44px 行）。
- Inspector 抽屉：右侧 fixed、左圆角 18px、`--shadow-overlay`、背景 Canvas；
  标题 17/600、字段对照块 1px Hairline + 圆角 11px；仅展示状态/原因与姓名、账号、金额字段对照，
  不展示“原始整行对照”表格。
- Toast：`--color-tile-1` 底 + 白字 + 圆角 11px + `--shadow-overlay`；字号 14px；
  错误 toast 使用 `--diff-text` 底并以 `role="alert"` 播报。
- Update banner：info/ok/diff 语义色底 + 1px 同色系半透明边框，圆角 18px / 11px；
  仅文本区域作 live region，操作按钮不放入 `aria-live`。
- 模态焦点：SettingsSheet 与 DetailInspector 使用统一焦点陷阱——打开聚焦弹层内首个控件，
  Tab/Shift+Tab 循环，Escape 关闭，关闭后归还触发元素焦点。

### 4.8 步骤2 双卡与步骤3 结果区

- 不再使用独立 300px 右栏；步骤2 内采用左右 1 : 1 双卡（左字段映射、右运行日志），不恢复独立右栏。
- **确认队列卡片已移除**：步骤3 结果区以紧凑 `.summary-bar` 呈现四项指标（文件1记录 / 对不上 /
  一致 / 文件2另有），“对不上”内联 `差异/待确认/疑似/未找到` 小字，右侧显示两侧合计金额；
  点击前三项切换表格视图（`全部` / `对不上` / `一致`），`对不上` 时问题类型筛选 chip 位于摘要条内
  同一行，空间不足自动换行。点击结果表行（或聚焦后 Enter/Space）打开右侧 `DetailInspector` 抽屉；
  保留待确认状态徽章与筛选，不重新引入确认队列。
- **运行日志**：位于步骤2 右侧卡片，始终展开（核对开始、自动识别、导出/打开文件失败均追加日志），
  自动滚动到底部、保留最近 40 条显示，长路径 `overflow-wrap:anywhere`。
- 核对进行中在操作区显示可见运行状态条：spinner + 当前阶段/进度文案 + “取消核对”按钮；
  取消通过 `cancel` RPC 在段/批次边界中止并保留上一次可用结果。
- 步骤3 成功后由 `App.tsx` 平滑滚动定位；`.section` 设置 `scroll-margin-top: 64px`，
  避免分区标题被 48px sticky 工具栏遮挡。

### 4.9 圆角与焦点

- 圆角只允许：`--radius-xs: 5px`、`--radius-sm: 8px`、`--radius-md: 11px`、
  `--radius-lg: 18px`、`--radius-pill/full: 9999px`。
- 圆角禁止出现 6/7/9/10/12/14/16/20px 等中间值；改样式前先确认使用对应 token（间距阶梯例外见第5节）。
- 全局 `:focus-visible` 统一 `2px solid var(--accent-focus); outline-offset: 2px`。

---

## 5. 布局与间距

- 间距阶梯：`4 / 6 / 8 / 12 / 16 / 24 / 32 / 48px`（Apple 8px 基准 + 6px 紧凑行/单元格例外）。
  结构布局优先使用 8/12/16/24/32；4px 用于紧凑控件内部，6px 仅用于映射行与表格单元格上下 padding。
- 主布局：`max-width: 1280px` 居中、左右 24px、上下 12/16px；**单栏全宽**（无独立右栏，
  步骤2 内部左右 1 : 1 双卡、运行日志常显右侧），步骤间距 16px；结果表 9 列在内容宽度内完整容纳。
- 分区标题（`.section-head`）：紧凑双行高约 40px——步骤标签 + 17/600 标题同一行，12px 说明第二行，
  右侧按钮垂直居中；`.section` gap 8px、`scroll-margin-top: 64px`。
- 文件区：两列等宽卡片，间距 12px；`<=900px` 折单列。
- 工具栏：高度 48px，左右 24px；品牌区为 24px 图标 + 14/600 产品名 + 12px 版本号 +
  “本地 OCR”轻标签（不重复大标题/副标题）；保留原生 Windows 标题栏。
- 卡片 padding：统一 12px；卡片内部区块间距 8px；步骤间距 16px；结构间距落在
  `4/6/8/12/16/24/32`，不再使用 10/14/15/17/18/20px 等零散值，除控件固有高度（32/28/24px）。
- 桌面控件尺寸：默认按钮/输入/下拉 32px、分段/筛选 chip 28px、设置行 ≥44px；
  作为 Apple 44px 触控目标的桌面精度适配，不要求桌面鼠标控件全部 44px。

---

## 6. 阴影层级

| 层级 | 处理 | 用途 |
|---|---|---|
| Flat | 无阴影、无边框 | 页面画布、工具栏底、文本 |
| Hairline | 1px `#e0e0e0` / `#f0f0f0` | 卡片、输入、表格、分隔 |
| Backdrop blur | `saturate(180%) blur(20px)` + Parchment 80% | sticky 工具栏/浮层条 |
| Product shadow | `rgba(0,0,0,0.22) 3px 5px 30px` | 仅产品图标/展示图（本工具基本不用） |
| Overlay shadow | `0 18px 50px rgba(0,0,0,.18), 0 2px 8px rgba(0,0,0,.08)` | 仅 sheet / inspector / toast 模态浮层（桌面模态适配） |
| Knob shadow | `0 2px 4px rgba(0,0,0,.18), 0 0 0 .5px rgba(0,0,0,.05)` | 仅 `.switch-knob` 平台开关圆钮（平台控件例外） |

**规则**：
- 卡片、按钮、文字、表格**禁止投影**；层级来自白卡 vs Parchment 与 Hairline。
- 只有 sheet/inspector/toast 可以使用 `--shadow-overlay`；开关圆钮使用 `--shadow-knob`；
  不得给摘要指标选中态加投影。
- 禁止装饰性渐变背景；深色 tile 只用于 toast 等小面积浮层。

---

## 7. Do's and Don'ts

### Do
- 所有可交互元素（链接、主按钮、焦点环、选中态、进度条）统一 Action Blue `#0066cc` /
  Focus Blue `#0071e3`；不新增第二强调色。
- 层级优先用表面色（Canvas/Parchment/Pearl）+ 1px Hairline，而不是阴影。
- 标题 17px+ 使用 600 字重与 Apple tight 字距（-0.374px 等）；正文 400；禁用 500。
- 金额/计数/账号强制 `font-variant-numeric: tabular-nums`。
- 圆角只用 5 / 8 / 11 / 18 / 9999 五档 token。
- 所有颜色走 `:root` token；改配色后跑 `node scripts/check_contrast.mjs` 全过。
- 保留 `:focus-visible`、`aria-*`、`prefers-reduced-motion / reduced-transparency /
  prefers-contrast: more` 降级规则。
- 页面/组件保持桌面高密度：14px UI 正文、12px 表格/辅助、32px 紧凑控件、44px 设置行。

### Don't
- 不要引入第二个可交互强调色或旧 Apple 蓝 `#007aff/#0071ec`；不要使用装饰渐变。
- 不要给卡片、按钮、文字、表格、摘要指标选中态加阴影。
- 不要使用 `font-weight: 500`（Apple 梯子无 500）；不要在 12px/10px 小字上加负字距。
- 不要混用 6/7/9/10/12/14/16/20px 圆角；不要新增未登记色值。
- 不要在小字上使用 `#7a7a7a` 作为正文色（对比度不足）；正文/辅助用 `--label-2`。
- 不要把业务语义色当成按钮/链接强调色；Action Blue 才是唯一交互色。
- 不要引入外部字体/图标库；继续使用系统字体栈与内联 SVG 图标。
- 不要改变三步流程、表格列、inspector、sheet、更新横幅与现有数据展示密度来模仿 Apple 营销页的大留白；
  步骤2 保持左侧字段映射/右侧运行日志 1 : 1 双卡，不恢复独立右栏，不重新引入确认队列卡片；
  不要在步骤3 重新加入固定 540px 高度或四格大摘要卡。

---

## 8. 响应式行为

桌面窗口最小 1080×680（`tauri.conf.json`），布局断点：

| 断点 | 行为 |
|---|---|
| ≥1081px | 单栏全宽：步骤1 文件两列、步骤2 映射/日志 1 : 1 双卡、步骤3 摘要条单行（内容过长时自动换行） |
| ≤1080px | 文件区保持两列；步骤2 保持 1 : 1 双卡，摘要条自动换行，表格高度下限 200px |
| ≤900px | 文件区折单列、步骤2 双卡折单列、摘要条与合计金额换行、表格横向滚动 |
| ≤520px | inspector 字段对照双栏折单列（窗口极端窄时） |

- 表格保持 9 列 `min-width:1080px` 不压缩；窗宽不足时容器横向滚动且前两列 sticky 固定。
- 动效统一 `--ease-sheet: cubic-bezier(.32,.72,0,1)`；sheet 进入 `scale(.98)+translateY(6px)`，
  inspector 滑入 24px；`prefers-reduced-motion: reduce` 时全部降到 0.01ms。
- 减少透明度：工具栏回退为纯白无 blur；高对比模式提高 label-2/label-3 与分隔线对比度。
- 触控/鼠标目标：设置行 44px、主要按钮 32px；小图标按钮 28–32px（桌面精度）。

---

## 9. Agent 提示指南

实现或修改界面时按以下顺序检查：

1. **先查 token**：只使用 `frontend/src/styles.css` 的 `:root` 变量与本文 token；
   需要新颜色先登记到 DESIGN.md 与 `:root`，不要在组件内写死 hex。
2. **一个强调色**：交互一律 `--accent`（Action Blue `#0066cc`）；
   状态色只用于业务语义，不用于按钮/链接。
3. **Apple 组件语法**：
   - 主按钮 = Action Blue 胶囊；次按钮 = Pearl capsule；文本按钮 = Action Blue 文本链接；
   - 卡片 = 白底 + 1px Hairline + 18px 圆角 + 无阴影；
   - 结果摘要条 = Parchment 分组底 + 指标按钮白底/Hairline 选中态 + 无投影；筛选 chip 同行且可换行；
   - 开关 = 平台系统绿（例外）；输入/下拉 = 8px 圆角 + Hairline + Focus Blue 2px 焦点环。
4. **字重与字阶**：只用 300/400/600/700；正文字号 14px、辅助/表格 12px、微标签 10px；
   分区/弹层标题 17px、摘要指标数 20px/600、金额/计数 `tabular-nums`。
5. **圆角只用五档**：5 / 8 / 11 / 18 / 9999；禁止新增中间值。
6. **阴影**：卡片/按钮/文字无投影；仅 sheet/inspector/toast 用 `--shadow-overlay`；
   禁止装饰渐变。
7. **不要改变信息架构与功能**：保留现有三步流程、单栏全宽布局（步骤2 映射/日志 1 : 1 双卡、
   无确认队列、步骤3 摘要条即筛选、行开右侧抽屉）、表格列、inspector、sheet、更新横幅与所有
   aria/键盘/偏好降级行为。
8. **提交前验证**：
   - `node scripts/check_contrast.mjs` 全部 ≥4.5:1；
   - `npm run build` 通过；
   - `grep` 检查无旧色值（`#007aff`/`#0071ec`/`#f2f2f7`）、无 `font-weight: 500`、
     无残留卡片阴影、圆角均在五档 token 内；
   - 预览或 `npm run tauri:dev` 冒烟五类界面（选文件、字段映射、结果表、明细、设置/更新）。
9. **主品牌唯一**：本项目只使用 Apple 规范；若需参考其他品牌 token，必须先获得确认并
   更新本文件，不得在多处混用不同品牌语言。
