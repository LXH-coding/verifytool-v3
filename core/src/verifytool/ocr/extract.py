"""OCR 提取主流程（本地 RapidOCR + OpenCV 版面几何，接入 v3 统一数据契约）。

产出 `Extraction`：每条 Record 的每个字段都是 `FieldValue`（source=ocr/text、
confidence 来自 OCR 置信度、normalized/valid 来自确定性校验层）。
长图在入口处切分；PDF 每页按真实页码计（页内分段号放 meta["seg"]），
独立图片按长图段序号计；每段独立诊断后按页合并，并计算扫描页风险标记，
由本地质量守卫（见 ocr/quality.py）对风险页与歧义字段做确定性降级。
"""
from __future__ import annotations

import logging
import re

import cv2

from ..config import load_config
from ..errors import CancelledError
from ..models import Extraction, FieldValue, Record
from ..normalize.text import clean_ocr_text, fuzzy_match, normalize_digits, parse_amount
from ..parsers import kinds
from ..parsers.header_map import field_indices as _field_indices
from ..record_rules import is_record_row
from ..validators.fields import validate_field
from .engine import (
    crop_has_ink, get_crop_engine, get_ocr_engine, ocr_crop_scored,
    ocr_crop_scored_batch, ocr_header_cell_scored, ocr_items,
)
from .layout import (
    _band_field_hits, _row_field_hits, anchor_bands_from_column, build_bands,
    build_intervals, deskew, detect_lines, fallback_grid, find_header_band,
    intervals_from_header, looks_like_repeat_header, map_columns, remap_columns,
    reuse_prior_columns,
)
from .long_image import guard_no_whole_long_image, split_long_image
from .quality import AMBIGUOUS_NOTE, apply_local_quality_guard, downgrade_field
from .source import (
    image_text_height, imread_unicode, no_rows_message, open_source, render_page,
)

logger = logging.getLogger("verifytool.ocr")

HEADER_SCAN_PAGES = 3
HEADER_MIN_FIELDS = 2
_NAME_MAX_LEN = 16


# ---------------------------------------------------------------- 字段构造

def _make_field(field: str, raw: str, score: float, cfg: dict, source: str = "ocr") -> FieldValue:
    raw = "" if raw is None else str(raw)
    valid, normalized, notes = validate_field(field, raw, cfg)
    conf = float(score) if raw.strip() else 0.0
    return FieldValue(raw=raw, normalized=normalized if normalized is not None else "",
                      source=source, confidence=conf, valid=valid, notes=list(notes))


def _name_plausible(text):
    t = clean_ocr_text(text)
    if not t or len(t) > _NAME_MAX_LEN:
        return False
    han = sum(1 for ch in t if "\u4e00" <= ch <= "\u9fff")
    return han >= 2 and han >= len(t) - 1


def _pick_cell(field, refined, fallback, cfg=None):
    cfg = cfg or load_config()
    if field == "name":
        for cand in (refined, fallback):
            if _name_plausible(cand):
                return cand
        return refined or fallback
    if field == "account":
        vcfg = ((cfg.get("validation") or {}).get("account") or {})
        lo, hi = int(vcfg.get("min_len", 14)), int(vcfg.get("max_len", 22))
        for cand in (refined, fallback):
            digits = normalize_digits(cand)
            if lo <= len(digits) <= hi:
                return cand
        return refined or fallback
    if field == "amount":
        for cand in (refined, fallback):
            if parse_amount(cand) is not None:
                return cand
        return refined or fallback
    return refined or fallback


def _fallback_needs_refine(field, text, score, cfg, trust_conf, item_count, overflow):
    """全页 fallback 是否足够可信（可信则跳过裁剪精识直接采信）。"""
    if not (text or "").strip():
        return True
    if float(score or 0.0) < trust_conf:
        return True
    if item_count != 1 or overflow:
        return True
    if field == "name":
        if not _name_plausible(text):
            return True
    elif field in ("account", "amount"):
        valid, _norm, _notes = validate_field(field, text, cfg)
        if valid is False:
            return True
    return False


def _resolve_refined_cell(field, refined, s2, fallback, fallback_score,
                          second, s3, cfg) -> tuple[str, float, bool]:
    """合并 2x 精识 / 行带 fallback / 3x 复核候选 → (文本, 置信度, 是否歧义)。"""
    if refined and refined == fallback:
        return refined, max(s2, fallback_score), False
    vals = [v for v in (refined, fallback, second) if v]
    ambiguous = len(vals) >= 2 and len(set(vals)) == len(vals)
    if second and second == fallback:
        pick = _pick_cell(field, fallback, refined, cfg)
        if pick == fallback:
            return pick, fallback_score, ambiguous
        return pick, (max(s2, s3) if pick == refined else s2), ambiguous
    pick = _pick_cell(field, refined, fallback, cfg)
    if pick and pick == refined:
        return pick, (max(s2, s3) if second and second == refined else s2), ambiguous
    if pick and pick == fallback:
        return pick, fallback_score, ambiguous
    return pick, s2, ambiguous


def _refine_cell_scored(engine, img, x0, x1, band, fallback, fallback_score,
                        field, cfg) -> tuple[str, float, bool]:
    """单格精识 + 分歧复核（兼容入口；_scan_rows 走批量等价路径）。"""
    y0, y1 = band
    refined, s2 = ocr_crop_scored(engine, img, x0 + 2, x1 - 2, y0 + 2, y1 - 2, scale=2)
    second, s3 = "", 0.0
    if not (refined and refined == fallback):
        second, s3 = ocr_crop_scored(engine, img, x0 + 2, x1 - 2, y0 + 2, y1 - 2, scale=3)
    return _resolve_refined_cell(field, refined, s2, fallback, fallback_score,
                                 second, s3, cfg)


