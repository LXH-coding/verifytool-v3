# v3 架构与关键决策

> 适用 v3.0.2：恢复 v2 本地 OCR（RapidOCR PP-OCRv6 + OpenCV 版面几何）为主解析路径，Qwen 复核/兜底。

## 1. 总览

```
Tauri 2 桌面壳 (Rust)                         Python sidecar (verifytool serve)
├─ sidecar.rs  ── JSON-lines stdin/stdout ──▶  RpcServer（后台读线程 + 主循环顺序执行）
│   └─ ai_request(target/options) ──┐          ├─ service（提取缓存/编排/比对/导出/存储）
│                                   ▼          ├─ ocr（本地 OCR：engine/layout/long_image/source/extract）
├─ model.rs（reqwest 单 Qwen 客户端）◀─ ai_response ├─ document（source/table_parse/agent/review）
│   target=agent → Qwen3.8-27B                 ├─ extractors（rule/ocr/model）
├─ update.rs（检查/验签/下载/更新助手/回滚）      ├─ matching（对齐/比对/映射推断/合并/自检）
├─ settings.rs（数据目录 %APPDATA%\com.verifytool.desktop） └─ rpc/server.py BridgeGateway（线程安全等待器）
└─ clipboard.rs / 托盘 / 单实例 / 全局快捷键 / 自启动
```

前端 React 18 + TS + Vite 只通过 Tauri `invoke` 调用 Rust 命令（`rpc`、`check_model_connection`、`update_*`、设置/文件对话框等）；
不接触模型 Key 与更新 Token。

## 2. 数据契约（core/src/verifytool/models.py）

- `FieldValue { raw, normalized, source, confidence, valid, notes }`，`SOURCES = ("rule","text","ocr","model")`。
- `Record { row_no, page, src_file, fields, source, confidence, raw_cols, meta }`。
- `Extraction { headers, field_map, records, declared_total, pages, source, confidence, diagnostics, diagnostics_extra }`。
- `CompareResult { items, summary, diagnostics, meta }`；`CompareItem.status ∈ {ok,diff,pending,suspect,unmatched}`。
- 兼容旧数据：`FieldValue/Record/Extraction.from_dict` 在构造前把遗留旧来源值重写为 `"ocr"`（历史 tasks.db 结果显示为「本地 OCR」）；未知来源回退 `rule`。
- 来源含义：`rule` 表格规则（1.0）、`text` 文本层 PDF（1.0）、`ocr` 本地 OCR（逐格置信度）、`model` 仅 Qwen；OCR `Extraction.source`：含 ocr 字段 → `ocr`，纯文本层 → `text`，全部为 Qwen → `model`。
- `Extraction.diagnostics`（本地 OCR）关键键：`pages`（每页一条：page/source/rows/dropped_rows/non_person_rows/skipped_after_total/no_grid/cols_from_header/header_fields/used_prior_columns/remap_dropped/invalid_fields/ambiguous_cells/cross_column_items/skew_deg/errors/segs）、`units`（`{page,seg,y0,y1,source}` 相对页像素坐标，供 Qwen 复核 y 映射）、`no_grid_pages`、`no_header_pages`、`column_risk_pages`、`failed_pages`、`risk_flags`、`errors`。风险键只由 `source=="ocr"` 页计算。
- 页编号约定：PDF 所有 `Record.page = 真实页码`（文本层页与扫描页同规则），页内分段号放 `meta["seg"]` 与 `units`；独立图片 `Record.page = 长图段序号`（1 起）。

## 3. 文档解析流水线

### 3.1 分流

| 输入 | 路径 | 来源 |
|---|---|---|
| Excel/CSV | `parsers/excel_parser.py` → `rule_extractor` | `rule`（confidence 1.0） |
| 文本层 PDF（页面 `get_text()` ≥ 30 字符） | `ocr/extract._extract_text_page`（pdfplumber `extract_tables`） | `text`（confidence 1.0） |
| 图片 / 扫描件 PDF | RapidOCR PP-OCRv6 + OpenCV 版面几何（`ocr/extract.py`）→ 风险/低置信/失败时 Qwen 按段结构化重读并交叉校验 | `ocr`（本地逐格置信度，交叉校验后 0.90/0.60）/ `model`（Qwen 补齐或兜底） |

