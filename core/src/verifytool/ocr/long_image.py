"""长图切分：禁止整张长图直接送入 RapidOCR 或模型 API。

判定（配置 limits.long_image）：高度 > max_height 或高宽比 > max_aspect_ratio → 长图。
切分：按 segment_max_side 目标高度找「最空白」的水平缝隙切段；找不到空白缝时
强制切并把 overlap 作为重叠区（调用方负责边界去重）。返回的每段都带原图 y 偏移，
供行坐标还原与跨段去重。
"""
from __future__ import annotations

import cv2
import numpy as np

from ..config import load_config


def _limits(cfg: dict) -> dict:
    return ((cfg or {}).get("limits") or {}).get("long_image") or {}


def is_long_image(img: np.ndarray, cfg: dict | None = None) -> bool:
    cfg = cfg or load_config()
    lim = _limits(cfg)
    if img is None or getattr(img, "size", 0) == 0:
        return False
    h, w = img.shape[:2]
    if h > int(lim.get("max_height", 4500)):
        return True
    if w > 0 and h / w > float(lim.get("max_aspect_ratio", 2.2)):
        return True
    return False


def _row_dark_fraction(img: np.ndarray) -> np.ndarray:
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
    bw = (gray < 200).astype(np.float32)
    return bw.mean(axis=1)


def _find_cut(img: np.ndarray, start: int, target: int) -> tuple[int, bool]:
    """在 [start+55%*target, start+target] 找最空的整行切缝 → (cut_y, 是否空白缝)。"""
    h = img.shape[0]
    lo = min(h - 1, start + max(1, int(target * 0.55)))
    hi = min(h, start + target)
    if hi <= lo:
        return min(h, start + target), False
    frac = _row_dark_fraction(img[lo:hi])
    if len(frac) == 0:
        return hi, False
    best_len, best_mid = 0, None
    run = 0
    for i, v in enumerate(frac):
        if v <= 0.0015:          # 近乎纯白的一行
            run += 1
            if run > best_len:
                best_len = run
                best_mid = lo + i - run // 2
        else:
            run = 0
    if best_mid is not None and best_len >= 2:
        return min(h, max(lo, best_mid)), True
    # 没有空白缝：取最空的一行强制切
    cut = lo + int(np.argmin(frac))
    return min(h, max(lo, cut)), False


def split_long_image(img: np.ndarray, cfg: dict | None = None) -> list[dict]:
    """长图 → 若干段。每段 ``{"img", "y0", "y1", "blank_cut"}``（非长图整图一段）。"""
    cfg = cfg or load_config()
    lim = _limits(cfg)
    h, w = img.shape[:2]
    if not is_long_image(img, cfg):
        return [{"img": img, "y0": 0, "y1": h, "blank_cut": True}]
    target = max(200, int(lim.get("segment_max_side", 2000)))
    # 每段自身也不能被判定为「长图」：高度再受宽度×(比例上限×0.95) 约束，
    # 否则 600×8000 这类窄长图切出来的段仍会触发 guard 的整图禁令。
    ratio_cap = int(w * float(lim.get("max_aspect_ratio", 2.2)) * 0.95)
    if ratio_cap >= 200:
        target = min(target, ratio_cap)
    overlap = max(0, int(lim.get("overlap", 96)))
    segments = []
    start = 0
    while start < h:
        if h - start <= target:
            segments.append({"img": img[start:h].copy(), "y0": start, "y1": h,
                             "blank_cut": True})
            break
        cut, blank = _find_cut(img, start, target)
        if cut <= start + 50:
            cut = min(h, start + target)
            blank = False
        segments.append({"img": img[start:cut].copy(), "y0": start, "y1": cut,
                         "blank_cut": blank})
        next_start = cut if blank else max(0, cut - overlap)
        if next_start <= start:
            next_start = cut
        start = next_start
    return segments


def guard_no_whole_long_image(img: np.ndarray, cfg: dict | None = None,
                              what: str = "OCR") -> None:
    """送入 OCR/模型前的硬校验：长图必须先切分。"""
    if is_long_image(img, cfg):
        raise ValueError(
            f"长图未切分，禁止整张送入 {what}（请先调用 split_long_image；"
            "长图直接识别会超限/丢字）")
