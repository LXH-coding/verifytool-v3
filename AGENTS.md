# AGENTS.md — 接手必读（v3）

> 本项目 `课酬支付信息核对-v3` 是 v2 的重构：**Tauri 2 桌面壳 + React 18 前端 + 精简 Python 核心（sidecar）
> + 本地 OCR 主解析（RapidOCR PP-OCRv6 + OpenCV 版面几何）+ 内网 Qwen 复核/兜底 + ed25519 签名自动更新**。
> v2 目录保持原样不动，作为本地 OCR 回归参考来源。

## 0. 一句话

Windows 桌面工具：拿 **文件2（基准侧）** 核对 **文件1（明细表）** 的 **姓名 / 账号 / 金额**，标出差异、导 Excel。
硬约束：**统一 Extraction/Record（source + confidence）**、**模型输出必须过确定性校验**、
**低置信不直接判差异（进「待确认」）**、**长图/超限图必须先切段**、**对齐优先记录键（无键按行号并提示风险）**、
**更新清单必须验签（失败/哈希不符/降级一律拒绝）**。

## 1. 五分钟上手

```bat
:: 依赖
D:\python.exe -m pip install -r core\requirements.txt
npm install
npm --prefix frontend install

:: 核心测试（假网关）
D:\python.exe -X utf8 core\tests\test_core_contracts.py
D:\python.exe -X utf8 core\tests\test_rpc_protocol.py
node scripts\check_contrast.mjs

:: Rust 单元测试
cd src-tauri && cargo test --lib

:: 桌面开发
npm run tauri:dev

:: 发布（sidecar → 前端 → NSIS → 签名 latest.json）
D:\python.exe -X utf8 scripts\build_release.py --notes "更新说明"
D:\python.exe -X utf8 scripts\publish_release.py --version 3.0.1
D:\python.exe -X utf8 scripts\verify_package.py
```

- **解释器用 `D:\python.exe`**（3.12.9 + 项目依赖；裸 `python` 可能指向别的解释器）。
- Rust 工具链在 `D:\rust`（`RUSTUP_HOME=D:\rust\rustup`、`CARGO_HOME=D:\rust\cargo`，cargo 在 `D:\rust\cargo\bin`）；
  MSVC Build Tools 在 `D:\VSBuildTools`。运行 cargo/npm 前按需补 PATH。
- `verifytool/__init__.py` 非 frozen 模式会 `crt_fix.preload()`（规避 onnxruntime WinError 1114）；开发/测试进程须**先 import verifytool 再 import onnxruntime/rapidocr**；冻结 sidecar 由 `build_sidecar.py` 覆盖 System32 新版 CRT。
- 内网 Qwen 端点 `http://10.123.3.10:30552/v1/chat/completions` 需登录 Aone；本地 OCR 离线可跑，不依赖 Aone。
- 本地 OCR 引擎（RapidOCR）首次加载 1–2s、单页识别数秒（2 页扫描 PDF 冷启动约 55s），同一进程内引擎 `_OCR_LOCK` 串行；缓存命中后秒级。

## 2. 模块地图

