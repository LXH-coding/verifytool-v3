# v3 架构与关键决策

> 适用 v3.1.4：以本地 OCR（RapidOCR PP-OCRv6 + OpenCV 版面几何）为唯一识别路径，本地确定性质量守卫降级待确认，全流程离线。

## 1. 总览

```
Tauri 2 桌面壳 (Rust)                         Python sidecar (verifytool serve)
├─ sidecar.rs  ── JSON-lines stdin/stdout ──▶  RpcServer（后台读线程 + 主循环顺序执行）
│                                              ├─ service（提取缓存/编排/比对/导出/存储）
├─ update.rs（检查/验签/下载/更新助手/回滚）      ├─ ocr（本地 OCR：engine/layout/quality/long_image/source/extract）
├─ settings.rs（数据目录 %APPDATA%\com.verifytool.desktop） ├─ extractors（rule/ocr）
└─ clipboard.rs / 托盘 / 单实例 / 全局快捷键 / 自启动  ├─ matching（对齐/比对/映射推断/合并/自检）
                                               └─ rpc/server.py（纯 stdio JSON-lines，无模型桥接）
```

前端 React 18 + TS + Vite 只通过 Tauri `invoke` 调用 Rust 命令（`rpc`、`update_*`、设置/文件对话框等）；不接触更新 Token。

## 2. 数据契约（core/src/verifytool/models.py）

- `FieldValue { raw, normalized, source, confidence, valid, notes }`，`SOURCES = ("rule","text","ocr")`。
- `Record { row_no, page, src_file, fields, source, confidence, raw_cols, meta }`。
- `Extraction { headers, field_map, records, declared_total, pages, source, confidence, diagnostics, diagnostics_extra }`。
- `CompareResult { items, summary, diagnostics, meta }`；`CompareItem.status ∈ {ok,diff,pending,suspect,unmatched}`。
- 兼容旧数据：`FieldValue/Record/Extraction.from_dict` 在构造前把遗留旧来源值（`mineru` / `model`）重写为 `"ocr"`（历史 tasks.db 结果显示为「本地 OCR」）；未知来源回退 `rule`。
- 来源含义：`rule` 表格规则（1.0）、`text` 文本层 PDF（1.0）、`ocr` 本地 OCR（逐格置信度）。OCR `Extraction.source`：含 ocr 字段 → `ocr`，纯文本层 → `text`。
- `Extraction.diagnostics`（本地 OCR）关键键：`pages`（每页一条：page/source/rows/dropped_rows/non_person_rows/skipped_after_total/no_grid/cols_from_header/header_fields/used_prior_columns/remap_dropped/invalid_fields/ambiguous_cells/cross_column_items/skew_deg/errors/segs）、`units`（`{page,seg,y0,y1,source}` 相对页像素坐标）、`no_grid_pages`、`no_header_pages`、`column_risk_pages`、`failed_pages`、`risk_flags`、`quality_guard`、`errors`。风险键只由 `source=="ocr"` 页计算。
- 页编号约定：PDF 所有 `Record.page = 真实页码`（文本层页与扫描页同规则），页内分段号放 `meta["seg"]` 与 `units`；独立图片 `Record.page = 长图段序号`（1 起）。

## 3. 文档解析流水线

### 3.1 分流

| 输入 | 路径 | 来源 |
|---|---|---|
| Excel/CSV | `parsers/excel_parser.py` → `rule_extractor` | `rule`（confidence 1.0） |
| 文本层 PDF（页面 `get_text()` ≥ 30 字符） | `ocr/extract._extract_text_page`（pdfplumber `extract_tables`） | `text`（confidence 1.0） |
| 图片 / 扫描件 PDF | RapidOCR PP-OCRv6 + OpenCV 版面几何（`ocr/extract.py`）→ 本地质量守卫降级风险页/歧义字段 | `ocr`（本地逐格置信度；风险页/歧义 0.60） |

`extractors/ocr_extractor.py` 在函数体内延迟 `from ..ocr.extract import extract_pdf`，`import extractors` 不会加载 cv2/numpy/onnxruntime，本地 OCR 依赖异常时不影响表格/Excel 路径。

### 3.2 切段（ocr/long_image.py）

- 长图判定：高度 > 4500 或 高宽比 > 2.2；`guard_no_whole_long_image` 硬校验，禁止整张长图送入 OCR。
- `split_long_image`：在目标长度范围内找最空白横缝切段，空白缝不重叠、无空白缝按 `overlap=96` 重叠切（提取阶段按记录签名去重）；每段带 `y0/y1` 偏移用于坐标还原与跨段去重。

### 3.3 本地 OCR 主解析（ocr/）

