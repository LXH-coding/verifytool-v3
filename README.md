# 通用核对工具 v3

以「文件2（基准侧）」核对「文件1（明细表）」，逐字段比对 **姓名 / 账号 / 金额**，标出差异并导出 Excel 报告。

v3 以**本地 OCR 主解析**（RapidOCR PP-OCRv6 + OpenCV 版面几何）为核心，全程离线、逐格置信度；
全页引擎使用 PP-OCRv6 small 做版面定位，单元格按需裁剪精识（无表格线页关闭 det、前景包围盒收紧 + **rec medium**；有表格线扫描页账号强制裁剪；全页 fallback 高置信且通过字段校验时直接采信）；
风险页与歧义字段由**本地确定性质量守卫**降级为 0.60 置信进入「待确认」，并保留 **带 ed25519 签名的自动更新**：
`规则/文本层 → 本地 OCR（逐格置信度）→ 确定性校验与本地质量守卫 → 待确认队列`。

> 接手开发先读 [AGENTS.md](AGENTS.md)；自动更新运维见 [docs/update.md](docs/update.md)。

## 功能

- **Apple 风格浅色界面**：遵循项目根 [DESIGN.md](DESIGN.md) 的 Apple token（Action Blue `#0066cc` 唯一交互强调色、Parchment `#f5f5f7` 分组底、1px Hairline、卡片/按钮无投影、圆角 5/8/11/18/9999）；紧凑三步主流程（字段映射/运行日志 1:1 双卡、结果摘要条即筛选、表格行点击打开右侧明细抽屉）、原生开关、sheet 设置面板；配色经 WCAG 对比度脚本验证（37/37 组 ≥ 4.5:1）
- 两侧支持：表格（`.xlsx/.xlsm/.xls/.csv`）、PDF（文本层/扫描件）、图片（`.png/.jpg/.bmp/.tif`）；同侧可多选多份自动合并
- **文档解析流水线（纯本地）**：
  - Excel/CSV：规则抽取（`source=rule`）；
  - 文本层 PDF：pdfplumber 确定性解析（`source=text`）；
  - 图片/扫描件 PDF：RapidOCR PP-OCRv6 + OpenCV 版面几何（`ocr/`）逐格识别并给出逐格置信度（`source=ocr`）；
  - **按需裁剪精识**：全页 fallback 高置信（默认 ≥0.90）且通过字段校验/单文本框检查时直接采信；低置信、校验失败、空值/歧义或（有表格线页面的）账号列才做单元格裁剪精识（无表格线页 `Global.use_det=False` + 前景包围盒收紧，减少逐格检测与空白格浪费；候选不一致仍做 3x 复核）；
  - **本地质量守卫**：无表格线（no_grid）、无表头（no_header）、列风险（column_risk）或扫描段失败（failed）等风险页，OCR 字段置信度封顶 `0.60` 并追加「已降级待确认」说明；单元格 2x/3x 识别候选互异时同样降级；低置信（< 0.80）字段不直接判「差异」，进入「待确认」队列；
  - 本地 OCR 整文件失败时直接抛出可操作错误（如「未识别到表头行」），不静默放行。
- **每条字段自带 `source`（`rule/text/ocr`）与 `confidence`**
- **确定性校验**：金额（Decimal）、账号（14~22 位）、身份证（18 位校验码）、日期、单号
- **长图/密集页强制切段**（禁止整张长图或超限图直接送入 OCR；单段最长边有上限）
- **自动推断字段映射（纯本地）**：表头别名 + 列内容特征 + 两侧同值交集；未命中字段留空由用户手动选择/覆盖
- **核对结果以文件1 为主体**：一致 / 差异 / 待确认 / 疑似 / 文件2中未找到；文件2 多余记录只计 `file2_only`
- **自动更新**：公开 GitHub Releases（免 Token）/ 静态签名 Feed → ed25519 验签 + SHA-256 校验 → 提示确认后下载 → 退出并静默安装（NSIS 用户级，无需管理员）→ 自动重启；失败自动回滚；设置面板可配置启动自动检查与更新方式
- 桌面集成：系统托盘、单实例唤醒、全局快捷键（默认 `Alt+Space`）、开机自启、Ctrl+V 粘贴截图/文件
- 任务可追溯：SQLite（任务/文件哈希/映射版本/结果）+ 每任务 JSONL 审计
- 数据目录固定在 `%APPDATA%\com.verifytool.desktop`，升级/覆盖安装不丢设置与数据库

