//! 应用设置与数据目录（SQLite / 审计 / 设置文件 / 更新日志）。
//!
//! v3：数据目录固定在系统 appData（%APPDATA%\com.verifytool.desktop），
//! 不再写安装目录，避免升级/静默覆盖安装时丢失设置、数据库与日志。

use serde_json::{json, Value};
use std::fs;
use std::path::PathBuf;
use tauri::{AppHandle, Manager};

pub fn defaults() -> Value {
    json!({
        "minimize_to_tray": true,
        "close_to_tray": true,
        "autostart": false,
        "hotkey_enabled": true,
        "hotkey": "Alt+Space",
        "confidence_low": 0.8,
        "record_key": "account",
        "update": {
            "auto_check": true,
            "mode": "confirm",
            "use_system_proxy": true,
            "enable_mirror": true
        },
        "last_update_check": 0
    })
}

pub fn exe_dir() -> Option<PathBuf> {
    std::env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(|d| d.to_path_buf()))
}

/// 数据目录：始终使用系统 appData（用户级升级不丢数据）。
pub fn data_dir(app: &AppHandle) -> PathBuf {
    let dir = app
        .path()
        .app_data_dir()
        .unwrap_or_else(|_| std::env::temp_dir().join("verifytool-v3-data"));
    let _ = fs::create_dir_all(&dir);
    dir
}

/// 不依赖 AppHandle 的数据目录（供 --apply-update 更新助手使用）。
pub fn data_dir_headless() -> PathBuf {
    #[cfg(windows)]
    {
        if let Ok(appdata) = std::env::var("APPDATA") {
            if !appdata.is_empty() {
                let dir = PathBuf::from(appdata).join("com.verifytool.desktop");
                let _ = fs::create_dir_all(&dir);
                return dir;
            }
        }
    }
    let dir = std::env::temp_dir().join("verifytool-v3-data");
    let _ = fs::create_dir_all(&dir);
    dir
}

pub fn settings_path(app: &AppHandle) -> PathBuf {
    data_dir(app).join("settings.json")
}

fn merge(base: &mut Value, over: Value) {
    match (&mut *base, over) {
        (Value::Object(b), Value::Object(o)) => {
            for (k, v) in o {
                if let (Some(bv), Value::Object(ov)) = (b.get_mut(&k), &v) {
                    if bv.is_object() {
                        merge(bv, Value::Object(ov.clone()));
                        continue;
                    }
                }
                b.insert(k, v);
            }
        }
        _ => {}
    }
}

pub fn load(app: &AppHandle) -> Value {
    let mut base = defaults();
    if let Ok(text) = fs::read_to_string(settings_path(app)) {
        if let Ok(v) = serde_json::from_str::<Value>(&text) {
            merge(&mut base, v);
        }
    }
    base
}

pub fn save(app: &AppHandle, settings: Value) -> Result<Value, String> {
    let path = settings_path(app);
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent).map_err(|e| format!("创建设置目录失败：{e}"))?;
    }
    let mut merged = defaults();
    merge(&mut merged, settings);
    fs::write(
        &path,
        serde_json::to_string_pretty(&merged).map_err(|e| e.to_string())?,
    )
    .map_err(|e| format!("写入设置失败：{e}"))?;
    Ok(merged)
}
