//! 通用核对工具 v2 — Tauri 桌面壳。
//!
//! 职责：窗口/托盘/单实例/全局快捷键/设置；Python sidecar 的启动、超时、日志、
//! 崩溃重启与退出清理；模型 API 客户端（Rust 侧持有 Key）；前端只通过命令调用。

mod clipboard;
mod model;
mod settings;
mod sidecar;
mod update;

use serde_json::{json, Value};
use tauri::{AppHandle, Emitter, Manager, RunEvent, WindowEvent};

fn show_main(app: &AppHandle) {
    if let Some(w) = app.get_webview_window("main") {
        let _ = w.show();
        let _ = w.unminimize();
        let _ = w.set_focus();
    }
}

#[tauri::command]
async fn rpc(
    state: tauri::State<'_, sidecar::SidecarState>,
    method: String,
    params: Option<Value>,
    timeout_ms: Option<u64>,
) -> Result<Value, String> {
    state
        .inner
        .call(&method, params.unwrap_or_else(|| json!({})), timeout_ms.unwrap_or(600_000))
        .await
}

#[tauri::command]
async fn pick_files(app: AppHandle, kind: String) -> Result<Vec<String>, String> {
    use tauri_plugin_dialog::DialogExt;
    let (tx, rx) = tokio::sync::oneshot::channel::<Option<Vec<String>>>();
    let dlg = app.dialog().file();
    let dlg = if kind == "file1" {
        dlg.set_title("选择文件1（可多选）")
    } else {
        dlg.set_title("选择文件2（可多选）")
    };
    dlg.add_filter(
        "支持的文件",
        &["xlsx", "xlsm", "xls", "csv", "pdf", "png", "jpg", "jpeg", "bmp", "tif", "tiff"],
    )
    .add_filter("表格文件", &["xlsx", "xlsm", "xls", "csv"])
    .add_filter("PDF 文件", &["pdf"])
    .add_filter("图片文件", &["png", "jpg", "jpeg", "bmp", "tif", "tiff"])
    .pick_files(move |paths| {
        let out = paths.map(|ps| {
            ps.into_iter()
                .filter_map(|p| p.into_path().ok().map(|pb| pb.to_string_lossy().to_string()))
                .collect()
        });
        let _ = tx.send(out);
    });
    match rx.await {
        Ok(Some(v)) => Ok(v),
        _ => Ok(vec![]),
    }
}

#[tauri::command]
async fn pick_save_path(app: AppHandle, default_name: String) -> Result<Option<String>, String> {
    use tauri_plugin_dialog::DialogExt;
    let (tx, rx) = tokio::sync::oneshot::channel::<Option<String>>();
    app.dialog()
        .file()
        .set_file_name(&default_name)
        .add_filter("Excel 工作簿", &["xlsx"])
        .save_file(move |path| {
            let out = path
                .and_then(|fp| fp.into_path().ok())
                .map(|pb| pb.to_string_lossy().to_string());
            let _ = tx.send(out);
        });
    rx.await.map_err(|e| e.to_string())
}

#[tauri::command]
fn save_pasted_image(bytes: Vec<u8>) -> Result<String, String> {
    clipboard::save_pasted_image(&bytes)
}

#[tauri::command]
fn clipboard_read() -> Value {
    json!({"files": clipboard::clipboard_files()})
}

#[tauri::command]
fn get_settings(app: AppHandle) -> Value {
    crate::settings::load(&app)
}

#[tauri::command]
fn save_settings(app: AppHandle, settings: Value) -> Result<Value, String> {
    let saved = crate::settings::save(&app, settings)?;
    apply_desktop_settings(&app, &saved);
    Ok(saved)
}

fn apply_desktop_settings(app: &AppHandle, saved: &Value) {
    use tauri_plugin_global_shortcut::GlobalShortcutExt;
    let _ = app.global_shortcut().unregister_all();
    let enabled = saved
        .get("hotkey_enabled")
        .and_then(|v| v.as_bool())
        .unwrap_or(true);
    if enabled {
        let hk = saved
            .get("hotkey")
            .and_then(|v| v.as_str())
            .unwrap_or("Alt+Space");
        if let Err(e) = app.global_shortcut().register(hk) {
            eprintln!("注册全局快捷键失败（{hk}）：{e}");
        }
    }
    use tauri_plugin_autostart::ManagerExt;
    let auto = app.autolaunch();
    match saved.get("autostart").and_then(|v| v.as_bool()).unwrap_or(false) {
        true => {
            let _ = auto.enable();
        }
        false => {
            let _ = auto.disable();
        }
    }
}

#[tauri::command]
fn get_model_config(app: AppHandle) -> Value {
    model::masked(&app)
}

#[tauri::command]
async fn check_model_connection(app: AppHandle, target: Option<String>) -> Value {
    let t = target.unwrap_or_else(|| "agent".to_string());
    model::check_connection(&app, if t == "mineru" { "mineru" } else { "agent" }).await
}

