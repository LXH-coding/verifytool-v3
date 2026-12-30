"""RapidOCR 3.x 引擎封装（自 v1 pdf_ocr.py 迁移）。

- 双引擎：全页引擎（PP-OCRv6 small 做版面定位）+ 单元格裁剪引擎
  （det small / rec medium，Det.limit_type=max / 关 cls / 关输入预处理）；
- 裁剪引擎处理单行单元格文本：默认关闭 det，按前景包围盒收紧后按批/单格调用
  RapidOCR.recognize_txt，避免逐格重复检测与逐次推理开销；
- 同一时刻只允许一个推理（onnxruntime 会话非线程安全）；引擎惰性构造走双重检查；
- ocr_items 返回带坐标与 score 的文本框；ocr_crop_scored(_batch) 返回单元格文本与置信度。
"""
from __future__ import annotations

import logging
import threading
import time

import numpy as np

from ..config import load_config
from ..normalize.text import clean_ocr_text

logger = logging.getLogger("verifytool.ocr")

_ENGINE = None
_CROP_ENGINE = None
_OCR_LOCK = threading.RLock()
_OCR_HOLDER: list[str | None] = [None]
_BLANK_GRAY = 235


def _engine_params(crop_mode: bool = False, cfg: dict | None = None) -> dict:
    cfg = cfg or load_config()
    oc = cfg.get("ocr_engine") or {}
    if crop_mode:
        from rapidocr.utils.typings import ModelType
        return {
            "Det.limit_side_len": 736,
            "Det.limit_type": "max",
            "Global.use_preprocess_img": False,
            "Global.log_level": "warning",
            "Global.use_cls": False,
            "Global.use_det": bool(oc.get("crop_use_det", False)),
            "Rec.model_type": ModelType.MEDIUM,
            "Rec.rec_batch_num": max(1, int(oc.get("crop_rec_batch_num", 8))),
        }
    return {
        "Det.limit_side_len": int(oc.get("fullpage_det_limit_side", 736)),
        "Det.limit_type": str(oc.get("fullpage_det_limit_type", "max")),
        "Global.use_preprocess_img": False,
        "Global.log_level": "warning",
    }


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


def _run_locked(fn):
    """串行化推理调用（唯一允许触碰引擎的入口）。"""
    t0 = time.monotonic()
    if not _OCR_LOCK.acquire(blocking=False):
        holder = _OCR_HOLDER[0] or "?"
        _OCR_LOCK.acquire()
        logger.debug("[ocr] %s 等待 %d ms（%s 正在推理）",
                     threading.current_thread().name,
                     int((time.monotonic() - t0) * 1000), holder)
    _OCR_HOLDER[0] = threading.current_thread().name
    try:
        return fn()
    finally:
        _OCR_HOLDER[0] = None
        _OCR_LOCK.release()


def _infer(engine, img, use_det=None):
    def call():
        if use_det is None:
            return engine(img)
        return engine(img, use_det=use_det)
    return _normalize_output(_run_locked(call))


def _infer_rec_batch(engine, imgs: list):
    """批量识别多张单行裁剪图（不跑 det/cls，内部自动按 rec_batch_num 分批）。"""
    if not imgs:
        return []
    try:
        res = _run_locked(lambda: engine.recognize_txt(list(imgs)))
    except Exception as e:
        logger.warning("裁剪批量识别失败：%s", e)
        return [("", 0.0)] * len(imgs)
    txts = getattr(res, "txts", None)
    if txts is None:
        return [("", 0.0)] * len(imgs)
    txts = list(txts)
    scores = list(getattr(res, "scores", None) or [])
    out = []
    for i in range(len(imgs)):
        text = txts[i] if i < len(txts) else ""
        score = float(scores[i]) if i < len(scores) else 0.0
        out.append((text, score))
    return out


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


def _crop_region(img, x0, x1, y0, y1, scale: float = 1):
    import cv2
    h, w = img.shape[:2]
    crop = img[max(0, int(y0)):min(h, int(y1)),
               max(0, int(x0)):min(w, int(x1))]
    if crop.size == 0:
        return None
    if scale != 1:
        crop = cv2.resize(crop, None, fx=scale, fy=scale,
                          interpolation=cv2.INTER_CUBIC)
    return crop


def _crop_has_ink(crop) -> bool:
    """保守判断裁剪区是否有前景（空白格直接跳过，避免无效 OCR）。"""
    if crop is None or crop.size == 0:
        return False
    if crop.ndim == 3:
        import cv2
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    else:
        gray = crop
    return bool(np.any(gray < _BLANK_GRAY))


