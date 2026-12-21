# 通用核对工具 v3

以「文件2（基准侧）」核对「文件1（明细表）」，逐字段比对 **姓名 / 账号 / 金额**，标出差异并导出 Excel 报告。

v3 在 v2 基础上把本地 OCR（RapidOCR/onnxruntime/opencv/numpy）**全部替换为内网 MinerU 文档解析模型**，
保留 **Qwen3.8-27B** 多模态模型作为结构化/复核助手，并新增 **带 ed25519 签名的自动更新**：
`规则/文本层 → MinerU（OCR 文本）+ Qwen（结构化）双通道交叉校验 → 确定性校验 → 待确认队列`。

> 接手开发先读 [AGENTS.md](AGENTS.md)；自动更新运维见 [docs/update.md](docs/update.md)。

## 功能

- **Apple 风格浅色界面**：分组卡片、分段控件、原生开关、sheet 设置面板、明细 inspector；配色经 WCAG 对比度脚本验证（38/38 组 ≥ 4.5:1）
- 两侧支持：表格（`.xlsx/.xlsm/.xls/.csv`）、PDF（文本层/扫描件）、图片（`.png/.jpg/.bmp/.tif`）；同侧可多选多份自动合并
- **文档解析流水线（v3）**：
  - Excel/CSV：规则抽取（`source=rule`）；
  - 文本层 PDF：pdfplumber 确定性解析（`source=text`）；
  - 图片/扫描件 PDF：PyMuPDF/Pillow 渲染并按行带切段 → **MinerU**（`MinerU2.5-Pro-1.2B`，OCR 纯文本）+ **Qwen**（`Qwen3.8-27B`，结构化表头/数据行）双通道并行 → 确定性交叉校验；
  - 交叉校验：Qwen 的姓名/账号/金额须在 MinerU 文本中以完整 token 命中（可识别并消解「交易笔数 1 + 8300.00 → 18300.00」这类相邻列粘连）；命中 → 置信度 0.90、`source=mineru`；未命中/冲突 → 降级 0.60 进入「待确认」；校验失败 → 0.40 拒收；
  - MinerU 输出截断（`finish_reason=length`）→ 自动对半切图重试；MinerU 整段失败（超时/错误）→ Qwen 字段降级 0.60 进入「待确认」（未交叉校验，不静默高置信）；Qwen 失败 → MinerU 纯文本兜底（仅列数一致时）。
- **每条字段自带 `source`（`rule/text/mineru/model`）与 `confidence`**；低置信字段不直接判「差异」，进入「待确认」队列
- **确定性校验**：金额（Decimal）、账号（14~22 位）、身份证（18 位校验码）、日期、单号；模型输出不通过即拒收
- **长图/密集页强制切段**（禁止整张长图或超限图直接送模型；单段最长边 ≤ 2400px，满足 MinerU <3500×3500 限制）
- **自动推断字段映射**：表头别名 + 列内容特征 + 两侧同值交集；内网模型仅歧义兜底；可手动覆盖
- **核对结果以文件1 为主体**：一致 / 差异 / 待确认 / 疑似 / 文件2中未找到；文件2 多余记录只计 `file2_only`
- **双模型状态卡片**：MinerU（文档解析）与 Qwen（助手/复核）各自显示连接状态/延迟，可单独重检；任一未连接提示登录 Aone 连接内网
- **自动更新**：私有 GitHub Releases / 静态签名 Feed → ed25519 验签 + SHA-256 校验 → 提示确认后下载 → 退出并静默安装（NSIS 用户级，无需管理员）→ 自动重启；失败自动回滚；设置面板可配置启动自动检查与更新方式
- 桌面集成：系统托盘、单实例唤醒、全局快捷键（默认 `Alt+Space`）、开机自启、Ctrl+V 粘贴截图/文件
- 任务可追溯：SQLite（任务/文件哈希/映射版本/结果）+ 每任务 JSONL 审计
- 数据目录固定在 `%APPDATA%\com.verifytool.desktop`，升级/覆盖安装不丢设置与数据库

## 技术栈

| 层 | 技术 |
|---|---|
| 桌面壳 | Tauri 2（Rust）· 系统 WebView2 |
| 前端 | React 18 + TypeScript + Vite |
| 核心 | Python 3.12（无 UI 依赖）· openpyxl / xlrd / pdfplumber / PyMuPDF / Pillow |
| 文档解析 | 内网 **MinerU2.5-Pro-1.2B**（OpenAI 兼容 `/v1/chat/completions`，`image_url` data URL） |
| 结构化/复核 | 内网 **Qwen3.8-27B** 视觉多模态（OpenAI 兼容 Chat Completions） |
| 自动更新 | Rust 自研：GitHub 私有 Releases / 静态 Feed、ed25519-dalek、SHA-256、NSIS `/S` 静默覆盖 + 回滚 |
| 存储 | SQLite（stdlib sqlite3）+ JSONL 审计 |

## 目录结构

