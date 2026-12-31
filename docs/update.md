# 自动更新 Runbook（v3）

> 适用版本：`>= 3.0.0`（`FIRST_SIGNED_VERSION = 3.0.0`）。所有 v3 更新必须带 **ed25519 签名清单**，验签失败、哈希不一致、版本降级一律拒绝安装。
> **自下一个公开版本起仓库为公开仓（`LXH-coding/verifytool-v3`），客户端匿名检查与下载，默认不需要 Token；ed25519 验签与 SHA-256 校验不变。**
> 本文档不含任何密钥/Token 明文；签名私钥只存在本机 `.secrets/`（gitignored）与 GitHub Actions Secrets。

## 1. 组件与流程

| 组件 | 位置 | 说明 |
|---|---|---|
| 更新配置（内置） | `src-tauri/resources/update_defaults.json`（gitignored，随安装包内置） | 只需 `{"repo_owner":"LXH-coding","repo_name":"verifytool-v3"}`（非敏感公开配置；**严禁写入真实 PAT/token**）；代码已内置同样默认值兜底。`token` 仅保留为可选调试覆盖字段 |
| 公钥 | `src-tauri/src/update.rs` → `UPDATE_PUBLIC_KEY_HEX` | 32 字节 hex；源码内置，用于验签 |
| 私钥 | 本机 `.secrets/update_ed25519_private.pem` + GitHub Actions secret `UPDATE_SIGNING_KEY` | **绝不入库、不打印、不进安装包** |
| 更新客户端 | `src-tauri/src/update.rs` | 检查（启动 +5s 自动、每 6h 最多一次、手动强制）、下载、验签、安装助手 |
| 更新 UI | 前端设置面板「软件更新」+ 顶部更新横幅 | 显示版本/说明/大小/进度/校验结果；按钮「下载并安装」「立即重启安装」「退出时安装」「取消退出安装」 |
| 发布工具 | `scripts/build_release.py`、`scripts/publish_release.py`（唯一发布者）；`.github/workflows/release.yml` 仅手动 `workflow_dispatch` 兜底 | 构建 sidecar/前端/NSIS → 生成 `SHA256SUMS` + `latest.json` → 发布到 GitHub Releases（公开仓库） |
| 日志 | `%APPDATA%\com.verifytool.desktop\logs\update.log` | 检查/下载/验签/安装助手/回滚记录 |

### 当前 Release 状态说明

- 仓库转为公开时已清理全部历史 Release 与远端 `v*` tag，当前 GitHub 上 **0 个 Release**。
- 因此在**首个公开版发布之前**点击「检查更新」，客户端收到 HTTP 404 并提示「未找到发布版本（仓库暂无 Release 或仓库地址配置有误）」属于**正常预期行为**，不是程序故障。

### 检查与安装时序

1. **检查**：客户端读取 `update_defaults.json`（可被设置项与环境变量覆盖，见 §6；缺省 `repo_owner/repo_name` 回落 `LXH-coding/verifytool-v3`）。
   - 配置了 `feed_url` → `GET <feed_url>` 读取静态签名 Feed（本地测试、镜像）。
   - 否则走 **GitHub 公开仓 Releases（默认免 Token、匿名请求）**：`GET https://api.github.com/repos/<owner>/<repo>/releases/latest`（匿名限流 60 次/小时/出口 IP），优先从资产 API URL 下载 `latest.json`（`asset.url` + `Accept: application/octet-stream`，302 跳到 `release-assets.githubusercontent.com`，全程不碰 `github.com` 主站，直连友好）；若 `token` 为空时匿名 API 限流（HTTP 403 且 `x-ratelimit-remaining: 0` 或响应体含 `rate limit`），回退该资产的公开 `browser_download_url` 直链拉取 `latest.json`（不消耗 API 配额）。
   - **401 去 token 匿名重试兜底**：若本地 `update_defaults.json` 或环境变量配置了非空 `token`（例如调试覆盖残留），请求收到 HTTP 401 会自动去掉 `Authorization` 匿名重试一次（覆盖 `releases/latest`、`latest.json`、静态 Feed 与安装包下载）；重试仍失败才报错。客户端报错文案已不再提「私有仓库 / 更新 Token 权限」；403 区分限流（提示「请求频率已达上限（匿名 60 次/小时/出口 IP）」）与其他拒绝。