- **引擎**（`ocr/engine.py`）：RapidOCR 双引擎 + `_OCR_LOCK` 串行保护（onnxruntime 会话非线程安全），逐文本框返回内容与置信度。
  - 全页引擎：PP-OCRv6 det small + rec small（版面定位/行带 fallback）；`Det.limit_side_len=736`、`Det.limit_type=max`、`Global.use_preprocess_img=False`；保留默认 cls（PP-OCRv4 mobile）。
  - 裁剪引擎：**rec PP-OCRv6 medium**（`Rec.model_type=ModelType.MEDIUM`，必须传枚举）；默认 `Global.use_det=False`、`Global.use_cls=False`；单行单元格走 `ocr_crop_scored_batch`（内部按 `crop_batch_size` 调 `RapidOCR.recognize_txt`），裁剪前按前景包围盒 + 去表格线/噪点收紧（`_tighten_crop`）；`crop_use_det=True` 时仍可逐格走 det+rec（兼容/对照）。
- **版面几何**（`ocr/layout.py`）：OpenCV 灰度/二值化、纠偏、水平/垂直投影与表格线检测，定位表头带、列区间、数据行带；无表格线时按 y 聚类成行，并按表头各项 x 中心推列（`intervals_from_header`）；续段沿用上一段列定义（`remap_columns`/`reuse_prior_columns`）。
- **提取**（`ocr/extract.py`）：
  - **按需精识**：`_scan_rows` 先收集需要复核的单元格——全页 fallback 为空/低置信（`ocr_engine.fullpage_trust_confidence`，默认 0.90）/字段校验失败/非单文本框或越界，以及有表格线页面的账号列（数字串对全页 small 不稳定，强制裁剪）；其余高置信且校验通过的 fallback 直接采信。待复核格子先整批 2x 精识，仅对「2x 与 fallback 不一致或 2x 为空且有前景」的格子再整批 3x 复核，空白格短路；`_resolve_refined_cell` 保留原 `_pick_cell`/歧义判定/置信度合并语义（`_refine_cell_scored` 为兼容包装），逐格置信度取 OCR 分数。
  - 页/段诊断独立累计：`rows/dropped_rows/non_person_rows/skipped_after_total/remap_dropped/invalid_fields/ambiguous_cells/cross_column_items/errors`。
  - 风险标记（仅扫描单元）：`no_grid`（无表格线且表头/列推导不可靠）、`no_header`（沿用前页列或表头字段 < 2）、`column_risk`（重映射丢列/非法字段比 ≥ 0.2/丢弃+非人员行占比 ≥ 0.2/歧义格占比 ≥ 0.1/跨列重叠 ≥ 2 或 ≥ 5%）、`failed`（errors/terminated）。
  - 容错：每个扫描段/长图段 try/except，失败写入 `errors` 与 `failed_pages` 继续其它段；全部无行时抛 `no_rows_message`；`extract_pdf_headers` 纯本地 OCR。

### 3.4 本地质量守卫（ocr/quality.py）

- **触发**：仅含 `source=="ocr"` 字段的 Extraction；诊断 `risk_flags`（no_grid / no_header / column_risk / failed）中的风险页。
- **页级降级**（`apply_local_quality_guard`）：对风险页上的 OCR 字段 `confidence = min(confidence, thresholds.confidence_warn)`（默认 0.60），追加 note「本地 OCR 风险页（no_grid/…）未经复核，已降级待确认」，写 `diagnostics["quality_guard"] = {triggered, risky_pages, risk_flags, downgraded_fields}`，并重算 Record/Extraction 置信度。
- **单格歧义降级**：`_scan_rows` 中 `ambiguous=True` 的字段同样封顶 `confidence_warn` + note「多次识别候选不一致，已降级待确认」。
- **低置信待确认**：`matching/matcher.py` 对所有字段按 `thresholds.confidence_low`（0.80）判定，低于阈值的不直接判「差异」，进入「待确认」；带「已降级待确认」note 的字段即使两文件值一致也判 `pending`（不静默放行）。
- **失败处理**：本地 OCR 整文件失败直接抛出可操作错误（不静默放行）。

### 3.5 字段映射推断（matching/mapping_infer.py，纯本地）

- **入口**：前端两侧文件就绪后调用 `infer_mapping` RPC → `service.infer_mapping_files` → 每侧 `extract_file`（同侧多份 `merge_extractions`）→ `infer_mapping(ext1, ext2, cfg)`。
- **分层打分**：
  1. 列画像：每列采样前 200 条非空值 + 完整度；内容特征 `_name_like` / `_account_like` / `_amount_like` / `_seq_like`（序号列压低账号/金额特征分）；
  2. 表头分：`parsers/header_map.field_column_scores`（别名强命中 0.9、模糊阈值 0.45、≥4 字别名只认强命中、排除词、金额合计列降权）；
  3. 配对分：姓名/账号 `0.55×内容 + 0.35×表头 + 0.9×同值交集`；金额 `0.65×内容 + 0.40×表头 + 0.35×同值交集`；`min_pair_score=0.55`，按分高低贪心一对一分配；置信度 = 分/1.6，≥ `auto_confidence` 才标 `auto`；
  4. 未命中的槽位按侧用 `field_indices` 表头别名回退（confidence 0.45，source=`header`）；
  5. 仍未命中留空（source=`none`），由用户在字段映射下拉框手动选择（source=`manual`）。
