"""PDF/图片输入适配与图像质量诊断（自 v1 pdf_ocr.py 迁移）。"""
from __future__ import annotations

import os

import cv2
import numpy as np
import pymupdf

from ..config import load_config
from ..parsers import kinds

IMAGE_ASSUME_DPI = 300
TEXT_PX_OK = 10.0
TEXT_PX_FLOOR = 3


def imread_unicode(path):
    """中文路径安全的图片读取（cv2.imread 在 Windows 下对中文路径返回 None）。"""
    with open(path, "rb") as f:
        raw = f.read()
    return cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)


def imwrite_unicode(path, img, params=()):
    ext = os.path.splitext(path)[1].lower() or ".png"
    ok, buf = cv2.imencode(ext, img, list(params))
    if not ok:
        return False
    with open(path, "wb") as f:
        f.write(buf.tobytes())
    return True


def open_source(path):
    """打开 PDF/图片 → pymupdf Document；图片在内存里转一页 PDF（零重采样）。"""
    if not kinds.is_image(path):
        return pymupdf.open(path)
    cfg = load_config()
    max_side = int((cfg.get("thresholds") or {}).get("ocr_image_max_side", 6000))
    assume = int((cfg.get("thresholds") or {}).get("ocr_image_assume_dpi", IMAGE_ASSUME_DPI))
    img = imread_unicode(path)
    if img is None:
        raise ValueError(
            f"图片无法解码：{os.path.basename(path)}"
            f"（仅支持 {'/'.join(kinds.IMAGE_EXTS)}；若为手机拍摄的斜拍照片，"
            "请先拍正、裁齐表格四边）")
    h, w = img.shape[:2]
    if max(h, w) > max_side:
        s = max_side / max(h, w)
        img = cv2.resize(img, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
        h, w = img.shape[:2]
    ok, buf = cv2.imencode(".png", img)
    if not ok:
        raise ValueError(f"图片编码失败：{os.path.basename(path)}")
    doc = pymupdf.open()
    page = doc.new_page(width=w * 72 / assume, height=h * 72 / assume)
    page.insert_image(page.rect, stream=buf.tobytes())
    return doc


def render_page(page, dpi=300):
    pix = page.get_pixmap(dpi=dpi)
    img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
    if pix.n == 4:
        img = cv2.cvtColor(img, cv2.COLOR_RGBA2BGR)
    else:
        img = cv2.cvtColor(img, cv2.COLOR_RGB2BGR)
    return np.ascontiguousarray(img)


def image_text_height(img, band_h=800):
    """估算汉字高度（像素），取原分辨率横带测量（只用于解释失败原因）。"""
    h, w = img.shape[:2]
    for frac in (0.5, 0.25, 0.15, 0.75, 0.05, 0.95):
        y0 = int(max(0, min(h - band_h, h * frac - band_h / 2))) if h > band_h else 0
        band = img[y0:y0 + band_h] if h > band_h else img
        gray = cv2.cvtColor(band, cv2.COLOR_BGR2GRAY) if band.ndim == 3 else band
        bw = (gray < 160).astype("uint8")
        _n, _lab, stats, _cent = cv2.connectedComponentsWithStats(bw, 8)
        hs = [int(s[cv2.CC_STAT_HEIGHT]) for s in stats[1:]
              if TEXT_PX_FLOOR <= s[cv2.CC_STAT_HEIGHT] <= 40
              and 2 <= s[cv2.CC_STAT_WIDTH] <= 60]
        if len(hs) >= 20:
            hs.sort()
            return float(hs[len(hs) // 2])
    return 0.0


def no_rows_message(pdf_path, page_diags):
    """一行都没提出来时给能照着做的原因。"""
    ds = [d for d in (page_diags or []) if d]
    name = os.path.basename(str(pdf_path))
    best = max(ds, key=lambda d: d.get("text_px") or 0) if ds else {}
    px = best.get("text_px") or 0
    w, h = best.get("img_w"), best.get("img_h")
    dropped = sum((d.get("dropped_rows") or 0) for d in ds)
    no_grid = bool(ds) and all(d.get("no_grid") for d in ds)
    if px and px < TEXT_PX_OK and (best.get("header_fields") or 0) <= 1:
        size = (f"（{w}×{h} 像素，汉字高度约 {px:.0f} 像素）" if w and h
                else f"（汉字高度约 {px:.0f} 像素）")
        return (f"「{name}」的图片分辨率不足，文字认不出来{size}。"
                f"正常表格需要 10 像素以上。如果是缩小过的截图或很长的长截图，"
                f"请提供未缩放的原始图片，或直接上传 PDF / Excel。")
    if dropped:
        return (f"「{name}」读到 {dropped} 行，但没有一行的姓名/账号能识别出来，"
                f"无法作为核对记录。请确认图片是否清晰，或改用 PDF / Excel。")
    if no_grid:
        return (f"「{name}」里没有检测到表格线，也没有分出可用的行。"
                f"请确认这是明细表，并把整张表的边框都包含在图片里。")
    return f"「{name}」没有提取到任何数据行，请确认文件内容或图像/扫描质量"
