//! 自动更新（v3）：公开 GitHub 仓库 Releases（默认免 Token，兼容静态 Feed）+ ed25519 验签 + SHA-256 + NSIS 静默覆盖 + 回滚。
//!
//! - 更新源：内置 `update_defaults.json`（gitignore：仅 repo_owner/repo_name 等非敏感公开配置，可选 feed_url；严禁写真实 token），
//!   未配置时默认回落 `LXH-coding/verifytool-v3`；默认不带 token 匿名请求，配置的 token 仅在显式调试覆盖时使用，
//!   且带 token 收到 HTTP 401 会自动去 token 匿名重试一次；支持环境变量 `VERIFYTOOL_UPDATE_REPO / TOKEN / FEED / API_BASE` 覆盖（测试用）；
//! - 签名：ed25519 对 `"app release <version>\n" + sums` 验签（公钥内置源码，私钥仅本地 .secrets 与 CI secret）；
//! - 安装：下载 NSIS 安装包到临时目录 → 校验 SHA-256 → 复制当前 exe 为更新助手
//!   （`--apply-update` 模式）→ 主程序退出 → 助手备份安装目录为 `.old` → 静默运行安装包 `/S`
//!   → 校验新 exe → 重启；失败则恢复 `.old` 并重启旧版；全程写 `logs/update.log`。

use base64::Engine as _;
use ed25519_dalek::{Signature, Verifier, VerifyingKey};
use futures_util::StreamExt;
use serde::Serialize;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::HashMap;
use std::fs::{self, File, OpenOptions};
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tauri::{AppHandle, Emitter, Manager};

/// ed25519 公钥（32 字节 hex）；私钥在本地 .secrets/ 与 GitHub Actions secret，绝不入库。
pub const UPDATE_PUBLIC_KEY_HEX: &str =
    "cb29687f7a7cb5af4e73021e0f33eee936955c078d3451933e6094c795096e85";
pub const FIRST_SIGNED_VERSION: &str = "3.0.0";
const CHECK_INTERVAL_SECS: u64 = 6 * 3600;
const MAX_INSTALLER_BYTES: u64 = 600 * 1024 * 1024;
const DEFAULT_API_BASE: &str = "https://api.github.com";
const DEFAULT_REPO_OWNER: &str = "LXH-coding";
const DEFAULT_REPO_NAME: &str = "verifytool-v3";

// ============================================================ 配置

#[derive(Clone, Debug)]
pub struct UpdateConfig {
    pub repo_owner: String,
    pub repo_name: String,
    pub token: String,
    pub feed_url: String,
    pub api_base: String,
}

impl Default for UpdateConfig {
    fn default() -> Self {
        Self {
            repo_owner: DEFAULT_REPO_OWNER.to_string(),
            repo_name: DEFAULT_REPO_NAME.to_string(),
            token: String::new(),
            feed_url: String::new(),
            api_base: DEFAULT_API_BASE.to_string(),
        }
    }
}

fn defaults_candidates(app: &AppHandle) -> Vec<PathBuf> {
    let mut out = vec![PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("resources")
        .join("update_defaults.json")];
    if let Ok(res) = app.path().resource_dir() {
        out.push(res.join("resources").join("update_defaults.json"));
        out.push(res.join("update_defaults.json"));
    }
    if let Some(d) = crate::settings::exe_dir() {
        out.push(d.join("resources").join("update_defaults.json"));
        out.push(d.join("update_defaults.json"));
    }
    out
}

/// 纯函数：合并内置 JSON 配置与外部非敏感覆盖（`repo_owner`/`repo_name`/`feed_url`），再合并环境变量覆盖。
/// `env_overrides` 为 `(key, value)` 列表（由 `load_config` 从环境变量收集），便于单测隔离、不污染全局环境变量。
pub fn build_config(v: &Value, setting_overrides: &Value, env_overrides: &[(&str, &str)]) -> UpdateConfig {
    let mut merged = v.clone();
    if !merged.is_object() {
        merged = json!({});
    }
    if let Some(u) = setting_overrides.get("update").or(Some(setting_overrides)) {
        for key in ["repo_owner", "repo_name", "feed_url"] {
            if let Some(val) = u.get(key).and_then(|x| x.as_str()) {
                if !val.is_empty() {
                    merged[key] = json!(val);
                }
            }
        }
    }
    let mut env_map = HashMap::new();
    for (k, val) in env_overrides {
        env_map.insert(*k, *val);
    }
    let mut put_env = |key: &str, field: &str| {
        if let Some(s) = env_map.get(key).filter(|s| !s.is_empty()) {
            merged[field] = json!(s);
        }
    };
    put_env("VERIFYTOOL_UPDATE_TOKEN", "token");
    put_env("VERIFYTOOL_UPDATE_FEED", "feed_url");
    put_env("VERIFYTOOL_UPDATE_API_BASE", "api_base");
    if let Some(s) = env_map.get("VERIFYTOOL_UPDATE_REPO").filter(|s| !s.is_empty()) {
        if let Some((owner, name)) = s.split_once('/') {
            merged["repo_owner"] = json!(owner);
            merged["repo_name"] = json!(name);
        }
    }
    let non_empty_or = |key: &str, default: &str| -> String {
        merged[key]
            .as_str()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .unwrap_or(default)
            .to_string()
    };
    UpdateConfig {
        repo_owner: non_empty_or("repo_owner", DEFAULT_REPO_OWNER),
        repo_name: non_empty_or("repo_name", DEFAULT_REPO_NAME),
        // 公开仓默认免 Token；token 仅作显式调试/兼容字段保留
        token: merged["token"].as_str().unwrap_or("").trim().to_string(),
        feed_url: merged["feed_url"].as_str().unwrap_or("").trim().to_string(),
        api_base: non_empty_or("api_base", DEFAULT_API_BASE)
            .trim_end_matches('/')
            .to_string(),
    }
}

pub fn load_config(app: &AppHandle) -> UpdateConfig {
    let mut v = json!({});
    for p in defaults_candidates(app) {
        if let Ok(text) = fs::read_to_string(&p) {
            if let Ok(j) = serde_json::from_str::<Value>(&text) {
                v = j;
                break;
            }
        }
    }
    let settings = crate::settings::load(app);
    let env_names = [
        "VERIFYTOOL_UPDATE_REPO",
        "VERIFYTOOL_UPDATE_TOKEN",
        "VERIFYTOOL_UPDATE_FEED",
        "VERIFYTOOL_UPDATE_API_BASE",
    ];
    let env_pairs: Vec<(&str, String)> = env_names
        .iter()
        .filter_map(|name| std::env::var(name).ok().map(|val| (*name, val)))
        .collect();
    let env_refs: Vec<(&str, &str)> = env_pairs.iter().map(|(k, val)| (*k, val.as_str())).collect();
    build_config(&v, &settings, &env_refs)
}

// ============================================================ 基础工具

fn now_secs() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

pub fn log_update(msg: &str) {
    let dir = crate::settings::data_dir_headless().join("logs");
    let _ = fs::create_dir_all(&dir);
    let path = dir.join("update.log");
    if let Ok(mut f) = OpenOptions::new().create(true).append(true).open(&path) {
        let _ = writeln!(f, "[{}] {}", now_secs(), msg);
    }
}

fn snippet(text: &str, n: usize) -> String {
    let s: String = text.chars().take(n).collect();
    s.replace('\n', " ")
}

fn hex_encode(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(bytes.len() * 2);
    for b in bytes {
        out.push_str(&format!("{:02x}", b));
    }
    out
}

fn hex_decode(s: &str) -> Option<Vec<u8>> {
    let s = s.trim();
    if s.len() % 2 != 0 {
        return None;
    }
    let mut out = Vec::with_capacity(s.len() / 2);
    let bytes = s.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        let hi = (bytes[i] as char).to_digit(16)?;
        let lo = (bytes[i + 1] as char).to_digit(16)?;
        out.push(((hi << 4) | lo) as u8);
        i += 2;
    }
    Some(out)
}

pub fn parse_version(s: &str) -> Option<(u64, u64, u64)> {
    let t = s.trim().trim_start_matches(['v', 'V']);
    let core = t.split(['-', '+']).next().unwrap_or(t);
    let mut it = core.split('.');
    let a = it.next()?.parse::<u64>().ok()?;
    let b = it.next().unwrap_or("0").parse::<u64>().unwrap_or(0);
    let c = it.next().unwrap_or("0").parse::<u64>().unwrap_or(0);
    Some((a, b, c))
}

pub fn is_newer(latest: &str, current: &str) -> bool {
    match (parse_version(latest), parse_version(current)) {
        (Some(l), Some(c)) => l > c,
        _ => false,
    }
}

pub fn parse_sums(sums: &str) -> HashMap<String, String> {
    let mut out = HashMap::new();
    for line in sums.lines() {
        let line = line.trim();
        if line.is_empty() {
            continue;
        }
        let mut parts = line.splitn(2, |c: char| c.is_whitespace());
        let hash = match parts.next() {
            Some(h) if h.len() == 64 && h.chars().all(|c| c.is_ascii_hexdigit()) => h.to_lowercase(),
            _ => continue,
        };
        let rest = match parts.next() {
            Some(r) => r.trim(),
            None => continue,
        };
        let name = rest.trim_start_matches('*').trim();
        if !name.is_empty() {
            out.insert(name.to_string(), hash);
        }
    }
    out
}

pub fn sha256_file(path: &Path) -> Result<String, String> {
    let mut f = File::open(path).map_err(|e| format!("读取文件失败（{}）：{e}", path.display()))?;
    let mut hasher = Sha256::new();
    let mut buf = [0u8; 64 * 1024];
    loop {
        let n = f.read(&mut buf).map_err(|e| format!("读取文件失败：{e}"))?;
        if n == 0 {
            break;
        }
        hasher.update(&buf[..n]);
    }
    Ok(hex_encode(&hasher.finalize()))
}