- 输出 `{file1, file2, confidence, sources, evidence}`；source 仅 `auto/header/none`（界面手动为 `manual`），无 AI 兜底。

### 3.6 缓存（service.extract_file）

- 进程内 LRU（24），key = `(abs path, mtime_ns, size, sheet, dpi, cfg 指纹[:16])`；
- `_cfg_fingerprint` 对整个 cfg 序列化（含 thresholds / OCR 参数）；
- 缓存只存确定性的本地 OCR 基础 `Extraction`，返回深拷贝。

### 3.7 配置要点（config/defaults.yaml）

```yaml
thresholds: { confidence_low: 0.80, confidence_warn: 0.60, ocr_header_fuzzy: 0.45, ocr_header_strong: 0.90,
              ocr_fullpage_max_side: 2200, ocr_image_max_side: 6000, ocr_image_assume_dpi: 300 }
limits:     { long_image: { max_height: 4500, max_aspect_ratio: 2.2, overlap: 96, segment_max_side: 2000 } }
ocr_engine: { fullpage_det_limit_side: 736, fullpage_det_limit_type: max, crop_use_det: false,
              crop_batch_size: 1, crop_rec_batch_num: 8, fullpage_trust_confidence: 0.90 }
inference:  { sample_rows: 200, min_pair_score: 0.55, auto_confidence: 0.55, ... }
```

## 4. RPC 并发与预载

- `RpcServer` 启动后台读线程 `_reader_loop`，请求进入 `_inbox` 由主循环顺序处理；协议只有请求/响应/事件，无模型桥接。
- `RpcServer.serve` 启动读线程前预载 `openpyxl/xlrd/pdfplumber/pymupdf/PIL/cv2/numpy/onnxruntime`（不预载 rapidocr 引擎；规避 Windows 下后台线程阻塞于 `stdin.readline` 时主线程再 import 原生扩展卡在 DLL 初始化）。
- `service.py`：`extract_file` 对非表格走本地 OCR（已含质量守卫）；`inspect_file/extract_headers/infer_mapping_files/compare_files` 全部纯本地。

## 5. 前端（Apple 浅色 UI）

> 视觉 token、组件状态与 Do's/Don'ts 以项目根 `DESIGN.md` 为准（Apple canonical token + 桌面密度适配层）；所有颜色/圆角/阴影走 `frontend/src/styles.css` 的 `:root` 变量。

- 文件区：表格走 `headers`；PDF/图片直接 `inspect`（本地 OCR 主解析并缓存），支持拖拽/点击/粘贴；失败文件可重试；卡片显示「正在本地 OCR 识别…」与条数/列数。
- 字段映射：列头 + 三行下拉始终展开（无来源/置信度/证据文字），未选文件时下拉禁用显示 `—`；增删文件/切工作表保留仍有效的手工映射；「重新自动识别」在有手工选择时先确认。
- 长任务：状态条显示 spinner/阶段进度与取消按钮；RPC `cancel` 由读者线程即时置位，抽取在文件/页/段/行边界以 `CancelledError` 中止并保留上一次结果。
- 布局：单栏全宽；步骤2 左侧字段映射卡 / 右侧运行日志卡（1 : 1，日志卡常显展开，无确认队列卡片）；步骤3 使用紧凑摘要条（四项指标可点击切换视图、内联待确认细分与金额、问题筛选 chip 同行换行），点击结果行（每行右侧有详情 chevron 与“点击查看详情”提示）打开右侧 `DetailInspector` 抽屉（仅字段对照，不含原始整行对照）；结果表 9 列全宽容纳、高度随窗口自适应（`clamp(200px, calc(100vh - 600px), 460px)`），窄窗横向滚动且前两列 sticky。
- 设置面板：「比对与对齐」（低置信阈值、记录键校验）、「软件更新」、「桌面集成」；无模型配置项；支持脏检查确认与焦点陷阱。
- 字段来源标签：`rule 规则 / text 文本层 / ocr 本地 OCR`。
- 更新 UI：顶部横幅（发现新版本/下载进度/已下载可安装/退出时安装/失败）+ 设置面板「软件更新」；下载文案为“下载更新”，重启安装前二次确认。
- 样式：Apple 浅色桌面适配——Action Blue `#0066cc`（Focus Blue `#0071e3`）、Parchment `#f5f5f7`、Canvas `#ffffff`、Hairline `#e0e0e0`；卡片白底 + 1px Hairline、无卡片投影；主按钮 Action Blue 胶囊、次按钮 Pearl capsule；结果摘要指标条按钮白底/Hairline 选中态；圆角仅 5/8/11/18/9999；字阶 10/12/14/17/20/21，字重仅 300/400/600/700；配色对比度脚本 37 组全部 ≥ 4.5:1。