```
课酬支付信息核对-v3/
├─ core/                      # Python 核心（sidecar）
│  ├─ src/verifytool/
│  │  ├─ models.py            # 统一数据契约 FieldValue/Record/Extraction/CompareResult
│  │  ├─ document/            # v3 文档解析：source(Pillow切段)/mineru/agent(Qwen)/table_parse/extract
│  │  ├─ extractors/          # 抽取器注册表：rule / mineru / model
│  │  ├─ matching/            # 对齐、比对（低置信降级）、映射推断、合并、自检
│  │  ├─ model/               # ModelGateway + HTTP 双模型网关（target=mineru/agent）
│  │  ├─ rpc/                 # stdio JSON-lines sidecar 协议（线程安全 AI 桥接）
│  │  ├─ storage/ export/     # SQLite+审计 / Excel 报告
│  │  └─ config/defaults.yaml # 字段别名、校验、切段、MinerU/Qwen 参数配置
│  ├─ tests/                  # 契约测试 / RPC 协议测试
│  ├─ requirements.txt        # 无 OCR 依赖（无 rapidocr/onnxruntime/opencv/numpy）
│  └─ pyproject.toml
├─ frontend/                  # React + TS + Vite（Apple 风格浅色 UI）
│  └─ src/{App.tsx,api.ts,types.ts,styles.css,components/,hooks/}
├─ src-tauri/                 # Tauri 2 桌面壳
│  ├─ src/{lib,sidecar,model,settings,update,clipboard}.rs
│  └─ resources/{model_defaults.json,update_defaults.json}  # gitignore，构建时打入安装包
├─ scripts/                   # build_sidecar/build_release/publish_release/验证脚本
├─ docs/                      # architecture.md / update.md
└─ release/ results/          # 发布产物 / 测试输出（gitignore）
```

## 数据契约（core/src/verifytool/models.py）

所有来源（`rule / text / mineru / model`）输出同一结构：

```
FieldValue { raw, normalized, source, confidence, valid, notes }
Record     { row_no, page, src_file, fields{field: FieldValue}, source, confidence, raw_cols, meta }
Extraction { path, kind, sheet_name, headers, field_map, records[], declared_total, pages, confidence, diagnostics }
CompareResult { items[CompareItem], summary, diagnostics, meta }
```

- 置信度分级（确定性推导，不信任模型自报）：双通道确认 `0.90` / 结构告警或未确认 `0.60` / 校验失败 `0.40`；低于 `thresholds.confidence_low`（默认 0.80）进入「待确认」。
- `CompareItem.status`：`ok` / `diff` / `pending` / `suspect` / `unmatched`；`summary.total` = 文件1 记录数，文件2 多余只计 `file2_only`。

## 开发运行

```bash
# Python 核心依赖（D:\python.exe 为开发机解释器）
D:\python.exe -m pip install -r core\requirements.txt

# 前端与 Tauri CLI
npm install
npm --prefix frontend install

# 核心测试（秒级，假网关；真实夹具存在时会跑表格端到端）
D:\python.exe -X utf8 core\tests\test_core_contracts.py
D:\python.exe -X utf8 core\tests\test_rpc_protocol.py
node scripts\check_contrast.mjs

# Rust 单元测试（验签/Feed/版本比较）
cd src-tauri && cargo test --lib

# 模型端点探测（内网需先登录 Aone）
D:\python.exe -X utf8 scripts\probe_mineru.py --image <表格截图或渲染图>

# 内部调试 CLI
set PYTHONPATH=core\src
D:\python.exe -X utf8 -m verifytool compare <文件1> <文件2> --record-key account

# 桌面开发
npm run tauri:dev
```

## 打包与发布

```bash
# 仅用户级 NSIS 安装包（安装到 %LOCALAPPDATA%\通用核对工具，无需管理员）
D:\python.exe -X utf8 scripts\build_sidecar.py        # PyInstaller onedir → dist/verifytool-sidecar/（约 112MB）
D:\python.exe -X utf8 scripts\build_release.py --notes "更新说明"
#   → sidecar + 前端 + tauri build(nsis) + SHA256SUMS + ed25519 签名 latest.json，产物在 release/v3.0.0/
D:\python.exe -X utf8 scripts\publish_release.py --version 3.0.0   # gh 发布到私有仓库 LXH-coding/verifytool-v3
D:\python.exe -X utf8 scripts\verify_package.py                   # 校验发布产物/静默安装/签名与 sidecar 冒烟
node scripts\check_webview.mjs                                    # 真机 WebView2 CDP 验证
```

自动更新密钥、Secrets、发布/回滚流程见 [docs/update.md](docs/update.md)。

## 内置配置（安装即用，gitignore 不入库）

- `src-tauri/resources/model_defaults.json`：`base_url` / `api_key` / `mineru_model` / `agent_model` / 超时与 token 上限
- `src-tauri/resources/update_defaults.json`：`repo_owner` / `repo_name` / 只读 `token`（仅该私有仓库 `Contents: Read-only`）
- 两者均只随安装包分发；不提交、不打印、不进日志/前端。

## 测试数据

真实业务夹具（含真实姓名/银行账号）位于同工作区 `课酬支付信息核对/` 或桌面附件，**不复制进仓库、不入库**。