pub fn verify_release_signature(
    pubkey_hex: &str,
    version: &str,
    sums: &str,
    sig_b64: &str,
) -> Result<(), String> {
    let key_bytes = hex_decode(pubkey_hex).ok_or_else(|| "内置更新公钥格式错误".to_string())?;
    if key_bytes.len() != 32 {
        return Err("内置更新公钥长度错误".into());
    }
    let mut key_arr = [0u8; 32];
    key_arr.copy_from_slice(&key_bytes);
    let vk = VerifyingKey::from_bytes(&key_arr).map_err(|e| format!("内置更新公钥无效：{e}"))?;
    let sig_bytes = base64::engine::general_purpose::STANDARD
        .decode(sig_b64.trim())
        .map_err(|_| "更新清单签名不是有效 Base64".to_string())?;
    if sig_bytes.len() != 64 {
        return Err("更新清单签名长度错误".into());
    }
    let mut sig_arr = [0u8; 64];
    sig_arr.copy_from_slice(&sig_bytes);
    let sig = Signature::from_bytes(&sig_arr);
    let ver = version.trim().trim_start_matches(['v', 'V']);
    let msg = format!("app release {ver}\n{sums}");
    vk.verify(msg.as_bytes(), &sig)
        .map_err(|_| "更新清单签名校验失败（内容被篡改或签名不匹配），已拒绝更新".to_string())
}

fn resolve_url(base: &str, url: &str) -> String {
    let url = url.trim();
    if url.starts_with("http://") || url.starts_with("https://") {
        return url.to_string();
    }
    if let Some(scheme_end) = base.find("://") {
        let after = &base[scheme_end + 3..];
        if url.starts_with('/') {
            let host_end = after.find('/').map(|i| scheme_end + 3 + i).unwrap_or(base.len());
            return format!("{}{}", &base[..host_end], url);
        }
        if let Some((prefix, _)) = base.rsplit_once('/') {
            return format!("{prefix}/{url}");
        }
    }
    url.to_string()
}

fn sanitize_filename(name: &str) -> String {
    let cleaned: String = name
        .chars()
        .map(|c| match c {
            '\\' | '/' | ':' | '*' | '?' | '"' | '<' | '>' | '|' => '_',
            _ => c,
        })
        .collect();
    if cleaned.is_empty() {
        "installer.exe".to_string()
    } else {
        cleaned
    }
}

// ============================================================ Feed 解析

#[derive(Clone, Debug, Serialize, Default)]
pub struct ReleaseInfo {
    pub version: String,
    pub notes: String,
    #[serde(default)]
    pub published_at: String,
    pub filename: String,
    #[serde(default)]
    pub size: u64,
    pub sha256: String,
    #[serde(default)]
    pub html_url: String,
    #[serde(default)]
    pub source: String,
}

#[derive(Clone, Debug)]
pub struct PendingUpdate {
    pub info: ReleaseInfo,
    pub url: String,
    pub api_asset: bool,
    /// API 资产下载失败/限流时的回退地址（公开仓 `browser_download_url` 直链）。
    pub fallback_url: Option<String>,
}

fn pick_installer(feed: &Value, sums: &HashMap<String, String>) -> Result<(String, Value), String> {
    let mut names: Vec<String> = Vec::new();
    if let Some(obj) = feed.get("assets").and_then(|x| x.as_object()) {
        for (k, v) in obj {
            if k.to_lowercase().ends_with(".exe") && !v.is_null() {
                names.push(k.clone());
            }
        }
    }
    if names.is_empty() {
        if let Some(u) = feed.get("url").and_then(|x| x.as_str()) {
            if let Some(base) = u.rsplit('/').next() {
                if base.to_lowercase().ends_with(".exe") {
                    names.push(base.to_string());
                }
            }
        }
    }
    if names.is_empty() {
        return Err("更新清单中没有可安装的 .exe 安装包".into());
    }
    names.sort_by(|a, b| b.cmp(a));
    let filename = names[0].clone();
    let signed_hash = sums
        .get(&filename)
        .cloned()
        .ok_or_else(|| "签名清单未覆盖安装包文件，已拒绝更新".to_string())?;
    let asset = feed
        .get("assets")
        .and_then(|a| a.get(&filename))
        .cloned()
        .unwrap_or(Value::Null);
    if let Some(declared) = asset.get("sha256").and_then(|x| x.as_str()) {
        if !declared.eq_ignore_ascii_case(&signed_hash) {
            return Err("更新清单中资产哈希与签名清单不一致（疑似被篡改），已拒绝更新".into());
        }
    }
    Ok((filename, asset))
}

pub fn parse_signed_feed(
    feed_url: &str,
    feed: &Value,
    pubkey_hex: &str,
) -> Result<PendingUpdate, String> {
    let version = feed
        .get("version")
        .and_then(|x| x.as_str())
        .unwrap_or("")
        .trim()
        .trim_start_matches(['v', 'V'])
        .to_string();
    if version.is_empty() {
        return Err("更新清单缺少 version".into());
    }
    if let (Some(v), Some(first)) = (parse_version(&version), parse_version(FIRST_SIGNED_VERSION)) {
        if v < first {
            return Err(format!(
                "更新清单版本 {version} 低于最低签名版本 {FIRST_SIGNED_VERSION}，已拒绝更新"
            ));
        }
    }
    let signed = feed
        .get("signed")
        .ok_or_else(|| "更新清单缺少 signed 签名块，已拒绝更新".to_string())?;
    let sums_text = signed.get("sums").and_then(|x| x.as_str()).unwrap_or("");
    let sig = signed.get("sig").and_then(|x| x.as_str()).unwrap_or("");
    if sums_text.trim().is_empty() || sig.trim().is_empty() {
        return Err("更新清单缺少签名或校验清单，已拒绝更新".into());
    }
    verify_release_signature(pubkey_hex, &version, sums_text, sig)?;
    let sums = parse_sums(sums_text);
    if sums.is_empty() {
        return Err("签名清单中没有有效 SHA-256 条目，已拒绝更新".into());
    }
    let (filename, asset) = pick_installer(feed, &sums)?;
    let sha256 = sums.get(&filename).cloned().unwrap_or_default();
    let mut size = asset.get("size").and_then(|x| x.as_u64()).unwrap_or(0);
    if size == 0 {
        size = feed.get("size").and_then(|x| x.as_u64()).unwrap_or(0);
    }
    let mut url = String::new();
    let mut api_asset = false;
    for (key, is_api) in [
        ("url", false),
        ("github", false),
        ("api", true),
        ("browser_download_url", false),
    ] {
        if let Some(u) = asset.get(key).and_then(|x| x.as_str()).filter(|s| !s.trim().is_empty()) {
            url = resolve_url(feed_url, u);
            api_asset = is_api;
            break;
        }
    }
    if url.is_empty() {
        if let Some(u) = feed.get("url").and_then(|x| x.as_str()).filter(|s| !s.trim().is_empty()) {
            url = resolve_url(feed_url, u);
        }
    }
    if url.is_empty() {
        return Err("更新清单缺少安装包下载地址".into());
    }
    let fallback_url = asset
        .get("browser_download_url")
        .and_then(|x| x.as_str())
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(|u| resolve_url(feed_url, u))
        .filter(|u| u != &url);
    let notes = feed.get("notes").and_then(|x| x.as_str()).unwrap_or("").to_string();
    let published_at = feed
        .get("published_at")
        .and_then(|x| x.as_str())
        .unwrap_or("")
        .to_string();
    let html_url = feed.get("html_url").and_then(|x| x.as_str()).unwrap_or("").to_string();
    Ok(PendingUpdate {
        info: ReleaseInfo {
            version,
            notes,
            published_at,
            filename,
            size,
            sha256,
            html_url,
            source: "feed".into(),
        },
        url,
        api_asset,
        fallback_url,
    })
}

fn http_client(secs: u64) -> Result<reqwest::Client, String> {
    reqwest::Client::builder()
        .connect_timeout(Duration::from_secs(secs.min(20)))
        .timeout(Duration::from_secs(secs))
        .build()
        .map_err(|e| format!("创建 HTTP 客户端失败：{e}"))
}

fn mask_token(text: &str, token: &str) -> String {
    if !token.is_empty() && text.contains(token) {
        text.replace(token, "***")
    } else {
        text.to_string()
    }
}

/// 匿名 API 限流判定：HTTP 403 且 `x-ratelimit-remaining: 0` 或响应体含 `rate limit`。
fn is_rate_limited(status: reqwest::StatusCode, headers: &reqwest::header::HeaderMap, body: &str) -> bool {
    if status.as_u16() != 403 {
        return false;
    }
    let remaining_zero = headers
        .get("x-ratelimit-remaining")
        .and_then(|v| v.to_str().ok())
        .map(|s| s.trim() == "0")
        .unwrap_or(false);
    remaining_zero || body.to_ascii_lowercase().contains("rate limit")
}

fn http_error_message(context: &str, code: u16, rate_limited: bool, detail: &str) -> String {
    match code {
        404 => "检查更新失败：未找到发布版本（仓库暂无 Release 或仓库地址配置有误）".into(),
        401 => {
            "检查更新失败：访问更新源未授权（HTTP 401，请检查更新源配置或手动到 Releases 页面下载）".into()
        }
        403 if rate_limited => {
            "检查更新失败：GitHub API 请求频率已达上限（匿名 60 次/小时/出口 IP），请稍后重试或检查网络代理"
                .into()
        }
        403 => format!("检查更新失败：访问更新源被拒绝（HTTP 403，{detail}）"),
        _ => format!("{context}：更新源返回 HTTP {code}（{detail}）"),
    }
}

struct GhError {
    message: String,
    rate_limited: bool,
}

impl From<GhError> for String {
    fn from(e: GhError) -> String {
        e.message
    }
}

/// GitHub GET：配置了非空 token 时先带 token 请求，收到 401 自动去掉 `Authorization` 匿名重试一次。
async fn gh_get(
    client: &reqwest::Client,
    url: &str,
    token: &str,
    accept: &str,
) -> Result<String, GhError> {
    let send_once = |with_auth: bool| async move {
        let mut req = client
            .get(url)
            .header("User-Agent", "verifytool-v3")
            .header("Accept", accept)
            .header("X-GitHub-Api-Version", "2022-11-28");
        if with_auth && !token.is_empty() {
            req = req.bearer_auth(token);
        }
        req.send().await
    };
    let mut used_token = !token.is_empty();
    let mut resp = send_once(used_token).await.map_err(|e| GhError {
        message: mask_token(&format!("检查更新失败：无法连接更新源（{e}）"), token),
        rate_limited: false,
    })?;
    if resp.status().as_u16() == 401 && used_token {
        log_update("更新请求携带的 token 返回 HTTP 401，已去 token 匿名重试");
        used_token = false;
        resp = send_once(false).await.map_err(|e| GhError {
            message: mask_token(&format!("检查更新失败：无法连接更新源（{e}）"), token),
            rate_limited: false,
        })?;
    }
    let status = resp.status();
    let headers = resp.headers().clone();
    let text = resp.text().await.unwrap_or_default();
    if !status.is_success() {
        let code = status.as_u16();
        let limited = is_rate_limited(status, &headers, &text);
        let detail = mask_token(&snippet(&text, 160), if used_token { token } else { "" });
        return Err(GhError {
            message: http_error_message("检查更新失败", code, limited, &detail),
            rate_limited: limited,
        });
    }
    Ok(text)
}

