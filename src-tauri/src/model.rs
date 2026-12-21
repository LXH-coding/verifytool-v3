//! 双模型 API 客户端（OpenAI 兼容 Chat Completions）：MinerU 文档解析 + Qwen 视觉助手。
//!
//! 配置优先级：内置 model_defaults.json（随安装包分发，gitignore）→ 设置页覆盖 → 环境变量。
//! API Key 只存在后端，不返回给前端原文（仅掩码）；日志不输出 Key。
//! target=mineru 使用 mineru_model / mineru_timeout_seconds / max_completion_tokens
//! （服务端 400 不支持时自动回退 max_tokens）；target=agent 使用 agent_model / max_tokens。

use serde_json::{json, Map, Value};
use std::fs;
use std::path::PathBuf;
use std::time::{Duration, Instant};
use tauri::{AppHandle, Manager};

#[derive(Clone, Debug)]
pub struct ModelConfig {
    pub base_url: String,
    pub api_key: String,
    pub mineru_model: String,
    pub agent_model: String,
    pub timeout_seconds: u64,
    pub mineru_timeout_seconds: u64,
    pub max_tokens: u64,
    pub mineru_max_tokens: u64,
}

fn candidate_paths(app: &AppHandle) -> Vec<PathBuf> {
    let mut out = vec![];
    // 开发态：src-tauri/resources/model_defaults.json
    out.push(
        PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("resources")
            .join("model_defaults.json"),
    );
    // 打包态资源目录
    if let Ok(res) = app.path().resource_dir() {
        out.push(res.join("resources").join("model_defaults.json"));
        out.push(res.join("model_defaults.json"));
    }
    if let Some(d) = crate::settings::exe_dir() {
        out.push(d.join("resources").join("model_defaults.json"));
        out.push(d.join("model_defaults.json"));
    }
    out
}

pub fn load(app: &AppHandle) -> ModelConfig {
    let mut v = json!({});
    for p in candidate_paths(app) {
        if let Ok(text) = fs::read_to_string(&p) {
            if let Ok(j) = serde_json::from_str::<Value>(&text) {
                v = j;
                break;
            }
        }
    }
    // 设置页覆盖（仅非空字段）
    let s = crate::settings::load(app);
    if let Some(m) = s.get("model") {
        for key in ["base_url", "model", "agent_model", "mineru_model", "api_key"] {
            if let Some(val) = m.get(key).and_then(|x| x.as_str()) {
                if !val.is_empty() {
                    v[key] = json!(val);
                }
            }
        }
    }
    // 环境变量覆盖（测试/调试）
    for (env, key) in [
        ("VERIFYTOOL_MODEL_BASE_URL", "base_url"),
        ("VERIFYTOOL_MODEL_API_KEY", "api_key"),
        ("VERIFYTOOL_MODEL_NAME", "agent_model"),
        ("VERIFYTOOL_MINERU_MODEL", "mineru_model"),
    ] {
        if let Ok(val) = std::env::var(env) {
            if !val.is_empty() {
                v[key] = json!(val);
            }
        }
    }
    let agent_model = v["agent_model"]
        .as_str()
        .filter(|s| !s.is_empty())
        .or_else(|| v["model"].as_str())
        .unwrap_or("")
        .to_string();
    let mineru_model = v["mineru_model"]
        .as_str()
        .filter(|s| !s.is_empty())
        .unwrap_or(&agent_model)
        .to_string();
    ModelConfig {
        base_url: v["base_url"].as_str().unwrap_or("").to_string(),
        api_key: v["api_key"].as_str().unwrap_or("").to_string(),
        mineru_model,
        agent_model,
        timeout_seconds: v["timeout_seconds"].as_u64().unwrap_or(150).max(5),
        mineru_timeout_seconds: v["mineru_timeout_seconds"].as_u64().unwrap_or(280).max(5),
        max_tokens: v["max_tokens"].as_u64().unwrap_or(4096),
        mineru_max_tokens: v["mineru_max_tokens"].as_u64().unwrap_or(2048),
    }
}

