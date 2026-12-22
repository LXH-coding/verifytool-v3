"""RapidOCR 3.x 引擎封装（自 v1 pdf_ocr.py 迁移）。

- 双引擎：全页引擎（PP-OCRv6 small 做版面定位）+ 单元格裁剪引擎
  （det small / rec medium，Det.limit_type=max / 关 cls / 关输入预处理）；
- 同一时刻只允许一个推理（onnxruntime 会话非线程安全）；引擎惰性构造走双重检查；
- ocr_items 返回带坐标与 score 的文本框；ocr_crop 返回单元格文本与置信度。
"""
from __future__ import annotations

import logging
import threading
import time

import numpy as np

from ..normalize.text import clean_ocr_text

logger = logging.getLogger("verifytool.ocr")

_ENGINE = None
_CROP_ENGINE = None
_OCR_LOCK = threading.RLock()
_OCR_HOLDER: list[str | None] = [None]


def _engine_params(crop_mode: bool = False) -> dict:
    params = {
        "Det.limit_side_len": 736,
        "Det.limit_type": "max",
        "Global.use_preprocess_img": False,
        "Global.log_level": "warning",
    }
    if crop_mode:
        from rapidocr.utils.typings import ModelType
        params["Global.use_cls"] = False
        params["Rec.model_type"] = ModelType.MEDIUM
    return params


def _new_engine(crop_mode: bool = False):
    from rapidocr import RapidOCR
    return RapidOCR(params=_engine_params(crop_mode))


def _normalize_output(res):
    """RapidOCR 3.x 的 RapidOCROutput → ([(box, text, score)], elapse)。"""
    if res is None or getattr(res, "txts", None) is None:
        return None, 0.0
    boxes = getattr(res, "boxes", None)
    items = []
    for i, text in enumerate(res.txts):
        box = boxes[i] if boxes is not None and i < len(boxes) else None
        if box is None:
            continue
        items.append(([[float(p[0]), float(p[1])] for p in np.asarray(box)],
                      text, float(res.scores[i])))
    return items, getattr(res, "elapse", 0.0) or 0.0


def get_ocr_engine():
    global _ENGINE
    if _ENGINE is None:
        with _OCR_LOCK:
            if _ENGINE is None:
                _ENGINE = _new_engine()
    return _ENGINE


def get_crop_engine():
    global _CROP_ENGINE
    if _CROP_ENGINE is None:
        with _OCR_LOCK:
            if _CROP_ENGINE is None:
                _CROP_ENGINE = _new_engine(crop_mode=True)
    return _CROP_ENGINE


def _infer(engine, img):
    """串行化的推理调用（唯一允许触碰引擎的入口）。"""
    t0 = time.monotonic()
    if not _OCR_LOCK.acquire(blocking=False):
        holder = _OCR_HOLDER[0] or "?"
        _OCR_LOCK.acquire()
        logger.debug("[ocr] %s 等待 %d ms（%s 正在推理）",
                     threading.current_thread().name,
                     int((time.monotonic() - t0) * 1000), holder)
    _OCR_HOLDER[0] = threading.current_thread().name
    try:
        return _normalize_output(engine(img))
    finally:
        _OCR_HOLDER[0] = None
        _OCR_LOCK.release()


def ocr_items(engine, img, scale_back: float = 1.0) -> list[dict]:
    """整图 OCR，返回文本框列表；scale_back 把降采样坐标还原到原图。"""
    res, _ = _infer(engine, img)
    items = []
    if not res:
        return items
    for box, text, score in res:
        xs = [p[0] * scale_back for p in box]
        ys = [p[1] * scale_back for p in box]
        text = clean_ocr_text(text)
        if not text:
            continue
        items.append({
            "x0": min(xs), "x1": max(xs), "y0": min(ys), "y1": max(ys),
            "cx": (min(xs) + max(xs)) / 2, "cy": (min(ys) + max(ys)) / 2,
            "text": text, "score": float(score),
        })
    return items


def ocr_crop_scored(engine, img, x0, x1, y0, y1, scale: float = 1):
    """裁剪单元格区域后 OCR → (文本, 置信度)。"""
    import cv2
    h, w = img.shape[:2]
    crop = img[max(0, int(y0)):min(h, int(y1)), max(0, int(x0)):min(w, int(x1))]
    if crop.size == 0:
        return "", 0.0
    if scale != 1:
        crop = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    res, _ = _infer(engine, crop)
    if not res:
        return "", 0.0
    parts = sorted(res, key=lambda r: min(p[0] for p in r[0]))
    text = clean_ocr_text("".join(t for _, t, _ in parts))
    total_len = sum(len(t) for _, t, _ in parts) or 1
    conf = sum(float(s) * len(t) for _, t, s in parts) / total_len
    return text, float(conf)


def ocr_crop(engine, img, x0, x1, y0, y1, scale: int = 1) -> str:
    """兼容旧接口：只返回文本。"""
    return ocr_crop_scored(engine, img, x0, x1, y0, y1, scale)[0]
