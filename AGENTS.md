# AGENTS.md — 接手必读（v3）

> 本项目 `课酬支付信息核对-v3` 是 v2 的重构：**Tauri 2 桌面壳 + React 18 前端 + 精简 Python 核心（sidecar）
> + 本地 OCR 主解析（RapidOCR PP-OCRv6 + OpenCV 版面几何）+ 本地质量守卫 + ed25519 签名自动更新**。
> v2 目录保持原样不动，作为本地 OCR 回归参考来源。

## 0. 一句话

Windows 桌面工具：拿 **文件2（基准侧）** 核对 **文件1（明细表）** 的 **姓名 / 账号 / 金额**，标出差异、导 Excel。
硬约束：**统一 Extraction/Record（source + confidence）**、**所有字段必须过确定性校验**、
**低置信与风险页/歧义字段不静默通过（降级待确认）**、**长图/超限图必须先切段**、**对齐优先记录键（无键按行号并提示风险）**、
**更新清单必须验签（失败/哈希不符/降级一律拒绝）**。

## 1. 五分钟上手

```bat
:: 依赖
D:\python.exe -m pip install -r core\requirements.txt
npm install
npm --prefix frontend install

:: 核心测试（离线，不依赖远程模型）
D:\python.exe -X utf8 core\tests\test_core_contracts.py
D:\python.exe -X utf8 core\tests\test_rpc_protocol.py
node scripts\check_contrast.mjs

:: Rust 单元测试
cd src-tauri && cargo test --lib

:: 桌面开发
npm run tauri:dev

:: 发布（sidecar → 前端 → NSIS → 签名 latest.json）
D:\python.exe -X utf8 scripts\build_release.py --notes "更新说明"
D:\python.exe -X utf8 scripts\publish_release.py --version 3.1.4
D:\python.exe -X utf8 scripts\verify_package.py
```

- **解释器用 `D:\python.exe`**（3.12.9 + 项目依赖；裸 `python` 可能指向别的解释器；本机开发可用项目 `.venv`）。
- Rust 工具链在 `D:\rust`（`RUSTUP_HOME=D:\rust\rustup`、`CARGO_HOME=D:\rust\cargo`，cargo 在 `D:\rust\cargo\bin`）；
  MSVC Build Tools 在 `D:\VSBuildTools`。运行 cargo/npm 前按需补 PATH。
- `verifytool/__init__.py` 非 frozen 模式会 `crt_fix.preload()`（规避 onnxruntime WinError 1114）；开发/测试进程须**先 import verifytool 再 import onnxruntime/rapidocr**；冻结 sidecar 由 `build_sidecar.py` 覆盖 System32 新版 CRT。
- 本地 OCR 引擎（RapidOCR）首次加载 1–2s；按需裁剪精识后 122 行长截图冷启动约 **78–83s**（优化前约 288–346s），2 页扫描 PDF 约 **54–71s**；同一进程内引擎 `_OCR_LOCK` 串行；缓存命中后秒级。全流程离线，不依赖任何远程模型。
- 本地模型组合：全页 `PP-OCRv6` det small + rec small（版面定位）；裁剪引擎 **rec `PP-OCRv6` medium**（默认 `Global.use_det=False`，前景包围盒收紧 + 按需精识；有表格线页面账号强制裁剪；参数见 `defaults.yaml` 的 `ocr_engine` 段）。`PP-OCRv6_rec_medium.onnx` 须在 `.venv/Lib/site-packages/rapidocr/models/`，由 `build_sidecar.py --collect-data rapidocr` 打包。

## 2. 模块地图