def _items_in_band_interval_scored(items, band, interval):
    """行带×列区间内文本拼接（按 x 排序），返回 (文本, 加权平均置信度)。"""
    y0, y1 = band
    x0, x1 = interval
    got = [it for it in items if y0 <= it["cy"] <= y1 and x0 <= it["cx"] <= x1]
    got.sort(key=lambda it: it["x0"])
    text = "".join(it["text"] for it in got)
    if not got:
        return text, 0.0
    total_len = sum(len(it["text"]) for it in got) or 1
    conf = sum(float(it["score"]) * len(it["text"]) for it in got) / total_len
    return clean_ocr_text(text), float(conf)


def _item_nearest(items, band, cx, exclude):
    y0, y1 = band
    cand = [it for it in items if y0 <= it["cy"] <= y1 and it["text"] not in exclude]
    if not cand:
        return ""
    best = min(cand, key=lambda it: abs(it["cx"] - cx))
    return best["text"] if abs(best["cx"] - cx) < 60 else ""


# ---------------------------------------------------------------- 每段诊断与页级风险

def _new_scan_diag() -> dict:
    """一个扫描段（或长图段）的独立诊断（不与其它段共享字典）。"""
    return {
        "source": "ocr", "no_grid": False, "cols_from_header": 0,
        "used_prior_columns": False, "remap_dropped": 0,
        "rows": 0, "dropped_rows": 0, "non_person_rows": 0,
        "skipped_after_total": 0, "repeat_headers": 0,
        "invalid_fields": 0, "ambiguous_cells": 0, "cross_column_items": 0,
        "errors": [],
    }


_SUM_DIAG_KEYS = ("rows", "dropped_rows", "non_person_rows", "skipped_after_total",
                  "skipped", "repeat_headers", "invalid_fields", "ambiguous_cells",
                  "cross_column_items")


def _merge_page_diag(seg_diags: list[dict], page: int,
                     segments_meta: list[dict] | None = None) -> dict:
    """把同一页的多个扫描段 diag 合并为一条页级 diag（计数求和、flags OR）。"""
    seg_diags = [d for d in (seg_diags or []) if d]
    merged: dict = {"page": page, "source": "ocr"}
    for k in _SUM_DIAG_KEYS:
        merged[k] = sum(int(d.get(k, 0) or 0) for d in seg_diags)
    merged["no_grid"] = any(bool(d.get("no_grid")) for d in seg_diags)
    merged["cols_from_header"] = max(
        (int(d.get("cols_from_header", 0) or 0) for d in seg_diags), default=0)
    merged["used_prior_columns"] = any(bool(d.get("used_prior_columns")) for d in seg_diags)
    merged["remap_dropped"] = sum(int(d.get("remap_dropped", 0) or 0) for d in seg_diags)
    hf = [int(d["header_fields"]) for d in seg_diags
          if d.get("header_fields") is not None]
    if hf:
        merged["header_fields"] = max(hf)
    errs: list[str] = []
    for d in seg_diags:
        errs.extend(str(e) for e in (d.get("errors") or []))
    merged["errors"] = errs
    widths = [int(d["img_w"]) for d in seg_diags if d.get("img_w")]
    if widths:
        merged["img_w"] = max(widths)
    heights = [int(d["img_h"]) for d in seg_diags if d.get("img_h")]
    if heights:
        merged["img_h"] = sum(heights)
    pxs = [float(d["text_px"]) for d in seg_diags if d.get("text_px") is not None]
    if pxs:
        merged["text_px"] = max(pxs)
    skews = [float(d["skew_deg"]) for d in seg_diags if d.get("skew_deg")]
    if skews:
        merged["skew_deg"] = max(skews, key=abs)
    term = [d["terminated"] for d in seg_diags if d.get("terminated")]
    if term:
        merged["terminated"] = term[0]
    merged["segments"] = list(segments_meta or [])
    return merged


def _page_risk_flags(d: dict) -> list[str]:
    """扫描页风险标记（仅 source=="ocr" 页；文本层页不参与）。

    无网格截图/长图续段并不天然是风险：首段能由表头稳定推列
    （header_fields≥2 且列数≥3），或续段无表头但完整复用上一段列定义
    （remap_dropped=0 且有数据行）时，视为布局可靠，不触发质量守卫降级；
    只有列推导不可靠/丢列/校验或串列指标超阈值时才打风险标记。
    """
    if not d or d.get("source") != "ocr":
        return []
    flags: list[str] = []
    rows = int(d.get("rows", 0) or 0)
    dropped = int(d.get("dropped_rows", 0) or 0)
    non_person = int(d.get("non_person_rows", 0) or 0)
    invalid = int(d.get("invalid_fields", 0) or 0)
    ambiguous = int(d.get("ambiguous_cells", 0) or 0)
    cross = int(d.get("cross_column_items", 0) or 0)
    used_prior = bool(d.get("used_prior_columns"))
    remap_dropped = int(d.get("remap_dropped", 0) or 0)
    header_fields = d.get("header_fields")
    cols_from_header = int(d.get("cols_from_header", 0) or 0)
    if used_prior:
        layout_ok = rows > 0 and remap_dropped == 0
    else:
        layout_ok = bool(header_fields is not None
                         and int(header_fields or 0) >= 2
                         and cols_from_header >= 3)
    if d.get("no_grid") and not layout_ok:
        flags.append("no_grid")
    no_header = False
    if used_prior:
        # 续段完整复用上一段列定义是长图/多页常态；仅丢列或无数据行时算风险
        no_header = remap_dropped > 0 or rows <= 0
    elif header_fields is not None:
        no_header = int(header_fields or 0) < 2
    if no_header:
        flags.append("no_header")
    total_rows = rows + dropped + non_person
    col_risk = bool(
        remap_dropped > 0
        or (rows > 0 and invalid / (rows * 3) >= 0.2)
        or (total_rows > 0 and (dropped + non_person) / total_rows >= 0.2)
        or (rows > 0 and ambiguous / (rows * 3) >= 0.1)
        or cross >= 2
        or (rows > 0 and cross / rows >= 0.05)
    )
    if col_risk:
        flags.append("column_risk")
    if d.get("errors") or d.get("terminated"):
        flags.append("failed")
    return flags