async fn fetch_pending(cfg: &UpdateConfig) -> Result<PendingUpdate, String> {
    fetch_pending_with_pubkey(cfg, UPDATE_PUBLIC_KEY_HEX).await
}

/// 与 `fetch_pending` 逻辑一致，仅公钥可注入（单测用测试密钥对签名 Feed，生产固定用 `UPDATE_PUBLIC_KEY_HEX`）。
async fn fetch_pending_with_pubkey(cfg: &UpdateConfig, pubkey_hex: &str) -> Result<PendingUpdate, String> {
    // 1) 静态 Feed（本地签名测试源 / 自建镜像）
    if !cfg.feed_url.trim().is_empty() {
        let client = http_client(20)?;
        let send_feed = |with_token: bool| {
            let client = &client;
            async move {
                let mut req = client
                    .get(cfg.feed_url.trim())
                    .header("User-Agent", "verifytool-v3")
                    .header("Accept", "application/json");
                if with_token && !cfg.token.is_empty() {
                    req = req.bearer_auth(&cfg.token);
                }
                req.send().await
            }
        };
        let mut used_token = !cfg.token.is_empty();
        let mut resp = send_feed(used_token)
            .await
            .map_err(|e| mask_token(&format!("检查更新失败：无法连接更新源（{e}）"), &cfg.token))?;
        if resp.status().as_u16() == 401 && used_token {
            used_token = false;
            resp = send_feed(false)
                .await
                .map_err(|e| mask_token(&format!("检查更新失败：无法连接更新源（{e}）"), &cfg.token))?;
        }
        let status = resp.status();
        let headers = resp.headers().clone();
        let text = resp.text().await.unwrap_or_default();
        if !status.is_success() {
            let limited = is_rate_limited(status, &headers, &text);
            return Err(http_error_message(
                "检查更新失败",
                status.as_u16(),
                limited,
                &mask_token(&snippet(&text, 120), if used_token { cfg.token.as_str() } else { "" }),
            ));
        }
        let feed: Value = serde_json::from_str(&text)
            .map_err(|e| format!("检查更新失败：更新清单不是有效 JSON（{e}）"))?;
        let mut pending = parse_signed_feed(cfg.feed_url.trim(), &feed, pubkey_hex)?;
        pending.info.source = "feed".into();
        return Ok(pending);
    }
    // 2) 公开 GitHub 仓库 Releases（默认免 Token，兼容静态 Feed）
    let client = http_client(25)?;
    let release_url = format!(
        "{}/repos/{}/{}/releases/latest",
        cfg.api_base, cfg.repo_owner, cfg.repo_name
    );
    let text = gh_get(&client, &release_url, &cfg.token, "application/vnd.github+json")
        .await
        .map_err(String::from)?;
    let release: Value = serde_json::from_str(&text)
        .map_err(|e| format!("检查更新失败：Release 响应不是有效 JSON（{e}）"))?;
    let tag = release.get("tag_name").and_then(|x| x.as_str()).unwrap_or("");
    let rel_version = tag.trim().trim_start_matches(['v', 'V']).to_string();
    let assets = release
        .get("assets")
        .and_then(|x| x.as_array())
        .cloned()
        .unwrap_or_default();
    let latest_asset = assets
        .iter()
        .find(|a| a.get("name").and_then(|x| x.as_str()) == Some("latest.json"))
        .ok_or_else(|| "发布缺少 latest.json 签名清单，已拒绝更新".to_string())?;
    let latest_api_url = latest_asset
        .get("url")
        .and_then(|x| x.as_str())
        .unwrap_or("");
    let latest_browser_url = latest_asset
        .get("browser_download_url")
        .and_then(|x| x.as_str())
        .unwrap_or("");
    // 优先 API 资产地址 + octet-stream（302 跳到 release-assets.githubusercontent.com，不碰 github.com 主站，直连友好）；
    // 匿名 API 限流时回退公开仓 browser_download_url 直链（不消耗 API 配额）。
    let feed_text = if !latest_api_url.is_empty() {
        match gh_get(&client, latest_api_url, &cfg.token, "application/octet-stream").await {
            Ok(t) => t,
            Err(e) if e.rate_limited && !latest_browser_url.is_empty() => {
                log_update("latest.json API 下载触发限流，回退 browser_download_url 直链");
                gh_get(&client, latest_browser_url, "", "application/json")
                    .await
                    .map_err(String::from)?
            }
            Err(e) => return Err(e.into()),
        }
    } else if !latest_browser_url.is_empty() {
        gh_get(&client, latest_browser_url, "", "application/json")
            .await
            .map_err(String::from)?
    } else {
        return Err("发布缺少 latest.json 下载地址，已拒绝更新".into());
    };
    let feed: Value = serde_json::from_str(&feed_text)
        .map_err(|e| format!("更新清单 latest.json 不是有效 JSON（{e}）"))?;
    let mut pending = parse_signed_feed(&release_url, &feed, pubkey_hex)?;
    if !rel_version.is_empty() && pending.info.version != rel_version {
        return Err(format!(
            "发布版本 {} 与签名清单版本 {} 不一致，已拒绝更新",
            rel_version, pending.info.version
        ));
    }
    let Some(asset) = assets
        .iter()
        .find(|a| a.get("name").and_then(|x| x.as_str()) == Some(pending.info.filename.as_str()))
    else {
        return Err(format!(
            "发布中未找到安装包资产 {}，已拒绝更新",
            pending.info.filename
        ));
    };
    if let Some(u) = asset.get("url").and_then(|x| x.as_str()).filter(|s| !s.is_empty()) {
        pending.url = u.to_string();
        pending.api_asset = true;
    }
    // 安装包同样优先 API 资产地址（直连友好），保留公开直链作回退
    pending.fallback_url = asset
        .get("browser_download_url")
        .and_then(|x| x.as_str())
        .map(str::trim)
        .filter(|s| !s.is_empty() && *s != pending.url.as_str())
        .map(str::to_string);
    if let Some(sz) = asset.get("size").and_then(|x| x.as_u64()) {
        pending.info.size = sz;
    }
    if let Some(notes) = release.get("body").and_then(|x| x.as_str()) {
        if !notes.trim().is_empty() {
            pending.info.notes = notes.to_string();
        }
    }
    pending.info.published_at = release
        .get("published_at")
        .and_then(|x| x.as_str())
        .unwrap_or("")
        .to_string();
    pending.info.html_url = release
        .get("html_url")
        .and_then(|x| x.as_str())
        .unwrap_or("")
        .to_string();
    pending.info.source = "github".into();
    Ok(pending)
}

// ============================================================ 状态

#[derive(Clone, Debug, Default, Serialize)]
pub struct ProgressInfo {
    pub downloaded: u64,
    pub total: u64,
    pub percent: f64,
}

#[derive(Clone, Debug, Serialize)]
pub struct UpdateStateInner {
    pub status: String,
    pub error: Option<String>,
    pub release: Option<ReleaseInfo>,
    pub download_path: Option<String>,
    pub progress: Option<ProgressInfo>,
    pub last_checked: u64,
    pub current_version: String,
    pub pending_on_exit: bool,
    #[serde(skip)]
    pub pending: Option<PendingUpdate>,
}

impl Default for UpdateStateInner {
    fn default() -> Self {
        Self {
            status: "idle".into(),
            error: None,
            release: None,
            download_path: None,
            progress: None,
            last_checked: 0,
            current_version: env!("CARGO_PKG_VERSION").to_string(),
            pending_on_exit: false,
            pending: None,
        }
    }
}

#[derive(Clone)]
pub struct UpdateState {
    pub inner: Arc<Mutex<UpdateStateInner>>,
}

impl UpdateState {
    pub fn new() -> Self {
        Self {
            inner: Arc::new(Mutex::new(UpdateStateInner::default())),
        }
    }
}

impl Default for UpdateState {
    fn default() -> Self {
        Self::new()
    }
}

fn snapshot_arc(arc: &Arc<Mutex<UpdateStateInner>>) -> Value {
    let s = arc.lock().unwrap();
    let mut v = serde_json::to_value(&*s).unwrap_or_else(|_| json!({}));
    if let Some(obj) = v.as_object_mut() {
        let can_install = s
            .download_path
            .as_ref()
            .map(|p| Path::new(p).is_file())
            .unwrap_or(false);
        obj.insert("can_install".into(), json!(can_install));
        obj.insert("current_version".into(), json!(env!("CARGO_PKG_VERSION")));
    }
    v
}

pub fn snapshot(state: &UpdateState) -> Value {
    snapshot_arc(&state.inner)
}

fn save_last_checked(app: &AppHandle, ts: u64) {
    let mut s = crate::settings::load(app);
    s["last_update_check"] = json!(ts);
    let _ = crate::settings::save(app, s);
}

// ============================================================ 检查 / 下载 / 安装

async fn check_internal(app: &AppHandle, state: &UpdateState, force: bool) -> Value {
    let arc = state.inner.clone();
    let current = env!("CARGO_PKG_VERSION").to_string();
    {
        let mut s = arc.lock().unwrap();
        if !force && matches!(s.status.as_str(), "checking" | "downloading" | "installing") {
            drop(s);
            return snapshot_arc(&arc);
        }
        if !force {
            let settings = crate::settings::load(app);
            let last = settings
                .get("last_update_check")
                .and_then(|v| v.as_u64())
                .unwrap_or(0);
            let now = now_secs();
            if last > 0
                && now.saturating_sub(last) < CHECK_INTERVAL_SECS
                && matches!(s.status.as_str(), "up_to_date" | "available")
            {
                drop(s);
                return snapshot_arc(&arc);
            }
        }
        s.status = "checking".into();
        s.error = None;
        s.current_version = current.clone();
    }
    let cfg = load_config(app);
    let result = fetch_pending(&cfg).await;
    let now = now_secs();
    match result {
        Ok(pending) => {
            let newer = is_newer(&pending.info.version, &current);
            let mut s = arc.lock().unwrap();
            s.last_checked = now;
            s.progress = None;
            if newer {
                s.status = "available".into();
                s.error = None;
                s.release = Some(pending.info.clone());
                s.pending = Some(pending);
            } else {
                s.status = "up_to_date".into();
                s.error = None;
                s.release = None;
                s.pending = None;
            }
            drop(s);
            save_last_checked(app, now);
            let snap = snapshot_arc(&arc);
            let _ = app.emit(
                "update-event",
                json!({"event": if newer {"available"} else {"up_to_date"}, "status": snap}),
            );
            snap
        }
        Err(e) => {
            let mut s = arc.lock().unwrap();
            s.status = "error".into();
            s.error = Some(e.clone());
            s.last_checked = now;
            drop(s);
            let snap = snapshot_arc(&arc);
            let _ = app.emit(
                "update-event",
                json!({"event": "error", "message": e, "status": snap}),
            );
            snap
        }
    }
}

