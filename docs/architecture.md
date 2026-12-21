# v3 架构与关键决策

## 1. 总览

```
Tauri 2 桌面壳 (Rust)                         Python sidecar (verifytool serve)
├─ sidecar.rs  ── JSON-lines stdin/stdout ──▶  RpcServer（后台读线程 + 主循环顺序执行）
│   └─ ai_request(target/options) ──┐          ├─ service（提取缓存/编排/比对/导出/存储）
│                                   ▼          ├─ document（source/mineru/agent/table_parse/extract）
├─ model.rs（reqwest 双模型客户端）◀─ ai_response └─ extractors（rule/mineru/model）
│   target=mineru → MinerU2.5-Pro-1.2B          ├─ matching（对齐/比对/映射推断/合并/自检）
│   target=agent  → Qwen3.8-27B                 └─ rpc/server.py BridgeGateway（线程安全等待器）
├─ update.rs（检查/验签/下载/更新助手/回滚）
├─ settings.rs（数据目录 %APPDATA%\com.verifytool.desktop）
└─ clipboard.rs / 托盘 / 单实例 / 全局快捷键 / 自启动
```

前端 React 18 + TS + Vite 只通过 Tauri `invoke` 调用 Rust 命令（`rpc`、`check_model_connection`、`update_*`、设置/文件对话框等）；
不接触模型 Key 与更新 Token。

## 2. 数据契约（core/src/verifytool/models.py）

- `FieldValue { raw, normalized, source, confidence, valid, notes }`，`SOURCES = ("rule","text","mineru","model")`。
- `Record { row_no, page, src_file, fields, source, confidence, raw_cols, meta }`。
- `Extraction { headers, field_map, records, declared_total, pages, source, confidence, diagnostics, diagnostics_extra }`。
- `CompareResult { items, summary, diagnostics, meta }`；`CompareItem.status ∈ {ok,diff,pending,suspect,unmatched}`。

## 3. 文档解析流水线（document/）

### 3.1 分流

| 输入 | 路径 | 来源 |
|---|---|---|
| Excel/CSV | `parsers/excel_parser.py` → `rule_extractor` | `rule`（confidence 1.0） |
| 文本层 PDF（页面 `get_text()` ≥ 30 字符） | `extract._extract_text_page`（pdfplumber `extract_tables`） | `text`（confidence 1.0） |
| 图片 / 扫描件 PDF | 渲染 → 切段 → Qwen 结构化 + MinerU OCR 文本 → 交叉校验 | `mineru`（双通道确认）/ `model`（仅 Qwen） |

### 3.2 渲染与切段（document/source.py，纯 Pillow/PyMuPDF）

- 图片：Pillow 打开（EXIF 旋转、RGB、最长边 ≤ `document.image_max_side` 6000）；PDF 扫描页：PyMuPDF `get_pixmap(dpi=300)`。
- 长图判定沿用 v2：高度 > 4500 或 高宽比 > 2.2；`guard_no_whole_long_image` 硬校验。
- `split_page_segments`：
  - 每段缩放后最长边 ≤ `document.segment_max_side`（默认 2400，满足 MinerU <3500×3500 与 <10MiB）；
  - 目标显示高度 `document.segment_max_height`（默认 420）→ 原图目标高度 = 420 / (2400 / 页宽)；
  - 在 `[55%·target, target]` 找最空行（`row_dark_fraction`）切缝；空白缝不重叠，否则带 `limits.long_image.overlap=96` 重叠切（聚合层按记录签名去重）；
  - 每段自身仍受高宽比上限约束，不会触发长图禁令。
- 模型调用前：`to_data_url` 再次确保最长边 ≤ 2400，超过 10MiB 自动转 JPEG 并继续缩放。

### 3.3 双通道（为什么不是 MinerU 直接出表）

内网 MinerU2.5-Pro-1.2B 实测（`scripts/probe_mineru.py`）：
- `GET /v1/models` 404，仅 `/v1/chat/completions`；
- 官方提示 `"\nTable Recognition:"` + 采样参数（temperature 0、presence_penalty 1.0、frequency_penalty 0.005）下，
  **只返回每行纯文本、单元格直接粘连**（不返回 Markdown/HTML/OTSL），且相邻数值列会粘连（如「交易笔数 1」+「8300.00」→ `18300.00`）；
- 吞吐低（约 10–20 token/s），长图/大段容易超过 280s 超时或 `finish_reason=length` 截断；
- Qwen3.8-27B 对同一图片可返回结构化 JSON（表头+行），速度快约 5–10 倍，但在密集小字/分辨率不足时会读错个别姓名/账号。