2. **验签**（`parse_signed_feed`）：
   - `signed.sums`：`SHA256SUMS` 文本（每行 `<sha256>  <filename>`）；
   - `signed.sig`：Base64 编码的 64 字节 ed25519 签名，签名消息为
     `"app release <version>\n" + signed.sums`（version 不带 `v` 前缀）；
   - 验签失败 / 缺 `signed` / 版本低于 3.0.0 → 拒绝；
   - `assets[filename].sha256`（若存在）必须等于签名清单里的哈希，否则视为篡改拒绝；
   - 安装包文件名必须被签名清单覆盖。
3. **版本比较**：语义化三元组 `major.minor.patch`；只有 `latest > current` 才提示更新；相同/更旧 →「已是最新版本」。
4. **下载**：优先走安装包 API 资产地址（`asset.url` + `Accept: application/octet-stream`，直连稳定）流式下载到 `%TEMP%\verifytool-update\<version>\<filename>.exe.part`：
   - 若 API 下载失败（网络错误/超时、HTTP 5xx 或 HTTP 403 限流），清理 `.part` 后回退到 `browser_download_url`（公开直链，不带 `Accept: application/octet-stream`、不带 token）重试一次；
   - 所有路径下载完成后统一计算 SHA-256 与签名清单比对 → 不一致立即删除并拒绝（SHA-256 不符属于内容不可信，不盲目回退重复下载）；大小上限 600MB；进度事件 `update-progress`；
   - 若两条路径都失败，错误信息附带 Release 的 `html_url` 提示手动下载。
5. **安装（重启安装 / 退出时安装）**：
   - 将当前 exe 复制到 `%TEMP%\verifytool-updater\updater-<pid>.exe`，以 `--apply-update <installer> <sha256> <version> <pid> <install_dir> <exe_name>` 启动（独立进程，不启动 GUI，不弹控制台）；
   - 主程序退出（`update_install` 立即退出或应用退出事件）；
   - 助手等待主进程退出 → 再次校验安装包 SHA-256 → 将安装目录重命名为 `<安装目录>.old` → 静默运行 NSIS 安装包 `"/S /D=<安装目录>"`（用户级安装，无需 UAC）→ 校验 `<安装目录>\<exe>` 已就位 → 重启新版本 → 清理 `.old`；
   - 任一步失败：删除半成品安装目录 → `.old` 还原 → 重启旧版本 → 写入 `logs/update.log`。
6. **数据保留**：数据目录固定在 `%APPDATA%\com.verifytool.desktop`（`settings.json`、`tasks.db`、`logs/`、`audit/`），安装目录仅程序文件，升级/卸载覆盖不会丢失用户数据与设置。

### 1.1 存量旧版客户端（v3.0.0–v3.1.3）升级到首个公开版的兼容性

以下结论基于对已发布 v3.1.3 安装包只读解包与 GitHub 接口实测（2026-12-31）：

- 实测已发布的 `v3.1.3` 安装包内 `resources/update_defaults.json` 含**非空 `token`（长度 93）**（当时发版打入的配置与磁盘上 token 为空的文件不同）；该内置 token 目前请求公开仓 `releases/latest` 与 `latest.json` 仍返回 HTTP 200。
- 旧客户端行为：`token` 非空就带 `Authorization: Bearer <token>`，请求 `releases/latest` → `latest.json` API `asset.url`（`Accept: application/octet-stream`）→ 安装包 API `asset.url`。旧代码**没有 401 去 token 重试逻辑**。
- 因此旧客户端升级到首个公开版有且仅有三种情况（**不要绝对化表述为「都能无感升级」**）：
  1. **旧客户端 `token` 为空，或其内置旧 token 仍有效** → 都能正常从 GitHub 公开 Release 拉到 `latest.json` 并自动升级（带有效 token 时限流配额也从匿名 60 次/小时提升到 5000 次/小时）；
  2. **旧客户端内置的旧 token 后来被吊销/过期** → GitHub 对无效 Bearer Token 即使访问公开仓也返回 **401**，旧客户端会提示「检查更新失败」。此时用户到仓库 Releases 页面手动下载新版 `*-setup.exe` 覆盖安装一次即可，用户数据在 `%APPDATA%\com.verifytool.desktop` 完整保留；
  3. **关于是否吊销旧 PAT 的权衡（需 owner 决策）**：建议**吊销/作废历史上写进旧安装包的那枚旧 PAT**（避免公开仓继续挂着一枚已泄露进旧安装包的有效凭据）。代价是吊销后走情况 1 的旧版用户会落入情况 2，需要手动下载覆盖安装一次；若不吊销，带有效旧 token 的旧版用户可继续自动升级，但凭据卫生上始终留有一枚历史 PAT 在流通。