| 路径 | 职责 |
|---|---|
| `core/src/verifytool/models.py` | 统一数据契约：FieldValue/Record/Extraction/CompareItem/CompareResult；`SOURCES=(rule,text,ocr,model)`；from_dict 兼容旧来源值 → `ocr` |
| `ocr/` | 本地 OCR 主解析（自 v2 迁移）：`engine.py`（RapidOCR PP-OCRv6 双引擎 + `_OCR_LOCK`）、`layout.py`（OpenCV 版面几何/表格线/列）、`long_image.py`（长图判定）、`source.py`（图像来源工具）、`extract.py`（页/段编排、逐格置信度、诊断与风险标记） |
| `document/source.py` | Pillow/PyMuPDF：读图/渲染、长图切分（`split_long_image`/`guard_no_whole_long_image`）、按显示高度切段（`split_page_segments`）、data URL 编码（限 2400px/字节上限） |
| `document/agent.py` | Qwen 结构化抽取（target=agent，JSON 数组格式）、表格→Extraction、字段裁图重读；校验失败 0.40 拒收 |
| `document/table_parse.py` | 表格内容解析：JSON / HTML `<table>`（colspan/rowspan）/ Markdown 管道表 |
| `document/review.py` | Qwen 复核/兜底：`render_review_units`（按段渲染并用归一化 y 映射 OCR 单元）、`read_qwen_units`（split 重试、跨段去重、表头/合计过滤）、`align_qwen_records`、`crosscheck_ocr_with_qwen`（一致 0.90 / 冲突 0.60 / 补齐 / Qwen-only 0.60）、`qwen_review_reasons`（触发条件）、`review_extraction`（always 不可用降级语义） |
| `extractors/` | 抽取器注册表：`rule` / `ocr`（`ocr_extractor.py` 延迟导入 `ocr.extract`）/ `model`（`model_extractor.py` = Qwen 整文件兜底/映射建议/差异解释） |
| `model/http_gateway.py` | 单 Qwen HTTP 网关（恒用 agent_model + max_tokens、SSE 汇总、超时不重试；target 入参保留兼容） |
| `matching/` | 对齐（记录键/姓名兜底/行号）、比对（低置信→pending）、自动映射推断、合并、自检；`ocr` 与 `model` 同等走置信度规则 |
| `rpc/server.py` | stdio JSON-lines 协议；`BridgeGateway` 线程安全等待器 + 后台读线程分发 `ai_response`；启动预载重型模块（`cv2/numpy/onnxruntime` 等，规避 Windows 线程读 stdin 时 import 原生扩展卡死，不预载 rapidocr 引擎） |
| `service.py` | 编排/提取缓存（指纹含 cfg + 模型配置，剔除 `ocr` 复核开关）；`extract_file` 非表格走本地 OCR（不依赖网关）；`extract_file_with_ai` 按 `qwen_review_reasons`/always 走复核，本地 OCR 失败或 inspect 失败走 Qwen 兜底；`inspect_file/extract_headers/compare_files/infer_mapping_files` |
| `config/defaults.yaml` | 字段别名、校验、`ocr`（always_crosscheck / review_on_* / review_low_ratio）、`thresholds`（ocr_*）、`limits`（long_image / model_image_max_side / model_segment_max_bytes）、`document`（切段/并发/token）、`model`（超时/置信度分级） |
| `frontend/src/App.tsx` | 文件区、自动映射、结果、单 Qwen 模型状态卡、更新横幅、设置；compare 传 `ocr.always_crosscheck` 与 1800s 超时 |
| `frontend/src/components/` | `ui.tsx`、`FileIntake`、`ResultView`、`DetailInspector`、`SettingsSheet`（含软件更新区与「始终用 Qwen 交叉校验（安全模式）」开关）、`UpdateBanner` |
| `frontend/src/hooks/useModelStatus.ts` | 单 Qwen 连通性自动检测（启动 / 回窗口 >30s / 手动重检） |
| `src-tauri/src/model.rs` | 单 Qwen HTTP 客户端：`chat(cfg, target, messages, options)`（恒 agent_model + max_tokens）、`check_connection`（恒 Qwen，返回 target=agent）、Key 掩码 |
| `src-tauri/src/update.rs` | 自动更新：配置/Feed 解析/验签/SHA-256/流式下载/进度事件/更新助手 `--apply-update`/回滚/日志/单测 |
| `src-tauri/src/settings.rs` | 设置默认值（含 `ocr_always_crosscheck: false`、`update.auto_check/mode`、`last_update_check`）；数据目录固定 appData（`data_dir_headless` 供更新助手） |
| `src-tauri/src/sidecar.rs` | sidecar 生命周期 + `ai_request` 透传 target/options 到 `model::chat`（兼容旧 payload） |
| `scripts/build_release.py` / `publish_release.py` | 构建 NSIS + 生成签名 `latest.json` / gh 发布私有 Release |
| `scripts/build_sidecar.py` | PyInstaller onedir：`--collect-data rapidocr`、保留 cv2/numpy/onnxruntime/rapidocr、prune opencv ffmpeg DLL、CRT 覆盖 |
| `scripts/verify_package.py` | 发布产物/静默安装/签名/冻结 sidecar 含本地 OCR 依赖与 PP-OCRv6 模型/冒烟校验 |
| `docs/update.md` | 自动更新 runbook（密钥/Secrets/发布/回滚/本地测试 Feed/负向测试） |