| 路径 | 职责 |
|---|---|
| `core/src/verifytool/models.py` | 统一数据契约：FieldValue/Record/Extraction/CompareItem/CompareResult；`SOURCES=(rule,text,ocr)`；from_dict 兼容旧来源值（`mineru`/`model`）→ `ocr` |
| `ocr/` | 本地 OCR 主解析（自 v2 迁移）：`engine.py`（RapidOCR PP-OCRv6 双引擎 + `_OCR_LOCK`；裁剪 rec medium、无 det、前景收紧、批量/单格识别入口）、`layout.py`（OpenCV 版面几何/表格线/列）、`quality.py`（本地质量守卫：风险页/歧义字段降级 0.60）、`long_image.py`（长图判定）、`source.py`（图像来源工具）、`extract.py`（页/段编排、按需精识、逐格置信度、诊断与风险标记） |
| `extractors/` | 抽取器注册表：`rule` / `ocr`（`ocr_extractor.py` 延迟导入 `ocr.extract`） |
| `matching/` | 对齐（记录键/姓名兜底/行号）、比对（低置信→pending）、自动映射推断（纯本地：表头别名 + 内容特征 + 两侧同值交集）、合并、自检 |
| `rpc/server.py` | stdio JSON-lines 协议（无模型桥接）；启动预载重型模块（`cv2/numpy/onnxruntime` 等，规避 Windows 线程读 stdin 时 import 原生扩展卡死，不预载 rapidocr 引擎） |
| `service.py` | 编排/提取缓存（指纹为整份 cfg）；`extract_file` 非表格走本地 OCR；`inspect_file/extract_headers/compare_files/infer_mapping_files` 全部纯本地 |
| `config/defaults.yaml` | 字段别名、校验、`thresholds`（`confidence_low` 0.80 / `confidence_warn` 0.60 / `ocr_*`）、`limits.long_image`、`inference/alignment` |
| `frontend/src/App.tsx` | 文件区、自动映射、结果、更新横幅、设置；compare 传 `thresholds.confidence_low` 与 1800s 超时 |
| `frontend/src/components/` | `ui.tsx`、`FileIntake`、`ResultView`、`DetailInspector`、`SettingsSheet`（比对与对齐 / 软件更新 / 桌面集成）、`UpdateBanner` |
| `src-tauri/src/update.rs` | 自动更新：配置/Feed 解析/验签/SHA-256/流式下载/进度事件/更新助手 `--apply-update`/回滚/日志/单测 |
| `src-tauri/src/settings.rs` | 设置默认值（`update.auto_check/mode`、`last_update_check`、`confidence_low` 等）；数据目录固定 appData（`data_dir_headless` 供更新助手） |
| `src-tauri/src/sidecar.rs` | sidecar 生命周期管理（启动/JSON-lines RPC/超时/日志/崩溃重启/退出清理） |
| `scripts/build_release.py` / `publish_release.py` | 构建 NSIS + 生成签名 `latest.json` / gh 发布 GitHub 公开 Release |
| `scripts/build_sidecar.py` | PyInstaller onedir：`--collect-data rapidocr`、保留 cv2/numpy/onnxruntime/rapidocr、prune opencv ffmpeg DLL、CRT 覆盖 |
| `scripts/verify_package.py` | 发布产物/静默安装/签名/冻结 sidecar 含本地 OCR 依赖与 PP-OCRv6 模型（含裁剪 rec medium）/冒烟校验 |
| `scripts/eval_ocr.py` | 本地 OCR 引擎评测（准确率 / CER / 耗时 / 内存；分全页/2x/3x 裁剪指标；baseline 显式 small、crop_rec_medium 等变体） |
| `docs/update.md` | 自动更新 runbook（密钥/Secrets/发布/回滚/本地测试 Feed/负向测试） |

## 3. 必须守的规则