## 2. 密钥与凭证

### 2.1 生成 ed25519 密钥对（仅首次）

```python
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives import serialization
key = Ed25519PrivateKey.generate()
open(".secrets/update_ed25519_private.pem", "wb").write(key.private_bytes(
    serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
print(key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex())
```

- 公钥 hex 写入 `src-tauri/src/update.rs` 的 `UPDATE_PUBLIC_KEY_HEX`（会进源码与安装包，不是秘密）；
- 私钥放 `.secrets/update_ed25519_private.pem`（`.gitignore` 已忽略 `.secrets/`）；
- `build_release.py` 会校验「私钥推导出的公钥 == 源码内置公钥」，不一致直接报错，防止签出无法被客户端验证的包。

### 2.2 GitHub Actions Secrets

在公开仓库 `LXH-coding/verifytool-v3` → Settings → Secrets and variables → Actions：

| Secret | 是否必需 | 内容 |
|---|---|---|
| `UPDATE_SIGNING_KEY` | **必需**（本地签名发布仍是正式流程，CI 为手动兜底） | `.secrets/update_ed25519_private.pem` 的全文（PEM） |
| `UPDATE_DEFAULTS_JSON` | 可选 | 非敏感 JSON，如 `{"repo_owner":"LXH-coding","repo_name":"verifytool-v3"}`；`release.yml` 无论该 Secret 是否设置都会解析并只白名单提取 `repo_owner`/`repo_name`/`feed_url`（缺失/解析失败回落 `LXH-coding` / `verifytool-v3`），强制剔除 `token` 后写入，绝不把 Secret 里残留的历史 token 打进安装包 |

写入命令示例（值不出现在输出中）：

```bash
gh secret set UPDATE_SIGNING_KEY --repo LXH-coding/verifytool-v3 < .secrets/update_ed25519_private.pem
# 可选（不设置时 CI 自动写默认 {"repo_owner":"LXH-coding","repo_name":"verifytool-v3"}）
gh secret set UPDATE_DEFAULTS_JSON --repo LXH-coding/verifytool-v3 < src-tauri/resources/update_defaults.json
```

### 2.3 内置配置与 Token 策略

- **公开仓默认免 Token**：`src-tauri/resources/update_defaults.json`（gitignored，随安装包内置）只写 `{"repo_owner":"LXH-coding","repo_name":"verifytool-v3"}`，**严禁写入任何真实 PAT/token**；客户端代码本身也内置了 `LXH-coding/verifytool-v3` 默认值，即使文件缺失/字段为空也能匿名更新。
- 代码里的 `token` 字段仅作为**可选调试覆盖**保留（默认空）；不返回前端、不写日志（`mask_token` 防御性脱敏保留）。若调试配置了非空 token 且收到 HTTP 401，客户端自动去 token 匿名重试一次。
- 本地 `gh` 的登录态只用于 `publish_release.py` 上传发布，绝不嵌入安装包。

## 3. 发布新版本

### 3.1 本地发布（推荐流程）

1. 修改版本号（保持一致，当前版本 3.1.3）：`src-tauri/tauri.conf.json`（version + 窗口标题）、`src-tauri/Cargo.toml`（及 `Cargo.lock` 的 `verifytool` 包）、`package.json`、`package-lock.json`、`frontend/package.json`、`frontend/package-lock.json`、`core/pyproject.toml`、`core/src/verifytool/__init__.py`、`core/src/verifytool/rpc/server.py` 的 `VERSION`、`core/tests/test_rpc_protocol.py`（ping 版本断言 `3.1.3`）、前端 mock 常量（`api.ts`/`App.tsx`）、`scripts/check_webview.mjs`（`pong.version`/`info.version` 断言 `3.1.3`）；
2. 核对 `src-tauri/resources/update_defaults.json` 仅含非敏感公开配置（无 `token`），提交并推送；
3. 构建 + 签名：

```bash
python scripts/build_release.py --notes "v3.1.3 更新说明..."   # 产物在 release/v3.1.3/
```

   - 依次执行：`scripts/build_sidecar.py`（PyInstaller onedir）→ 前端 `tsc -b && vite build` → `tauri build`（仅 `nsis`，`installMode=currentUser`）→ 复制 `*-setup.exe` 到 `release/v<version>/` → 生成 `SHA256SUMS` → 生成并自检 `latest.json`；
   - 可加 `--skip-sidecar` / `--skip-frontend` / `--skip-tauri`（复用已有构建）或 `--installer <路径>`；