`extractors/ocr_extractor.py` 在函数体内延迟 `from ..ocr.extract import extract_pdf`，`import extractors` 不会加载 cv2/numpy/onnxruntime，本地 OCR 依赖异常时不影响表格/Excel 路径。

### 3.2 渲染与切段（document/source.py，纯 Pillow/PyMuPDF）

- 图片：Pillow 打开（EXIF 旋转、RGB、最长边 ≤ `document.image_max_side` 6000）；PDF 扫描页：PyMuPDF `get_pixmap(dpi=300)`。
- 长图判定沿用 v2：高度 > 4500 或 高宽比 > 2.2；`guard_no_whole_long_image` 硬校验。
- `split_page_segments`：
  - 每段缩放后最长边 ≤ `document.segment_max_side`（默认 2400，满足 Qwen data URL 与 `limits.model_segment_max_bytes` 上限）；
  - 目标显示高度 `document.segment_max_height`（默认 420）→ 原图目标高度 = 420 / (2400 / 页宽)；
  - 在 `[55%·target, target]` 找最空行（`row_dark_fraction`）切缝；空白缝不重叠，否则带 `limits.long_image.overlap=96` 重叠切（`review.read_qwen_units` 按记录签名去重）；
  - 每段自身仍受高宽比上限约束，不会触发长图禁令。
- 模型调用前：`to_data_url` 再次确保最长边 ≤ 2400，超过 `limits.model_segment_max_bytes`（约 10MiB）自动转 JPEG 并继续缩放。

### 3.3 本地 OCR 主解析（ocr/）

- **引擎**（`ocr/engine.py`）：RapidOCR PP-OCRv6（det/rec/cls ONNX 模型随包分发）+ `_OCR_LOCK` 串行保护，逐文本框返回内容与置信度。
- **版面几何**（`ocr/layout.py`）：OpenCV 灰度/去噪/二值化、水平/垂直投影与表格线检测，定位表头带、列区间、数据行带；无表格线时按文本框聚类推断列。
- **提取**（`ocr/extract.py`）：
  - 单元格按 `_refine_cell_scored` 细化并给出 `(text, score, ambiguous)`；逐格置信度取 OCR 分数与细化一致性；
  - 页/段诊断独立累计：`rows/dropped_rows/non_person_rows/skipped_after_total/remap_dropped/invalid_fields/ambiguous_cells/cross_column_items/errors`；
  - 风险标记（仅扫描单元）：`no_grid`（无表格线）、`no_header`（沿用前页列或表头字段 < 2）、`column_risk`（列来自表头推断/重映射丢列/非法字段比 ≥ 0.2/丢弃+非人员行占比 ≥ 0.2/歧义格占比 ≥ 0.1/跨列重叠 ≥ 2 或 ≥ 5%）；
  - 容错：每个扫描段/长图段 try/except，失败写入 `errors` 与 `failed_pages` 继续其它段；全部无行时抛 `no_rows_message`；
  - `extract_pdf_headers` 保持本地 OCR，无网关依赖。

### 3.4 Qwen 复核 / 兜底（document/review.py）

- **触发**（`qwen_review_reasons(extraction, cfg)`，顺序固定）：
  1. extraction 不含 `source=="ocr"` 字段（纯文本层 PDF、表格）→ `[]`（always 也不调用）；
  2. `ocr.always_crosscheck == true` → `["always_crosscheck"]`（不受 `model.enabled/auto_fallback` 影响）；
  3. 非 always 且 `model.enabled==false` 或 `model.auto_fallback==false` → `[]`；
  4. 否则：`no_records`、`low_confidence`（name/account/amount 非空且 confidence < `model.fallback_confidence`(0.80) 的记录占比 ≥ `ocr.review_low_ratio`(0.25)）、`no_grid`、`no_header`、`column_risk`、`failed_segment`。