#[tauri::command]
pub async fn update_status(state: tauri::State<'_, UpdateState>) -> Result<Value, String> {
    Ok(snapshot(&state))
}

#[tauri::command]
pub async fn update_check(
    app: AppHandle,
    state: tauri::State<'_, UpdateState>,
    force: Option<bool>,
) -> Result<Value, String> {
    let st = UpdateState {
        inner: state.inner.clone(),
    };
    Ok(check_internal(&app, &st, force.unwrap_or(false)).await)
}

fn manual_download_hint(pending: &PendingUpdate) -> String {
    if !pending.info.html_url.trim().is_empty() {
        format!("；也可手动到 Release 页面下载：{}", pending.info.html_url)
    } else {
        "；也可手动到仓库 Releases 页面下载安装包覆盖安装".into()
    }
}

enum DownloadFail {
    /// 网络错误/超时或限流等可回退到直链的错误
    Retriable(String),
    /// 校验/大小等确定性失败（或两条路径都失败后的汇总），不应盲目重试同一内容
    Fatal(String),
}

impl DownloadFail {
    fn msg(self) -> String {
        match self {
            DownloadFail::Retriable(m) | DownloadFail::Fatal(m) => m,
        }
    }
}

/// 单路下载到 `.part` 并计算流式 SHA-256：网络/超时/5xx/403 限流/401（去 token 重试仍失败）返回 `Retriable`，
/// 以便回退到公开仓 `browser_download_url` 直链；SHA-256 不符属于内容不可信，删除 `.part` 后返回 `Fatal`。
async fn download_once(
    app: Option<&AppHandle>,
    client: &reqwest::Client,
    url: &str,
    api_asset: bool,
    token: &str,
    pending: &PendingUpdate,
    tmp_path: &Path,
    arc: &Arc<Mutex<UpdateStateInner>>,
) -> Result<(), DownloadFail> {
    let _ = fs::remove_file(tmp_path);
    let send_once = |with_token: bool| async move {
        let mut req = client.get(url).header("User-Agent", "verifytool-v3");
        if api_asset {
            req = req.header("Accept", "application/octet-stream");
        }
        if with_token && !token.is_empty() {
            req = req.bearer_auth(token);
        }
        req.send().await
    };
    let mut used_token = !token.is_empty();
    let mut resp = send_once(used_token).await.map_err(|e| {
        DownloadFail::Retriable(mask_token(&format!("下载安装包失败：无法连接下载地址（{e}）"), token))
    })?;
    if resp.status().as_u16() == 401 && used_token {
        log_update("安装包下载携带的 token 返回 HTTP 401，已去 token 匿名重试");
        used_token = false;
        resp = send_once(false).await.map_err(|e| {
            DownloadFail::Retriable(mask_token(&format!("下载安装包失败：无法连接下载地址（{e}）"), token))
        })?;
    }
    let status = resp.status();
    if !status.is_success() {
        let code = status.as_u16();
        if code == 403 {
            let body = resp.text().await.unwrap_or_default();
            let limited = body.to_ascii_lowercase().contains("rate limit") || body.contains("速率");
            let detail = mask_token(&snippet(&body, 120), if used_token { token } else { "" });
            let msg = if limited {
                "下载安装包失败：GitHub 请求频率已达上限（HTTP 403 限流）".to_string()
            } else {
                format!("下载安装包失败：更新源返回 HTTP {code}（{detail}）")
            };
            return Err(DownloadFail::Retriable(msg));
        }
        if code == 401 {
            return Err(DownloadFail::Retriable(
                "下载安装包失败：访问下载地址未授权（HTTP 401，去 token 重试后仍失败）".into(),
            ));
        }
        if code == 408 || code >= 500 {
            return Err(DownloadFail::Retriable(format!(
                "下载安装包失败：更新源返回 HTTP {code}"
            )));
        }
        return Err(DownloadFail::Fatal(format!(
            "下载安装包失败：更新源返回 HTTP {code}"
        )));
    }
    let total = resp
        .content_length()
        .or(if pending.info.size > 0 {
            Some(pending.info.size)
        } else {
            None
        })
        .unwrap_or(0);
    if total > MAX_INSTALLER_BYTES {
        return Err(DownloadFail::Fatal(format!(
            "安装包大小异常（{total} 字节），已拒绝下载"
        )));
    }
    let mut file = File::create(tmp_path)
        .map_err(|e| DownloadFail::Fatal(format!("创建临时文件失败：{e}")))?;
    let mut hasher = Sha256::new();
    let mut downloaded: u64 = 0;
    let mut last_emit = Instant::now() - Duration::from_secs(1);
    let mut stream = resp.bytes_stream();
    while let Some(chunk) = stream.next().await {
        let chunk = match chunk {
            Ok(c) => c,
            Err(e) => {
                drop(file);
                let _ = fs::remove_file(tmp_path);
                return Err(DownloadFail::Retriable(format!("下载中断：{e}")));
            }
        };
        downloaded += chunk.len() as u64;
        if downloaded > MAX_INSTALLER_BYTES {
            drop(file);
            let _ = fs::remove_file(tmp_path);
            return Err(DownloadFail::Fatal("安装包超过大小上限，已终止下载".into()));
        }
        hasher.update(&chunk);
        if let Err(e) = file.write_all(&chunk) {
            drop(file);
            let _ = fs::remove_file(tmp_path);
            return Err(DownloadFail::Fatal(format!("写入临时文件失败：{e}")));
        }
        if last_emit.elapsed() >= Duration::from_millis(150)
            || (total > 0 && downloaded >= total)
        {
            let pct = if total > 0 {
                (downloaded as f64 / total as f64 * 100.0).min(100.0)
            } else {
                0.0
            };
            if let Ok(mut s) = arc.lock() {
                s.progress = Some(ProgressInfo {
                    downloaded,
                    total,
                    percent: pct,
                });
            }
            if let Some(app) = app {
                let _ = app.emit(
                    "update-progress",
                    json!({"status": "downloading", "downloaded": downloaded, "total": total, "percent": pct}),
                );
            }
            last_emit = Instant::now();
        }
    }
    let _ = file.flush();
    drop(file);
    let digest = hex_encode(&hasher.finalize());
    if !digest.eq_ignore_ascii_case(&pending.info.sha256) {
        let _ = fs::remove_file(tmp_path);
        return Err(DownloadFail::Fatal(
            "安装包 SHA-256 与签名清单不一致，已删除下载文件并拒绝安装".into(),
        ));
    }
    Ok(())
}

async fn download_to_path(
    app: Option<&AppHandle>,
    cfg: &UpdateConfig,
    pending: &PendingUpdate,
    path: &Path,
    arc: &Arc<Mutex<UpdateStateInner>>,
) -> Result<(), String> {
    let client = http_client(600)?;
    let tmp_path = path.with_extension("exe.part");
    let _ = fs::remove_file(&tmp_path);
    let fallback = pending
        .fallback_url
        .as_deref()
        .map(str::trim)
        .filter(|u| !u.is_empty() && *u != pending.url.as_str());

    let primary = download_once(
        app,
        &client,
        &pending.url,
        pending.api_asset,
        &cfg.token,
        pending,
        &tmp_path,
        arc,
    )
    .await;
    match primary {
        Ok(()) => {}
        Err(first_err) => {
            let _ = fs::remove_file(&tmp_path);
            match (first_err, fallback) {
                (DownloadFail::Retriable(_), Some(fb_url)) => {
                    log_update("安装包 API 下载失败或限流，回退 browser_download_url 直链（免 token）");
                    if let Err(e) = download_once(
                        app,
                        &client,
                        fb_url,

                        false,
                        "", // 直链回退不带 token、不带 octet-stream Accept
                        pending,
                        &tmp_path,
                        arc,
                    )
                    .await
                    {
                        let _ = fs::remove_file(&tmp_path);
                        return Err(format!("{}{}", e.msg(), manual_download_hint(pending)));
                    }
                }
                (e, _) => {
                    let _ = fs::remove_file(&tmp_path);
                    return Err(format!("{}{}", e.msg(), manual_download_hint(pending)));
                }
            }
        }
    }
    if fs::rename(&tmp_path, path).is_err() {
        let _ = fs::copy(&tmp_path, path);
        let _ = fs::remove_file(&tmp_path);
        if !path.is_file() {
            return Err(format!("保存安装包失败{}", manual_download_hint(pending)));
        }
    }
    Ok(())
}

async fn download_to_temp(
    app: &AppHandle,
    cfg: &UpdateConfig,
    pending: &PendingUpdate,
    arc: &Arc<Mutex<UpdateStateInner>>,
) -> Result<PathBuf, String> {
    let dir = std::env::temp_dir()
        .join("verifytool-update")
        .join(sanitize_filename(&pending.info.version));
    fs::create_dir_all(&dir).map_err(|e| format!("创建临时目录失败：{e}"))?;
    let path = dir.join(sanitize_filename(&pending.info.filename));
    download_to_path(Some(app), cfg, pending, &path, arc).await?;
    Ok(path)
}

#[tauri::command]
pub async fn update_download(
    app: AppHandle,
    state: tauri::State<'_, UpdateState>,
) -> Result<Value, String> {
    download_internal(&app, state.inner.clone()).await
}

