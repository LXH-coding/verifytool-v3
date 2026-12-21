//! 剪贴板辅助：读取资源管理器复制的文件路径（CF_HDROP）与保存粘贴图片。

use std::fs;
use std::path::PathBuf;
use std::time::{SystemTime, UNIX_EPOCH};

const MAX_IMAGE_BYTES: usize = 30 * 1024 * 1024;

#[cfg(windows)]
pub fn clipboard_files() -> Vec<String> {
    use std::ffi::OsString;
    use std::os::windows::ffi::OsStringExt;
    use windows_sys::Win32::System::DataExchange::{
        CloseClipboard, GetClipboardData, IsClipboardFormatAvailable, OpenClipboard,
    };
    use windows_sys::Win32::UI::Shell::DragQueryFileW;

    const CF_HDROP: u32 = 15;
    let mut out = Vec::new();
    unsafe {
        if IsClipboardFormatAvailable(CF_HDROP) == 0 {
            return out;
        }
        if OpenClipboard(std::ptr::null_mut()) == 0 {
            return out;
        }
        let handle = GetClipboardData(CF_HDROP);
        if !handle.is_null() {
            let count = DragQueryFileW(handle as _, u32::MAX, std::ptr::null_mut(), 0);
            for i in 0..count {
                let len = DragQueryFileW(handle as _, i, std::ptr::null_mut(), 0) as usize;
                if len == 0 {
                    continue;
                }
                let mut buf = vec![0u16; len + 1];
                DragQueryFileW(handle as _, i, buf.as_mut_ptr(), (len + 1) as u32);
                let path = OsString::from_wide(&buf[..len])
                    .to_string_lossy()
                    .to_string();
                if !path.is_empty() {
                    out.push(path);
                }
            }
        }
        CloseClipboard();
    }
    out
}

#[cfg(not(windows))]
pub fn clipboard_files() -> Vec<String> {
    Vec::new()
}

/// 保存前端粘贴的图片字节到临时目录；校验大小与图片魔数（只接受 PNG / JPEG）。
pub fn save_pasted_image(bytes: &[u8]) -> Result<String, String> {
    if bytes.is_empty() {
        return Err("粘贴的图片为空".into());
    }
    if bytes.len() > MAX_IMAGE_BYTES {
        return Err(format!(
            "粘贴的图片过大（{} MB，上限 {} MB）",
            bytes.len() / 1024 / 1024,
            MAX_IMAGE_BYTES / 1024 / 1024
        ));
    }
    let is_png = bytes.starts_with(&[0x89, b'P', b'N', b'G', 0x0D, 0x0A, 0x1A, 0x0A]);
    let is_jpeg = bytes.starts_with(&[0xFF, 0xD8, 0xFF]);
    let ext = if is_png {
        "png"
    } else if is_jpeg {
        "jpg"
    } else {
        return Err("粘贴的内容不是有效的 PNG/JPEG 图片".into());
    };
    let dir = std::env::temp_dir()
        .join("通用核对工具-v2")
        .join("粘贴截图");
    fs::create_dir_all(&dir).map_err(|e| format!("创建粘贴目录失败：{e}"))?;
    let ts = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis())
        .unwrap_or(0);
    let path: PathBuf = dir.join(format!("粘贴截图_{ts}.{ext}"));
    fs::write(&path, bytes).map_err(|e| format!("保存粘贴图片失败：{e}"))?;
    Ok(path.to_string_lossy().to_string())
}