pub fn resolve_endpoint(base_url: &str) -> String {
    let url = base_url.trim().trim_end_matches('/');
    if url.is_empty() {
        return String::new();
    }
    if url.ends_with("/chat/completions") {
        url.to_string()
    } else if url.ends_with("/v1") {
        format!("{url}/chat/completions")
    } else {
        format!("{url}/v1/chat/completions")
    }
}

fn mask_key(k: &str) -> String {
    if k.len() > 10 {
        format!("{}…{}", &k[..6], &k[k.len() - 4..])
    } else if k.is_empty() {
        "".to_string()
    } else {
        "***".to_string()
    }
}

pub fn masked(app: &AppHandle) -> Value {
    let c = load(app);
    json!({
        "base_url": resolve_endpoint(&c.base_url),
        "model": c.agent_model,
        "agent_model": c.agent_model,
        "mineru_model": c.mineru_model,
        "has_api_key": !c.api_key.is_empty(),
        "api_key_masked": mask_key(&c.api_key),
    })
}

/// 写入设置页覆盖（空字符串不覆盖原值）。
pub fn save_override(app: &AppHandle, cfg: &Value) -> Result<Value, String> {
    let mut s = crate::settings::load(app);
    let mut m = s.get("model").cloned().unwrap_or_else(|| json!({}));
    if !m.is_object() {
        m = json!({});
    }
    for key in ["base_url", "model", "agent_model", "mineru_model", "api_key"] {
        if let Some(val) = cfg.get(key).and_then(|x| x.as_str()) {
            if !val.is_empty() {
                m[key] = json!(val);
            }
        }
    }
    s["model"] = m;
    crate::settings::save(app, s)?;
    Ok(masked(app))
}

fn mask_secret(text: &str, key: &str) -> String {
    if !key.is_empty() && text.contains(key) {
        text.replace(key, "***")
    } else {
        text.to_string()
    }
}

/// 检测指定模型连通性：发一个最小文本请求（1 token，5 秒超时）。
/// state: connected | unreachable | error | unconfigured。
pub async fn check_connection(app: &AppHandle, target: &str) -> Value {
    let cfg = load(app);
    let endpoint = resolve_endpoint(&cfg.base_url);
    let is_mineru = target == "mineru";
    let model = if is_mineru {
        cfg.mineru_model.clone()
    } else {
        cfg.agent_model.clone()
    };
    let checked_at = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    if endpoint.is_empty() || model.is_empty() {
        return json!({
            "target": target,
            "state": "unconfigured",
            "latency_ms": Value::Null,
            "error": "未配置模型端点或模型名",
            "endpoint": endpoint,
            "model": model,
            "checked_at": checked_at,
        });
    }
    let payload = json!({
        "model": model,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 1,
        "temperature": 0,
        "stream": false,
    });
    let client = match reqwest::Client::builder()
        .timeout(Duration::from_secs(5))
        .build()
    {
        Ok(c) => c,
        Err(e) => {
            return json!({
                "target": target, "state": "error", "latency_ms": Value::Null,
                "error": format!("创建 HTTP 客户端失败：{e}"),
                "endpoint": endpoint, "model": model, "checked_at": checked_at,
            })
        }
    };
    let mut req = client.post(&endpoint).json(&payload);
    if !cfg.api_key.is_empty() {
        req = req.bearer_auth(&cfg.api_key);
    }
    let started = Instant::now();
    match req.send().await {
        Err(e) => {
            let err = if e.is_timeout() {
                "连接超时（5 秒）".to_string()
            } else if e.is_connect() {
                format!("无法连接模型服务器：{e}")
            } else {
                format!("模型接口请求失败：{e}")
            };
            json!({
                "target": target,
                "state": "unreachable",
                "latency_ms": started.elapsed().as_millis() as u64,
                "error": mask_secret(&err, &cfg.api_key),
                "endpoint": endpoint, "model": model, "checked_at": checked_at,
            })
        }
        Ok(resp) => {
            let status = resp.status();
            let latency = started.elapsed().as_millis() as u64;
            let body = resp.text().await.unwrap_or_default();
            if status.is_success() {
                json!({
                    "target": target,
                    "state": "connected", "latency_ms": latency, "error": Value::Null,
                    "endpoint": endpoint, "model": model, "checked_at": checked_at,
                })
            } else {
                let detail: String = body.chars().take(200).collect();
                json!({
                    "target": target,
                    "state": "error", "latency_ms": latency,
                    "error": mask_secret(
                        &format!("模型接口返回 HTTP {}：{}", status.as_u16(), detail),
                        &cfg.api_key),
                    "endpoint": endpoint, "model": model, "checked_at": checked_at,
                })
            }
        }
    }
}