def _err_text(e: Exception) -> str:
    s = str(e).strip()
    return s if s else f"{type(e).__name__}"


def _no_rows_error(path, page_diags, errors) -> ValueError:
    msg = no_rows_message(path, page_diags)
    if errors:
        msg += "（" + "；".join(str(e) for e in errors[:2]) + "）"
    return ValueError(msg)


# ---------------------------------------------------------------- 扫描件/图片单页

def _check_cancel(should_cancel) -> None:
    if should_cancel is not None and should_cancel():
        raise CancelledError("已取消")


def _scan_rows(page, seg, img, bands, intervals, columns, field_col, items,
               first_data_band, cfg, diag=None, progress=None, has_grid=False,
               should_cancel=None):
    """从行带中提取数据行 → (records, total_fv, columns, field_col)。

    单元格精识按行带收集后两阶段批量识别：先整批 2x，再只对「2x 与行带
    fallback 不一致 / 2x 为空且有前景」的格子整批 3x；结果与逐格
    `_refine_cell_scored` 完全等价。每行带与批次边界检查 should_cancel。
    """
    rows, total_fv = [], None
    plans = []
    trust_conf = float((cfg.get("ocr_engine") or {}).get(
        "fullpage_trust_confidence", 0.90))
    for bi, band in enumerate(bands):
        _check_cancel(should_cancel)
        if bi < first_data_band:
            continue
        band_items = [it for it in items if band[0] <= it["cy"] <= band[1]]
        if not band_items:
            continue
        band_text = "".join(it["text"] for it in band_items)
        if fuzzy_match(band_text, ("合计",), 0.5):
            amt_i = field_col.get("amount")
            if amt_i is not None:
                x0, x1 = intervals[amt_i]
                total_text, total_score = ocr_crop_scored(
                    get_crop_engine(), img, x0, x1, band[0], band[1])
                total_fv = _make_field("amount", total_text, total_score, cfg, "ocr")
            if diag is not None:
                diag["skipped_after_total"] = diag.get("skipped_after_total", 0) + sum(
                    1 for b in bands[bi + 1:]
                    if any(b[0] <= it["cy"] <= b[1] for it in items))
            break

        if looks_like_repeat_header(band_items, columns):
            if diag is not None:
                diag["repeat_headers"] = diag.get("repeat_headers", 0) + 1
            continue

        # 跨列粘连框（如“账号+开户行”连成一条长文本框）：按涉及的列区间分别裁剪精识，
        # 拆成列内独立文本框替换原粘连框，避免全页 fallback 取整串把字段吞串、并误标整页风险。
        cross_boxes = []
        for it in list(band_items):
            w = max(1.0, float(it["x1"]) - float(it["x0"]))
            hits = []
            for ci, (ix0, ix1) in enumerate(intervals):
                cw = max(1.0, float(ix1) - float(ix0))
                ov = min(float(it["x1"]), float(ix1)) - max(float(it["x0"]), float(ix0))
                if ov >= 0.2 * w and ov >= 0.35 * min(w, cw):
                    hits.append(ci)
            if len(hits) >= 2:
                cross_boxes.append((it, hits))

        band_field_items = list(items)
        resolved_boxes = 0
        for it, hit_cis in cross_boxes:
            if img is None:
                continue
            col_texts, col_sc = {}, {}
            for ci in hit_cis:
                x0, x1 = intervals[ci]
                if crop_has_ink(img, x0 + 2, x1 - 2, band[0] + 2, band[1] - 2):
                    t, s = ocr_crop_scored(get_crop_engine(), img, x0 + 2, x1 - 2,
                                           band[0] + 2, band[1] - 2, scale=2)
                else:
                    t, s = "", 0.0
                col_texts[ci] = t
                col_sc[ci] = s
            band_field_items = [x for x in band_field_items if x is not it]
            for ci in hit_cis:
                band_field_items.append({
                    "x0": intervals[ci][0], "x1": intervals[ci][1],
                    "y0": band[0], "y1": band[1],
                    "cx": (intervals[ci][0] + intervals[ci][1]) / 2,
                    "cy": (band[0] + band[1]) / 2,
                    "text": col_texts[ci], "score": col_sc[ci],
                })
            resolved_boxes += 1
        if resolved_boxes:
            items = band_field_items
            band_items = [it for it in band_field_items if band[0] <= it["cy"] <= band[1]]

        if diag is not None:
            # 串列风险：未能消解的跨列重叠框才计入；已通过按列裁剪消解的不连坐整页
            for it in band_items:
                w = max(1.0, float(it["x1"]) - float(it["x0"]))
                hit = 0
                for (ix0, ix1) in intervals:
                    cw = max(1.0, float(ix1) - float(ix0))
                    ov = (min(float(it["x1"]), float(ix1))
                          - max(float(it["x0"]), float(ix0)))
                    if ov >= 0.2 * w and ov >= 0.35 * min(w, cw):
                        hit += 1
                if hit >= 2:
                    diag["cross_column_items"] = diag.get("cross_column_items", 0) + 1

        cols, col_scores = {}, {}
        for c in columns:
            text, sc = _items_in_band_interval_scored(items, band, c["interval"])
            cols[c["header"]] = text
            col_scores[c["header"]] = sc

        fields: dict[str, FieldValue] = {}
        tasks = []
        for field, col_i in field_col.items():
            if col_i is None:
                fields[field] = FieldValue(raw="", normalized="", source="ocr",
                                           confidence=0.0, valid=None,
                                           notes=["该字段未映射到列"])
                continue
            x0, x1 = intervals[col_i]
            header = columns[col_i]["header"]
            fallback = cols.get(header, "")
            fb_score = col_scores.get(header, 0.0)
            if field == "seq":
                header_cx = (x0 + x1) / 2
                val = _item_nearest(items, band, header_cx,
                                    exclude=[c["header"] for c in columns]) or fallback
                fields[field] = _make_field(field, val, fb_score or 0.9, cfg, "ocr")
                continue
            cell_items = [it for it in band_items if x0 <= it["cx"] <= x1]
            overflow = any(it["x0"] < x0 or it["x1"] > x1 for it in cell_items)
            # 有表格线页面（扫描件）全页 fallback 对账号数字串容易少/多一位，账号一律裁剪精识
            force_refine = bool(has_grid and field == "account")
            if not force_refine and not _fallback_needs_refine(
                    field, fallback, fb_score, cfg, trust_conf,
                    len(cell_items), overflow):
                fields[field] = _make_field(field, fallback, fb_score, cfg, "ocr")
                continue
            if not fallback and not crop_has_ink(
                    img, x0 + 2, x1 - 2, band[0] + 2, band[1] - 2):
                fields[field] = _make_field(field, "", 0.0, cfg, "ocr")
                continue
            tasks.append({
                "field": field, "x0": x0, "x1": x1,
                "y0": band[0], "y1": band[1],
                "fallback": fallback, "fb_score": fb_score,
                "refined": "", "s2": 0.0, "second": "", "s3": 0.0,
            })
            fields[field] = None
        plans.append({"band": band, "cols": cols, "col_scores": col_scores,
                      "fields": fields, "tasks": tasks})

    _check_cancel(should_cancel)
    all_tasks = [t for p in plans for t in p["tasks"]]
    if all_tasks:
        if progress:
            progress(f"正在本地 OCR 识别第 {page} 页/段（{len(plans)} 行 {len(all_tasks)} 格）…")
        oc = cfg.get("ocr_engine") or {}
        batch_size = max(1, int(oc.get("crop_batch_size", 256)))
        crop_engine = get_crop_engine()
        specs2 = [(t["x0"] + 2, t["x1"] - 2, t["y0"] + 2, t["y1"] - 2, 2)
                  for t in all_tasks]
        crop_use_det = bool(oc.get("crop_use_det", False))
        if crop_use_det:
            res2 = ocr_crop_scored_batch(crop_engine, img, specs2,
                                         batch_size=batch_size, use_det=True)
        else:
            res2 = ocr_crop_scored_batch(crop_engine, img, specs2,
                                         batch_size=batch_size)
        needs3 = []
        for t, (refined, s2) in zip(all_tasks, res2):
            t["refined"], t["s2"] = refined, s2
            if refined and refined == t["fallback"]:
                continue
            # 空白裁剪格（2x 与 fallback 都为空且无前景）直接短路，不跑 3x
            if (not refined and not t["fallback"]
                    and not crop_has_ink(img, t["x0"] + 2, t["x1"] - 2,
                                         t["y0"] + 2, t["y1"] - 2)):
                continue
            needs3.append(t)
        if needs3:
            _check_cancel(should_cancel)
            specs3 = [(t["x0"] + 2, t["x1"] - 2, t["y0"] + 2, t["y1"] - 2, 3)
                      for t in needs3]
            if crop_use_det:
                res3 = ocr_crop_scored_batch(crop_engine, img, specs3,
                                             batch_size=batch_size, use_det=True)
            else:
                res3 = ocr_crop_scored_batch(crop_engine, img, specs3,
                                             batch_size=batch_size)
            for t, (second, s3) in zip(needs3, res3):
                t["second"], t["s3"] = second, s3
        if progress:
            progress(f"第 {page} 页/段精识完成（{len(plans)} 行）")

    for plan in plans:
        fields = plan["fields"]
        for t in plan["tasks"]:
            val, sc, ambiguous = _resolve_refined_cell(
                t["field"], t["refined"], t["s2"], t["fallback"], t["fb_score"],
                t["second"], t["s3"], cfg)
            if ambiguous and diag is not None:
                diag["ambiguous_cells"] = diag.get("ambiguous_cells", 0) + 1
            fields[t["field"]] = _make_field(t["field"], val, sc, cfg, "ocr")
            if ambiguous:
                downgrade_field(fields[t["field"]], cfg, AMBIGUOUS_NOTE)
            fv = fields[t["field"]]
            if diag is not None and fv.raw.strip() and fv.valid is False:
                diag["invalid_fields"] = diag.get("invalid_fields", 0) + 1

        cols, col_scores = plan["cols"], plan["col_scores"]
        # 精识后的字段值回写 raw_cols / col_scores：详情面板与后续映射覆盖都看到最终值
        for fld, ci in field_col.items():
            if ci is None or ci >= len(columns):
                continue
            hdr = columns[ci]["header"]
            if fld in fields:
                cols[hdr] = fields[fld].raw
                col_scores[hdr] = fields[fld].confidence
        confs = [fields[f].confidence for f in ("name", "account", "amount")
                 if fields.get(f) and fields[f].raw.strip()]
        row_conf = sum(confs) / len(confs) if confs else 0.0
        band = plan["band"]
        record = Record(
            row_no=0, page=page, fields=fields, source="ocr",
            confidence=row_conf, raw_cols=cols,
            meta={"y": band[0], "seg": seg, "col_conf": col_scores},
        )
        if is_record_row(record, cfg):
            rows.append(record)
        elif diag is not None:
            if record.fields.get("amount") and record.fields["amount"].raw:
                diag["non_person_rows"] = diag.get("non_person_rows", 0) + 1
            else:
                diag["dropped_rows"] = diag.get("dropped_rows", 0) + 1
    if diag is not None:
        diag["rows"] = diag.get("rows", 0) + len(rows)
    return rows, total_fv, columns, field_col