- **按段渲染**（`render_review_units`）：图片按 `document.image_max_side`、PDF 逐页跳过文本页（`get_text().strip() >= 30`）按 `document.render_dpi` 渲染，`split_page_segments` 切段；若传入 `ocr_units`（`diagnostics["units"]`），按归一化 y 区间 `(y0/H, y1/H)` 重叠把每个 Qwen 段映射到 OCR 的 `page/seg`（同页取重叠最大），PDF 文本页不生成 Qwen 单元。
- **Qwen 单元读取**（`read_qwen_units`）：首段 `headers_hint=None`（避免对含表头首段重复提示）；后续段携带首个成功单元表头；失败对半切图重试（`split_in_half`，深度 ≤ 1）；每段结果 `filter_qwen_records` 丢弃合计行与重复表头行，跨段重叠（`overlap=96`）尾部 3 条按签名去重；并发度 `document.concurrency`；记录 `meta.qwen_unit={page,seg}` 与 `meta.qwen_field_map`。
- **对齐**（`align_qwen_records`）：贪心一对一，分值 账号相等 +5 / 姓名相等 +3 / 金额相等（Decimal 差 ≤ 0.005）+2 / 同页 +1；剩余为 `qwen_only`。
- **交叉校验**（`crosscheck_ocr_with_qwen`）：
  - 一致 → `confidence=max(conf, 0.90)`、保持 `source=ocr`、note「Qwen 复核一致」；
  - 冲突（双方有效非空且不等）→ 保留本地 raw/source、降 `min(conf, 0.60)`、note「本地 OCR 与 Qwen 不一致（OCR「x」/ Qwen「y」），已降级待确认」（任何模式均降级，不静默通过）；
  - 本地空或 `valid=False` 且 Qwen 合法 → 补齐 `source=model`，confidence `0.60`（always）/ `0.90`（非 always），note「Qwen 复核补充」；
  - 本地有效但 Qwen 无值/无对应行 → always 或记录位于 `risky_pages` 时降 0.60 + note「…无法交叉校验，已降级待确认」，否则保持；
  - Qwen-only 行：`is_record_row` → `filter_qwen_records` → 与全部 OCR 行（及已追加行）碰撞检查（归一化签名相等 / 姓名+金额相等 / 账号相等命中即丢）→ `raw_cols` 先 `_canonical_records` 对齐参考列、再按 `qwen_field_map` 写入 `base.field_map` 对应参考列 → 追加 `source=model`、confidence=0.60、note「仅 Qwen 识别到（本地 OCR 未识别），已降级待确认」。
- **always 安全模式不可用语义**（`review_extraction`，禁止静默放行）：
  - `always=true`：Qwen 不可用/全部失败/网关为空/model 禁用 → 所有 `source=="ocr"` 字段 `min(conf,0.60)` + note「Qwen 交叉校验不可用（原因），已降级待确认」+ `diagnostics.qwen_review.error`，返回 base 不抛错；
  - `always=false`：仅 `risky_pages`（no_grid ∪ no_header ∪ column_risk ∪ failed）上的 ocr 字段降 0.60 + note「风险页未完成 Qwen 交叉校验，已降级待确认」+ error diag，其余保持；
  - 复核结果写 `diagnostics["qwen_review"]`，重算 `Extraction.source/confidence`。
- **整文件 Qwen 兜底**（`extract_with_model`，本地 OCR 失败时）：经 `render_review_units` + `read_qwen_units`（split 重试/去重/过滤）；合法非空字段 confidence=0.60 + note「仅 Qwen 识别（本地 OCR 失败，未交叉校验），已降级待确认」，非法字段 0.40 + `valid=False`，`source=model`；`diagnostics_extra["model_fallback"]={reason:"local_ocr_failed",rows,units_ok,units_error}`。`inspect` 失败兜底返回 `source="model"`、`fallback="qwen"`、`ocr_error`。

### 3.5 缓存（service.extract_file）

- 进程内 LRU（24），key = `(abs path, mtime_ns, size, sheet, dpi, cfg 指纹[:16], 模型配置指纹[:12])`；
- `_cfg_fingerprint` 对 `{k:v for k,v in cfg.items() if k != "ocr"}` 序列化（`ocr` 段仅含复核开关，不影响本地 OCR 结果），使 `inspect`（默认 cfg）与 `compare`（含 `ocr.always_crosscheck`）命中同一份基础 OCR 缓存；未来若在 `ocr` 段新增影响识别行为的配置须纳入指纹；
- `_model_fingerprint` 仅取 `(base_url, agent_model, model)`（不含 api_key、无旧模型字段）；
- 缓存只存本地 OCR 基础 `Extraction`，Qwen 复核结果不入缓存；返回深拷贝。