#[tauri::command]
fn save_model_config(app: AppHandle, cfg: Value) -> Result<Value, String> {
    model::save_override(&app, &cfg)
}

#[tauri::command]
fn app_info() -> Value {
    json!({"name": "通用核对工具", "version": env!("CARGO_PKG_VERSION")})
}

#[tauri::command]
fn update_get_state(state: tauri::State<'_, update::UpdateState>) -> Value {
    update::snapshot(&state)
}

fn setup_tray(app: &tauri::App) -> tauri::Result<()> {
    use tauri::menu::{Menu, MenuItem};
    use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};

    let show_i = MenuItem::with_id(app, "show", "显示主窗口", true, None::<&str>)?;
    let settings_i = MenuItem::with_id(app, "settings", "设置…", true, None::<&str>)?;
    let quit_i = MenuItem::with_id(app, "quit", "退出", true, None::<&str>)?;
    let menu = Menu::with_items(app, &[&show_i, &settings_i, &quit_i])?;
    let mut builder = TrayIconBuilder::with_id("main-tray")
        .tooltip("通用核对工具")
        .menu(&menu)
        .show_menu_on_left_click(false)
        .on_menu_event(|app, event| match event.id.as_ref() {
            "show" => show_main(app),
            "settings" => {
                show_main(app);
                let _ = app.emit("sidecar-event", json!({"event": "open-settings", "message": ""}));
            }
            "quit" => app.exit(0),
            _ => {}
        })
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                show_main(tray.app_handle());
            }
        });
    if let Some(icon) = app.default_window_icon() {
        builder = builder.icon(icon.clone());
    }
    builder.build(app)?;
    Ok(())
}

fn setup_window_events(app: &tauri::App) {
    let Some(window) = app.get_webview_window("main") else {
        return;
    };
    let app_handle = app.handle().clone();
    let w = window.clone();
    window.on_window_event(move |event| match event {
        WindowEvent::CloseRequested { api, .. } => {
            let s = crate::settings::load(&app_handle);
            if s.get("close_to_tray")
                .and_then(|v| v.as_bool())
                .unwrap_or(true)
            {
                api.prevent_close();
                let _ = w.hide();
            }
        }
        WindowEvent::Resized(_) => {
            if w.is_minimized().unwrap_or(false) {
                let s = crate::settings::load(&app_handle);
                if s.get("minimize_to_tray")
                    .and_then(|v| v.as_bool())
                    .unwrap_or(true)
                {
                    let _ = w.hide();
                }
            }
        }
        _ => {}
    });
}

fn setup_hotkey(app: &tauri::App) {
    use tauri_plugin_global_shortcut::GlobalShortcutExt;
    let s = crate::settings::load(app.handle());
    let enabled = s
        .get("hotkey_enabled")
        .and_then(|v| v.as_bool())
        .unwrap_or(true);
    if !enabled {
        return;
    }
    let hk = s
        .get("hotkey")
        .and_then(|v| v.as_str())
        .unwrap_or("Alt+Space");
    if let Err(e) = app.global_shortcut().register(hk) {
        eprintln!("注册全局快捷键失败（{hk}）：{e}");
    }
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    // 更新助手模式：--apply-update <installer> <sha256> <version> <pid> <install_dir> <exe_name>
    let args: Vec<String> = std::env::args().collect();
    if args.get(1).map(|s| s.as_str()) == Some("--apply-update") {
        std::process::exit(update::run_apply_update(&args));
    }
    tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            show_main(app);
        }))
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_autostart::init(
            tauri_plugin_autostart::MacosLauncher::LaunchAgent,
            Some(vec!["--hidden"]),
        ))
        .plugin(
            tauri_plugin_global_shortcut::Builder::new()
                .with_handler(|app, _shortcut, event| {
                    if event.state() == tauri_plugin_global_shortcut::ShortcutState::Pressed {
                        show_main(app);
                    }
                })
                .build(),
        )
        .setup(|app| {
            if let Err(e) = setup_tray(app) {
                eprintln!("托盘初始化失败：{e}");
            }
            app.manage(update::UpdateState::new());
            app.manage(sidecar::SidecarState::start(app.handle().clone()));
            setup_window_events(app);
            setup_hotkey(app);
            update::spawn_startup_check(app.handle().clone());
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            rpc,
            pick_files,
            pick_save_path,
            save_pasted_image,
            clipboard_read,
            get_settings,
            save_settings,
            get_model_config,
            check_model_connection,
            save_model_config,
            app_info,
            update::update_status,
            update::update_check,
            update::update_download,
            update::update_install,
            update_get_state
        ])
        .build(tauri::generate_context!())
        .expect("构建应用失败")
        .run(|app, event| {
            if let RunEvent::Exit = event {
                // 用户选择「退出时安装」→ 在退出前启动更新助手（它等待本进程退出后再覆盖安装）
                update::spawn_helper_if_pending(app);
                if let Some(state) = app.try_state::<sidecar::SidecarState>() {
                    state.inner.shutdown();
                }
            }
        });
}