def _refine_header_cells(items, img, band, intervals, cfg):
    """整页 OCR 对窄列/断行表头易拆成多个文本框或漏检，导致表头名落错列区间；
    对表头行中「字段关键词可能命中但未命中」或拆分的单元格做 det+rec 精识合成单框。"""
    y0, y1 = band
    cell_engine = get_crop_engine()
    out = [it for it in items if not (y0 <= it["cy"] <= y1)]
    for x0, x1 in intervals:
        cell_items = [it for it in items if x0 <= it["cx"] <= x1 and y0 <= it["cy"] <= y1]
        has_field = bool(_band_field_hits(band, cell_items, cfg))
        if has_field and len(cell_items) <= 1:
            out.extend(cell_items)
            continue
        text, score = ocr_header_cell_scored(cell_engine, img, x0, x1, y0, y1)
        if text:
            out.append({"x0": x0, "x1": x1, "y0": y0, "y1": y1,
                        "cx": (x0 + x1) / 2, "cy": (y0 + y1) / 2,
                        "text": text, "score": score})
        else:
            out.extend(cell_items)
    return out


def _extract_scan_image(img, page, cfg, prior=None, diag=None, progress=None, seg=1,
                        should_cancel=None):
    """对一页（或长图的一段）BGR 图像做完整扫描件提取。"""
    _check_cancel(should_cancel)
    if diag is not None:
        for k, v in _new_scan_diag().items():
            diag.setdefault(k, v)
        diag["source"] = "ocr"
    img, skew = deskew(img)
    if skew and diag is not None:
        diag["skew_deg"] = skew
    if diag is not None:
        diag["img_w"], diag["img_h"] = img.shape[1], img.shape[0]
        diag["text_px"] = image_text_height(img)
    hlines, vlines = detect_lines(img)

    scale = 1.0
    work = img
    full_max = int((cfg.get("thresholds") or {}).get("ocr_fullpage_max_side", 2200))
    if max(img.shape[:2]) > full_max:
        scale = full_max / max(img.shape[:2])
        work = cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    # 硬约束：长图必须先切分（此处图像不应再是长图）
    guard_no_whole_long_image(work, cfg, what="RapidOCR")
    items = ocr_items(get_ocr_engine(), work, scale_back=1.0 / scale)

    has_grid = len(hlines) >= 3 and len(vlines) >= 4
    if has_grid:
        bands = build_bands(hlines)
        intervals = build_intervals(vlines)
    else:
        bands, intervals, items = fallback_grid(items)
        if diag is not None:
            diag["no_grid"] = True
    if not bands or not items:
        if diag is not None:
            diag["terminated"] = "本页未分出任何行（无表格线且行聚类失败）"
        return [], None, [], None

    header_band = find_header_band(bands, items, cfg)
    header_hits = 0
    if header_band is not None:
        header_hits = len(_band_field_hits(bands[header_band], items, cfg))
        if diag is not None:
            diag["header_fields"] = header_hits
    # 有上一段列定义时，先校验表头命中；数据行带里的假表头不能用来推列
    if header_band is not None and prior is not None and header_hits < 2:
        header_band = None
    if not intervals and header_band is not None:
        intervals = intervals_from_header(
            [it for it in items
             if bands[header_band][0] <= it["cy"] <= bands[header_band][1]],
            img.shape[1])
        if diag is not None:
            diag["cols_from_header"] = len(intervals)
    if header_band is not None and intervals:
        items = _refine_header_cells(items, img, bands[header_band], intervals, cfg)
        header_hits = len(_band_field_hits(bands[header_band], items, cfg))
        if diag is not None:
            diag["header_fields"] = header_hits
        # 有上一段列定义时，先校验表头命中；数据行带里的假表头不能用来推列
        if prior is not None and header_hits < 2:
            header_band = None
    if header_band is None and prior is not None:
        if intervals:
            # 有可靠表格线（或无网格残留区间）时按 x 区间重叠对位
            columns, p2n = remap_columns(intervals, prior["columns"])
            dropped = max(0, len(prior.get("columns") or []) - len(columns))
        else:
            # 无表格线续段：直接沿用上一段列区间/列定义（1:1 保留，避免串列）
            columns, p2n, intervals = reuse_prior_columns(
                prior.get("columns") or [], page_w=img.shape[1],
                prior_w=prior.get("img_w"))
            dropped = max(0, len(prior.get("columns") or []) - len(columns))
        field_col = {f: (p2n.get(pi) if pi is not None else None)
                     for f, pi in prior["field_col"].items()}
        if diag is not None:
            diag["used_prior_columns"] = True
            diag["remap_dropped"] = dropped
        if columns and not has_grid and intervals:
            acc_i = field_col.get("account")
            acc_iv = intervals[acc_i] if acc_i is not None else intervals[min(2, len(intervals) - 1)]
            ab = anchor_bands_from_column(items, (0, 0), acc_iv, img.shape[0])
            if len(ab) >= 5:
                bands = ab
        if columns:
            if progress:
                progress("本页无表头行，沿用第一页的列定义")
            return _scan_rows(page, seg, img, bands, intervals, columns, field_col,
                              items, first_data_band=0, cfg=cfg, diag=diag,
                              progress=progress, has_grid=has_grid,
                              should_cancel=should_cancel)
        raise ValueError(
            f"第 {page} 页未能沿用第一页的列定义（列数差异过大：本页 "
            f"{len(intervals)} 列 / 第一页 {len(prior['columns'])} 列），"
            "请确认各页是同一张表的连续页")

    if header_band is None:
        logger.info("第 %d 页未识别到表头行: hlines=%d vlines=%d items=%d bands=%d",
                    page, len(hlines), len(vlines), len(items), len(bands))
        raise ValueError(
            f"第 {page} 页未识别到表头行（需包含 姓名/账号/金额 等表头字样），"
            "请确认这是明细表（扫描件、导出图或截图），或图像质量是否过差")
    columns, field_col = map_columns(items, bands[header_band], intervals, cfg)
    if not has_grid and field_col.get("account") is not None:
        ab = anchor_bands_from_column(
            items, bands[header_band], intervals[field_col["account"]], img.shape[0])
        # 无表格线截图优先按账号长数字框锚定行（一行对应一个账号框，避免折行串并）
        if len(ab) >= 5:
            return _scan_rows(page, seg, img, ab, intervals, columns, field_col,
                              items, 0, cfg, diag, progress=progress,
                              has_grid=has_grid, should_cancel=should_cancel)
    return _scan_rows(page, seg, img, bands, intervals, columns, field_col,
                      items, first_data_band=header_band + 1, cfg=cfg, diag=diag,
                      progress=progress, has_grid=has_grid,
                      should_cancel=should_cancel)


