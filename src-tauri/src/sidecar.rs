//! Python sidecar 管理：启动、JSON-lines RPC、超时、日志、崩溃重启、退出清理。
//!
//! 协议（stdio JSON-lines）：
//!   → {"id": "...", "method": "...", "params": {...}}
//!   ← {"id": "...", "ok": true, "result": ...} / {"id": "...", "ok": false, "error": {...}}
//!   ← {"event": "progress", "payload": {"message": "..."}}
//!   ← {"type": "ai_request", "id": "ai-...", "payload": {"messages": [...], "max_tokens": N}}
//!   → {"type": "ai_response", "id": "ai-...", "ok": true, "result": {...}}
//!
//! 模型 HTTP 客户端在 Rust 侧（见 model.rs）；Python 侧 BridgeGateway 把 ai_request
//! 写到 stdout，Rust 读线程 spawn 异步任务调用模型后把 ai_response 写回 stdin。

use serde_json::{json, Value};
use std::collections::HashMap;
use std::fs::{self, OpenOptions};
use std::io::{BufRead, BufReader, Write};
use std::path::PathBuf;
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;
use tauri::{AppHandle, Emitter, Manager};

pub struct SidecarState {
    pub inner: Arc<SidecarInner>,
}

pub struct SidecarInner {
    app: AppHandle,
    stdin: Mutex<Option<ChildStdin>>,
    pending: Mutex<HashMap<String, tokio::sync::oneshot::Sender<Result<Value, String>>>>,
    next_id: AtomicU64,
    shutting_down: AtomicBool,
}

impl SidecarState {
    pub fn start(app: AppHandle) -> Self {
        let inner = Arc::new(SidecarInner {
            app,
            stdin: Mutex::new(None),
            pending: Mutex::new(HashMap::new()),
            next_id: AtomicU64::new(0),
            shutting_down: AtomicBool::new(false),
        });
        let clone = inner.clone();
        std::thread::Builder::new()
            .name("sidecar-supervisor".into())
            .spawn(move || clone.supervise())
            .ok();
        Self { inner }
    }
}

fn log_sidecar(app: &AppHandle, line: &str) {
    let dir = crate::settings::data_dir(app).join("logs");
    let _ = fs::create_dir_all(&dir);
    let path = dir.join("sidecar.log");
    if let Ok(mut f) = OpenOptions::new().create(true).append(true).open(&path) {
        let _ = writeln!(f, "{line}");
    }
}

impl SidecarInner {
    fn emit_status(&self, message: &str) {
        let _ = self.app.emit(
            "sidecar-event",
            json!({"event": "status", "message": message}),
        );
    }

    fn write_line(&self, value: &Value) -> Result<(), String> {
        let line = serde_json::to_string(value).map_err(|e| e.to_string())? + "\n";
        let mut guard = self.stdin.lock().map_err(|e| e.to_string())?;
        let stdin = guard.as_mut().ok_or_else(|| "sidecar 未就绪".to_string())?;
        stdin
            .write_all(line.as_bytes())
            .map_err(|e| format!("写入 sidecar 失败：{e}"))?;
        stdin.flush().map_err(|e| format!("刷新 sidecar 失败：{e}"))?;
        Ok(())
    }