### 3.6 配置要点（config/defaults.yaml）

```yaml
ocr:      { always_crosscheck: false, review_low_ratio: 0.25,
            review_on_no_grid: true, review_on_no_header: true, review_on_column_risk: true }
thresholds: { confidence_low: 0.80, ocr_header_fuzzy: 0.45, ocr_header_strong: 0.90,
              ocr_fullpage_max_side: 2200, ocr_image_max_side: 6000, ocr_image_assume_dpi: 300 }
limits:   { long_image: { max_height: 4500, max_aspect_ratio: 2.2, overlap: 96, segment_max_side: 2000 },
            model_image_max_side: 1600, model_segment_max_bytes: 9437184 }
document: { render_dpi: 300, image_max_side: 6000, segment_max_side: 2400,
            segment_max_height: 420, concurrency: 4, agent_max_tokens: 8192 }
model:    { enabled: true, auto_fallback: true, timeout_seconds: 120, max_retries: 1, max_tokens: 4096,
            fallback_confidence: 0.80,
            confidence_confirmed: 0.90, confidence_warn: 0.60, confidence_invalid: 0.40 }
```

模型端点/名称/Key 与时间参数来自 gitignored `model_defaults.json`（`base_url`、`api_key`、`agent_model`、`timeout_seconds`、`max_tokens`；遗留旧键忽略不转发），可被设置页（非敏感 + api_key）与环境变量覆盖。

## 4. 模型网关与 RPC 并发

- Python `ModelGateway.complete(messages, **kwargs)`；`HttpGateway`（CLI/测试）与 `BridgeGateway`（sidecar）：
  - 单 Qwen：恒用 `agent_model` + `max_tokens` + `timeout_seconds`；`target` 保留兼容（恒按 `agent` 处理）；
  - 支持 `temperature/presence_penalty/frequency_penalty/top_p/seed`；响应兼容普通 JSON 与 SSE（`data:` 行汇总 `content/finish_reason/usage/model`）；错误信息掩码 Key；超时不重试（避免长推理重复耗时，由上层切分处理）。
- Rust `model.rs::chat(cfg, target, messages, options)` 与 Python 语义一致（恒 `agent_model` + `max_tokens`，不发 `max_completion_tokens`）；`sidecar.rs` 收到 `ai_request` 后读取 `target`（兼容旧 payload）与采样参数并异步调用，`ai_response` 写回 stdin。
- RPC 并发：
  - Qwen 复核/兜底用线程池并发调用模型（`document.concurrency=4`），`BridgeGateway.complete` 可被多个线程同时调用；
  - `RpcServer` 启动后台读线程 `_reader_loop`：`type=ai_response` 按 id 唤醒对应等待器（`Event + box`），其余请求进入 `_inbox` 由主循环顺序处理；
  - `RpcServer.serve` 启动读线程前预载 `openpyxl/xlrd/pdfplumber/pymupdf/PIL/cv2/numpy/onnxruntime`（不预载 rapidocr 引擎；规避 Windows 下后台线程阻塞于 `stdin.readline` 时主线程再 import 原生扩展卡在 DLL 初始化）。
- `service.py` 对 PDF/图片：`extract_file` 非表格走本地 OCR，不依赖 gateway（保留形参兼容）；`extract_file_with_ai` 按 `qwen_review_reasons` / always 调用 `review_extraction`；本地 OCR 失败且 `model.enabled` 时走 `extract_with_model`；`inspect` 只在本地 OCR 失败时走 Qwen 兜底，成功路径不触发 Qwen 复核（保持离线可用）。

## 5. 前端（Apple 浅色 UI）