## 3. 必须守的规则

1. **核心零 UI 依赖**；`core/` 不 import GUI 库。
2. **所有字段必须带 `source` + `confidence`**；新来源走 `FieldValue`；前端来源标签 `SOURCE_LABEL` 同步（`rule/text/ocr/model`，ocr=本地 OCR，model=Qwen）。
3. **模型不能绕过校验**：Qwen 输出必须过 `validators`；非法值 `valid=False, confidence=0.40`；不得覆盖确定性高置信值。
4. **置信度由确定性规则推导**：本地 OCR 高置信 / 交叉校验一致 0.90、未确认/冲突/模型兜底 0.60、校验失败 0.40；< `confidence_low`（0.80）由 matcher 判 `pending`，不直接判差异。**冲突不静默通过**（任何模式下本地 OCR 与 Qwen 冲突均降 0.60）。
5. **长图/超限图禁止整图送模型**：`split_page_segments` 切段；`guard_no_whole_long_image` 硬校验；每段最长边 ≤ `document.segment_max_side`（2400，满足 Qwen data URL 上限）。
6. **保留本地 OCR 依赖**：`core/requirements.txt`、`scripts/build_sidecar.py` 必须打包 rapidocr/onnxruntime/opencv-python-headless/numpy 与 `rapidocr` 模型数据（`--collect-data rapidocr`），不得引入外部文档解析模型替代本地 OCR 主解析；仅可删除未使用的 `opencv_videoio_ffmpeg*.dll` 减体积。开发/测试进程先 `import verifytool` 再 `import onnxruntime/rapidocr`。
7. **新增格式只加 parser 注册**（`PARSERS`），**新增抽取方式只加 extractor 注册**（`EXTRACTORS`：rule/ocr/model），不改 `matching`。
8. **配置驱动**：字段别名/阈值/切段/OCR 复核开关/模型参数在 `config/defaults.yaml`。
9. **原始值 + 归一化值双留档**；任务可追溯（SQLite + JSONL 审计）。
10. **密钥红线**：`model_defaults.json`、`update_defaults.json`、`.secrets/` 全部 gitignored；不得打印/提交/写入日志/前端；`save_model_config` 只回传掩码；更新 Token 只读且只用于下载私有 Release。`model_defaults.json` 中遗留旧模型键忽略不转发、不改写文件。
11. **更新安全红线**：验签消息必须是 `"app release <version>\n" + signed.sums`；签名失败/缺失、资产哈希与签名清单不符、版本低于 3.0.0、版本不新于当前 → 一律拒绝；安装前再次校验 SHA-256；安装失败必须回滚 `.old` 并重启旧版；不动用户数据目录。
12. **数据目录**：`settings::data_dir` 固定 `%APPDATA%\com.verifytool.desktop`（settings.json / tasks.db / logs / audit），不得写安装目录。
13. **安装形态**：仅 NSIS 用户级（`installMode=currentUser`），无 MSI/便携包；升级用 `/S /D=<安装目录>` 静默覆盖。
14. **UI 为 Apple 浅色设计系统**：改配色后跑 `node scripts/check_contrast.mjs` 全部 ≥ 4.5:1；保留 focus-visible / aria-label / reduced-motion。
15. **改动后跑回归**：核心两套测试 + `cargo test --lib` + `node scripts/check_contrast.mjs`；**本地 OCR 离线回归**用真实夹具 `compare_files(..., use_ai=False)`（无需 Aone，冷启动约 55s/2 页）；**Qwen 复核/兜底内网回归**（`use_ai=True` / always 模式 / 失败兜底）需登录 Aone；真实夹具不入库。

## 4. 验证基线

