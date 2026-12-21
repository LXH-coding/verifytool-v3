"""OCR 版面几何：纠偏 / 表格线检测 / 行带列区间 / 无表格线兜底 / 表头行定位。

自 v1 pdf_ocr.py 迁移（经真实文件验证的几何规则）：
- 倾斜扫描件：横线投影集中度最大化搜索，集中度不升不纠（自校验）；
- 有表格线：横线→行带，竖线→列区间；
- 无竖线（网银截图）：按表头各项 x 中心切列（intervals_from_header）；
- 表头定位：band 内字段强命中计数，只在 bands[:6] 中找。
"""
from __future__ import annotations

import re

import cv2
import numpy as np

from ..config import load_config
from ..normalize.text import fuzzy_match, ratio
from ..parsers.header_map import field_indices

DESKEW_LIMIT_DEG = 4.0
DESKEW_STEP_DEG = 0.25
DESKEW_APPLY_DEG = 0.25
DESKEW_GAIN = 1.2
DESKEW_SEARCH_SIDE = 1400


def _binarize(img):
    """表格线检测/纠偏共用的二值图（前景=255）。"""
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
    return cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_MEAN_C,
                                 cv2.THRESH_BINARY_INV, 25, 15)


def _rotate(img, angle, interp=cv2.INTER_LINEAR, border_replicate=True):
    h, w = img.shape[:2]
    m = cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1.0)
    if border_replicate:
        return cv2.warpAffine(img, m, (w, h), flags=interp, borderMode=cv2.BORDER_REPLICATE)
    return cv2.warpAffine(img, m, (w, h), flags=interp,
                          borderMode=cv2.BORDER_CONSTANT, borderValue=0)


def _line_concentration(bw, topk=40):
    hl = cv2.morphologyEx(bw, cv2.MORPH_OPEN,
                          cv2.getStructuringElement(cv2.MORPH_RECT, (80, 1)))
    proj = hl.sum(axis=1) / 255.0
    return float(np.sort(proj)[-topk:].sum())