## 6. 自动更新模块（src-tauri/src/update.rs）

详见 `docs/update.md`。要点：
- 配置：`update_defaults.json`（gitignored，仅 `repo_owner`/`repo_name` 非敏感公开配置，缺省默认 `LXH-coding/verifytool-v3`）+ 设置项 + 环境变量；前端不接触更新 Token（公开仓默认免 Token，前端也不返回任何 token）。
- 检查：静态 Feed 或 GitHub 公开 Release `latest`（优先用 `latest.json` 的 API 资产 URL + `Accept: application/octet-stream`，其匿名限流时回退公开 `browser_download_url`）；匿名 `releases/latest` API 限流或连接失败时走免配额 tag 回退（直连 `github.com/.../releases/latest` 跟随 302 从最终 URL 解析 tag → 标准直链 / `ghproxy.net` 镜像拉 `latest.json` 过 ed25519 验签，安装包地址只由签名清单 `filename` 拼接；最后才用 jsDelivr 探版本号，绝不用 jsDelivr 下载文件）；若调试配置了非空 `token` 且返回 HTTP 401，自动去 token 匿名重试一次；验签 `"app release <version>\n" + sums`（ed25519-dalek，内置公钥）；
- 状态机：`idle → checking → available → downloading → downloaded → installing / ready_on_exit / error`；事件 `update-progress`（进度）与 `update-event`（阶段/状态快照）。
- 下载：有序候选 `candidate_urls` = API 资产地址（`asset.url` + octet-stream，302 跳 `release-assets.githubusercontent.com`）→ 直连 `browser_download_url` → `ghproxy.net` 镜像前缀（`update.enable_mirror` 开启时）；仅首候选带 token/octet-stream（401 去 token 重试一次），后续候选匿名不带 octet-stream；网络/超时/断流/5xx/限流或 SHA-256 不符均清理 `.part` 后切下一候选（哈希不符坏文件绝不保存），全候选哈希失败明确报「SHA-256 不一致拒绝安装」，本地写盘/超限 Fatal 直接停止；代理经 `reqwest::Proxy::custom`（env 代理优先于 Windows 注册表系统代理，`update.use_system_proxy` 默认开，本地回环与 `ProxyOverride` 强制直连）；大小上限 600MB；全失败错误提示 Release `html_url` 供手动下载。
- 安装助手：`--apply-update <installer> <sha256> <version> <pid> <install_dir> <exe_name>`（在 `run()` 最前面拦截，不启动 GUI）；等待主进程退出 → 校验哈希 → 备份 `<install_dir>.old` → `installer /S /D=<install_dir>`（`raw_arg` 保持 `/D=` 不加引号）→ 校验新 exe → 重启新版本并清理 `.old`；失败则删除半成品、还原 `.old`、重启旧版；写 `logs/update.log`。
- 数据目录：`settings::data_dir` 固定 `app.path().app_data_dir()`（`%APPDATA%\com.verifytool.desktop`）；`data_dir_headless()` 供更新助手使用。

## 7. 关键决策与权衡

1. **本地 OCR 唯一路径**：RapidOCR PP-OCRv6 + OpenCV 版面几何离线、逐格置信度；全页 small 负责版面定位，单元格按需裁剪 rec medium 精识（真实截图 122 条三字段 100%、CER 0，冷启动约 78–83s；优化前约 288–346s；2 页扫描 PDF 32/32，约 54–71s）。
2. **风险不静默通过**：无表格线/无表头/列风险/失败页与歧义单元格的 OCR 字段由本地质量守卫降级 0.60 并带「已降级待确认」note，匹配层进入「待确认」队列；不依赖外部模型。
3. **纯本地映射推断**：表头别名 + 内容特征 + 两侧同值交集 + 表头回退 + 人工手动覆盖；低置信槽位不再调用模型。
4. **缓存按整份 cfg 失效**：阈值或 OCR 参数变化会重新提取；缓存存确定性 Extraction 的深拷贝。
5. **更新只接受 NSIS 用户级安装包**：`installMode=currentUser`、`/S` 静默覆盖无需 UAC；不提供 MSI/便携包，避免多形态导致的数据目录与升级路径分裂。
6. **更新签名私钥永不入库**：公钥进源码（可验证性），私钥只在本机 `.secrets/`（gitignored）；构建脚本强制比对公钥一致性。