1. **核心零 UI 依赖**；`core/` 不 import GUI 库。
2. **所有字段必须带 `source` + `confidence`**；新来源走 `FieldValue`；前端来源标签 `SOURCE_LABEL` 同步（`rule/text/ocr`，ocr=本地 OCR）。
3. **所有字段必须过确定性校验**：`validators` 输出 `valid/notes`；不得用任何未校验值覆盖确定性高置信值。
4. **置信度由确定性规则推导**：本地 OCR 高置信 / 风险页、歧义或未确认 `confidence_warn`（0.60）/ 校验失败 0.40；< `confidence_low`（0.80）由 matcher 判 `pending`，不直接判差异。**风险不静默通过**：`no_grid`/`no_header`/`column_risk`/`failed` 风险页及歧义单元格的 OCR 字段由 `ocr/quality.py` 封顶降级并写 note「已降级待确认」。
5. **长图/超限图禁止整图送 OCR**：`ocr/long_image.py` 的 `split_long_image` 切段 + `guard_no_whole_long_image` 硬校验。
6. **保留本地 OCR 依赖**：`core/requirements.txt`、`scripts/build_sidecar.py` 必须打包 rapidocr/onnxruntime/opencv-python-headless/numpy 与 `rapidocr` 模型数据（`--collect-data rapidocr`），不得引入外部文档解析模型替代本地 OCR 主解析；仅可删除未使用的 `opencv_videoio_ffmpeg*.dll` 减体积。开发/测试进程先 `import verifytool` 再 `import onnxruntime/rapidocr`。
7. **新增格式只加 parser 注册**（`PARSERS`），**新增抽取方式只加 extractor 注册**（`EXTRACTORS`：rule/ocr），不改 `matching`。
8. **配置驱动**：字段别名/阈值/切段/OCR 参数在 `config/defaults.yaml`。
9. **原始值 + 归一化值双留档**；任务可追溯（SQLite + JSONL 审计）。
10. **密钥红线**：更新链路默认免 Token；私钥 `.secrets/` 绝不提交/打印/写入日志/前端；`update_defaults.json`（gitignored）只允许含 `repo_owner`/`repo_name` 等非敏感公开配置，**严禁写入真实 PAT/token**。
11. **更新安全红线**：验签消息必须是 `"app release <version>\n" + signed.sums`；签名失败/缺失、资产哈希与签名清单不符、版本低于 3.0.0、版本不新于当前 → 一律拒绝；安装前再次校验 SHA-256；安装失败必须回滚 `.old` 并重启旧版；不动用户数据目录。
12. **数据目录**：`settings::data_dir` 固定 `%APPDATA%\com.verifytool.desktop`（settings.json / tasks.db / logs / audit），不得写安装目录。
13. **安装形态**：仅 NSIS 用户级（`installMode=currentUser`），无 MSI/便携包；升级用 `/S /D=<安装目录>` 静默覆盖。
14. **UI 以项目根 `DESIGN.md` 的 Apple 设计规范为准**：Action Blue `#0066cc` 是唯一交互强调色、Parchment `#f5f5f7` 分组底、1px Hairline、圆角仅 5/8/11/18/9999、字重仅 300/400/600/700（禁 500）、卡片/按钮/文字无投影（仅 sheet/inspector/toast 用 `--shadow-overlay`）、金额/计数 `tabular-nums`；主布局单栏全宽（步骤2 字段映射/运行日志 1:1 双卡且日志卡常显、无确认队列，步骤3 摘要条即筛选、行打开右侧抽屉，无独立右栏）；紧凑间距为卡片 padding 12 / 内部 gap 8 / 步骤间距 16 / 映射行与表格单元格 6px；所有颜色走 `:root` token，禁止组件内硬编码 hex；改配色后跑 `node scripts/check_contrast.mjs` 全部 ≥ 4.5:1；保留 focus-visible / aria-label / reduced-motion / reduced-transparency / prefers-contrast；保留拖拽/粘贴、取消长任务、手动映射保留、设置校验与模态焦点陷阱等交互闭环。
15. **改动后跑回归**：核心两套测试 + `cargo test --lib` + `node scripts/check_contrast.mjs` + `npm run build`；本地 OCR 离线回归用真实夹具 `compare_files(...)`（无需网络，冷启动截图约 78–83s / 2 页 PDF 约 54–71s）；真实夹具不入库。

## 4. 验证基线