## 技术栈

| 层 | 技术 |
|---|---|
| 桌面壳 | Tauri 2（Rust）· 系统 WebView2 |
| 前端 | React 18 + TypeScript + Vite |
| 核心 | Python 3.12（无 UI 依赖）· openpyxl / xlrd / pdfplumber / PyMuPDF / Pillow |
| 本地 OCR（主解析） | 全页 **RapidOCR PP-OCRv6 small**（det+rec）+ 按需裁剪精识 **rec PP-OCRv6 medium**（无表格线页关 det + 前景包围盒收紧；有表格线页账号强制裁剪；rapidocr + onnxruntime + opencv-python-headless + numpy，离线、逐格置信度） |
| 质量兜底 | 本地确定性质量守卫（风险页 / 歧义字段降级 0.60 待确认），不依赖远程模型 |
| 自动更新 | Rust 自研：GitHub 公开 Releases（免 Token）/ 静态 Feed、ed25519-dalek、SHA-256、NSIS `/S` 静默覆盖 + 回滚 |
| 存储 | SQLite（stdlib sqlite3）+ JSONL 审计 |

## 目录结构

```
课酬支付信息核对-v3/
├─ core/                      # Python 核心（sidecar）
│  ├─ src/verifytool/
│  │  ├─ models.py            # 统一数据契约 FieldValue/Record/Extraction/CompareResult
│  │  ├─ ocr/                 # 本地 OCR：engine(RapidOCR 双引擎)/layout/quality(质量守卫)/long_image/source/extract
│  │  ├─ extractors/          # 抽取器注册表：rule / ocr
│  │  ├─ matching/            # 对齐、比对（低置信降级）、映射推断、合并、自检
│  │  ├─ rpc/                 # stdio JSON-lines sidecar 协议
│  │  ├─ storage/ export/     # SQLite+审计 / Excel 报告
│  │  └─ config/defaults.yaml # 字段别名、校验、切段、阈值、OCR 参数配置
│  ├─ tests/                  # 契约测试 / RPC 协议测试
│  ├─ requirements.txt        # 含 rapidocr/onnxruntime/numpy/opencv-python-headless
│  └─ pyproject.toml
├─ frontend/                  # React + TS + Vite（Apple 风格浅色 UI）
│  └─ src/{App.tsx,api.ts,types.ts,styles.css,components/}
├─ src-tauri/                 # Tauri 2 桌面壳
│  ├─ src/{lib,sidecar,settings,update,clipboard}.rs
│  └─ resources/update_defaults.json  # gitignore，构建时打入安装包
├─ scripts/                   # build_sidecar/build_release/publish_release/验证脚本
├─ docs/                      # architecture.md / update.md
├─ DESIGN.md                  # Apple 设计规范（品牌 token + 桌面适配层）
└─ release/ results/          # 发布产物 / 测试输出（gitignore）
```

## 数据契约（core/src/verifytool/models.py）

所有来源（`rule / text / ocr`）输出同一结构：

```
FieldValue { raw, normalized, source, confidence, valid, notes }
Record     { row_no, page, src_file, fields{field: FieldValue}, source, confidence, raw_cols, meta }
Extraction { path, kind, sheet_name, headers, field_map, records[], declared_total, pages, confidence, diagnostics }
CompareResult { items[CompareItem], summary, diagnostics, meta }
```