| 命令 | 覆盖 | 耗时 |
|---|---|---|
| `core\tests\test_core_contracts.py` | 核心契约：数据契约与旧来源值→`ocr` 兼容、校验、低置信 pending、长图切段、模型拒收、注册表/配置、存储、表格端到端、Qwen 复核触发/交叉校验字段语义、整文件 Qwen 兜底 0.60、页编号统一、inspect 失败兜底、文件1 主体、自动映射、缓存、表格解析 JSON/HTML/MD、单 Qwen HTTP 网关/SSE、假网关流水线/缓存/双失败报错 | 秒级 |
| `core\tests\test_rpc_protocol.py` | sidecar 协议（ping 3.0.1 / 单 Qwen model_info / headers / inspect / infer_mapping / extract / compare / 错误 / shutdown） | 秒级 |
| `cd src-tauri && cargo test --lib` | 4 项：版本比较、SHA256SUMS 解析、验签往返与篡改拒绝、Feed 解析（篡改哈希/缺签名/清单未覆盖安装包拒绝） | 编译后秒级 |
| 真实课酬 PDF × xlsx（`use_ai=False`） | 32/32 一致、合计 36290 双向对平（本地 OCR 离线主解析，2 页扫描件冷启动约 55s；默认配置不触发 Qwen；缓存后秒级） | 慢（离线） |
| `scripts\check_model.py` | 内网 Qwen 端点连通性探测（需 Aone） | 快 |
| `node scripts/check_contrast.mjs` | 38 组文字配色对比度全部 ≥4.5:1 | 秒级 |
| `node scripts/check_webview.mjs` | 已安装 exe 真机 CDP：单 Qwen 状态卡、文件区、inspect、自动映射、compare、更新 UI、设置面板（安全模式开关） | ~15s+ |
| `scripts\check_sidecar_exe.py` | 冻结 sidecar 对真实扫描 PDF 调 `headers`（本地 OCR 真实冒烟，离线） | ~1min |
| `scripts\verify_package.py` | 发布产物（latest.json 验签/哈希）、NSIS 静默安装目录结构、冻结 sidecar 含 OCR 依赖与 PP-OCRv6 模型、冒烟（ping 3.0.1 / model_info 仅 Qwen） | ~1min |

## 5. 模型与更新内置配置

- `src-tauri/resources/model_defaults.json`：`base_url`、`api_key`、`agent_model`（Qwen3.8-27B）、`timeout_seconds`、`max_tokens`；gitignore，随安装包分发；旧版本遗留的旧模型键忽略不转发、不改写文件。
- `src-tauri/resources/update_defaults.json`：`repo_owner`、`repo_name`、只读 `token`；gitignore，随安装包分发。
- 优先级：内置默认文件 → 设置页覆盖（仅非敏感项；api_key 可覆盖）→ 环境变量（`VERIFYTOOL_MODEL_BASE_URL` / `VERIFYTOOL_MODEL_API_KEY` / `VERIFYTOOL_MODEL_NAME` / `VERIFYTOOL_UPDATE_*`，调试用）。
- 单 Qwen 模型：Rust `model.rs` 恒用 `agent_model`（缺省回退 `model`）+ `max_tokens`；`target` 入参保留兼容，恒返回 `target="agent"`。
- 桌面端模型 HTTP 在 Rust；Python sidecar 通过 `ai_request`/`ai_response` 桥接（`rpc/server.py` 的 `BridgeGateway` + `sidecar.rs`）。Qwen 复核并发调用，BridgeGateway 用「后台读线程 + 按 id 分发 + 等待器」保证线程安全。
- 更新公钥内置 `src-tauri/src/update.rs::UPDATE_PUBLIC_KEY_HEX`；私钥只在 `.secrets/`（gitignored，不得读取/打印/提交）。

## 6. 文档地图

- `README.md`：对外介绍、功能、技术栈、开发/打包/发布命令
- `docs/architecture.md`：v3 架构、数据流、本地 OCR 主解析 + Qwen 复核/兜底、always 安全模式、RPC 并发协议、缓存、更新模块设计
- `docs/update.md`：自动更新 runbook（密钥/Secrets/发布/回滚/本地测试 Feed/负向测试/环境变量）
- v1 技术档案（历史参考）：`../课酬支付信息核对/docs/交接文档.md`
