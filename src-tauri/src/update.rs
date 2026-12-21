//! 自动更新（v3）：私有 GitHub Releases / 静态签名 Feed + ed25519 验签 + SHA-256 + NSIS 静默覆盖 + 回滚。
//!
//! - 更新源：内置 `update_defaults.json`（gitignore：repo_owner/repo_name/只读 token/可选 feed_url），
//!   支持环境变量 `VERIFYTOOL_UPDATE_REPO / TOKEN / FEED / API_BASE` 覆盖（测试用）；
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

// ============================================================ 配置

#[derive(Clone, Debug, Default)]
pub struct UpdateConfig {
    pub repo_owner: String,
    pub repo_name: String,
    pub token: String,
    pub feed_url: String,
    pub api_base: String,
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
    // 设置页只允许覆盖非敏感项（仓库名 / 静态 feed 地址）
    if let Some(u) = crate::settings::load(app).get("update") {
        for key in ["repo_owner", "repo_name", "feed_url"] {
            if let Some(val) = u.get(key).and_then(|x| x.as_str()) {
                if !val.is_empty() {
                    v[key] = json!(val);
                }
            }
        }
    }
    if let Ok(s) = std::env::var("VERIFYTOOL_UPDATE_REPO") {
        if let Some((owner, name)) = s.split_once('/') {
            v["repo_owner"] = json!(owner);
            v["repo_name"] = json!(name);
        }
    }
    if let Ok(s) = std::env::var("VERIFYTOOL_UPDATE_TOKEN") {
        if !s.is_empty() {
            v["token"] = json!(s);
        }
    }
    if let Ok(s) = std::env::var("VERIFYTOOL_UPDATE_FEED") {
        if !s.is_empty() {
            v["feed_url"] = json!(s);
        }
    }
    if let Ok(s) = std::env::var("VERIFYTOOL_UPDATE_API_BASE") {
        if !s.is_empty() {
            v["api_base"] = json!(s);
        }
    }
    let api_base = v["api_base"]
        .as_str()
        .filter(|s| !s.is_empty())
        .unwrap_or(DEFAULT_API_BASE)
        .trim_end_matches('/')
        .to_string();
    UpdateConfig {
        repo_owner: v["repo_owner"].as_str().unwrap_or("").to_string(),
        repo_name: v["repo_name"].as_str().unwrap_or("").to_string(),
        token: v["token"].as_str().unwrap_or("").to_string(),
        feed_url: v["feed_url"].as_str().unwrap_or("").to_string(),
        api_base,
    }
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

async fn gh_get(
    client: &reqwest::Client,
    url: &str,
    token: &str,
    accept: &str,
) -> Result<String, String> {
    let mut req = client
        .get(url)
        .header("User-Agent", "verifytool-v3")
        .header("Accept", accept)
        .header("X-GitHub-Api-Version", "2022-11-28");
    if !token.is_empty() {
        req = req.bearer_auth(token);
    }
    let resp = req
        .send()
        .await
        .map_err(|e| mask_token(&format!("检查更新失败：无法连接更新源（{e}）"), token))?;
    let status = resp.status();
    let text = resp.text().await.unwrap_or_default();
    if !status.is_success() {
        let code = status.as_u16();
        let detail = mask_token(&snippet(&text, 160), token);
        if code == 404 {
            return Err("检查更新失败：未找到发布版本（仓库无 Release 或更新 Token 无权访问）".into());
        }
        if code == 401 || code == 403 {
            return Err(format!(
                "检查更新失败：访问私有仓库被拒绝（HTTP {code}，请检查内置更新 Token 权限）"
            ));
        }
        return Err(format!("检查更新失败：更新源返回 HTTP {code}（{detail}）"));
    }
    Ok(text)
}

async fn fetch_pending(cfg: &UpdateConfig) -> Result<PendingUpdate, String> {
    // 1) 静态 Feed（本地签名测试源 / 自建镜像）
    if !cfg.feed_url.trim().is_empty() {
        let client = http_client(20)?;
        let mut req = client
            .get(cfg.feed_url.trim())
            .header("User-Agent", "verifytool-v3")
            .header("Accept", "application/json");
        if !cfg.token.is_empty() {
            req = req.bearer_auth(&cfg.token);
        }
        let resp = req
            .send()
            .await
            .map_err(|e| mask_token(&format!("检查更新失败：无法连接更新源（{e}）"), &cfg.token))?;
        let status = resp.status();
        let text = resp.text().await.unwrap_or_default();
        if !status.is_success() {
            return Err(format!(
                "检查更新失败：更新源返回 HTTP {}（{}）",
                status.as_u16(),
                mask_token(&snippet(&text, 120), &cfg.token)
            ));
        }
        let feed: Value = serde_json::from_str(&text)
            .map_err(|e| format!("检查更新失败：更新清单不是有效 JSON（{e}）"))?;
        let mut pending = parse_signed_feed(cfg.feed_url.trim(), &feed, UPDATE_PUBLIC_KEY_HEX)?;
        pending.info.source = "feed".into();
        return Ok(pending);
    }
    // 2) 私有 GitHub 仓库 Releases
    if cfg.repo_owner.is_empty() || cfg.repo_name.is_empty() {
        return Err("未配置更新仓库（update_defaults.json 缺少 repo_owner / repo_name）".into());
    }
    let client = http_client(25)?;
    let release_url = format!(
        "{}/repos/{}/{}/releases/latest",
        cfg.api_base, cfg.repo_owner, cfg.repo_name
    );
    let text = gh_get(&client, &release_url, &cfg.token, "application/vnd.github+json").await?;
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
    if latest_api_url.is_empty() {
        return Err("发布缺少 latest.json 下载地址，已拒绝更新".into());
    }
    let feed_text = gh_get(
        &client,
        latest_api_url,
        &cfg.token,
        "application/octet-stream",
    )
    .await?;
    let feed: Value = serde_json::from_str(&feed_text)
        .map_err(|e| format!("更新清单 latest.json 不是有效 JSON（{e}）"))?;
    let mut pending = parse_signed_feed(&release_url, &feed, UPDATE_PUBLIC_KEY_HEX)?;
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
    if let Some(u) = asset.get("url").and_then(|x| x.as_str()) {
        pending.url = u.to_string();
        pending.api_asset = true;
    }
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

async fn download_to_temp(
    app: &AppHandle,
    cfg: &UpdateConfig,
    pending: &PendingUpdate,
    arc: &Arc<Mutex<UpdateStateInner>>,
) -> Result<PathBuf, String> {
    let client = http_client(600)?;
    let mut req = client
        .get(&pending.url)
        .header("User-Agent", "verifytool-v3");
    if pending.api_asset {
        req = req.header("Accept", "application/octet-stream");
    }
    if !cfg.token.is_empty() {
        req = req.bearer_auth(&cfg.token);
    }
    let resp = req
        .send()
        .await
        .map_err(|e| mask_token(&format!("下载安装包失败：{e}"), &cfg.token))?;
    let status = resp.status();
    if !status.is_success() {
        return Err(format!("下载安装包失败：更新源返回 HTTP {}", status.as_u16()));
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
        return Err(format!("安装包大小异常（{total} 字节），已拒绝下载"));
    }
    let dir = std::env::temp_dir()
        .join("verifytool-update")
        .join(sanitize_filename(&pending.info.version));
    fs::create_dir_all(&dir).map_err(|e| format!("创建临时目录失败：{e}"))?;
    let path = dir.join(sanitize_filename(&pending.info.filename));
    let tmp_path = path.with_extension("exe.part");
    let _ = fs::remove_file(&tmp_path);
    let mut file = File::create(&tmp_path).map_err(|e| format!("创建临时文件失败：{e}"))?;
    let mut hasher = Sha256::new();
    let mut downloaded: u64 = 0;
    let mut last_emit = Instant::now() - Duration::from_secs(1);
    let mut stream = resp.bytes_stream();
    while let Some(chunk) = stream.next().await {
        let chunk = match chunk {
            Ok(c) => c,
            Err(e) => {
                let _ = fs::remove_file(&tmp_path);
                return Err(format!("下载中断：{e}"));
            }
        };
        downloaded += chunk.len() as u64;
        if downloaded > MAX_INSTALLER_BYTES {
            let _ = fs::remove_file(&tmp_path);
            return Err("安装包超过大小上限，已终止下载".into());
        }
        hasher.update(&chunk);
        if let Err(e) = file.write_all(&chunk) {
            let _ = fs::remove_file(&tmp_path);
            return Err(format!("写入临时文件失败：{e}"));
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
            let _ = app.emit(
                "update-progress",
                json!({"status": "downloading", "downloaded": downloaded, "total": total, "percent": pct}),
            );
            last_emit = Instant::now();
        }
    }
    let _ = file.flush();
    drop(file);
    let digest = hex_encode(&hasher.finalize());
    if !digest.eq_ignore_ascii_case(&pending.info.sha256) {
        let _ = fs::remove_file(&tmp_path);
        return Err("安装包 SHA-256 与签名清单不一致，已删除下载文件并拒绝安装".into());
    }
    if fs::rename(&tmp_path, &path).is_err() {
        let _ = fs::copy(&tmp_path, &path);
        let _ = fs::remove_file(&tmp_path);
        if !path.is_file() {
            return Err("保存安装包失败".into());
        }
    }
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
}