因此 v3 采用：
1. **每段并行**调用 Qwen（`target=agent`，JSON 数组格式 `{"headers":[...],"rows":[[...]]}`；续段附带已知表头）与 MinerU（`target=mineru`，纯文本 OCR）；
2. **确定性交叉校验**（`document/extract.py::_crosscheck_records`）：
   - 姓名：`clean_ocr_text` 后子串匹配，要求前后均非汉字；
   - 账号：纯数字串匹配，要求后一位非数字（前一位可为数字，因为前一列常是预填单号等纯数字列）；
   - 金额：按规范 Decimal 生成模式，允许后接日期（`YYYY-MM-DD`）；若匹配前紧邻连续数字且其尾部等于本行其它 1~4 位数值列（如「交易笔数=1」），判为 `merged`（相邻列粘连，已按结构化列拆分）；
   - 以「账号/姓名」锚定最佳 MinerU 行；命中（`ok`/`merged`）→ 字段 `confidence=0.90`、`source=mineru`；未命中/冲突 → 降级 `0.60` 并写入 notes（比对层进入「待确认」，不直接判差异）；校验失败字段维持 `0.40 / valid=False`；
   - MinerU 整段失败（超时/HTTP 错误）→ 没有第二来源可交叉校验：Qwen 字段降级 `0.60` 并写入 notes（比对层进入「待确认」，与基准侧恰好一致的行仍可为 ok；不会把未校验的模型输出当作高置信，也不会直接判差异）；若显式关闭 `mineru.crosscheck` 则保留 `0.90 / source=model`；Qwen 失败且 MinerU 存在 → 仅当空白分词列数与已知表头一致时按列分列，置信度 0.60。
3. **失败重试**：MinerU `finish_reason=length` → `split_in_half` 对半切开重试（深度 ≤1）并拼接文本；超时不重试（避免排队放大）；Qwen 失败 → 对半切开重试并合并 records。
4. **聚合**：首段确定参考表头/字段映射；续段列名/列位归一；跳过重复表头行；`合计/小计/总计` 行 → `declared_total` 并停止该段；`is_record_row` 过滤空行/非人员行；跨段相邻重叠去重（相同 `(name, 账号数字, 金额规范串)`，或姓名+金额相同视为重叠 OCR 抖动副本）。
5. **缓存**：`service.extract_file` 进程内 LRU（24），key 含 `(abs path, mtime_ns, size, sheet, dpi, cfg 指纹, 模型配置指纹)`；返回深拷贝；文档解析结果（含交叉校验）整体缓存，重复 `inspect`/`compare` 秒级。

### 3.4 配置要点（config/defaults.yaml）

```yaml
document: { render_dpi: 300, image_max_side: 6000, segment_max_side: 2400,
            segment_max_height: 420, concurrency: 4, agent_max_tokens: 8192 }
mineru:   { enabled: true, prompt: "\nTable Recognition:",
            system_prompt: "You are a helpful assistant.", temperature: 0.0,
            presence_penalty: 1.0, frequency_penalty: 0.005, max_tokens: 2048,
            timeout_seconds: 280, max_retries: 1, crosscheck: true }
model:    { enabled: true, timeout_seconds: 150, max_retries: 1, max_tokens: 4096,
            fallback_confidence: 0.80,
            confidence_confirmed: 0.90, confidence_warn: 0.60, confidence_invalid: 0.40 }
```

模型端点/名称/Key 与时间参数来自 gitignored `model_defaults.json`（`base_url`、`api_key`、`mineru_model`、`agent_model`、
`timeout_seconds`、`mineru_timeout_seconds`、`max_tokens`、`mineru_max_tokens`），可被设置页（非敏感 + api_key）与环境变量覆盖。

## 4. 模型网关与 RPC 并发

- Python `ModelGateway.complete(messages, **kwargs)`；`HttpGateway`（CLI/测试）与 `BridgeGateway`（sidecar）：
  - `target="mineru"`：模型名 `mineru_model`、超时 `mineru_timeout_seconds`、`max_completion_tokens`（HTTP 400 自动回退 `max_tokens`）；
  - `target="agent"`：模型名 `agent_model`、`max_tokens`；
  - 支持 `temperature/presence_penalty/frequency_penalty/top_p/seed`；响应兼容普通 JSON 与 SSE（`data:` 行汇总 `content/finish_reason/usage/model`）；错误信息掩码 Key；超时不重试（避免长推理重复耗时，由上层切分处理）。