# ---------------------------------------------------------------- 文本层单页

def _extract_text_page(pno, plumber_page, cfg, prior=None, diag=None):
    tables = plumber_page.extract_tables()
    if not tables:
        if diag is not None:
            diag["terminated"] = "本页未找到表格"
        return [], None, [], None
    table = max(tables, key=len)
    cells = [[clean_ocr_text(c or "") for c in row] for row in table]
    if len(cells) < 2:
        return [], None, [], None

    headers, body = cells[0], cells[1:]
    if prior is not None and len(_row_field_hits(headers, cfg)) < 2:
        headers = [c["header"] for c in prior["columns"]]
        field_col = dict(prior["field_col"])
        body = cells
    else:
        field_col = _field_indices(headers, cfg)
    ncol = len(headers)
    intervals = [(i * 100, i * 100 + 99) for i in range(ncol)]
    columns = [{"idx": i, "interval": intervals[i],
                "header": headers[i] or f"第{i + 1}列"} for i in range(ncol)]

    rows, total_fv = [], None
    for ri, r in enumerate(body):
        cols = {columns[i]["header"]: (r[i] if i < len(r) else "") for i in range(ncol)}
        if any("合计" in v for v in r):
            ai = field_col.get("amount")
            if ai is not None and ai < len(r):
                total_fv = _make_field("amount", r[ai], 1.0, cfg, "text")
            if diag is not None:
                diag["skipped_after_total"] = diag.get("skipped_after_total", 0) + sum(
                    1 for rest in body[ri + 1:] if any(str(c).strip() for c in rest))
            break
        fields = {}
        for field, i in field_col.items():
            val = r[i] if (i is not None and i < len(r)) else ""
            fields[field] = _make_field(field, val, 1.0, cfg, "text")
        confs = [fields[f].confidence for f in ("name", "account", "amount")
                 if fields.get(f) and fields[f].raw.strip()]
        record = Record(row_no=0, page=pno + 1, fields=fields, source="text",
                        confidence=(sum(confs) / len(confs) if confs else 0.0),
                        raw_cols=cols, meta={"y": 0})
        if is_record_row(record, cfg):
            rows.append(record)
        elif diag is not None:
            if record.fields.get("amount") and record.fields["amount"].raw:
                diag["non_person_rows"] = diag.get("non_person_rows", 0) + 1
            else:
                diag["dropped_rows"] = diag.get("dropped_rows", 0) + 1
    if diag is not None:
        diag["rows"] = diag.get("rows", 0) + len(rows)
    return rows, total_fv, columns, field_col