- 置信度分级（确定性推导）：本地 OCR 高置信 / 结构告警、风险页、歧义或未确认 `0.60` / 校验失败 `0.40`；低于 `thresholds.confidence_low`（默认 0.80）进入「待确认」。
- `CompareItem.status`：`ok` / `diff` / `pending` / `suspect` / `unmatched`；`summary.total` = 文件1 记录数，文件2 多余只计 `file2_only`。
- 兼容旧数据：历史 `tasks.db` 中遗留的旧来源标签（`mineru` / `model`）在反序列化时映射为 `ocr`。

## 开发运行

```bash
# Python 核心依赖（D:\python.exe 为开发机解释器；本地可用项目 .venv 解释器；含本地 OCR 依赖）
D:\python.exe -m pip install -r core\requirements.txt

# 前端与 Tauri CLI
npm install
npm --prefix frontend install

# 核心测试（离线；真实夹具存在时会跑表格端到端）
D:\python.exe -X utf8 core\tests\test_core_contracts.py
D:\python.exe -X utf8 core\tests\test_rpc_protocol.py
node scripts\check_contrast.mjs

# Rust 单元测试（验签/Feed/版本比较）
cd src-tauri && cargo test --lib

# OCR 引擎评测（可选；对比不同本地模型/裁剪引擎）
D:\python.exe -X utf8 scripts\eval_ocr.py --image <png> --gt <xls> --variant crop_rec_medium --runs 1

# 内部调试 CLI
set PYTHONPATH=core\src
D:\python.exe -X utf8 -m verifytool compare <文件1> <文件2> --record-key account

# 桌面开发
npm run tauri:dev
```

## 打包与发布

```bash
# 仅用户级 NSIS 安装包（安装到 %LOCALAPPDATA%\通用核对工具，无需管理员）
D:\python.exe -X utf8 scripts\build_sidecar.py        # PyInstaller onedir（含本地 OCR 模型与依赖，约 350MB）
D:\python.exe -X utf8 scripts\build_release.py --notes "更新说明"
#   → sidecar + 前端 + tauri build(nsis) + SHA256SUMS + ed25519 签名 latest.json，产物在 release/v3.1.3/
D:\python.exe -X utf8 scripts\publish_release.py --version 3.1.3   # gh 发布到公开仓库 LXH-coding/verifytool-v3 的 Releases
D:\python.exe -X utf8 scripts\verify_package.py                   # 校验发布产物/静默安装/签名/OCR 依赖与 sidecar 冒烟
node scripts\check_webview.mjs                                    # 真机 WebView2 CDP 验证
```

自动更新密钥、Secrets、发布/回滚流程见 [docs/update.md](docs/update.md)。

## 内置配置（安装即用，gitignore 不入库）

- `src-tauri/resources/update_defaults.json`：只需 `{"repo_owner": "LXH-coding", "repo_name": "verifytool-v3"}`（非敏感公开配置，代码已内置同样默认值兜底）；gitignored 随安装包分发，**严禁写入任何 PAT/token**；公开仓客户端默认免 Token 匿名检查与下载，ed25519 验签与 SHA-256 校验不变。

## 本地模型说明

- 已评测组合：全页 PP-OCRv6 small + 按需裁剪 rec PP-OCRv6 medium（真实截图 122 条，三字段准确率 100%、CER 0；优化后冷启动约 **78–83s**，优化前约 **288–346s**，约 3.5–4.4×；峰值内存约 359MB；2 页扫描 PDF 32/32，约 **54–71s**，优化前约 79s）。
- 性能参数集中在 `core/src/verifytool/config/defaults.yaml` 的 `ocr_engine` 段（`fullpage_det_limit_side`、`crop_use_det`、`crop_batch_size`、`fullpage_trust_confidence` 等）。
- `PP-OCRv6_rec_medium.onnx` 需放入 `.venv/Lib/site-packages/rapidocr/models/`，由 `build_sidecar.py --collect-data rapidocr` 打包。

## 测试数据

真实业务夹具（含真实姓名/银行账号）位于同工作区 `课酬支付信息核对/` 或桌面附件，**不复制进仓库、不入库**。