async fn download_internal(
    app: &AppHandle,
    arc: Arc<Mutex<UpdateStateInner>>,
) -> Result<Value, String> {
    let pending = { arc.lock().unwrap().pending.clone() };
    let pending = match pending {
        Some(p) => p,
        None => {
            let st = UpdateState {
                inner: arc.clone(),
            };
            let snap = check_internal(app, &st, true).await;
            match { arc.lock().unwrap().pending.clone() } {
                Some(p) => p,
                None => {
                    let err = snap
                        .get("error")
                        .and_then(|x| x.as_str())
                        .unwrap_or("没有可下载的新版本")
                        .to_string();
                    return Err(err);
                }
            }
        }
    };
    {
        let s = arc.lock().unwrap();
        if s.status == "downloaded" {
            if let Some(p) = s.download_path.as_ref() {
                if Path::new(p).is_file() {
                    drop(s);
                    return Ok(snapshot_arc(&arc));
                }
            }
        }
        if s.status == "downloading" {
            drop(s);
            return Ok(snapshot_arc(&arc));
        }
    }
    {
        let mut s = arc.lock().unwrap();
        s.status = "downloading".into();
        s.error = None;
        s.progress = Some(ProgressInfo {
            downloaded: 0,
            total: pending.info.size,
            percent: 0.0,
        });
    }
    let _ = app.emit(
        "update-progress",
        json!({"status": "downloading", "downloaded": 0, "total": pending.info.size, "percent": 0.0}),
    );
    let cfg = load_config(app);
    match download_to_temp(app, &cfg, &pending, &arc).await {
        Ok(path) => {
            let mut s = arc.lock().unwrap();
            s.status = "downloaded".into();
            s.download_path = Some(path.to_string_lossy().to_string());
            s.error = None;
            if let Some(pr) = s.progress.as_mut() {
                pr.percent = 100.0;
                if pr.total == 0 {
                    pr.total = pr.downloaded;
                }
            }
            drop(s);
            let snap = snapshot_arc(&arc);
            let _ = app.emit(
                "update-progress",
                json!({"status": "downloaded", "downloaded": pending.info.size, "total": pending.info.size, "percent": 100.0}),
            );
            let _ = app.emit("update-event", json!({"event": "downloaded", "status": snap}));
            let _ = &app;
            Ok(snap)
        }
        Err(e) => {
            {
                let mut s = arc.lock().unwrap();
                s.status = "error".into();
                s.error = Some(e.clone());
            }
            let _ = app.emit("update-event", json!({"event": "error", "message": e}));
            Err(e)
        }
    }
}

#[tauri::command]
pub async fn update_install(
    app: AppHandle,
    state: tauri::State<'_, UpdateState>,
    mode: Option<String>,
) -> Result<Value, String> {
    let arc = state.inner.clone();
    let mode = mode.unwrap_or_else(|| "restart".into());
    let (path, release, pending_on_exit) = {
        let s = arc.lock().unwrap();
        let p = s
            .download_path
            .clone()
            .ok_or_else(|| "尚未下载更新安装包，请先点击「下载」".to_string())?;
        let r = s
            .release
            .clone()
            .ok_or_else(|| "缺少更新版本信息，请重新检查更新".to_string())?;
        (PathBuf::from(p), r, s.pending_on_exit)
    };
    if mode == "cancel" {
        let mut s = arc.lock().unwrap();
        s.pending_on_exit = false;
        if s.status == "ready_on_exit" {
            s.status = "downloaded".into();
        }
        drop(s);
        return Ok(snapshot_arc(&arc));
    }
    if !path.is_file() {
        return Err("下载的安装包不存在，请重新下载".into());
    }
    let digest = sha256_file(&path)?;
    if !digest.eq_ignore_ascii_case(&release.sha256) {
        return Err("安装包校验失败（SHA-256 不一致），已拒绝安装，请重新下载".into());
    }
    if mode == "on_exit" || pending_on_exit {
        let mut s = arc.lock().unwrap();
        s.pending_on_exit = true;
        s.status = "ready_on_exit".into();
        drop(s);
        let snap = snapshot_arc(&arc);
        let _ = app.emit("update-event", json!({"event": "ready_on_exit", "status": snap}));
        return Ok(snap);
    }
    let exe = std::env::current_exe().map_err(|e| format!("定位当前程序失败：{e}"))?;
    let install_dir = exe
        .parent()
        .map(|p| p.to_path_buf())
        .ok_or_else(|| "定位安装目录失败".to_string())?;
    let exe_name = exe
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("verifytool.exe")
        .to_string();
    spawn_helper(&path, &release.sha256, &release.version, &install_dir, &exe_name)?;
    {
        let mut s = arc.lock().unwrap();
        s.status = "installing".into();
        s.pending_on_exit = false;
    }
    let snap = snapshot_arc(&arc);
    let _ = app.emit("update-event", json!({"event": "installing", "status": snap}));
    let app2 = app.clone();
    std::thread::spawn(move || {
        std::thread::sleep(Duration::from_millis(600));
        app2.exit(0);
    });
    Ok(snap)
}

/// 退出时安装：若用户选择了「退出时安装」，在应用退出事件里启动更新助手。
pub fn spawn_helper_if_pending(app: &AppHandle) {
    let Some(st) = app.try_state::<UpdateState>() else {
        return;
    };
    let (path, release, pending_on_exit) = {
        let s = st.inner.lock().unwrap();
        (s.download_path.clone(), s.release.clone(), s.pending_on_exit)
    };
    if !pending_on_exit {
        return;
    }
    let (Some(p), Some(r)) = (path, release) else {
        return;
    };
    if let Ok(exe) = std::env::current_exe() {
        if let (Some(dir), Some(name)) = (exe.parent(), exe.file_name().and_then(|s| s.to_str())) {
            if let Err(e) = spawn_helper(Path::new(&p), &r.sha256, &r.version, dir, name) {
                log_update(&format!("退出时启动更新助手失败：{e}"));
            } else {
                log_update(&format!("退出时安装 v{} 已启动更新助手", r.version));
            }
        }
    }
}

pub fn spawn_startup_check(app: AppHandle) {
    tauri::async_runtime::spawn(async move {
        tokio::time::sleep(Duration::from_secs(5)).await;
        let settings = crate::settings::load(&app);
        let auto = settings
            .get("update")
            .and_then(|u| u.get("auto_check"))
            .and_then(|v| v.as_bool())
            .unwrap_or(true);
        if !auto {
            return;
        }
        let state = {
            let st = app.state::<UpdateState>();
            UpdateState {
                inner: st.inner.clone(),
            }
        };
        let _ = check_internal(&app, &state, false).await;
        // 更新方式 = 自动下载（仅提示安装）：检查到新版本后自动下载并校验
        let mode = settings
            .get("update")
            .and_then(|u| u.get("mode"))
            .and_then(|v| v.as_str())
            .unwrap_or("confirm");
        if mode == "auto" {
            let snap = snapshot(&state);
            if snap.get("status").and_then(|x| x.as_str()) == Some("available") {
                let _ = download_internal(&app, state.inner.clone()).await;
            }
        }
    });
}

// ============================================================ 更新助手（--apply-update）

fn spawn_helper(
    installer: &Path,
    sha256: &str,
    version: &str,
    install_dir: &Path,
    exe_name: &str,
) -> Result<(), String> {
    let exe = std::env::current_exe().map_err(|e| format!("定位当前程序失败：{e}"))?;
    let dir = std::env::temp_dir().join("verifytool-updater");
    fs::create_dir_all(&dir).map_err(|e| format!("创建更新助手目录失败：{e}"))?;
    let helper = dir.join(format!("updater-{}.exe", std::process::id()));
    let _ = fs::remove_file(&helper);
    fs::copy(&exe, &helper).map_err(|e| format!("复制更新助手失败：{e}"))?;
    let ver = version.trim().trim_start_matches(['v', 'V']);
    let mut cmd = Command::new(&helper);
    cmd.args([
        "--apply-update",
        &installer.to_string_lossy(),
        sha256,
        ver,
        &std::process::id().to_string(),
        &install_dir.to_string_lossy(),
        exe_name,
    ])
    .stdin(Stdio::null())
    .stdout(Stdio::null())
    .stderr(Stdio::null());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        const DETACHED_PROCESS: u32 = 0x0000_0008;
        cmd.creation_flags(CREATE_NO_WINDOW | DETACHED_PROCESS);
    }
    cmd.spawn().map_err(|e| format!("启动更新助手失败：{e}"))?;
    log_update(&format!(
        "已启动更新助手：version={ver} installer={}",
        installer.display()
    ));
    Ok(())
}

fn launch_quiet(path: &Path) -> bool {
    if !path.is_file() {
        return false;
    }
    let mut cmd = Command::new(path);
    cmd.stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const DETACHED_PROCESS: u32 = 0x0000_0008;
        const CREATE_NEW_PROCESS_GROUP: u32 = 0x0000_0200;
        cmd.creation_flags(DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP);
    }
    cmd.spawn().is_ok()
}

#[cfg(windows)]
fn wait_pid_exit(pid: u32, timeout: Duration) -> bool {
    use windows_sys::Win32::Foundation::{CloseHandle, WAIT_OBJECT_0};
    use windows_sys::Win32::System::Threading::{OpenProcess, WaitForSingleObject};
    const SYNCHRONIZE: u32 = 0x0010_0000;
    unsafe {
        let h = OpenProcess(SYNCHRONIZE, 0, pid);
        if h.is_null() {
            return true;
        }
        let start = Instant::now();
        let mut exited = false;
        loop {
            let r = WaitForSingleObject(h, 500);
            if r == WAIT_OBJECT_0 {
                exited = true;
                break;
            }
            if start.elapsed() >= timeout {
                break;
            }
        }
        CloseHandle(h);
        exited
    }
}

#[cfg(not(windows))]
fn wait_pid_exit(_pid: u32, _timeout: Duration) -> bool {
    true
}

fn remove_dir_retry(dir: &Path, tries: u32) {
    for _ in 0..tries {
        if !dir.exists() {
            return;
        }
        if fs::remove_dir_all(dir).is_ok() {
            return;
        }
        std::thread::sleep(Duration::from_millis(300));
    }
}

fn fail_and_relaunch(install_dir: &Path, exe_name: &str, msg: &str) -> i32 {
    log_update(&format!("apply-update 中止：{msg}"));
    let exe = install_dir.join(exe_name);
    if launch_quiet(&exe) {
        log_update(&format!("apply-update 已重启旧版本：{}", exe.display()));
    }
    1
}

