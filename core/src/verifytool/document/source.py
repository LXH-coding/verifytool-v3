"""图像来源与切段（纯 Pillow / PyMuPDF，无 OpenCV/numpy）。

职责：
- 读取图片（中文路径安全、EXIF 旋转、超大图缩放）；
- PyMuPDF 渲染 PDF 页面为 PIL Image；
- 长图切分（``split_long_image`` / ``guard_no_whole_long_image``，沿用 v2 语义）；
- 行带切分（``split_page_segments``）：检测水平表格线/空白行，把密集宽页按行切成
  多段（每段整边缩放到 ``document.segment_max_side``），既满足 MinerU <3500px 限制，
  又避免整页缩小后小字被模型误读；
- 编码为 ``data:image/png;base64,...``（超过字节上限自动转 JPEG/继续缩放）。
"""
from __future__ import annotations

import base64
import io

from PIL import Image, ImageOps

from ..config import load_config


# ---------------------------------------------------------------- 图像读取/渲染

def open_image(path: str) -> Image.Image:
    """打开图片 → RGB（中文路径安全；按 EXIF 旋转；失败给出可操作报错）。"""
    try:
        with Image.open(path) as im:
            im.load()
            img = ImageOps.exif_transpose(im)
            if img.mode != "RGB":
                img = img.convert("RGB")
            return img.copy()
    except Exception as e:
        raise ValueError(
            f"图片无法解码：{path}（仅支持 png/jpg/jpeg/bmp/tif/tiff；"
            f"若为手机拍摄的斜拍照片，请先拍正、裁齐表格四边）：{type(e).__name__}: {e}"
        ) from e


def render_page(page, dpi: int = 300) -> Image.Image:
    """PyMuPDF 页面 → PIL RGB Image。"""
    pix = page.get_pixmap(dpi=dpi)
    if pix.n == 4:
        img = Image.frombytes("RGBA", (pix.width, pix.height), pix.samples)
        return img.convert("RGB")
    if pix.n == 3:
        return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    return Image.frombytes("L", (pix.width, pix.height), pix.samples).convert("RGB")


def cap_image_size(img: Image.Image, max_side: int) -> Image.Image:
    """最长边超过 max_side 时等比缩小。"""
    w, h = img.size
    m = max(w, h)
    if max_side and m > max_side:
        s = max_side / m
        img = img.resize((max(1, int(round(w * s))), max(1, int(round(h * s)))),
                         Image.LANCZOS)
    return img


def to_data_url(img: Image.Image, max_side: int = 2400,
                max_bytes: int | None = None) -> tuple[str, dict]:
    """PIL Image → data URL（PNG，超过 max_bytes 时转 JPEG 并继续缩小）。"""
    img = cap_image_size(img, max_side)
    w, h = img.size
    meta = {"width": w, "height": h, "bytes": 0, "mime": "image/png", "scale": 1.0}
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    raw = buf.getvalue()
    mime = "image/png"
    if max_bytes and len(raw) > max_bytes:
        # 白底 RGB → JPEG
        flat = Image.new("RGB", img.size, (255, 255, 255))
        flat.paste(img, mask=None)
        buf = io.BytesIO()
        flat.save(buf, format="JPEG", quality=88, optimize=True)
        raw = buf.getvalue()
        mime = "image/jpeg"
        attempts = 0
        while len(raw) > max_bytes and attempts < 3:
            attempts += 1
            scale = max(0.35, (max_bytes / len(raw)) ** 0.5 * 0.95)
            img2 = img.resize((max(1, int(img.size[0] * scale)),
                               max(1, int(img.size[1] * scale))), Image.LANCZOS)
            buf = io.BytesIO()
            img2.save(buf, format="JPEG", quality=85, optimize=True)
            raw = buf.getvalue()
            meta.update(width=img2.size[0], height=img2.size[1])
    meta.update(bytes=len(raw), mime=mime)
    return f"data:{mime};base64," + base64.b64encode(raw).decode("ascii"), meta


# ---------------------------------------------------------------- 行暗度投影

def _binarize(gray: Image.Image) -> Image.Image:
    return gray.point(lambda v: 255 if v < 200 else 0)


def row_dark_fraction(img: Image.Image, sample_w: int = 900) -> list[float]:
    """逐行暗像素占比（0~1，长度=图像高度）。用 BOX 缩放二值图求平均，避免逐像素循环。"""
    gray = img.convert("L")
    w, h = gray.size
    bw = _binarize(gray)
    sw = max(1, min(w, sample_w))
    if sw != w:
        bw = bw.resize((sw, h), Image.BOX)
    data = bw.tobytes()
    scale = 1.0 / (255.0 * sw)
    return [sum(data[y * sw:(y + 1) * sw]) * scale for y in range(h)]


# ---------------------------------------------------------------- 长图切分（v2 语义）

def _limits(cfg: dict) -> dict:
    return ((cfg or {}).get("limits") or {}).get("long_image") or {}


def is_long_image(img: Image.Image, cfg: dict | None = None) -> bool:
    cfg = cfg or load_config()
    lim = _limits(cfg)
    if img is None:
        return False
    w, h = img.size
    if w <= 0 or h <= 0:
        return False
    if h > int(lim.get("max_height", 4500)):
        return True
    if w > 0 and h / w > float(lim.get("max_aspect_ratio", 2.2)):
        return True
    return False