    pub async fn call(&self, method: &str, params: Value, timeout_ms: u64) -> Result<Value, String> {
        // sidecar 可能刚启动，最多等 20 秒就绪
        let mut ready = false;
        for _ in 0..200 {
            if self.stdin.lock().map(|g| g.is_some()).unwrap_or(false) {
                ready = true;
                break;
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
        if !ready {
            return Err("Python sidecar 尚未就绪（请稍后重试；若持续失败请查看 logs/sidecar.log）".into());
        }
        let id = format!("r{}", self.next_id.fetch_add(1, Ordering::SeqCst) + 1);
        let (tx, rx) = tokio::sync::oneshot::channel();
        self.pending
            .lock()
            .map_err(|e| e.to_string())?
            .insert(id.clone(), tx);
        let req = json!({"id": id, "method": method, "params": params});
        if let Err(e) = self.write_line(&req) {
            self.pending.lock().ok().map(|mut p| p.remove(&id));
            return Err(e);
        }
        match tokio::time::timeout(Duration::from_millis(timeout_ms.max(1000)), rx).await {
            Ok(Ok(result)) => result,
            Ok(Err(_)) => Err("sidecar 响应通道已关闭（进程可能已退出）".into()),
            Err(_) => {
                self.pending.lock().ok().map(|mut p| p.remove(&id));
                Err(format!("sidecar 请求超时（{timeout_ms} ms）"))
            }
        }
    }

    pub fn shutdown(&self) {
        self.shutting_down.store(true, Ordering::SeqCst);
        // 关闭 stdin 让 Python 端读到 EOF 正常退出；Windows Job Object 兜底强杀
        if let Ok(mut guard) = self.stdin.lock() {
            *guard = None;
        }
    }

    fn supervise(self: Arc<Self>) {
        loop {
            if self.shutting_down.load(Ordering::SeqCst) {
                break;
            }
            let mut child = match self.spawn_child() {
                Ok(c) => c,
                Err(e) => {
                    log_sidecar(&self.app, &format!("启动 sidecar 失败: {e}"));
                    self.emit_status(&format!("sidecar 启动失败：{e}"));
                    std::thread::sleep(Duration::from_secs(2));
                    continue;
                }
            };
            #[cfg(windows)]
            assign_to_job(&child);
            {
                let mut g = self.stdin.lock().unwrap();
                *g = child.stdin.take();
            }
            if let Some(stderr) = child.stderr.take() {
                let app = self.app.clone();
                std::thread::spawn(move || {
                    for line in BufReader::new(stderr).lines().map_while(Result::ok) {
                        log_sidecar(&app, &line);
                    }
                });
            }
            if let Some(stdout) = child.stdout.take() {
                for line in BufReader::new(stdout).lines().map_while(Result::ok) {
                    if line.trim().is_empty() {
                        continue;
                    }
                    self.handle_line(&line);
                }
            }
            {
                let mut g = self.stdin.lock().unwrap();
                *g = None;
            }
            let _ = child.wait();
            if self.shutting_down.load(Ordering::SeqCst) {
                break;
            }
            // 清理在途请求并通知前端，稍后自动重启
            let waiters: Vec<_> = {
                let mut p = self.pending.lock().unwrap();
                p.drain().map(|(_, tx)| tx).collect()
            };
            for tx in waiters {
                let _ = tx.send(Err("sidecar 进程已退出，正在重启".into()));
            }
            log_sidecar(&self.app, "sidecar 退出，1 秒后自动重启");
            self.emit_status("sidecar 已退出，正在自动重启…");
            std::thread::sleep(Duration::from_secs(1));
        }
    }

    fn handle_line(self: &Arc<Self>, line: &str) {
        let v: Value = match serde_json::from_str(line) {
            Ok(v) => v,
            Err(_) => {
                log_sidecar(&self.app, &format!("丢弃非 JSON 输出: {line}"));
                return;
            }
        };
        if v.get("type").and_then(|x| x.as_str()) == Some("ai_request") {
            let id = v.get("id").cloned().unwrap_or(Value::Null);
            let payload = v.get("payload").cloned().unwrap_or_else(|| json!({}));
            let messages = payload.get("messages").cloned().unwrap_or_else(|| json!([]));
            let target = payload
                .get("target")
                .and_then(|x| x.as_str())
                .unwrap_or("agent")
                .to_string();
            let inner = self.clone();
            tauri::async_runtime::spawn(async move {
                let app = inner.app.clone();
                let cfg = crate::model::load(&app);
                let res = crate::model::chat(&cfg, &target, &messages, &payload).await;
                let resp = match res {
                    Ok(r) => json!({"type": "ai_response", "id": id, "ok": true, "result": r}),
                    Err(e) => json!({"type": "ai_response", "id": id, "ok": false, "error": e}),
                };
                if let Err(e) = inner.write_line(&resp) {
                    log_sidecar(&inner.app, &format!("写回 ai_response 失败: {e}"));
                }
            });
            return;
        }
        if let Some(event) = v.get("event").and_then(|x| x.as_str()) {
            let msg = v
                .pointer("/payload/message")
                .and_then(|x| x.as_str())
                .unwrap_or("")
                .to_string();
            let _ = self
                .app
                .emit("sidecar-event", json!({"event": event, "message": msg}));
            return;
        }
        if let Some(id) = v.get("id").and_then(|x| x.as_str()) {
            let waiter = self.pending.lock().ok().and_then(|mut p| p.remove(id));
            if let Some(tx) = waiter {
                let result = if v.get("ok").and_then(|x| x.as_bool()).unwrap_or(false) {
                    Ok(v.get("result").cloned().unwrap_or(Value::Null))
                } else {
                    let err = v.get("error").cloned().unwrap_or_else(|| json!({}));
                    let msg = if let Some(s) = err.as_str() {
                        s.to_string()
                    } else {
                        err.get("message")
                            .and_then(|x| x.as_str())
                            .unwrap_or("sidecar 调用失败")
                            .to_string()
                    };
                    Err(msg)
                };
                let _ = tx.send(result);
            }
        }
    }

    fn spawn_child(&self) -> Result<Child, String> {
        let data_dir = crate::settings::data_dir(&self.app);
        let _ = fs::create_dir_all(&data_dir);
        let _ = fs::create_dir_all(data_dir.join("logs"));
        let db_path = data_dir.join("tasks.db");

        let mut cmd: Command;
        // 1) 显式指定 sidecar 可执行文件
        if let Ok(p) = std::env::var("VERIFYTOOL_SIDECAR") {
            if !p.is_empty() {
                cmd = Command::new(p);
                cmd.arg("serve");
            } else {
                cmd = self.default_sidecar_command(data_dir, db_path)?;
            }
        } else {
            cmd = self.default_sidecar_command(data_dir, db_path)?;
        }
        cmd.stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            const CREATE_NO_WINDOW: u32 = 0x0800_0000;
            cmd.creation_flags(CREATE_NO_WINDOW);
        }
        cmd.spawn().map_err(|e| format!("启动 Python sidecar 失败：{e}"))
    }

    fn default_sidecar_command(&self, data_dir: PathBuf, db_path: PathBuf) -> Result<Command, String> {
        // 2) 打包后的 sidecar 可执行文件（PyInstaller onedir）
        let mut candidates: Vec<PathBuf> = Vec::new();
        if let Ok(exe) = std::env::current_exe() {
            if let Some(dir) = exe.parent() {
                candidates.push(dir.join("sidecar").join("verifytool-sidecar.exe"));
                candidates.push(dir.join("verifytool-sidecar.exe"));
            }
        }
        if let Ok(res) = self.app.path().resource_dir() {
            candidates.push(res.join("sidecar").join("verifytool-sidecar.exe"));
        }
        for c in candidates {
            if c.is_file() {
                let mut cmd = Command::new(c);
                cmd.arg("serve");
                cmd.env("VERIFYTOOL_DB", &db_path);
                cmd.env("VERIFYTOOL_DATA_DIR", &data_dir);
                return Ok(cmd);
            }
        }
        // 3) 开发态：本地 Python + 源码
        let py = std::env::var("VERIFYTOOL_PYTHON").unwrap_or_else(|_| {
            if std::path::Path::new("D:\\python.exe").is_file() {
                "D:\\python.exe".to_string()
            } else {
                "python".to_string()
            }
        });
        let repo = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .map(|p| p.to_path_buf())
            .ok_or_else(|| "无法定位项目根目录".to_string())?;
        let py_src = repo.join("core").join("src");
        let mut cmd = Command::new(py);
        cmd.args(["-X", "utf8", "-m", "verifytool", "serve"]);
        cmd.current_dir(&repo);
        cmd.env("PYTHONPATH", py_src);
        cmd.env("VERIFYTOOL_DB", &db_path);
        cmd.env("VERIFYTOOL_DATA_DIR", &data_dir);
        Ok(cmd)
    }
}

#[cfg(windows)]
fn assign_to_job(child: &Child) {
    use std::os::windows::io::AsRawHandle;
    use windows_sys::Win32::System::JobObjects::{
        AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
        SetInformationJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
    };
    static JOBS: Mutex<Vec<usize>> = Mutex::new(Vec::new());
    unsafe {
        let job = CreateJobObjectW(std::ptr::null(), std::ptr::null());
        if job.is_null() {
            return;
        }
        let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = std::mem::zeroed();
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        let size = std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32;
        let ok = SetInformationJobObject(
            job,
            JobObjectExtendedLimitInformation,
            &info as *const _ as *const _,
            size,
        );
        if ok != 0 {
            AssignProcessToJobObject(job, child.as_raw_handle() as _);
        }
        // 保持 job 句柄存活直到进程结束（关闭即杀子进程）
        if let Ok(mut jobs) = JOBS.lock() {
            jobs.push(job as usize);
        }
    }
}