/// 更新助手入口：`--apply-update <installer> <sha256> <version> <pid> <install_dir> <exe_name>`。
pub fn run_apply_update(args: &[String]) -> i32 {
    // args[0]=exe, args[1]="--apply-update", args[2..]=installer sha256 version pid install_dir exe_name
    let base = if args.get(1).map(|s| s.as_str()) == Some("--apply-update") { 2 } else { 1 };
    let installer = args.get(base).cloned().unwrap_or_default();
    let sha256 = args.get(base + 1).cloned().unwrap_or_default();
    let version = args.get(base + 2).cloned().unwrap_or_default();
    let pid: u32 = args.get(base + 3).and_then(|s| s.parse().ok()).unwrap_or(0);
    let install_dir = PathBuf::from(args.get(base + 4).cloned().unwrap_or_default());
    let exe_name = args.get(base + 5).cloned().unwrap_or_default();
    if installer.is_empty()
        || sha256.is_empty()
        || version.is_empty()
        || install_dir.as_os_str().is_empty()
        || exe_name.is_empty()
    {
        log_update("apply-update 参数不完整");
        return 2;
    }
    let installer_path = PathBuf::from(&installer);
    log_update(&format!(
        "apply-update 开始：version={version} installer={installer} install_dir={} pid={pid}",
        install_dir.display()
    ));
    if pid > 0 {
        wait_pid_exit(pid, Duration::from_secs(180));
    }
    // 1) 再次校验安装包哈希
    match sha256_file(&installer_path) {
        Ok(h) if h.eq_ignore_ascii_case(&sha256) => {
            log_update("apply-update 安装包 SHA-256 校验通过")
        }
        Ok(h) => {
            let _ = fs::remove_file(&installer_path);
            return fail_and_relaunch(
                &install_dir,
                &exe_name,
                &format!("安装包哈希不一致 expected={sha256} got={h}"),
            );
        }
        Err(e) => {
            let _ = fs::remove_file(&installer_path);
            return fail_and_relaunch(&install_dir, &exe_name, &format!("安装包不可读：{e}"));
        }
    }
    // 2) 备份当前安装目录为 .old（清理上次残留）
    let old_dir = PathBuf::from(format!("{}.old", install_dir.to_string_lossy()));
    if old_dir.exists() {
        remove_dir_retry(&old_dir, 10);
    }
    let mut backed_up = false;
    if install_dir.exists() {
        let mut ok = false;
        for i in 0..40 {
            match fs::rename(&install_dir, &old_dir) {
                Ok(_) => {
                    ok = true;
                    break;
                }
                Err(e) => {
                    if i == 0 || i % 10 == 0 {
                        log_update(&format!("备份安装目录失败（重试中）：{e}"));
                    }
                    std::thread::sleep(Duration::from_millis(300));
                }
            }
        }
        if !ok {
            return fail_and_relaunch(&install_dir, &exe_name, "无法备份当前安装目录");
        }
        backed_up = true;
        log_update(&format!(
            "已备份安装目录：{} -> {}",
            install_dir.display(),
            old_dir.display()
        ));
    }
    // 3) 静默运行 NSIS 安装包（/S，/D= 指定原安装目录；NSIS 要求 /D= 最后且不加引号）
    let mut cmd = Command::new(&installer_path);
    cmd.arg("/S");
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        cmd.creation_flags(CREATE_NO_WINDOW);
        cmd.raw_arg(format!(" /D={}", install_dir.display()));
    }
    cmd.stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    let run_res = cmd.status();
    let mut install_ok = false;
    match &run_res {
        Ok(st) => {
            log_update(&format!("安装包退出码：{:?}", st.code()));
            install_ok = st.success();
        }
        Err(e) => log_update(&format!("运行安装包失败：{e}")),
    }
    // 4) 校验新版本 exe 已就位
    let new_exe = install_dir.join(&exe_name);
    if !install_ok || !new_exe.is_file() {
        log_update("安装未成功或新 exe 不存在，开始回滚");
        if backed_up {
            remove_dir_retry(&install_dir, 10);
            let mut restored = false;
            for _ in 0..30 {
                if fs::rename(&old_dir, &install_dir).is_ok() {
                    restored = true;
                    break;
                }
                std::thread::sleep(Duration::from_millis(300));
            }
            log_update(&format!("回滚恢复旧版本：restored={restored}"));
        }
        return fail_and_relaunch(&install_dir, &exe_name, "静默安装校验失败，已回滚");
    }
    log_update(&format!("安装成功：{} 已就位", new_exe.display()));
    // 5) 清理备份 + 启动新版本
    remove_dir_retry(&old_dir, 20);
    if launch_quiet(&new_exe) {
        log_update(&format!("已启动新版本 v{version}"));
    }
    0
}

// ============================================================ 单元测试

#[cfg(test)]
mod tests {
    use super::*;
    use ed25519_dalek::{Signer, SigningKey};

    fn test_key() -> (SigningKey, String) {
        let sk = SigningKey::from_bytes(&[7u8; 32]);
        let pub_hex = hex_encode(sk.verifying_key().as_bytes());
        (sk, pub_hex)
    }

    #[test]
    fn version_compare_rules() {
        assert!(is_newer("3.0.1", "3.0.0"));
        assert!(is_newer("v3.1.0", "3.0.9"));
        assert!(is_newer("4.0.0", "3.9.9"));
        assert!(!is_newer("3.0.0", "3.0.0"));
        assert!(!is_newer("2.9.9", "3.0.0"));
        assert!(!is_newer("", "3.0.0"));
        assert_eq!(parse_version("v3.0.1-beta"), Some((3, 0, 1)));
    }

    #[test]
    fn sums_parser() {
        let h = "a".repeat(64);
        let sums = format!("{h}  a.exe\n{} *b.exe\nbad line\n", "b".repeat(64));
        let m = parse_sums(&sums);
        assert_eq!(m.get("a.exe").map(|s| s.as_str()), Some(h.as_str()));
        assert!(m.contains_key("b.exe"));
        assert_eq!(m.len(), 2);
    }

    #[test]
    fn signature_roundtrip_and_tamper_rejection() {
        let (sk, pub_hex) = test_key();
        let sums = format!("{}  a.exe\n", "ab".repeat(32));
        let version = "3.0.1";
        let msg = format!("app release {version}\n{sums}");
        let sig = sk.sign(msg.as_bytes());
        let sig_b64 = base64::engine::general_purpose::STANDARD.encode(sig.to_bytes());
        assert!(verify_release_signature(&pub_hex, version, &sums, &sig_b64).is_ok());
        assert!(verify_release_signature(&pub_hex, "3.0.2", &sums, &sig_b64).is_err());
        assert!(verify_release_signature(&pub_hex, version, &sums.replace("ab", "ac"), &sig_b64).is_err());
        assert!(verify_release_signature(&pub_hex, version, &sums, "not-base64").is_err());
        assert!(verify_release_signature(UPDATE_PUBLIC_KEY_HEX, version, &sums, &sig_b64).is_err());
    }

    #[test]
    fn feed_parsing_verifies_signature_and_hashes() {
        let (sk, pub_hex) = test_key();
        let hash = "ab".repeat(32);
        let sums = format!("{hash}  app.exe\n");
        let version = "3.0.1";
        let msg = format!("app release {version}\n{sums}");
        let sig_b64 = base64::engine::general_purpose::STANDARD.encode(sk.sign(msg.as_bytes()).to_bytes());
        let feed = json!({
            "version": version,
            "notes": "test",
            "assets": {"app.exe": {"url": "files/app.exe", "size": 3, "sha256": hash}},
            "signed": {"sums": sums, "sig": sig_b64}
        });
        let p = parse_signed_feed("https://example.test/update/latest.json", &feed, &pub_hex).unwrap();
        assert_eq!(p.info.version, "3.0.1");
        assert_eq!(p.info.filename, "app.exe");
        assert_eq!(p.url, "https://example.test/update/files/app.exe");
        assert_eq!(p.info.sha256, hash);
        assert!(!p.api_asset);
        // 篡改资产哈希
        let mut bad = feed.clone();
        bad["assets"]["app.exe"]["sha256"] = json!("cd".repeat(32));
        assert!(parse_signed_feed("https://e.test/latest.json", &bad, &pub_hex).is_err());
        // 缺失签名
        let mut bad2 = feed.clone();
        bad2.as_object_mut().unwrap().remove("signed");
        assert!(parse_signed_feed("https://e.test/latest.json", &bad2, &pub_hex).is_err());
        // 签名不覆盖安装包
        let mut bad3 = feed.clone();
        bad3["signed"]["sums"] = json!(format!("{hash}  other.exe\n"));
        let msg3 = format!("app release {version}\n{hash}  other.exe\n");
        bad3["signed"]["sig"] = json!(base64::engine::general_purpose::STANDARD.encode(sk.sign(msg3.as_bytes()).to_bytes()));
        assert!(parse_signed_feed("https://e.test/latest.json", &bad3, &pub_hex).is_err());
    }

    // ---------------- 本地一次性 HTTP mock（不访问外网、不新增依赖） ----------------

    use std::net::{TcpListener, TcpStream};
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::thread::JoinHandle;

    #[derive(Clone, Debug)]
    struct RecordedReq {
        path: String,
        headers: HashMap<String, String>,
    }

    impl RecordedReq {
        fn header(&self, name: &str) -> Option<&str> {
            self.headers.get(&name.to_ascii_lowercase()).map(|s| s.as_str())
        }
    }

    struct MockResp {
        status: u16,
        headers: Vec<(String, String)>,
        body: Vec<u8>,
    }

    impl MockResp {
        fn json(status: u16, v: &Value) -> Self {
            Self {
                status,
                headers: vec![("Content-Type".into(), "application/json".into())],
                body: serde_json::to_vec(v).unwrap(),
            }
        }
        fn with_header(mut self, k: &str, v: &str) -> Self {
            self.headers.push((k.to_string(), v.to_string()));
            self
        }
    }

    struct MockServer {
        base_url: String,
        requests: Arc<Mutex<Vec<RecordedReq>>>,
        stop: Arc<AtomicBool>,
        handle: Option<JoinHandle<()>>,
    }