- 文件区：表格走 `headers`；PDF/图片直接 `inspect`（本地 OCR 主解析并缓存），卡片显示「正在本地 OCR 识别…」与条数/列数；inspect 返回 `fallback="qwen"` 时日志提示「本地 OCR 失败，已用 Qwen 重读」。
- 模型状态卡：单 Qwen 卡片（`表格结构化 · 复核/兜底`，`qwen-color.svg` 图标）显示状态/延迟/模型名/端点；`unreachable/error` 时显示 Aone 提示；卡片说明本地 OCR 主解析 + Qwen 触发条件 + always 安全模式 +「Qwen 不可用时降级待确认」。
- 设置面板：Base URL / Qwen 模型名 / API Key；「比对与对齐」新增「始终用 Qwen 交叉校验（安全模式）」开关（`ocr_always_crosscheck`，默认关闭），compare 以 `cfg_overrides.ocr.always_crosscheck` 下发，超时 1800s（`App.tsx`）。
- 字段来源标签：`rule 规则 / text 文本层 / ocr 本地 OCR / model Qwen`。
- 更新 UI：顶部横幅（发现新版本/下载进度/已下载可安装/退出时安装/失败）+ 设置面板「软件更新」（当前版本、上次检查、自动检查开关、更新方式、检查更新、下载/安装按钮、版本说明与大小）。
- 样式：延续 v2 主题变量；`.src-ocr`（配色不变）、`.model-row*`、`.update-banner`、`.update-progress` 等类；配色对比度脚本 38 组全部 ≥ 4.5:1。

## 6. 自动更新模块（src-tauri/src/update.rs）

详见 `docs/update.md`。要点：
- 配置：`update_defaults.json`（gitignored）+ 环境变量；只读 Token 仅在 Rust 侧使用，不返回前端/不写日志。
- 检查：静态 Feed 或 GitHub 私有 Release `latest`（`latest.json` 资产）；验签 `"app release <version>\n" + sums`（ed25519-dalek，内置公钥）；
- 状态机：`idle → checking → available → downloading → downloaded → installing / ready_on_exit / error`；事件 `update-progress`（进度）与 `update-event`（阶段/状态快照）。
- 下载：`reqwest` 流式写入 `%TEMP%\verifytool-update\<version>\<filename>.part` → SHA-256 比对 → 重命名；大小上限 600MB。
- 安装助手：`--apply-update <installer> <sha256> <version> <pid> <install_dir> <exe_name>`（在 `run()` 最前面拦截，不启动 GUI）；等待主进程退出 → 校验哈希 → 备份 `<install_dir>.old` → `installer /S /D=<install_dir>`（`raw_arg` 保持 `/D=` 不加引号）→ 校验新 exe → 重启新版本并清理 `.old`；失败则删除半成品、还原 `.old`、重启旧版；写 `logs/update.log`。
- 数据目录：`settings::data_dir` 固定 `app.path().app_data_dir()`（`%APPDATA%\com.verifytool.desktop`）；`data_dir_headless()` 供更新助手使用。

## 7. 关键决策与权衡

1. **本地 OCR 为主、Qwen 为辅**：RapidOCR PP-OCRv6 + OpenCV 版面几何离线、快、逐格置信度，避免把整页识别交给视觉大模型产生不可控幻觉；Qwen 仅在低置信、无表格线/无表头/串列风险或本地 OCR 失败时按段结构化重读，并做确定性交叉校验。
2. **冲突降级 0.60 不静默通过**：本地 OCR 与 Qwen 冲突时保留本地值并降级进入待确认；「始终用 Qwen 交叉校验」安全模式下 Qwen 不可用/失败同样全部降级 0.60（而非抛错或沿用高置信），保证安全模式不放行未经复核的结果。
3. **Qwen 失败对半切图重试**：`split_in_half` 深度 ≤ 1，小段输出更少，通常能在半段内返回成功；跨段重叠切结果按签名去重。
4. **缓存键剔除 `ocr` 复核开关**：`inspect` 与 `compare` 共享同一份本地 OCR 缓存，切换 always 不重算本地 OCR；模型配置变更仍使缓存失效，Key 不参与摘要。
5. **更新只接受 NSIS 用户级安装包**：`installMode=currentUser`、`/S` 静默覆盖无需 UAC；不提供 MSI/便携包，避免多形态导致的数据目录与升级路径分裂。
6. **更新签名私钥永不入库**：公钥进源码（可验证性），私钥只在本机 `.secrets/`（gitignored）；构建脚本强制比对公钥一致性。