fn content_text(content: Option<&Value>) -> String {
    match content {
        Some(Value::String(s)) => s.clone(),
        Some(Value::Array(arr)) => arr
            .iter()
            .filter_map(|p| p.get("text").and_then(|t| t.as_str()))
            .collect::<String>(),
        _ => String::new(),
    }
}

fn parse_sse_body(body: &str) -> Value {
    let mut content = String::new();
    let mut finish: Option<String> = None;
    let mut usage = Value::Null;
    let mut model: Option<String> = None;
    for raw in body.lines() {
        let line = raw.trim();
        let data = match line.strip_prefix("data:") {
            Some(d) => d.trim(),
            None => continue,
        };
        if data.is_empty() || data == "[DONE]" {
            continue;
        }
        let obj: Value = match serde_json::from_str(data) {
            Ok(v) => v,
            Err(_) => continue,
        };
        if let Some(m) = obj.get("model").and_then(|x| x.as_str()) {
            model = Some(m.to_string());
        }
        if let Some(choices) = obj.get("choices").and_then(|x| x.as_array()) {
            for ch in choices {
                let delta = ch.get("delta").or_else(|| ch.get("message"));
                if let Some(d) = delta {
                    content.push_str(&content_text(d.get("content")));
                }
                if let Some(fr) = ch.get("finish_reason").and_then(|x| x.as_str()) {
                    finish = Some(fr.to_string());
                }
            }
        }
        if let Some(u) = obj.get("usage") {
            if !u.is_null() {
                usage = u.clone();
            }
        }
    }
    let mut out = Map::new();
    out.insert("content".into(), json!(content));
    out.insert("finish_reason".into(), json!(finish));
    out.insert("usage".into(), usage);
    out.insert("model".into(), json!(model));
    Value::Object(out)
}