    impl MockServer {
        fn start<F>(handler: F) -> Self
        where
            F: Fn(&RecordedReq) -> MockResp + Send + Sync + 'static,
        {
            let listener = TcpListener::bind("127.0.0.1:0").unwrap();
            let addr = listener.local_addr().unwrap();
            listener.set_nonblocking(true).unwrap();
            let requests: Arc<Mutex<Vec<RecordedReq>>> = Arc::new(Mutex::new(Vec::new()));
            let reqs_clone = requests.clone();
            let stop = Arc::new(AtomicBool::new(false));
            let stop_clone = stop.clone();
            let handler = Arc::new(handler);
            let handle = std::thread::spawn(move || {
                while !stop_clone.load(Ordering::SeqCst) {
                    match listener.accept() {
                        Ok((stream, _)) => {
                            handle_conn(stream, &reqs_clone, &*handler);
                        }
                        Err(ref e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                            std::thread::sleep(Duration::from_millis(5));
                        }
                        Err(_) => std::thread::sleep(Duration::from_millis(5)),
                    }
                }
            });
            Self {
                base_url: format!("http://{addr}"),
                requests,
                stop,
                handle: Some(handle),
            }
        }
        fn recorded(&self) -> Vec<RecordedReq> {
            self.requests.lock().unwrap().clone()
        }
    }

    impl Drop for MockServer {
        fn drop(&mut self) {
            self.stop.store(true, Ordering::SeqCst);
            if let Some(h) = self.handle.take() {
                let _ = h.join();
            }
        }
    }

    fn handle_conn<F: Fn(&RecordedReq) -> MockResp>(
        mut stream: TcpStream,
        reqs: &Arc<Mutex<Vec<RecordedReq>>>,
        handler: &F,
    ) {
        let _ = stream.set_nonblocking(false);
        let _ = stream.set_read_timeout(Some(Duration::from_secs(5)));
        let mut buf = Vec::new();
        let mut chunk = [0u8; 1024];
        while !buf.windows(4).any(|w| w == b"\r\n\r\n") {
            match stream.read(&mut chunk) {
                Ok(0) | Err(_) => return,
                Ok(n) => buf.extend_from_slice(&chunk[..n]),
            }
        }
        let head = String::from_utf8_lossy(&buf).to_string();
        let mut lines = head.split("\r\n");
        let first = lines.next().unwrap_or("");
        let path = first.split_whitespace().nth(1).unwrap_or("").to_string();
        let mut headers = HashMap::new();
        for line in lines {
            if line.is_empty() {
                break;
            }
            if let Some((k, v)) = line.split_once(':') {
                headers.insert(k.trim().to_ascii_lowercase(), v.trim().to_string());
            }
        }
        let req = RecordedReq { path, headers };
        let resp = handler(&req);
        reqs.lock().unwrap().push(req);
        let reason = match resp.status {
            200 => "OK",
            302 => "Found",
            401 => "Unauthorized",
            403 => "Forbidden",
            404 => "Not Found",
            500 => "Internal Server Error",
            502 => "Bad Gateway",
            _ => "Status",
        };
        let mut out = format!(
            "HTTP/1.1 {} {}\r\nContent-Length: {}\r\nConnection: close\r\n",
            resp.status,
            reason,
            resp.body.len()
        );
        for (k, v) in &resp.headers {
            out.push_str(&format!("{k}: {v}\r\n"));
        }
        out.push_str("\r\n");
        if stream.write_all(out.as_bytes()).is_err() {
            return;
        }
        let _ = stream.write_all(&resp.body);
        let _ = stream.flush();
    }

    fn runtime() -> tokio::runtime::Runtime {
        tokio::runtime::Builder::new_multi_thread()
            .enable_all()
            .build()
            .unwrap()
    }

    fn sha256_hex(bytes: &[u8]) -> String {
        hex_encode(&Sha256::digest(bytes))
    }

    struct Fixture {
        pkg_name: String,
        payload: Vec<u8>,
        pkg_sha: String,
        feed_text: String,
        pub_hex: String,
    }

    fn make_fixture(version: &str) -> Fixture {
        let (sk, pub_hex) = test_key();
        let pkg_name = format!("verifytool_{version}_x64-setup.exe");
        // 以 MZ 头开头的假安装包字节，足以验证 SHA-256 与字节一致性
        let payload = format!("MZ-fake-installer-{version}").into_bytes();
        let pkg_sha = sha256_hex(&payload);
        let sums = format!("{pkg_sha}  {pkg_name}\n");
        let msg = format!("app release {version}\n{sums}");
        let sig_b64 =
            base64::engine::general_purpose::STANDARD.encode(sk.sign(msg.as_bytes()).to_bytes());
        let feed = json!({
            "version": version,
            "notes": "mock release",
            "assets": {pkg_name.clone(): {"url": "https://github.com/LXH-coding/verifytool-v3/releases/download/v9.9.9/verifytool_9.9.9_x64-setup.exe", "size": payload.len(), "sha256": pkg_sha}},
            "signed": {"sums": sums, "sig": sig_b64}
        });
        Fixture {
            pkg_name,
            payload,
            pkg_sha,
            feed_text: serde_json::to_string(&feed).unwrap(),
            pub_hex,
        }
    }

    fn github_release_json(base: &str, version: &str, pkg_name: &str) -> Value {
        json!({
            "tag_name": format!("v{version}"),
            "body": "mock notes",
            "html_url": format!("{base}/releases/tag/v{version}"),
            "assets": [
                {
                    "name": "latest.json",
                    "url": format!("{base}/api-asset/latest.json"),
                    "browser_download_url": format!("{base}/dl/latest.json"),
                    "size": 100
                },
                {
                    "name": pkg_name,
                    "url": format!("{base}/api-asset/pkg.exe"),
                    "browser_download_url": format!("{base}/dl/pkg.exe"),
                    "size": 64
                }
            ]
        })
    }

    #[test]
    fn build_config_defaults_and_overrides() {
        let c = build_config(&json!({}), &json!({}), &[]);
        assert_eq!(c.repo_owner, "LXH-coding");
        assert_eq!(c.repo_name, "verifytool-v3");
        assert_eq!(c.token, "");
        assert_eq!(c.feed_url, "");
        assert_eq!(c.api_base, DEFAULT_API_BASE);

        // 空字符串字段同样回落默认仓库
        let c2 = build_config(
            &json!({"repo_owner": "", "repo_name": "  "}),
            &json!({}),
            &[],
        );
        assert_eq!(c2.repo_owner, "LXH-coding");
        assert_eq!(c2.repo_name, "verifytool-v3");

        // defaults < 设置覆盖 < 环境变量覆盖
        let c3 = build_config(
            &json!({"repo_owner": "do", "repo_name": "dn", "token": "from-file-token"}),
            &json!({"update": {"repo_owner": "so", "feed_url": "http://127.0.0.1:9/feed.json"}}),
            &[
                ("VERIFYTOOL_UPDATE_REPO", "eo/en"),
                ("VERIFYTOOL_UPDATE_API_BASE", "http://127.0.0.1:1234/"),
            ],
        );
        assert_eq!(c3.repo_owner, "eo");
        assert_eq!(c3.repo_name, "en");
        assert_eq!(c3.feed_url, "http://127.0.0.1:9/feed.json");
        assert_eq!(c3.api_base, "http://127.0.0.1:1234");
        assert_eq!(c3.token, "from-file-token");

        let c4 = build_config(
            &json!({"repo_owner": "o", "repo_name": "n"}),
            &json!({}),
            &[("VERIFYTOOL_UPDATE_TOKEN", "env-token")],
        );
        assert_eq!(c4.token, "env-token");
        assert_eq!(c4.repo_owner, "o");
    }

    #[test]
    fn anonymous_fetch_pending_and_download_use_api_assets() {
        let fx = make_fixture("9.9.9");
        let fx_feed = fx.feed_text.clone();
        let fx_pkg = fx.pkg_name.clone();
        let fx_bytes = fx.payload.clone();
        let server = MockServer::start(move |req| match req.path.as_str() {
            "/repos/LXH-coding/verifytool-v3/releases/latest" => {
                let base = format!("http://{}", req.header("host").unwrap_or(""));
                MockResp::json(200, &github_release_json(&base, "9.9.9", &fx_pkg))
            }
            "/api-asset/latest.json" => MockResp {
                status: 200,
                headers: vec![("Content-Type".into(), "application/json".into())],
                body: fx_feed.clone().into_bytes(),
            },
            "/api-asset/pkg.exe" => MockResp {
                status: 200,
                headers: vec![],
                body: fx_bytes.clone(),
            },
            _ => MockResp::json(404, &json!({"message": "not found"})),
        });
        let cfg = UpdateConfig {
            api_base: server.base_url.clone(),
            ..Default::default()
        };
        runtime().block_on(async {
            let pending = fetch_pending_with_pubkey(&cfg, &fx.pub_hex).await.unwrap();
            assert_eq!(pending.info.version, "9.9.9");
            assert!(pending.api_asset);
            assert_eq!(pending.url, format!("{}/api-asset/pkg.exe", server.base_url));
            assert_eq!(
                pending.fallback_url.as_deref(),
                Some(format!("{}/dl/pkg.exe", server.base_url).as_str())
            );
            assert_eq!(pending.info.sha256, fx.pkg_sha);

            let arc = Arc::new(Mutex::new(UpdateStateInner::default()));
            let dest = std::env::temp_dir().join(format!(
                "verifytool-test-anon-{}-{}.exe",
                std::process::id(),
                now_secs()
            ));
            let _ = fs::remove_file(&dest);
            download_to_path(None, &cfg, &pending, &dest, &arc)
                .await
                .unwrap();
            assert_eq!(fs::read(&dest).unwrap(), fx.payload);
            assert!(!dest.with_extension("exe.part").exists());
            let _ = fs::remove_file(&dest);
        });
        let recorded = server.recorded();
        assert!(!recorded.is_empty());
        for r in &recorded {
            assert!(r.header("authorization").is_none(), "匿名模式不应发送 Authorization");
        }
        let latest_req = recorded
            .iter()
            .find(|r| r.path == "/api-asset/latest.json")
            .expect("应请求 latest.json API 资产地址");
        assert_eq!(latest_req.header("accept"), Some("application/octet-stream"));
        let pkg_req = recorded
            .iter()
            .find(|r| r.path == "/api-asset/pkg.exe")
            .expect("应默认走安装包 API 资产地址下载");
        assert_eq!(pkg_req.header("accept"), Some("application/octet-stream"));
    }