- Rust `model.rs::chat(cfg, target, messages, options)` 与 Python 语义一致；`sidecar.rs` 收到 `ai_request` 后从 `payload` 读取 `target` 与采样参数并异步调用，`ai_response` 写回 stdin。
- RPC 并发（v3 关键修复）：
  - 文档解析用线程池并发调用模型（4 段 × 2 模型），`BridgeGateway.complete` 可被多个线程同时调用；
  - `RpcServer` 启动后台读线程 `_reader_loop`：`type=ai_response` 按 id 唤醒对应等待器（`Event + box`），其余请求进入 `_inbox` 由主循环顺序处理；
  - `RpcServer.serve` 在读线程启动前预载 `openpyxl/xlrd/pdfplumber/pymupdf/PIL`（Windows 下后台线程阻塞于 `stdin.readline` 时主线程再 import 原生扩展模块会卡在 DLL 初始化）。
- `service.py` 对 PDF/图片：`extract_file` 未传 gateway 时自动 `make_gateway`（HttpGateway，用于 CLI/测试）；RPC 的 `headers/inspect/extract/compare/infer_mapping` 始终传入 `self.gateway`（BridgeGateway）。

## 5. 前端（Apple 浅色 UI）

- 文件区：表格走 `headers`；PDF/图片直接 `inspect`（首次完整解析并缓存），卡片显示「正在解析（MinerU + Qwen），已完成 x/y 段…」与条数/列数。
- 模型状态卡：MinerU（文档解析 · OCR 文本）与 Qwen（助手 · 表格结构化/复核）两行独立状态/延迟/错误，单模型或全部重检；任一 `unreachable/error` 显示 Aone 提示。
- 字段来源标签：`rule 规则 / text 文本层 / mineru MinerU / model Qwen`。
- 更新 UI：顶部横幅（发现新版本/下载进度/已下载可安装/退出时安装/失败）+ 设置面板「软件更新」（当前版本、上次检查、自动检查开关、更新方式、检查更新、下载/安装按钮、版本说明与大小）。
- 样式：延续 v2 主题变量；新增 `.model-row*`、`.update-banner`、`.update-progress` 等类。

## 6. 自动更新模块（src-tauri/src/update.rs）

详见 `docs/update.md`。要点：
- 配置：`update_defaults.json`（gitignored）+ 环境变量；只读 Token 仅在 Rust 侧使用，不返回前端/不写日志。
- 检查：静态 Feed 或 GitHub 私有 Release `latest`（`latest.json` 资产）；验签 `"app release <version>\n" + sums`（ed25519-dalek，内置公钥）；
- 状态机：`idle → checking → available → downloading → downloaded → installing / ready_on_exit / error`；事件 `update-progress`（进度）与 `update-event`（阶段/状态快照）。
- 下载：`reqwest` 流式写入 `%TEMP%\verifytool-update\<version>\<filename>.part` → SHA-256 比对 → 重命名；大小上限 600MB。
- 安装助手：`--apply-update <installer> <sha256> <version> <pid> <install_dir> <exe_name>`（在 `run()` 最前面拦截，不启动 GUI）；等待主进程退出 → 校验哈希 → 备份 `<install_dir>.old` → `installer /S /D=<install_dir>`（`raw_arg` 保持 `/D=` 不加引号）→ 校验新 exe → 重启新版本并清理 `.old`；失败则删除半成品、还原 `.old`、重启旧版；写 `logs/update.log`。
- 数据目录：`settings::data_dir` 固定 `app.path().app_data_dir()`（`%APPDATA%\com.verifytool.desktop`）；`data_dir_headless()` 供更新助手使用。

## 7. 关键决策与权衡

1. **不把 MinerU 纯文本直接解析成表**：该内网部署输出无单元格分隔符，直接切列必然错位；改由 Qwen 提供结构、MinerU 提供独立 OCR 文本做交叉校验（问题行降级待确认而非静默出错）。
2. **超时/截断切半重试**：MinerU 吞吐低且波动大；小段输出更少，通常能在半段内返回成功。
3. **缓存键包含模型配置指纹**：切换模型/端点后不会复用旧解析结果；Key 不参与摘要。
4. **交叉校验降级 0.60 而非直接拒收**：保留 Qwen 的值供人工确认（notes 标明「MinerU 文本未命中或无法确认」），避免信息丢失；比对层只会在差异字段确为低置信时判 `pending`。
5. **更新只接受 NSIS 用户级安装包**：`installMode=currentUser`、`/S` 静默覆盖无需 UAC；不提供 MSI/便携包，避免多形态导致的数据目录与升级路径分裂。
6. **更新签名私钥永不入库**：公钥进源码（可验证性），私钥只在本机 `.secrets/` 与 Actions secret；构建脚本强制比对公钥一致性。