def estimate_skew(img):
    bw = _binarize(img)
    scale = min(1.0, DESKEW_SEARCH_SIDE / max(bw.shape[:2]))
    small = (cv2.resize(bw, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
             if scale < 1.0 else bw)
    base = _line_concentration(small)
    if base <= 0:
        return 0.0
    best_a, best_s = 0.0, base
    steps = int(round(2 * DESKEW_LIMIT_DEG / DESKEW_STEP_DEG)) + 1
    for i in range(steps):
        a = -DESKEW_LIMIT_DEG + i * DESKEW_STEP_DEG
        s = _line_concentration(_rotate(small, a, cv2.INTER_NEAREST,
                                        border_replicate=False))
        if s > best_s:
            best_a, best_s = a, s
    if abs(best_a) < DESKEW_APPLY_DEG or best_s < base * DESKEW_GAIN:
        return 0.0
    return round(best_a, 2)


def deskew(img):
    """返回 (纠偏后的图, 角度)。角度为 0 时原样返回；纠偏后的图必须用到底。"""
    angle = estimate_skew(img)
    if not angle:
        return img, 0.0
    return _rotate(img, angle), angle


def _group_lines(positions, gap=3):
    lines, cur = [], [positions[0]]
    for p in positions[1:]:
        if p - cur[-1] <= gap:
            cur.append(p)
        else:
            lines.append(round(sum(cur) / len(cur)))
            cur = [p]
    lines.append(round(sum(cur) / len(cur)))
    return lines


def detect_lines(img):
    """检测表格横/竖线，返回 (横线y列表, 竖线x列表)，按坐标升序。"""
    bw = _binarize(img)
    hl = cv2.morphologyEx(bw, cv2.MORPH_OPEN,
                          cv2.getStructuringElement(cv2.MORPH_RECT, (80, 1)))
    vl = cv2.morphologyEx(bw, cv2.MORPH_OPEN,
                          cv2.getStructuringElement(cv2.MORPH_RECT, (1, 80)))
    hproj = hl.sum(axis=1) / 255
    vproj = vl.sum(axis=0) / 255
    if hproj.max() < 10 or vproj.max() < 10:
        return [], []
    hys = np.where(hproj > 0.25 * hproj.max())[0]
    vxs = np.where(vproj > 0.25 * vproj.max())[0]
    if len(hys) == 0 or len(vxs) == 0:
        return [], []
    return _group_lines(list(hys)), _group_lines(list(vxs))


def build_bands(lines, min_size=18):
    return [(a, b) for a, b in zip(lines, lines[1:]) if b - a >= min_size]


def build_intervals(lines, min_size=15):
    return [(a, b) for a, b in zip(lines, lines[1:]) if b - a >= min_size]


def intervals_from_header(header_items, page_w):
    """没有竖线时用表头各项的 x 中心推出列区间（网银/业务系统截图）。"""
    its = sorted(header_items, key=lambda it: it["cx"])
    if len(its) < 2:
        return []
    mids = [(a["cx"] + b["cx"]) / 2 for a, b in zip(its, its[1:])]
    bounds = [0] + mids + [max(page_w, its[-1]["x1"])]
    return [(int(round(b0)), int(round(b1))) for b0, b1 in zip(bounds, bounds[1:])]


def fallback_grid(items):
    """无表格线时的兜底：按 y 聚类成行，列区间留空（由 intervals_from_header 兜）。"""
    if not items:
        return [], [], items
    heights = sorted(it["y1"] - it["y0"] for it in items)
    med_h = heights[len(heights) // 2] or 20
    order = sorted(items, key=lambda it: it["cy"])
    rows, cur = [], [order[0]]
    for it in order[1:]:
        if it["cy"] - cur[-1]["cy"] <= med_h * 0.6:
            cur.append(it)
        else:
            rows.append(cur)
            cur = [it]
    rows.append(cur)
    bands = [(min(it["y0"] for it in g) - 2, max(it["y1"] for it in g) + 2) for g in rows]
    return bands, [], items


def _header_variants(header):
    out = [header]
    condensed = re.sub(r"[（(][^（）()]*[）)]", "", header).strip()
    if condensed and condensed != header:
        out.append(condensed)
    return out


def all_header_keywords(cfg=None):
    cfg = cfg or load_config()
    kws = []
    for fcfg in (cfg.get("fields") or {}).values():
        kws.extend(fcfg.get("aliases") or [])
    if "序号" not in kws:
        kws.append("序号")
    return tuple(kws)


def _band_header_hits(band, items, cfg=None):
    y0, y1 = band
    kws = all_header_keywords(cfg)
    threshold = float((cfg or load_config()).get("thresholds", {}).get("ocr_header_fuzzy", 0.45))
    hits = 0
    for it in items:
        if y0 <= it["cy"] <= y1 and fuzzy_match(it["text"], kws, threshold):
            hits += 1
    return hits


def find_header_band(bands, items, cfg=None):
    best_idx, best_hits = None, 0
    for i, band in enumerate(bands[:6]):
        hits = _band_header_hits(band, items, cfg)
        if hits > best_hits:
            best_idx, best_hits = i, hits
    return best_idx


def _band_field_hits(band, items, cfg=None):
    """一个行带里强命中（包含关系）了几个不同字段。"""
    cfg = cfg or load_config()
    fields_cfg = cfg.get("fields") or {}
    y0, y1 = band
    fields = set()
    for it in items:
        if not (y0 <= it["cy"] <= y1):
            continue
        for field, fcfg in fields_cfg.items():
            if any(kw in it["text"] or it["text"] in kw
                   for kw in (fcfg.get("aliases") or [])):
                fields.add(field)
    return fields


def _row_field_hits(row_texts, cfg=None):
    """文本层版：一行单元格里强命中了几个不同字段。"""
    cfg = cfg or load_config()
    fields_cfg = cfg.get("fields") or {}
    fields = set()
    for text in row_texts:
        if not text:
            continue
        for field, fcfg in fields_cfg.items():
            if any(kw in text or text in kw for kw in (fcfg.get("aliases") or [])):
                fields.add(field)
                break
    return fields


def remap_columns(cur_intervals, prior_columns):
    """把上一页的列定义按 x 区间重叠对位到当前页（无表头页）。"""
    pairs = []
    for pc in prior_columns:
        px0, px1 = pc["interval"]
        for ci, (cx0, cx1) in enumerate(cur_intervals):
            ov = min(px1, cx1) - max(px0, cx0)
            if ov > 0:
                pairs.append((ov, pc["idx"], ci))
    pairs.sort(reverse=True)
    used_p, used_c, assign = set(), set(), {}
    for _ov, pi, ci in pairs:
        if pi in used_p or ci in used_c:
            continue
        used_p.add(pi)
        used_c.add(ci)
        assign[pi] = ci
    columns, prior_to_new = [], {}
    for pc in sorted(prior_columns, key=lambda c: c["idx"]):
        ci = assign.get(pc["idx"])
        if ci is None:
            continue
        prior_to_new[pc["idx"]] = len(columns)
        columns.append({"idx": len(columns), "interval": cur_intervals[ci],
                        "header": pc["header"]})
    return columns, prior_to_new


def reuse_prior_columns(prior_columns, page_w=None, prior_w=None):
    """无表格线续段：直接沿用上一段列区间（宽度不同按比例缩放）。

    返回 ``(columns, prior_to_new, intervals)``。列定义与顺序 1:1 保留，
    不丢列、不合并相邻列（避免金额列吞并交易笔数等串列问题）。
    """
    scale = 1.0
    try:
        if page_w and prior_w and float(prior_w) > 0:
            scale = float(page_w) / float(prior_w)
    except (TypeError, ValueError):
        scale = 1.0
    columns, prior_to_new, intervals = [], {}, []
    for pc in sorted(prior_columns or [], key=lambda c: int(c.get("idx", 0))):
        iv = pc.get("interval") or (0, 0)
        x0 = int(round(float(iv[0]) * scale))
        x1 = int(round(float(iv[1]) * scale))
        if page_w:
            pw = int(page_w)
            x0 = max(0, min(pw, x0))
            x1 = min(pw, max(x0 + 1, x1))
        idx = len(columns)
        prior_to_new[int(pc.get("idx", idx))] = idx
        intervals.append((x0, x1))
        columns.append({"idx": idx, "interval": (x0, x1),
                        "header": pc.get("header") or f"第{idx + 1}列"})
    return columns, prior_to_new, intervals


def map_columns(items, band, intervals, cfg=None):
    """表头行内条目按列区间归位 → (columns, field_col)。"""
    cfg = cfg or load_config()
    col_texts = {i: [] for i in range(len(intervals))}
    for it in items:
        if not (band[0] <= it["cy"] <= band[1]):
            continue
        for i, (x0, x1) in enumerate(intervals):
            if x0 <= it["cx"] <= x1:
                col_texts[i].append(it)
                break
    columns = []
    for i in range(len(intervals)):
        got = sorted(col_texts[i], key=lambda it: it["x0"])
        name = "".join(t["text"] for t in got) or f"第{i + 1}列"
        if name in [c["header"] for c in columns]:
            name = f"{name}#{i + 1}"
        columns.append({"idx": i, "interval": intervals[i], "header": name})
    field_col = field_indices([c["header"] for c in columns], cfg)
    return columns, field_col


def looks_like_repeat_header(band_items, columns):
    """这一带的内容是不是「下一张表的表头」而不是数据行。"""
    heads = [str(c["header"]) for c in (columns or []) if c.get("header")]
    if len(heads) < 2:
        return False
    hit = 0
    for it in band_items:
        t = (it.get("text") or "").strip()
        if len(t) < 2:
            continue
        if any(t in h or h in t for h in heads):
            hit += 1
    return hit >= 2