    #[test]
    fn token_401_retries_anonymously_and_succeeds() {
        let fx = make_fixture("9.9.9");
        let fx_feed = fx.feed_text.clone();
        let fx_pkg = fx.pkg_name.clone();
        let fx_bytes = fx.payload.clone();
        let dummy_token = "dummy-expired-token-for-test";
        let server = MockServer::start(move |req| {
            if req.header("authorization").is_some() {
                return MockResp::json(401, &json!({"message": "Bad credentials"}));
            }
            match req.path.as_str() {
                "/repos/LXH-coding/verifytool-v3/releases/latest" => {
                    let base = format!("http://{}", req.header("host").unwrap_or(""));
                    MockResp::json(200, &github_release_json(&base, "9.9.9", &fx_pkg))
                }
                "/api-asset/latest.json" => MockResp {
                    status: 200,
                    headers: vec![("Content-Type".into(), "application/json".into())],
                    body: fx_feed.clone().into_bytes(),
                },
                "/api-asset/pkg.exe" => MockResp {
                    status: 200,
                    headers: vec![],
                    body: fx_bytes.clone(),
                },
                _ => MockResp::json(404, &json!({})),
            }
        });
        let cfg = UpdateConfig {
            api_base: server.base_url.clone(),
            token: dummy_token.to_string(),
            ..Default::default()
        };
        runtime().block_on(async {
            let pending = fetch_pending_with_pubkey(&cfg, &fx.pub_hex).await.unwrap();
            assert_eq!(pending.info.version, "9.9.9");
            let arc = Arc::new(Mutex::new(UpdateStateInner::default()));
            let dest = std::env::temp_dir().join(format!(
                "verifytool-test-401-{}-{}.exe",
                std::process::id(),
                now_secs()
            ));
            let _ = fs::remove_file(&dest);
            download_to_path(None, &cfg, &pending, &dest, &arc)
                .await
                .unwrap();
            assert_eq!(fs::read(&dest).unwrap(), fx.payload);
            assert!(!dest.with_extension("exe.part").exists());
            let _ = fs::remove_file(&dest);
        });
        for path in [
            "/repos/LXH-coding/verifytool-v3/releases/latest",
            "/api-asset/latest.json",
            "/api-asset/pkg.exe",
        ] {
            let reqs: Vec<_> = server
                .recorded()
                .into_iter()
                .filter(|r| r.path == path)
                .collect();
            assert_eq!(reqs.len(), 2, "{path} 应先带 token 一次、去 token 匿名重试一次");
            assert_eq!(
                reqs[0].header("authorization"),
                Some(format!("Bearer {dummy_token}").as_str())
            );
            assert!(reqs[1].header("authorization").is_none());
        }
    }

    #[test]
    fn token_401_and_anonymous_retry_also_401_returns_unauthorized() {
        let dummy_token = "dummy-expired-token-for-test";
        let server = MockServer::start(|_req| {
            MockResp::json(401, &json!({"message": "Bad credentials"}))
        });
        let cfg = UpdateConfig {
            api_base: server.base_url.clone(),
            token: dummy_token.to_string(),
            ..Default::default()
        };
        let err = runtime()
            .block_on(fetch_pending_with_pubkey(&cfg, "00"))
            .unwrap_err();
        assert!(err.contains("未授权") && err.contains("401"), "错误文案：{err}");
        assert!(!err.contains("私有"), "不应再出现私有仓库误导措辞：{err}");
        assert!(!err.contains(dummy_token), "错误信息不得泄露 token");
        let reqs = server.recorded();
        assert_eq!(reqs.len(), 2);
        assert!(reqs[0].header("authorization").is_some());
        assert!(reqs[1].header("authorization").is_none());
    }

    #[test]
    fn anonymous_rate_limit_message_and_latest_browser_fallback() {
        // 1) releases/latest 匿名限流 → 文案提示频率，不误报 token 权限
        let server = MockServer::start(|_req| {
            MockResp::json(403, &json!({"message": "API rate limit exceeded for 1.2.3.4"}))
                .with_header("x-ratelimit-remaining", "0")
        });
        let cfg = UpdateConfig {
            api_base: server.base_url.clone(),
            ..Default::default()
        };
        let err = runtime()
            .block_on(fetch_pending_with_pubkey(&cfg, "00"))
            .unwrap_err();
        assert!(err.contains("频率已达上限"), "错误文案：{err}");
        assert!(!err.contains("未授权") && !err.contains("Token") && !err.contains("私有"));

        // 2) latest.json API 限流（仅响应体含 rate limit）→ 回退 browser_download_url 成功
        let fx = make_fixture("9.9.9");
        let fx_feed = fx.feed_text.clone();
        let fx_pkg = fx.pkg_name.clone();
        let server = MockServer::start(move |req| match req.path.as_str() {
            "/repos/LXH-coding/verifytool-v3/releases/latest" => {
                let base = format!("http://{}", req.header("host").unwrap_or(""));
                MockResp::json(200, &github_release_json(&base, "9.9.9", &fx_pkg))
            }
            "/api-asset/latest.json" => MockResp::json(
                403,
                &json!({"message": "API rate limit exceeded for 1.2.3.4"}),
            ),
            "/dl/latest.json" => MockResp {
                status: 200,
                headers: vec![],
                body: fx_feed.clone().into_bytes(),
            },
            _ => MockResp::json(404, &json!({})),
        });
        let cfg = UpdateConfig {
            api_base: server.base_url.clone(),
            ..Default::default()
        };
        let pending = runtime()
            .block_on(fetch_pending_with_pubkey(&cfg, &fx.pub_hex))
            .unwrap();
        assert_eq!(pending.info.version, "9.9.9");
        let dl_req = server
            .recorded()
            .into_iter()
            .find(|r| r.path == "/dl/latest.json")
            .expect("限流后应回退 browser_download_url");
        assert_ne!(dl_req.header("accept"), Some("application/octet-stream"));
        assert!(dl_req.header("authorization").is_none());
    }

    #[test]
    fn installer_download_fallback_and_part_cleanup() {
        let payload = b"MZ-fallback-installer".to_vec();
        let sha = sha256_hex(&payload);
        let pkg_url = "/api-asset/pkg.exe".to_string();
        let fb_path = "/dl/pkg.exe".to_string();

        // 1) 主 API 地址 403 限流 → 回退直链（不带 token、不带 octet-stream）成功，无 .part 残留
        let srv1 = MockServer::start(|req| match req.path.as_str() {
            "/api-asset/pkg.exe" => {
                MockResp::json(403, &json!({"message": "API rate limit exceeded"}))
                    .with_header("x-ratelimit-remaining", "0")
            }
            "/dl/pkg.exe" => MockResp {
                status: 200,
                headers: vec![],
                body: b"MZ-fallback-installer".to_vec(),
            },
            _ => MockResp::json(404, &json!({})),
        });
        let pending = PendingUpdate {
            info: ReleaseInfo {
                version: "9.9.9".into(),
                filename: "pkg.exe".into(),
                sha256: sha.clone(),
                html_url: format!("{}/releases/tag/v9.9.9", srv1.base_url),
                ..Default::default()
            },
            url: format!("{}{}", srv1.base_url, pkg_url),
            api_asset: true,
            fallback_url: Some(format!("{}{}", srv1.base_url, fb_path)),
        };
        let cfg = UpdateConfig {
            token: "dummy-should-not-go-to-fallback".into(),
            ..Default::default()
        };
        let arc = Arc::new(Mutex::new(UpdateStateInner::default()));
        let dest = std::env::temp_dir().join(format!(
            "verifytool-test-fallback-{}-{}.exe",
            std::process::id(),
            now_secs()
        ));
        let _ = fs::remove_file(&dest);
        runtime()
            .block_on(download_to_path(None, &cfg, &pending, &dest, &arc))
            .unwrap();
        assert_eq!(fs::read(&dest).unwrap(), payload);
        assert!(!dest.with_extension("exe.part").exists());
        let fb_req = srv1
            .recorded()
            .into_iter()
            .find(|r| r.path == "/dl/pkg.exe")
            .expect("应请求回退直链");
        assert!(fb_req.header("authorization").is_none());
        assert_ne!(fb_req.header("accept"), Some("application/octet-stream"));
        let _ = fs::remove_file(&dest);

        // 2) 两条路径都失败 → 报错带 html_url 手动下载提示，不残留 .part
        let srv2 = MockServer::start(|req| match req.path.as_str() {
            "/api-asset/pkg.exe" => MockResp::json(502, &json!({"message": "bad gateway"})),
            "/dl/pkg.exe" => MockResp::json(404, &json!({"message": "not found"})),
            _ => MockResp::json(404, &json!({})),
        });
        let mut p2 = pending.clone();
        p2.url = format!("{}/api-asset/pkg.exe", srv2.base_url);
        p2.fallback_url = Some(format!("{}/dl/pkg.exe", srv2.base_url));
        p2.info.html_url = format!("{}/releases/tag/v9.9.9", srv2.base_url);
        let dest2 = std::env::temp_dir().join(format!(
            "verifytool-test-fallback-fail-{}-{}.exe",
            std::process::id(),
            now_secs()
        ));
        let _ = fs::remove_file(&dest2);
        let err = runtime()
            .block_on(download_to_path(
                None,
                &UpdateConfig::default(),
                &p2,
                &dest2,
                &arc,
            ))
            .unwrap_err();
        assert!(err.contains(&p2.info.html_url), "错误应附手动下载 html_url：{err}");
        assert!(!dest2.exists() && !dest2.with_extension("exe.part").exists());

        // 3) 主路径内容 SHA-256 不符 → 直接拒绝（不盲目回退下载同哈希的不可信内容），删除 .part
        let srv3 = MockServer::start(move |req| match req.path.as_str() {
            "/api-asset/pkg.exe" => MockResp {
                status: 200,
                headers: vec![],
                body: b"MZ-corrupted".to_vec(),
            },
            "/dl/pkg.exe" => MockResp {
                status: 200,
                headers: vec![],
                body: payload.clone(),
            },
            _ => MockResp::json(404, &json!({})),
        });
        let mut p3 = pending.clone();
        p3.url = format!("{}/api-asset/pkg.exe", srv3.base_url);
        p3.fallback_url = Some(format!("{}/dl/pkg.exe", srv3.base_url));
        let dest3 = std::env::temp_dir().join(format!(
            "verifytool-test-badhash-{}-{}.exe",
            std::process::id(),
            now_secs()
        ));
        let _ = fs::remove_file(&dest3);
        let err = runtime()
            .block_on(download_to_path(
                None,
                &UpdateConfig::default(),
                &p3,
                &dest3,
                &arc,
            ))
            .unwrap_err();
        assert!(err.contains("SHA-256"), "哈希不符必须明确拒绝：{err}");
        assert!(!dest3.exists() && !dest3.with_extension("exe.part").exists());
        assert!(!srv3.recorded().iter().any(|r| r.path == "/dl/pkg.exe"));
    }
}