# ---------------------------------------------------------------- 跨页聚合辅助

def _header_quality(columns):
    return sum(1 for c in columns
               if not re.fullmatch(r"第\d+列", (c.get("header") or "").strip()))


def _canonical_records(records, page_cols, page_field_col, ref_cols, ref_field_names):
    """把各页 Record.raw_cols 归一到对外列名（关键字段按字段语义，其余按列位）。"""
    if not records or not ref_cols:
        return records
    page_cols = page_cols or []
    same = list(page_cols) == list(ref_cols)
    for rec in records:
        raw = rec.raw_cols or {}
        cols = dict(raw)
        if not same:
            for field, final_name in (ref_field_names or {}).items():
                if not final_name or cols.get(final_name):
                    continue
                pi = (page_field_col or {}).get(field)
                pname = page_cols[pi] if (pi is not None and pi < len(page_cols)) else None
                fv = rec.fields.get(field)
                val = (cols.get(pname) if pname else "") or (fv.raw if fv else "")
                if val:
                    cols[final_name] = val
            if page_cols and len(page_cols) == len(ref_cols):
                for i, name in enumerate(page_cols):
                    if name != ref_cols[i] and not cols.get(ref_cols[i]):
                        cols[ref_cols[i]] = raw.get(name, "")
        rec.raw_cols = cols
    return records


def _record_signature(rec) -> tuple:
    def _v(field):
        fv = rec.fields.get(field)
        return (fv.normalized or fv.raw) if fv else ""
    return (_v("name"), _v("account"), _v("amount"))