| 命令 | 覆盖 | 耗时 |
|---|---|---|
| `core\tests\test_core_contracts.py` | 核心契约：数据契约与旧来源值（mineru/model）→`ocr` 兼容、校验、低置信 pending、长图切段、本地质量守卫（风险页/歧义降级）、引擎参数（裁剪 rec medium/无 det）、按需精识/空白短路/批量顺序/前景收紧/有表格线页账号强制裁剪、注册表/配置、存储、表格端到端、页编号统一、文件1 主体、自动映射（纯本地）、缓存 | 秒级 |
| `core\tests\test_rpc_protocol.py` | sidecar 协议（ping 3.1.4 / model_info 已移除 / headers / inspect / infer_mapping / extract / compare / 错误 / shutdown） | 秒级 |
| `cd src-tauri && cargo test --lib` | 15 项：版本比较、SHA256SUMS 解析、验签往返与篡改拒绝、Feed 解析 + 公开仓免 Token/401 匿名重试/限流/配置合并 + 国内加固（系统代理解析与本地直连、镜像候选顺序与开关、302 免配额 tag 回退验签、多候选哈希不符回退与全失败拒绝）本地 mock 测试 | 编译后秒级 |
| 真实课酬 PDF × xlsx | 32/32 一致、合计 36290 双向对平（本地 OCR 离线主解析，2 页扫描件冷启动约 54–71s；缓存后秒级） | 慢（离线） |
| 真实长截图 × xls（122 条） | 122/122 一致、无待确认；冷启动约 78–83s（按需精识）；真实夹具不入库 | 慢（离线） |
| `node scripts/check_contrast.mjs` | 37 组文字配色对比度全部 ≥4.5:1 | 秒级 |
| `node scripts/check_webview.mjs` | 已安装 exe 真机 CDP：本地 OCR 文案、文件区、inspect、自动映射、compare、更新 UI、设置面板（无内网模型残留） | ~15s+ |
| `scripts\check_sidecar_exe.py` | 冻结 sidecar 对真实扫描 PDF 调 `headers`（本地 OCR 真实冒烟，离线） | ~1min |
| `scripts\verify_package.py` | 发布产物（latest.json 验签/哈希）、NSIS 静默安装目录结构、冻结 sidecar 含 OCR 依赖与 PP-OCRv6 模型（含裁剪 rec medium）、冒烟（ping 3.1.4） | ~1min |

## 5. 更新内置配置与自动更新

- `src-tauri/resources/update_defaults.json`（gitignored，随安装包分发）只需 `{"repo_owner": "LXH-coding", "repo_name": "verifytool-v3"}`（仅非敏感公开配置，严禁写 token）；代码已内置同样默认值作为兜底。
- 更新源优先级：内置默认文件 → 设置项（`repo_owner`/`repo_name`/`feed_url`）→ 环境变量（`VERIFYTOOL_UPDATE_*`，调试用）。
- 仓库已公开：**更新 Token 已不需要**（仅调试覆盖保留；若配置了非空 `token` 且请求返回 401，客户端自动去 token 匿名重试一次）。安装包候选顺序：API 资产地址（`asset.url` + `Accept: application/octet-stream`，302 跳 `release-assets.githubusercontent.com`）→ 公开 `browser_download_url` → `ghproxy.net` 加速镜像（设置开关 `update.enable_mirror`/`update.use_system_proxy` 默认均开，env 代理优先、本地回环强制直连）；匿名 `releases/latest` API 限流/网络失败走免配额网页 302 tag 回退（`latest.json` 过 ed25519 验签、安装包过 SHA-256，镜像篡改无效）；ed25519 验签与 SHA-256 校验红线不变。
- 更新公钥内置 `src-tauri/src/update.rs::UPDATE_PUBLIC_KEY_HEX`；私钥只在 `.secrets/`（gitignored，不得读取/打印/提交）。

## 6. 文档地图

- `DESIGN.md`：Apple 设计规范（品牌 token + 桌面密度适配层、组件状态、Do's/Don'ts、Agent 提示指南）
- `README.md`：对外介绍、功能、技术栈、开发/打包/发布命令、本地模型说明
- `docs/architecture.md`：v3 架构、数据流、本地 OCR 主解析 + 本地质量守卫、本地映射推断、缓存、更新模块设计
- `docs/update.md`：自动更新 runbook（密钥/Secrets/发布/回滚/本地测试 Feed/负向测试/环境变量）
- v1 技术档案（历史参考）：`../课酬支付信息核对/docs/交接文档.md`