4. 发布到公开 GitHub Releases：

```bash
python scripts/publish_release.py --version 3.1.3 --repo LXH-coding/verifytool-v3
```

   - 首次创建 tag `v3.1.3` 的 Release 并标记 latest；已存在则 `--clobber` 覆盖资产并更新说明。

### 3.2 GitHub Actions（仅手动兜底）

- v3 发布由**本地发布脚本**完成：`scripts/build_release.py` + `scripts/publish_release.py` 是唯一发布者；
- `.github/workflows/release.yml` 仅保留手动 `workflow_dispatch` 触发作为兜底（已移除 `push: tags: v*`，推送 tag / `gh release create` 不再触发 CI，避免失败 run 与 `--clobber` 竞态）；
- 若手动触发 CI 兜底（在默认分支 `main` 上运行）：版本号从 `src-tauri/tauri.conf.json` 读取（不使用 `github.ref_name`，避免把分支名当成版本）；workflow 顶部统一设置 `PYTHONUTF8=1` / `PYTHONIOENCODING=utf-8`，Core tests 步骤同样设置这两个环境变量并使用 `python -X utf8`（防止 Windows 控制台 cp1252 打印 ✓ 报 `UnicodeEncodeError`）。其余步骤：安装依赖 → 用 Secrets 写入 gitignored 的内置配置与私钥（`UPDATE_SIGNING_KEY` 必需；`UPDATE_DEFAULTS_JSON` 可选，CI 会白名单过滤并剔除 `token`（缺失字段回落默认仓库））→ 跑核心测试 → `build_release.py` → `publish_release.py`（`GITHUB_TOKEN`）。CI 会用 `--clobber` 重新构建并覆盖同版本资产，**禁止与本地发布同时执行**；
- 历史记录：v3.0.0 的 3 次 tag 触发 run 均因 cp1252 打印 `✓` 触发 `UnicodeEncodeError` 失败，Release 由本地 `publish_release.py` 创建。

### 3.3 latest.json 格式

```json
{
  "version": "3.1.3",
  "notes": "更新说明",
  "published_at": "2026-12-21T10:00:00Z",
  "url": "https://github.com/<owner>/<repo>/releases/download/v3.1.3/<urlencoded-filename>",
  "html_url": "https://github.com/<owner>/<repo>/releases/tag/v3.1.3",
  "assets": {
    "<filename>": {
      "url": "...", "github": "...", "size": 123456789, "sha256": "<64hex>"
    }
  },
  "signed": {
    "sums": "<sha256>  <filename>\n",
    "sig": "<base64 ed25519 over 'app release 3.1.3\\n' + sums>"
  }
}
```

- Release 资产必须包含：`*-setup.exe`、`latest.json`、`SHA256SUMS`；
- 客户端在 GitHub 模式下默认用 Release 资产列表中的 API URL 覆盖 `assets[filename].url` 下载（`Accept: application/octet-stream`、匿名免 Token），并把公开 `browser_download_url` 作为失败回退 `fallback_url`；所有下载完成后统一做 ed25519 签名清单内的 SHA-256 校验。

## 4. 回滚与故障处理

| 场景 | 行为 / 处理 |
|---|---|
| 检查更新提示「未找到发布版本（仓库暂无 Release 或仓库地址配置有误）」 | 仓库 0 Release（如首个公开版发布前）或 `repo_owner/repo_name` 配错；先确认仓库 Releases 页面是否已发布最新版 |
| 带 token 请求返回 401 | 客户端自动去 token 匿名重试一次；若仍 401 → 状态 `error` 提示「访问更新源未授权（HTTP 401…）」，不下载、不安装 |
| 匿名 API 限流（HTTP 403 且 `x-ratelimit-remaining: 0` 或 body 含 `rate limit`） | 提示「请求频率已达上限（匿名 60 次/小时/出口 IP）」；`latest.json` 拉取会自动回退公开 `browser_download_url` 重试；安装包下载也会回退公开直链 |
| 验签失败 / 缺 `signed` / 版本不一致 / 资产哈希与签名清单不符 | 客户端拒绝该 Feed（状态 `error`，显示可操作错误）；不下载、不安装 |
| 下载中断 / SHA-256 不一致 | 删除 `.part`/安装包，状态 `error`；API 下载网络/限流失败会自动回退直链一次；SHA-256 不一致直接删除并拒绝；重新点击「下载并安装」 |
| 静默安装失败 / 新 exe 未就位 | 更新助手自动回滚：删除新目录 → `.old` 还原 → 重启旧版本；`logs/update.log` 有记录 |
| 升级后需要退回旧版 | 发布一个更高版本号（如 `3.1.3`）指向修复包；客户端**拒绝降级**（`latest <= current` 视为已是最新）。手工回退：卸载后安装旧版安装包即可（用户数据在 `%APPDATA%\com.verifytool.desktop` 保留） |
| 残留 `.old` / 临时文件 | 下次更新助手在备份前清理 `<安装目录>.old`；`%TEMP%\verifytool-update*` 可手工清理 |
| 更新后数据丢失排查 | 确认数据目录为 `%APPDATA%\com.verifytool.desktop`（不是安装目录）；检查 `logs/update.log`、`logs/sidecar.log` |