def extract_pdf(path, dpi=300, cfg=None, progress=None, source_type=None,
                should_cancel=None):
    """提取 PDF / 图片 → Extraction（本地 OCR 主解析）。"""
    cfg = cfg or load_config()

    def report(msg):
        _check_cancel(should_cancel)
        if progress:
            progress(msg)

    is_img = kinds.is_image(path)
    doc = None if is_img else open_source(path)
    try:
        all_units = []   # [(records, columns, field_col, is_ocr)]
        page_diags = []
        units_meta = []
        failed_pages: list[int] = []
        errors: list[str] = []
        declared_total = None

        def _add_failed(page_no):
            if page_no not in failed_pages:
                failed_pages.append(page_no)

        if is_img:
            img = imread_unicode(path)
            if img is None:
                raise ValueError(f"图片无法解码：{path}")
            max_side = int((cfg.get("thresholds") or {}).get("ocr_image_max_side", 6000))
            if max(img.shape[:2]) > max_side:
                s = max_side / max(img.shape[:2])
                img = cv2.resize(img, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
            units = split_long_image(img, cfg)
            prior = None
            for seg_idx, seg in enumerate(units, start=1):
                page_no = seg_idx
                report(f"正在处理第 {seg_idx}/{len(units)} 段…")
                seg_diag = _new_scan_diag()
                rows, total, cols, fcol = [], None, [], {}
                try:
                    rows, total, cols, fcol = _extract_scan_image(
                        seg["img"], page_no, cfg, prior=prior, diag=seg_diag,
                        progress=report, seg=1, should_cancel=should_cancel)
                    for r in rows:
                        r.meta["y"] = r.meta.get("y", 0) + seg["y0"]
                        r.meta["seg"] = 1
                except CancelledError:
                    raise
                except Exception as e:
                    err = _err_text(e)
                    seg_diag["errors"].append(err)
                    seg_diag["error"] = err
                    errors.append(f"第{page_no}段: {err}")
                    _add_failed(page_no)
                    rows, cols, fcol = [], [], {}
                if not rows and not seg_diag.get("errors"):
                    term = seg_diag.get("terminated") or "未提取到任何数据行"
                    seg_diag["errors"].append(term)
                    seg_diag["error"] = term
                    errors.append(f"第{page_no}段: {term}")
                    _add_failed(page_no)
                seg_meta = {"seg": 1, "y0": int(seg.get("y0", 0)),
                            "y1": int(seg.get("y1", 0)),
                            "rows": int(seg_diag.get("rows", 0) or 0),
                            "no_grid": bool(seg_diag.get("no_grid")),
                            "error": seg_diag.get("error")}
                page_diags.append(_merge_page_diag([seg_diag], page_no, [seg_meta]))
                units_meta.append({"page": page_no, "seg": 1,
                                   "y0": int(seg.get("y0", 0)),
                                   "y1": int(seg.get("y1", 0)), "source": "ocr"})
                all_units.append((rows, cols or [], fcol or {}, True))
                if cols and any(v is not None for v in (fcol or {}).values()):
                    prior = {"columns": cols, "field_col": fcol,
                             "img_w": int(seg_diag.get("img_w") or 0) or None}
                if total is not None:
                    declared_total = total
            total_pages = max(1, len(units))
        else:
            plumber_doc = None
            prior = None
            n_pages = len(doc)
            try:
                for pno, page in enumerate(doc):
                    report(f"正在处理第 {pno + 1}/{n_pages} 页…")
                    page_no = pno + 1
                    text_len = len(page.get_text().strip())
                    if text_len >= 30:
                        if plumber_doc is None:
                            import pdfplumber
                            plumber_doc = pdfplumber.open(path)
                        text_diag = {"source": "text"}
                        rows, total, cols, fcol = _extract_text_page(
                            pno, plumber_doc.pages[pno], cfg, prior, text_diag)
                        page_diags.append(dict(page=page_no, **text_diag))
                        all_units.append((rows, cols or [], fcol or {}, False))
                        units_meta.append({"page": page_no, "seg": 1, "y0": None,
                                           "y1": None, "source": "text"})
                        if cols and any(v is not None for v in (fcol or {}).values()):
                            prior = {"columns": cols, "field_col": fcol}
                        if total is not None:
                            declared_total = total
                    else:
                        img = render_page(page, dpi)
                        segs = split_long_image(img, cfg)
                        seg_diags, segs_meta = [], []
                        for seg_idx, seg in enumerate(segs, start=1):
                            seg_diag = _new_scan_diag()
                            rows, total, cols, fcol = [], None, [], {}
                            try:
                                rows, total, cols, fcol = _extract_scan_image(
                                    seg["img"], page_no, cfg, prior=prior,
                                    diag=seg_diag, progress=report, seg=seg_idx,
                                    should_cancel=should_cancel)
                                for r in rows:
                                    r.meta["y"] = r.meta.get("y", 0) + seg["y0"]
                                    r.meta["seg"] = seg_idx
                            except CancelledError:
                                raise
                            except Exception as e:
                                err = _err_text(e)
                                seg_diag["errors"].append(err)
                                seg_diag["error"] = err
                                errors.append(f"第{page_no}页/段{seg_idx}: {err}")
                                _add_failed(page_no)
                                rows, cols, fcol = [], [], {}
                            if not rows and not seg_diag.get("errors"):
                                term = seg_diag.get("terminated") or "未提取到任何数据行"
                                seg_diag["errors"].append(term)
                                seg_diag["error"] = term
                                errors.append(f"第{page_no}页/段{seg_idx}: {term}")
                                _add_failed(page_no)
                            seg_diags.append(seg_diag)
                            segs_meta.append({
                                "seg": seg_idx, "y0": int(seg.get("y0", 0)),
                                "y1": int(seg.get("y1", 0)),
                                "rows": int(seg_diag.get("rows", 0) or 0),
                                "no_grid": bool(seg_diag.get("no_grid")),
                                "error": seg_diag.get("error")})
                            units_meta.append({
                                "page": page_no, "seg": seg_idx,
                                "y0": int(seg.get("y0", 0)),
                                "y1": int(seg.get("y1", 0)), "source": "ocr"})
                            all_units.append((rows, cols or [], fcol or {}, True))
                            if cols and any(v is not None for v in (fcol or {}).values()):
                                prior = {"columns": cols, "field_col": fcol,
                                         "img_w": int(seg_diag.get("img_w") or 0) or None}
                            if total is not None:
                                declared_total = total
                        page_diags.append(_merge_page_diag(seg_diags, page_no, segs_meta))
            finally:
                if plumber_doc is not None:
                    try:
                        plumber_doc.close()
                    except Exception:
                        pass
            total_pages = n_pages

        # 聚合：对外列定义取「表头最完整的一页」
        cand = None
        for rows, cols, fcol, is_ocr in all_units:
            if cols and any(v is not None for v in (fcol or {}).values()):
                score = _header_quality(cols)
                if cand is None or score >= cand[0]:
                    cand = (score, cols, fcol)
        if cand is None:
            raise _no_rows_error(path, page_diags, errors)

        columns, field_col = cand[1], cand[2]
        field_names = {field: (columns[i]["header"] if (i is not None and i < len(columns)) else None)
                       for field, i in field_col.items()}
        ref_cols = [c["header"] for c in columns]

        all_rows = []
        seen_tail: list[tuple] = []
        for rows, cols, fcol, is_ocr in all_units:
            page_cols = [c["header"] for c in (cols or [])]
            _canonical_records(rows, page_cols, fcol, ref_cols, field_names)
            for r in rows:
                # 相邻重复（长图切分重叠）去重
                sig = _record_signature(r)
                if any(sig == s and any(sig) for s in seen_tail[-3:]):
                    continue
                seen_tail.append(sig)
                all_rows.append(r)
        if not all_rows:
            raise _no_rows_error(path, page_diags, errors)
        for i, r in enumerate(all_rows, start=1):
            r.row_no = i

        any_ocr_fields = any(fv.source == "ocr" for r in all_rows
                             for fv in (r.fields or {}).values())
        source = "ocr" if any_ocr_fields else "text"
        confidences = [r.confidence for r in all_rows if r.confidence > 0]
        ext_conf = sum(confidences) / len(confidences) if confidences else 0.0

        page_flags = [(d, _page_risk_flags(d)) for d in page_diags]
        diagnostics = {
            "pages": page_diags,
            "units": units_meta,
            "empty_pages": [d["page"] for d in page_diags if not d.get("rows")],
            "dropped_rows": sum(int(d.get("dropped_rows", 0) or 0) for d in page_diags),
            "non_person_rows": sum(int(d.get("non_person_rows", 0) or 0) for d in page_diags),
            "skipped_after_total": sum(int(d.get("skipped_after_total", 0) or 0)
                                       for d in page_diags),
            "no_grid_pages": [d["page"] for d, fl in page_flags if "no_grid" in fl],
            "no_header_pages": [d["page"] for d, fl in page_flags if "no_header" in fl],
            "column_risk_pages": [d["page"] for d, fl in page_flags if "column_risk" in fl],
            "failed_pages": sorted(set(failed_pages)),
            "errors": errors,
            "risk_flags": {d["page"]: fl for d, fl in page_flags if fl},
            "skew_deg": {d["page"]: d["skew_deg"] for d in page_diags
                         if d.get("skew_deg")},
        }

        report("提取完成")
        ext = Extraction(
            path=str(path), kind=("image" if is_img else "pdf"),
            headers=ref_cols, field_map=field_names, records=all_rows,
            declared_total=declared_total, pages=total_pages,
            source=source, confidence=ext_conf,
            diagnostics=diagnostics,
        )
        apply_local_quality_guard(ext, cfg)
        return ext
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:
                pass


# ---------------------------------------------------------------- 表头预识别

def _header_info(columns, field_col, cfg):
    names = [c["header"] for c in columns]
    info = {"columns": names, "field_col": {}}
    for field in (cfg.get("fields") or {}):
        fi = (field_col or {}).get(field)
        info["field_col"][field] = (names[fi] if fi is not None and fi < len(names) else None)
    return info


def _field_count(info):
    return sum(1 for v in ((info or {}).get("field_col") or {}).values() if v)


def _header_from_image(img, cfg):
    img, _skew = deskew(img)
    hlines, vlines = detect_lines(img)
    has_grid = len(hlines) >= 3 and len(vlines) >= 4

    def layout(of_items):
        if has_grid:
            return build_bands(hlines), build_intervals(vlines), of_items
        return fallback_grid(of_items)

    strip = img[: int(img.shape[0] * 0.25)]
    items = ocr_items(get_ocr_engine(), strip)
    bands, intervals, items = layout(items)
    header_band = find_header_band(bands, items, cfg)
    if header_band is None:
        items = ocr_items(get_ocr_engine(), img)
        bands, intervals, items = layout(items)
        header_band = find_header_band(bands, items, cfg)
    if header_band is None:
        return None
    if not intervals:
        intervals = intervals_from_header(
            [it for it in items
             if bands[header_band][0] <= it["cy"] <= bands[header_band][1]],
            img.shape[1])
    columns, field_col = map_columns(items, bands[header_band], intervals, cfg)
    return _header_info(columns, field_col, cfg)


def _page_header(pdf_path, doc, pno, is_img, dpi, cfg):
    page = doc[pno]
    if not is_img and len(page.get_text().strip()) >= 30:
        import pdfplumber
        with pdfplumber.open(pdf_path) as pdoc:
            _rows, _total, columns, field_col = _extract_text_page(
                pno, pdoc.pages[pno], cfg)
        return _header_info(columns, field_col, cfg) if columns else None
    img = render_page(page, dpi)
    units = split_long_image(img, cfg)
    return _header_from_image(units[0]["img"], cfg)


def extract_pdf_headers(pdf_path, dpi=300, cfg=None, progress=None):
    """快速表头预识别（逐页往后找第一个 ≥2 字段的表头；可降级返回空集，纯本地 OCR）。"""
    cfg = cfg or load_config()
    is_img = kinds.is_image(pdf_path)
    doc = open_source(pdf_path)
    try:
        best = None
        npages = 1 if is_img else min(len(doc), HEADER_SCAN_PAGES)
        for pno in range(npages):
            info = _page_header(pdf_path, doc, pno, is_img, dpi, cfg)
            if info is None:
                continue
            n = _field_count(info)
            if n >= HEADER_MIN_FIELDS:
                return info
            if best is None or n > _field_count(best):
                best = info
        return best or _header_info([], {}, cfg)
    finally:
        try:
            doc.close()
        except Exception:
            pass