async fn send_chat(
    client: &reqwest::Client,
    endpoint: &str,
    api_key: &str,
    payload: &Value,
    started: Instant,
    target: &str,
) -> Result<Value, (u16, String)> {
    let mut req = client.post(endpoint).json(payload);
    if !api_key.is_empty() {
        req = req.bearer_auth(api_key);
    }
    let resp = req
        .send()
        .await
        .map_err(|e| (0u16, format!("模型接口连接失败：{e}（{endpoint}）")))?;
    let status = resp.status();
    let ctype = resp
        .headers()
        .get(reqwest::header::CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        .unwrap_or("")
        .to_lowercase();
    let body = resp.text().await.unwrap_or_default();
    if !status.is_success() {
        let detail: String = mask_secret(&body.chars().take(300).collect::<String>(), api_key);
        return Err((status.as_u16(), format!("模型接口返回 HTTP {}：{}", status.as_u16(), detail)));
    }
    let obj: Value = if ctype.contains("text/event-stream") || body.trim_start().starts_with("data:") {
        parse_sse_body(&body)
    } else {
        let parsed: Value = serde_json::from_str(&body)
            .map_err(|e| (0u16, format!("模型返回非 JSON：{e}")))?;
        if let Some(err) = parsed.get("error") {
            let msg = err
                .get("message")
                .and_then(|x| x.as_str())
                .map(|s| s.to_string())
                .unwrap_or_else(|| err.to_string());
            return Err((0u16, format!("模型接口返回错误：{msg}")));
        }
        json!({
            "content": content_text(parsed.pointer("/choices/0/message/content")),
            "finish_reason": parsed.pointer("/choices/0/finish_reason").cloned().unwrap_or(Value::Null),
            "usage": parsed.get("usage").cloned().unwrap_or_else(|| json!({})),
            "model": parsed.get("model").cloned().unwrap_or(Value::Null),
        })
    };
    let model_name = obj
        .get("model")
        .and_then(|x| x.as_str())
        .map(|s| s.to_string())
        .or_else(|| payload.get("model").and_then(|x| x.as_str()).map(|s| s.to_string()))
        .unwrap_or_default();
    Ok(json!({
        "content": obj.get("content").cloned().unwrap_or_else(|| json!("")),
        "finish_reason": obj.get("finish_reason").cloned().unwrap_or(Value::Null),
        "usage": obj.get("usage").cloned().unwrap_or_else(|| json!({})),
        "model": model_name,
        "elapsed": started.elapsed().as_secs_f64(),
        "target": target,
    }))
}

/// 调用 Chat Completions（双模型）。
/// target: "mineru" | "agent"；options 可含 max_tokens/temperature/presence_penalty/
/// frequency_penalty/top_p/seed/stream。
pub async fn chat(cfg: &ModelConfig, target: &str, messages: &Value, options: &Value) -> Result<Value, String> {
    let is_mineru = target == "mineru";
    let endpoint = resolve_endpoint(&cfg.base_url);
    let model_name = if is_mineru { &cfg.mineru_model } else { &cfg.agent_model };
    if endpoint.is_empty() || model_name.is_empty() {
        return Err("未配置模型端点（内置 model_defaults.json 缺少 base_url / 模型名）".into());
    }
    let max_tokens = options
        .get("max_tokens")
        .and_then(|x| x.as_u64())
        .unwrap_or(if is_mineru { cfg.mineru_max_tokens } else { cfg.max_tokens });
    let timeout = if is_mineru {
        cfg.mineru_timeout_seconds
    } else {
        cfg.timeout_seconds
    };
    let mut payload = Map::new();
    payload.insert("model".into(), json!(model_name));
    payload.insert("messages".into(), messages.clone());
    payload.insert(
        "temperature".into(),
        options.get("temperature").cloned().unwrap_or(json!(0)),
    );
    payload.insert(
        "stream".into(),
        options.get("stream").cloned().unwrap_or(json!(false)),
    );
    for key in ["presence_penalty", "frequency_penalty", "top_p", "seed"] {
        if let Some(v) = options.get(key) {
            if !v.is_null() {
                payload.insert(key.into(), v.clone());
            }
        }
    }
    if is_mineru {
        payload.insert("max_completion_tokens".into(), json!(max_tokens));
    } else {
        payload.insert("max_tokens".into(), json!(max_tokens));
    }
    let client = reqwest::Client::builder()
        .timeout(Duration::from_secs(timeout))
        .build()
        .map_err(|e| format!("创建 HTTP 客户端失败：{e}"))?;
    let started = Instant::now();
    match send_chat(&client, &endpoint, &cfg.api_key, &Value::Object(payload.clone()), started, target).await {
        Ok(v) => Ok(v),
        Err((400, first_err)) => {
            // max_completion_tokens 不被支持 → 自动回退 max_tokens 重试一次
            if is_mineru && payload.contains_key("max_completion_tokens") {
                payload.remove("max_completion_tokens");
                payload.insert("max_tokens".into(), json!(max_tokens));
                send_chat(&client, &endpoint, &cfg.api_key, &Value::Object(payload), started, target)
                    .await
                    .map_err(|(_code, e)| mask_secret(&if e.is_empty() { first_err } else { e }, &cfg.api_key))
            } else {
                Err(mask_secret(&first_err, &cfg.api_key))
            }
        }
        Err((_code, e)) => Err(mask_secret(&e, &cfg.api_key)),
    }
}