日志字段（`%APPDATA%\com.verifytool.desktop\logs\update.log`）：`apply-update 开始`、`安装包 SHA-256 校验通过`、`已备份安装目录`、`安装包退出码`、`安装成功/回滚恢复旧版本`、`已启动新版本` 等。

## 5. 本地签名测试 Feed（不依赖 GitHub）

1. 任选端口启动静态文件服务（或直接 `file://` 不支持，请用 HTTP）：

```bash
cd release/v3.1.3 && python -m http.server 8765
```

2. 启动被测程序（开发态或已安装版）时设置环境变量，覆盖内置更新源：

```bash
VERIFYTOOL_UPDATE_FEED=http://127.0.0.1:8765/latest.json "<安装目录>/通用核对工具.exe"
```

   可选：`VERIFYTOOL_UPDATE_REPO=owner/name`、`VERIFYTOOL_UPDATE_API_BASE=http://127.0.0.1:xxxx`（模拟 GitHub API）、`VERIFYTOOL_UPDATE_TOKEN=...`（仅可选调试覆盖，公开仓无需配置）。

3. 在设置 →「软件更新」点击「检查更新」：应显示新版本号/说明/大小 →「下载并安装」→ 进度条 → 「立即重启安装」或「退出时安装」→ 程序退出 → 助手静默安装 → 自动重启为新版本 → 检查 `%APPDATA%\com.verifytool.desktop\settings.json` / `tasks.db` 仍在。

### 安全负向测试

| 用例 | 预期 |
|---|---|
| 改动 `latest.json` 的 `notes` / `version` / `assets` 但不重签 | 验签失败，拒绝更新 |
| 替换安装包为同版本不同内容（不改 `signed.sums`） | 下载后 SHA-256 不一致，删除并拒绝 |
| 把 Feed 版本改成低于当前版本（如 3.0.0 的客户端配 2.9.9 Feed） | 「已是最新版本」，不提示更新 |
| 把 Feed 版本改成 3.1.3 但资产文件名不在签名清单 | 拒绝更新（签名清单未覆盖安装包） |
| 本地配置残留失效 token 时请求返回 401 | 客户端自动去 token 匿名重试一次：匿名成功则正常完成更新；匿名重试也失败（如仍 401）则返回 `error`，不下载、不安装 |
| 静默安装包损坏 / 缺失 exe | 更新助手回滚 `.old` 并重启旧版本 |

## 6. 环境变量（调试/测试）

| 变量 | 作用 |
|---|---|
| `VERIFYTOOL_UPDATE_REPO` | 覆盖 `repo_owner/repo_name`（格式 `owner/name`；缺省默认 `LXH-coding/verifytool-v3`） |
| `VERIFYTOOL_UPDATE_TOKEN` | 可选调试覆盖 token（默认空、公开仓无需配置；收到 401 会自动去 token 匿名重试，不写入日志） |
| `VERIFYTOOL_UPDATE_FEED` | 使用静态签名 Feed URL（优先于 GitHub API） |
| `VERIFYTOOL_UPDATE_API_BASE` | 覆盖 GitHub API 根地址（默认 `https://api.github.com`） |

## 7. 卸载与用户数据

- NSIS 用户级安装包卸载只移除安装目录（`%LOCALAPPDATA%\通用核对工具` 或安装时目录），不删除 `%APPDATA%\com.verifytool.desktop`；
- 彻底清理：卸载后手工删除 `%APPDATA%\com.verifytool.desktop`、`%TEMP%\verifytool-update*`、`%TEMP%\verifytool-updater`。