def _find_cut(frac: list[float], start: int, target: int) -> tuple[int, bool]:
    """在 [start+55%*target, start+target] 找最空的整行切缝 → (cut_y, 是否空白缝)。"""
    h = len(frac)
    lo = min(h - 1, start + max(1, int(target * 0.55)))
    hi = min(h, start + target)
    if hi <= lo:
        return min(h, start + target), False
    window = frac[lo:hi]
    best_len, best_mid, run = 0, None, 0
    for i, v in enumerate(window):
        if v <= 0.0015:
            run += 1
            if run > best_len:
                best_len = run
                best_mid = lo + i - run // 2
        else:
            run = 0
    if best_mid is not None and best_len >= 2:
        return min(h, max(lo, best_mid)), True
    cut = lo + min(range(len(window)), key=lambda i: window[i])
    return min(h, max(lo, cut)), False


def split_long_image(img: Image.Image, cfg: dict | None = None) -> list[dict]:
    """长图 → 若干段。每段 ``{"img", "y0", "y1", "blank_cut"}``（非长图整图一段）。"""
    cfg = cfg or load_config()
    lim = _limits(cfg)
    w, h = img.size
    if not is_long_image(img, cfg):
        return [{"img": img, "y0": 0, "y1": h, "blank_cut": True}]
    target = max(200, int(lim.get("segment_max_side", 2000)))
    ratio_cap = int(w * float(lim.get("max_aspect_ratio", 2.2)) * 0.95)
    if ratio_cap >= 200:
        target = min(target, ratio_cap)
    overlap = max(0, int(lim.get("overlap", 96)))
    frac = row_dark_fraction(img)
    segments = []
    start = 0
    while start < h:
        if h - start <= target:
            segments.append({"img": img.crop((0, start, w, h)), "y0": start, "y1": h,
                             "blank_cut": True})
            break
        cut, blank = _find_cut(frac, start, target)
        if cut <= start + 50:
            cut = min(h, start + target)
            blank = False
        segments.append({"img": img.crop((0, start, w, cut)), "y0": start, "y1": cut,
                         "blank_cut": blank})
        next_start = cut if blank else max(0, cut - overlap)
        if next_start <= start:
            next_start = cut
        start = next_start
    return segments


def guard_no_whole_long_image(img: Image.Image, cfg: dict | None = None,
                              what: str = "模型 API") -> None:
    """送入模型前的硬校验：长图必须先切分。"""
    if is_long_image(img, cfg):
        raise ValueError(
            f"长图未切分，禁止整张送入 {what}（请先调用 split_page_segments；"
            "长图直接识别会超限/丢字）")


# ---------------------------------------------------------------- 行带切段

def _split_at_row_gap(img: Image.Image, target_y: int) -> tuple[Image.Image, Image.Image] | None:
    """在 target_y 附近 ±18% 高度找最空的一行切一刀（尽量不切断表格行）。"""
    w, h = img.size
    if h < 40:
        return None
    lo = max(8, int(target_y - h * 0.18))
    hi = min(h - 8, int(target_y + h * 0.18))
    if hi <= lo:
        lo, hi = max(1, h // 2 - 1), min(h - 1, h // 2 + 1)
    frac = row_dark_fraction(img.crop((0, lo, w, hi)))
    cut = lo + min(range(len(frac)), key=lambda i: frac[i])
    if cut <= 4 or cut >= h - 4:
        cut = h // 2
    return img.crop((0, 0, w, cut)), img.crop((0, cut, w, h))


def split_page_segments(img: Image.Image, cfg: dict | None = None) -> list[dict]:
    """把一页/一张图片切成模型可处理的若干段。

    返回 ``[{"img", "y0", "y1", "blank_cut"}]``：
    - 页面本来就不高（缩放后高度 ≤ segment_max_height）且非长图 → 整页一段；
    - 否则在目标高度附近找「最空的一行」切缝（优先真正的空白行，无空白则带 overlap
      重叠切，调用方按记录签名去重），确保每段缩放到最长边 ≤ segment_max_side 后
      高度不超过 segment_max_height，且每段自身不会触发「长图」禁令。
    """
    cfg = cfg or load_config()
    dcfg = cfg.get("document") or {}
    lim = _limits(cfg)
    max_side = int(dcfg.get("segment_max_side", 2400))
    max_disp_h = int(dcfg.get("segment_max_height", 780))
    w, h = img.size
    if w <= 0 or h <= 0:
        return []
    scale = min(1.0, max_side / max(w, h))
    if not is_long_image(img, cfg) and int(h * scale) <= max_disp_h * 1.2:
        return [{"img": img, "y0": 0, "y1": h, "blank_cut": True}]
    target = max(120, int(round(max_disp_h / max(scale, 1e-6))))
    ratio_cap = int(w * float(lim.get("max_aspect_ratio", 2.2)) * 0.95)
    if ratio_cap >= 120:
        target = min(target, ratio_cap)
    target = min(target, max(120, h))
    overlap = max(0, int(lim.get("overlap", 96)))
    frac = row_dark_fraction(img)
    segments: list[dict] = []
    start = 0
    while start < h:
        if h - start <= target:
            segments.append({"img": img.crop((0, start, w, h)), "y0": start, "y1": h,
                             "blank_cut": True})
            break
        cut, blank = _find_cut(frac, start, target)
        if cut <= start + 50:
            cut = min(h, start + target)
            blank = False
        segments.append({"img": img.crop((0, start, w, cut)), "y0": start, "y1": cut,
                         "blank_cut": blank})
        next_start = cut if blank else max(0, cut - overlap)
        if next_start <= start:
            next_start = cut
        start = next_start
    return segments


def split_in_half(img: Image.Image) -> list[Image.Image]:
    """把一段图像在行缝处对半切开（模型输出截断/失败时重试用）。"""
    w, h = img.size
    res = _split_at_row_gap(img, h // 2)
    if res is None:
        return [img]
    return [x for x in res if x.size[1] >= 20]