def _tighten_crop(crop):
    """按前景像素包围盒收紧裁剪图（等价于原 det 对单行单元格的紧框，不跑检测模型）。"""
    if crop is None or crop.size == 0:
        return None
    if crop.ndim == 3:
        import cv2
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    else:
        gray = crop
    mask = gray < 200
    if not np.any(mask):
        mask = gray < _BLANK_GRAY
    if not np.any(mask):
        return None
    # 去掉裁剪区边缘残留的表格横/竖线，避免包围盒被拉成整格
    try:
        import cv2
        h, w = gray.shape[:2]
        bw = (mask.astype(np.uint8)) * 255
        hl = cv2.morphologyEx(
            bw, cv2.MORPH_OPEN,
            cv2.getStructuringElement(cv2.MORPH_RECT, (max(8, w // 3), 1)))
        vl = cv2.morphologyEx(
            bw, cv2.MORPH_OPEN,
            cv2.getStructuringElement(cv2.MORPH_RECT, (1, max(8, h // 3))))
        cleaned = cv2.bitwise_and(mask.astype(np.uint8),
                                  cv2.bitwise_not(cv2.bitwise_or(hl, vl)))
        if np.any(cleaned):
            mask = cleaned.astype(bool)
    except Exception:
        pass
    h, w = gray.shape[:2]
    # 按行/列投影裁掉孤立噪点（扫描件边角残留），只保留文字主体区域
    rc = mask.sum(axis=1)
    cc = mask.sum(axis=0)
    mask[rc > 0.6 * w, :] = False
    mask[:, cc > 0.6 * h] = False
    rc = mask.sum(axis=1)
    cc = mask.sum(axis=0)
    if rc.max() == 0 or cc.max() == 0:
        return None
    # 动态阈值：以最密集文字行的投影为基准，过滤稀疏噪点/线残影
    rthr = max(3, int(rc.max() * 0.25))
    cthr = max(3, int(cc.max() * 0.25))
    rows = np.where(rc > rthr)[0]
    cols = np.where(cc > cthr)[0]
    if len(rows) == 0 or len(cols) == 0:
        ys, xs = np.where(mask)
        if len(ys) == 0:
            return None
        y_min, y_max = int(ys.min()), int(ys.max())
        x_min, x_max = int(xs.min()), int(xs.max())
    else:
        y_min, y_max = int(rows[0]), int(rows[-1])
        x_min, x_max = int(cols[0]), int(cols[-1])
    pad = 3
    y0 = max(0, y_min - pad)
    y1 = min(h, y_max + pad + 1)
    x0 = max(0, x_min - pad)
    x1 = min(w, x_max + pad + 1)
    return crop[y0:y1, x0:x1]


def _engine_det_enabled(engine) -> bool:
    try:
        return bool(engine.cfg.Global.use_det)
    except Exception:
        return False


def _rec_with_det(engine, crop):
    """有表格线页面：单格走 det+rec（复刻旧裁剪路径的紧框效果）。"""
    res, _ = _infer(engine, crop, use_det=True)
    if not res:
        return "", 0.0
    parts = sorted(res, key=lambda r: min(p[0] for p in r[0]))
    text = clean_ocr_text("".join(t for _, t, _ in parts))
    if not text:
        return "", 0.0
    total_len = sum(len(t) for _, t, _ in parts) or 1
    conf = sum(float(s) * len(t) for _, t, s in parts) / total_len
    return text, float(conf)


def crop_has_ink(img, x0, x1, y0, y1) -> bool:
    """裁剪区域是否有前景（img 为 None 时保守返回 True）。"""
    if img is None:
        return True
    return _crop_has_ink(_crop_region(img, x0, x1, y0, y1, 1))


def ocr_header_cell_scored(engine, img, x0, x1, y0, y1, scale: float = 2):
    """表头单元格 det+rec 精识（多行/断行表头用），返回 (text, score)。"""
    crop = _crop_region(img, x0, x1, y0, y1, scale)
    if crop is None or not _crop_has_ink(crop):
        return "", 0.0
    if _engine_det_enabled(engine):
        return _rec_with_det(engine, crop)
    res, _ = _infer(engine, crop, use_det=True)
    if not res:
        return "", 0.0
    parts = sorted(res, key=lambda r: min(p[0] for p in r[0]))
    text = clean_ocr_text("".join(t for _, t, _ in parts))
    if not text:
        return "", 0.0
    total_len = sum(len(t) for _, t, _ in parts) or 1
    conf = sum(float(s) * len(t) for _, t, s in parts) / total_len
    return text, float(conf)


def ocr_crop_scored_batch(engine, img, specs, batch_size: int | None = None,
                          use_det: bool | None = None):
    """批量裁剪 + 单行识别：specs = [(x0,x1,y0,y1,scale), ...] → [(text, conf), ...]。

    use_det=True 时（有表格线的扫描页）对每个单元格走 det+rec；否则单行裁剪
    直接走 rec（配合前景包围盒收紧），按批识别。
    """
    if not specs:
        return []
    results = [("", 0.0)] * len(specs)
    pending = []
    for i, spec in enumerate(specs):
        x0, x1, y0, y1 = spec[:4]
        scale = spec[4] if len(spec) > 4 else 1
        crop = _crop_region(img, x0, x1, y0, y1, scale)
        if crop is None or not _crop_has_ink(crop):
            continue
        pending.append((i, crop))
    if not pending:
        return results
    det_mode = _engine_det_enabled(engine) if use_det is None else bool(use_det)
    if det_mode:
        for idx, crop in pending:
            text, score = _rec_with_det(engine, crop)
            if text:
                results[idx] = (text, score)
        return results
    # 原 det 会对单行单元格再做紧框；无 det 时用前景包围盒近似收紧，避免整格留白稀释文字
    tightened = []
    for idx, crop in pending:
        tight = _tighten_crop(crop)
        if tight is not None:
            tightened.append((idx, tight))
    pending = tightened
    if not pending:
        return results
    bs = max(1, int(batch_size or 256))
    for start in range(0, len(pending), bs):
        chunk = pending[start:start + bs]
        pairs = _infer_rec_batch(engine, [c for _, c in chunk])
        for (idx, _crop), (text, score) in zip(chunk, pairs):
            cleaned = clean_ocr_text(text or "")
            if cleaned:
                results[idx] = (cleaned, float(score))
    return results


def ocr_crop_scored(engine, img, x0, x1, y0, y1, scale: float = 1):
    """裁剪单元格区域后 OCR → (文本, 置信度)。"""
    return ocr_crop_scored_batch(engine, img, [(x0, x1, y0, y1, scale)],
                                 batch_size=1)[0]


def ocr_crop(engine, img, x0, x1, y0, y1, scale: int = 1) -> str:
    """兼容旧接口：只返回文本。"""
    return ocr_crop_scored(engine, img, x0, x1, y0, y1, scale)[0]
