"""Qwen 复核 / 兜底（本地 OCR 为主解析路径，Qwen 按段结构化重读并交叉校验）。

职责：
1. ``render_review_units``：图片/PDF 渲染为复核单元（PDF 跳过文本层页），并用本地
   OCR ``diagnostics["units"]`` 的归一化 y 区间重叠把 Qwen 单元映射到 OCR 的
   page/seg（解决两套切段/编号不一致）；
2. ``read_qwen_units``：逐段调用 Qwen 结构化（首段不带表头提示、失败对半重试、
   合计/表头过滤、跨段重叠去重、并发按 document.concurrency）；
3. ``align_qwen_records`` / ``crosscheck_ocr_with_qwen``：与本地 OCR 结果对齐并
   逐字段交叉校验（一致 0.90、冲突降级 0.60、本地空/非法补齐、Qwen-only 行经
   过滤与碰撞检查后降级 0.60 追加并归一 raw_cols）；
4. ``qwen_review_reasons`` / ``review_extraction``：触发判定与复核入口；
   ``ocr.always_crosscheck`` 安全模式下 Qwen 不可用/全部失败也不静默放行（降级 0.60）。
"""
from __future__ import annotations

import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

from ..config import load_config
from ..models import FieldValue, Record
from ..normalize.text import clean_ocr_text, normalize_digits, normalize_name, parse_amount
from ..parsers import kinds
from ..parsers.header_map import header_score
from ..record_rules import is_record_row
from . import agent
from .source import (
    cap_image_size, open_image, render_page, split_in_half, split_page_segments,
)

_FIELDS = ("name", "account", "amount")


# ================================================================ 通用过滤/聚合工具

def _conf(cfg: dict) -> tuple[float, float, float]:
    mcfg = cfg.get("model") or {}
    return (float(mcfg.get("confidence_confirmed", 0.90)),
            float(mcfg.get("confidence_warn", 0.60)),
            float(mcfg.get("confidence_invalid", 0.40)))


def _looks_like_header_row(rec, headers: list[str], cfg: dict) -> bool:
    raw_cols = rec.get("raw_cols") if isinstance(rec, dict) else (rec.raw_cols or {})
    cells = [clean_ocr_text(v) for v in (raw_cols or {}).values()]
    cells = [c for c in cells if c]
    if len(cells) < 2:
        return False
    hset = {clean_ocr_text(h) for h in (headers or []) if h}
    if not hset:
        return False
    exact = sum(1 for c in cells if c in hset)
    digit_cells = sum(1 for c in cells if any(ch.isdigit() for ch in c))
    if digit_cells >= 2:
        return False
    if exact >= max(2, len(cells) // 2):
        return True
    hits = header_score(cells, cfg)
    return hits >= 2 and exact >= 1 and digit_cells == 0


def _is_total_row(rec, cfg: dict) -> bool:
    labels = cfg.get("non_person_labels") or (
        "小计", "合计", "总计", "累计", "本页合计", "本页小计", "总合计", "总计金额")
    for v in (rec.raw_cols or {}).values():
        c = clean_ocr_text(v or "")
        if c and any(lab in c for lab in labels):
            return True
    return False


def _sig_parts(rec) -> tuple:
    """记录签名（归一化）：(姓名, 账号纯数字, 金额规范串)。"""
    def _name():
        fv = rec.fields.get("name")
        return clean_ocr_text(fv.normalized or fv.raw) if fv else ""

    def _acc():
        fv = rec.fields.get("account")
        return normalize_digits(fv.raw) if fv else ""

    def _amt():
        fv = rec.fields.get("amount")
        if not fv:
            return ""
        v = parse_amount(fv.raw)
        return "" if v is None else str(v.normalize())

    return (_name(), _acc(), _amt())


def _is_overlap_dup(sig: tuple, prev: tuple) -> bool:
    """相邻段重叠区去重：完全一致，或姓名+金额一致（重叠行 OCR 偶发账号数字差异）。"""
    if sig == prev:
        return True
    return bool(sig[0] and sig[0] == prev[0] and sig[2] and sig[2] == prev[2])


def filter_qwen_records(records, headers, cfg: dict) -> list[Record]:
    """过滤 Qwen 解析出的合计行与重复表头行。"""
    out: list[Record] = []
    for rec in records or []:
        if _is_total_row(rec, cfg):
            continue
        if _looks_like_header_row(rec, headers or [], cfg):
            continue
        out.append(rec)
    return out


# ================================================================ 复核单元渲染 / 映射

def _norm_y_overlap(y0, y1, o0, o1, height, ocr_height=None) -> float:
    """归一化 y 区间重叠长度（两侧各自按自身高度归一，容忍缩放插值 1-2px 误差）。"""
    if not height or height <= 0:
        return 0.0
    oh = ocr_height if (ocr_height and ocr_height > 0) else height
    a0, a1 = float(y0) / height, float(y1) / height
    b0, b1 = float(o0) / oh, float(o1) / oh
    return max(0.0, min(a1, b1) - max(a0, b0))


def render_review_units(path, dpi: int = 300, cfg: dict | None = None,
                        ocr_units=None, skip_text_pages: bool = True) -> list[dict]:
    """把图片/PDF 渲染成 Qwen 复核单元 ``[{img, page, seg, y0, y1}]``。

    - 图片：``open_image`` + ``cap_image_size(image_max_side)`` + ``split_page_segments``；
    - PDF：逐页跳过文本层页（``get_text().strip() >= 30``），其余 ``render_page(dpi)``
      + ``cap_image_size`` + ``split_page_segments``；
    - 若传入本地 OCR ``diagnostics["units"]``，按归一化 y 区间重叠把每个 Qwen 段映射到
      对应 OCR 单元的 page/seg（同页取重叠最大的 OCR 段），保证交叉校验按统一编号对齐。
    """
    cfg = cfg or load_config()
    dcfg = cfg.get("document") or {}
    max_side = int(dcfg.get("image_max_side", 6000))
    ocr_list = [u for u in (ocr_units or [])
                if isinstance(u, dict) and u.get("source") == "ocr"]
    units: list[dict] = []
    if kinds.is_image(path):
        img = cap_image_size(open_image(path), max_side)
        height = img.size[1] or 1
        ys = [float(u["y1"]) for u in ocr_list if u.get("y1") is not None]
        ocr_height = max(ys) if ys else None
        for i, seg in enumerate(split_page_segments(img, cfg), start=1):
            y0 = int(seg.get("y0", 0))
            y1 = int(seg.get("y1", 0))
            page_no, seg_no = i, 1
            best = None
            for u in ocr_list:
                if u.get("y0") is None or u.get("y1") is None:
                    continue
                sc = _norm_y_overlap(y0, y1, u["y0"], u["y1"], height, ocr_height)
                if sc > 0 and (best is None or sc > best[0]):
                    best = (sc, int(u.get("page") or i), int(u.get("seg") or 1))
            if best is not None:
                page_no, seg_no = best[1], best[2]
            units.append({"img": seg["img"], "page": page_no, "seg": seg_no,
                          "y0": y0, "y1": y1})
        return units

    import pymupdf
    doc = pymupdf.open(path)
    try:
        for pno, page_obj in enumerate(doc, start=1):
            if skip_text_pages and len(page_obj.get_text().strip()) >= 30:
                continue
            img = cap_image_size(render_page(page_obj, dpi), max_side)
            height = img.size[1] or 1
            page_cands = [u for u in ocr_list if int(u.get("page") or 0) == pno]
            ys = [float(u["y1"]) for u in page_cands if u.get("y1") is not None]
            ocr_height = max(ys) if ys else None
            for j, seg in enumerate(split_page_segments(img, cfg), start=1):
                y0 = int(seg.get("y0", 0))
                y1 = int(seg.get("y1", 0))
                page_no, seg_no = pno, j
                best = None
                for u in page_cands:
                    if u.get("y0") is None or u.get("y1") is None:
                        continue
                    sc = _norm_y_overlap(y0, y1, u["y0"], u["y1"], height, ocr_height)
                    if sc > 0 and (best is None or sc > best[0]):
                        best = (sc, int(u.get("page") or pno), int(u.get("seg") or j))
                if best is not None:
                    page_no, seg_no = best[1], best[2]
                units.append({"img": seg["img"], "page": page_no, "seg": seg_no,
                              "y0": y0, "y1": y1})
    finally:
        try:
            doc.close()
        except Exception:
            pass
    return units


# ================================================================ Qwen 按段结构化

def _reread_with_split(gateway, img, headers_hint, cfg: dict, page: int, depth: int = 0):
    """调用 Qwen 结构化；失败时把图对半切开再试一次并合并结果。"""
    try:
        ext = agent.reread_table_image(gateway, img, headers_hint=headers_hint,
                                       cfg=cfg, page=page)
        return ext, None
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
        if depth >= 1:
            return None, err
        halves = split_in_half(img)
        if len(halves) < 2:
            return None, err
        exts, hint = [], headers_hint
        for h in halves:
            sub, _e2 = _reread_with_split(gateway, h, hint, cfg, page, depth + 1)
            if sub is not None:
                exts.append(sub)
                if not hint and sub.headers:
                    hint = sub.headers
        if not exts:
            return None, err
        if len(exts) == 1:
            exts[0].diagnostics = dict(exts[0].diagnostics or {})
            exts[0].diagnostics["split_retry"] = True
            return exts[0], None
        base = exts[0]
        records = [r for e in exts for r in e.records]
        for i, r in enumerate(records, start=1):
            r.row_no = i
        base.records = records
        base.confidence = (sum(r.confidence for r in records if r.confidence > 0)
                           / max(1, sum(1 for r in records if r.confidence > 0)))
        base.diagnostics = dict(base.diagnostics or {})
        base.diagnostics.update(split_retry=True, split_parts=len(exts))
        return base, None


def read_qwen_units(gateway, units, headers_hint=None, cfg: dict | None = None,
                    progress=None) -> dict:
    """按段调用 Qwen 结构化重读并合并记录。

    首段 headers_hint=None（让 Qwen 输出真实表头）；后续段使用首个成功单元的表头
    （无则退回 headers_hint）。每段结果过滤合计/表头行，并做相邻段重叠去重。
    返回 ``{records, headers, headers_by_unit, field_map_by_unit, errors,
    units_ok, units_error}``。
    """
    cfg = cfg or load_config()
    units = list(units or [])
    n = len(units)
    if n == 0:
        return {"records": [], "headers": list(headers_hint or []),
                "headers_by_unit": [], "field_map_by_unit": [],
                "errors": [], "units_ok": 0, "units_error": 0}
    if progress:
        try:
            progress(f"正在 Qwen 复核（按段结构化重读），共 {n} 段…")
        except Exception:
            pass
    results: list[dict] = [{} for _ in range(n)]
    done = [0]
    lock = threading.Lock()

    def _tick():
        with lock:
            done[0] += 1
            d = done[0]
        if progress:
            try:
                progress(f"正在 Qwen 复核（按段结构化重读）已完成 {d}/{n} 段…")
            except Exception:
                pass

    # 首段同步：其表头作为后续段 headers_hint
    unit0 = units[0]
    try:
        ext0, err0 = _reread_with_split(gateway, unit0["img"], None, cfg,
                                        int(unit0.get("page") or 1))
    except Exception as e:  # 防御：不让单段异常拖垮整体
        ext0, err0 = None, f"{type(e).__name__}: {e}"
    results[0] = {"ext": ext0, "error": err0}
    _tick()
    rest_hint = (list(ext0.headers) if (ext0 is not None and ext0.headers)
                 else (list(headers_hint) if headers_hint else None))

    def _run(idx):
        unit = units[idx]
        try:
            ext, err = _reread_with_split(gateway, unit["img"], rest_hint, cfg,
                                          int(unit.get("page") or 1))
        except Exception as e:
            ext, err = None, f"{type(e).__name__}: {e}"
        results[idx] = {"ext": ext, "error": err}
        _tick()

    if n > 1:
        concurrency = max(1, int((cfg.get("document") or {}).get("concurrency", 4)))
        with ThreadPoolExecutor(max_workers=min(concurrency, n - 1),
                                thread_name_prefix="vt-qwen") as pool:
            futs = [pool.submit(_run, i) for i in range(1, n)]
            for f in futs:
                f.result()

    headers_by_unit: list[list[str]] = []
    field_map_by_unit: list[dict] = []
    errors: list[str] = []
    units_ok = units_error = 0
    all_records: list[Record] = []
    first_headers: list[str] = []
    prev_tail: list[tuple] = []
    for idx, unit in enumerate(units):
        res = results[idx] or {}
        ext = res.get("ext")
        err = res.get("error")
        u_page = int(unit.get("page") or 1)
        u_seg = int(unit.get("seg") or 1)
        if ext is None:
            units_error += 1
            errors.append(f"第{u_page}页/段{u_seg}: {err or 'Qwen 解析失败'}")
            headers_by_unit.append([])
            field_map_by_unit.append({})
            prev_tail = []
            continue
        units_ok += 1
        u_headers = [str(h) for h in (ext.headers or [])]
        u_fmap = dict(ext.field_map or {})
        headers_by_unit.append(u_headers)
        field_map_by_unit.append(u_fmap)
        if u_headers and not first_headers:
            first_headers = list(u_headers)
        known_headers = (u_headers or (rest_hint or []) or list(headers_hint or []))
        recs = filter_qwen_records(list(ext.records or []), known_headers, cfg)
        unit_tail: list[tuple] = []
        for rec in recs:
            sig = _sig_parts(rec)
            if any(_is_overlap_dup(sig, s) for s in prev_tail):
                continue
            rec.meta = dict(rec.meta or {})
            rec.meta["qwen_unit"] = {"page": u_page, "seg": u_seg}
            rec.meta["qwen_field_map"] = dict(u_fmap)
            unit_tail.append(sig)
            all_records.append(rec)
        prev_tail = unit_tail[-3:]
    for i, r in enumerate(all_records, start=1):
        r.row_no = i
    return {
        "records": all_records,
        "headers": first_headers or list(headers_hint or []),
        "headers_by_unit": headers_by_unit,
        "field_map_by_unit": field_map_by_unit,
        "errors": errors,
        "units_ok": units_ok,
        "units_error": units_error,
    }


# ================================================================ 对齐与交叉校验

def _norm_field(field: str, raw: str):
    if field == "name":
        return normalize_name(raw or "")
    if field == "account":
        return normalize_digits(raw or "")
    if field == "amount":
        return parse_amount(raw or "")
    return clean_ocr_text(raw or "")


def _field_val(rec, field: str):
    fv = rec.fields.get(field) if rec is not None else None
    if fv is None or fv.valid is False:
        return None if field == "amount" else ""
    raw = (fv.raw or "").strip()
    if not raw:
        return None if field == "amount" else ""
    return _norm_field(field, raw)


def _amount_equal(a, b) -> bool:
    if a is None or b is None:
        return False
    return abs(a - b) <= Decimal("0.005")


def _same_page(a, b) -> bool:
    return (a.page is not None and b.page is not None
            and int(a.page) == int(b.page))


def align_qwen_records(ocr_records, qwen_records) -> dict:
    """贪心一对一匹配本地 OCR 与 Qwen 记录。

    分值：账号相等 +5 / 姓名相等 +3 / 金额相等 +2 / 同页 +1；
    接受条件：账号相等 或 姓名+金额相等 或 同页且姓名相等 或
    同页且金额相等且该页唯一。返回 ``{"pairs": [(i, j)], "ocr_only": [i],
    "qwen_only": [Record]}``。
    """
    ocr = list(ocr_records or [])
    qwen = list(qwen_records or [])
    ocr_vals = [(_field_val(r, "name"), _field_val(r, "account"), _field_val(r, "amount"))
                for r in ocr]
    q_vals = [(_field_val(r, "name"), _field_val(r, "account"), _field_val(r, "amount"))
              for r in qwen]
    ocr_page_amt = Counter((r.page, v[2]) for r, v in zip(ocr, ocr_vals)
                           if r.page is not None and v[2] is not None)
    q_page_amt = Counter((r.page, v[2]) for r, v in zip(qwen, q_vals)
                         if r.page is not None and v[2] is not None)
    cands = []
    for i, r1 in enumerate(ocr):
        n1, a1, m1 = ocr_vals[i]
        for j, r2 in enumerate(qwen):
            n2, a2, m2 = q_vals[j]
            acc_eq = bool(a1 and a2 and a1 == a2)
            name_eq = bool(n1 and n2 and n1 == n2)
            amt_eq = _amount_equal(m1, m2)
            same_page = _same_page(r1, r2)
            unique_page_amt = False
            if amt_eq and same_page:
                unique_page_amt = (ocr_page_amt.get((r1.page, m1), 0) == 1
                                   and q_page_amt.get((r1.page, m1), 0) == 1)
            accept = (acc_eq or (name_eq and amt_eq) or (same_page and name_eq)
                      or unique_page_amt)
            if not accept:
                continue
            score = ((5 if acc_eq else 0) + (3 if name_eq else 0)
                     + (2 if amt_eq else 0) + (1 if same_page else 0))
            cands.append((score, i, j))
    cands.sort(key=lambda x: (-x[0], x[1], x[2]))
    used_i, used_j = set(), set()
    pairs: list[tuple[int, int]] = []
    for _score, i, j in cands:
        if i in used_i or j in used_j:
            continue
        used_i.add(i)
        used_j.add(j)
        pairs.append((i, j))
    pairs.sort()
    ocr_only = [i for i in range(len(ocr)) if i not in used_i]
    qwen_only = [qwen[j] for j in range(len(qwen)) if j not in used_j]
    return {"pairs": pairs, "ocr_only": ocr_only, "qwen_only": qwen_only}


def _qwen_legal(fv) -> bool:
    return (fv is not None and bool((fv.raw or "").strip())
            and fv.valid is not False)


def _field_equal(field: str, ocr_fv: FieldValue, qwen_fv: FieldValue) -> bool:
    if field == "name":
        a, b = normalize_name(ocr_fv.raw), normalize_name(qwen_fv.raw)
        return bool(a) and a == b
    if field == "account":
        a, b = normalize_digits(ocr_fv.raw), normalize_digits(qwen_fv.raw)
        return bool(a) and a == b
    if field == "amount":
        a, b = parse_amount(ocr_fv.raw), parse_amount(qwen_fv.raw)
        if a is None or b is None:
            return False
        return abs(a - b) <= Decimal("0.005")
    return clean_ocr_text(ocr_fv.raw) == clean_ocr_text(qwen_fv.raw)


def _recompute_record_confidence(rec: Record) -> None:
    vals = [rec.fields[f].confidence for f in _FIELDS
            if rec.fields.get(f) is not None and (rec.fields[f].raw or "").strip()]
    rec.confidence = sum(vals) / len(vals) if vals else 0.0


def _add_note(fv: FieldValue, note: str) -> None:
    fv.notes = list(fv.notes or [])
    if note not in fv.notes:
        fv.notes.append(note)


def _sync_raw_col(rec: Record, field: str, raw: str, base_field_map) -> None:
    if not base_field_map:
        return
    col = (base_field_map or {}).get(field)
    if col and isinstance(rec.raw_cols, dict):
        rec.raw_cols[col] = raw


def _sig_collides(sig: tuple, existing: list[tuple]) -> bool:
    for prev in existing:
        if any(sig) and sig == prev:
            return True
        if sig[0] and sig[2] and sig[0] == prev[0] and sig[2] == prev[2]:
            return True
        if sig[1] and prev[1] and sig[1] == prev[1]:
            return True
    return False


def crosscheck_ocr_with_qwen(records, qwen_records, cfg, always: bool = False,
                             risky_pages=None, base_headers=None,
                             base_field_map=None, qwen_headers=None,
                             qwen_field_map=None) -> dict:
    """本地 OCR 记录与 Qwen 记录逐字段交叉校验（就地更新 records，追加 Qwen-only 行）。

    - 一致 → confidence=max(conf, 0.90)、source 保持 ocr、note「Qwen 复核一致」；
    - 冲突 → 保留本地 raw/source，confidence=min(conf, 0.60)、note 冲突说明（任何模式）；
    - 本地空/非法 且 Qwen 合法 → 补齐 source=model，always 时 0.60、否则 0.90；
    - 本地有效但 Qwen 无值/无对应行 → always 或记录在 risky_pages 时降 0.60，否则保持；
    - Qwen-only 行 → is_record_row + 去合计/表头 + 碰撞检查 + raw_cols 归一后追加，
      source=model、confidence=0.60、note「仅 Qwen 识别到…」。
    """
    cfg = cfg or load_config()
    confirmed, warn, invalid_conf = _conf(cfg)
    records = records if records is not None else []
    qwen_records = list(qwen_records or [])
    risky_set: set[int] = set()
    for p in (risky_pages or []):
        try:
            risky_set.add(int(p))
        except (TypeError, ValueError):
            continue
    stats = {"checked": 0, "matched": 0, "consistent": 0, "conflict": 0,
             "filled": 0, "kept": 0, "downgraded": 0,
             "qwen_only": 0, "qwen_only_dropped": 0}
    eligible = [r for r in records if r.source == "ocr"]
    align = align_qwen_records(eligible, qwen_records)
    paired = set()
    for i, j in align["pairs"]:
        rec, qrec = eligible[i], qwen_records[j]
        paired.add(i)
        stats["matched"] += 1
        stats["checked"] += 1
        for field in _FIELDS:
            fv = rec.fields.get(field)
            qfv = qrec.fields.get(field)
            local_ok = (fv is not None and bool((fv.raw or "").strip())
                        and fv.valid is not False)
            q_ok = _qwen_legal(qfv)
            if not local_ok:
                if q_ok:
                    rec.fields[field] = FieldValue(
                        raw=qfv.raw,
                        normalized=(qfv.normalized if qfv.normalized is not None
                                    else qfv.raw),
                        source="model",
                        confidence=(warn if always else confirmed),
                        valid=qfv.valid,
                        notes=list(qfv.notes or []) + ["Qwen 复核补充"],
                    )
                    _sync_raw_col(rec, field, qfv.raw, base_field_map)
                    stats["filled"] += 1
                continue
            if not q_ok:
                if always or (rec.page is not None and int(rec.page) in risky_set):
                    fv.confidence = min(fv.confidence, warn)
                    _add_note(fv, "Qwen 复核无有效值，无法交叉校验，已降级待确认")
                    stats["downgraded"] += 1
                else:
                    stats["kept"] += 1
                continue
            if _field_equal(field, fv, qfv):
                fv.confidence = max(fv.confidence, confirmed)
                _add_note(fv, "Qwen 复核一致")
                stats["consistent"] += 1
            else:
                fv.confidence = min(fv.confidence, warn)
                _add_note(
                    fv,
                    f"本地 OCR 与 Qwen 不一致（OCR「{fv.raw}」/ Qwen「{qfv.raw}」），"
                    "已降级待确认")
                stats["conflict"] += 1
        _recompute_record_confidence(rec)

    # 本地 OCR 记录没有 Qwen 对应（未匹配）
    for i, rec in enumerate(eligible):
        if i in paired:
            continue
        stats["checked"] += 1
        on_risky = rec.page is not None and int(rec.page) in risky_set
        if not (always or on_risky):
            continue
        for field in _FIELDS:
            fv = rec.fields.get(field)
            if fv is None or not (fv.raw or "").strip() or fv.valid is False:
                continue
            fv.confidence = min(fv.confidence, warn)
            _add_note(fv, "Qwen 未找到对应记录，无法交叉校验，已降级待确认")
            stats["downgraded"] += 1
        _recompute_record_confidence(rec)

    # ---- Qwen-only 行：过滤 → 碰撞检查 → raw_cols 归一 → 降级追加
    ref_cols = [str(h) for h in (base_headers or [])]
    ref_fmap = dict(base_field_map or {})
    existing_sigs = [_sig_parts(r) for r in records]
    for qrec in align["qwen_only"]:
        if not is_record_row(qrec, cfg):
            stats["qwen_only_dropped"] += 1
            continue
        qfmap = dict((qrec.meta or {}).get("qwen_field_map") or qwen_field_map or {})
        qheaders = list((qrec.raw_cols or {}).keys()) or list(qwen_headers or [])
        hdr_check = list(dict.fromkeys(list(ref_cols) + list(qheaders)))
        if not filter_qwen_records([qrec], hdr_check, cfg):
            stats["qwen_only_dropped"] += 1
            continue
        sig = _sig_parts(qrec)
        if _sig_collides(sig, existing_sigs):
            stats["qwen_only_dropped"] += 1
            continue
        if ref_cols:
            from ..ocr.extract import _canonical_records
            qfcol = {f: (qheaders.index(c) if c in qheaders else None)
                     for f, c in qfmap.items()}
            _canonical_records([qrec], qheaders, qfcol, ref_cols, ref_fmap)
        if ref_fmap:
            for field in _FIELDS:
                ref_col = ref_fmap.get(field)
                qfv = qrec.fields.get(field)
                if (ref_col and qfv is not None and (qfv.raw or "").strip()
                        and qfv.valid is not False):
                    qrec.raw_cols[ref_col] = qfv.raw
        note = "仅 Qwen 识别到（本地 OCR 未识别），已降级待确认"
        for field, fv in (qrec.fields or {}).items():
            if fv is None:
                continue
            fv.source = "model"
            if (fv.raw or "").strip():
                if fv.valid is False:
                    fv.confidence = min(fv.confidence, invalid_conf)
                else:
                    fv.confidence = min(fv.confidence, warn)
            _add_note(fv, note)
        qrec.source = "model"
        _recompute_record_confidence(qrec)
        qrec.meta = dict(qrec.meta or {})
        qrec.meta["qwen_only"] = True
        records.append(qrec)
        existing_sigs.append(sig)
        stats["qwen_only"] += 1
    if stats["qwen_only"]:
        for i, rec in enumerate(records, start=1):
            rec.row_no = i
    return stats


# ================================================================ 触发判定与入口

def _has_ocr_source(extraction) -> bool:
    if extraction is None:
        return False
    if getattr(extraction, "source", None) == "ocr":
        return True
    for r in getattr(extraction, "records", None) or []:
        if getattr(r, "source", None) == "ocr":
            return True
        for fv in (getattr(r, "fields", None) or {}).values():
            if getattr(fv, "source", None) == "ocr":
                return True
    diag = getattr(extraction, "diagnostics", None) or {}
    units = diag.get("units") or []
    if any(isinstance(u, dict) and u.get("source") == "ocr" for u in units):
        return True
    if diag.get("failed_pages"):
        return True
    return False


def qwen_review_reasons(extraction, cfg: dict | None = None) -> list[str]:
    """判断是否需要 Qwen 复核（触发顺序固定）。"""
    cfg = cfg or load_config()
    if not _has_ocr_source(extraction):
        return []
    ocfg = cfg.get("ocr") or {}
    if bool(ocfg.get("always_crosscheck", False)):
        return ["always_crosscheck"]
    mcfg = cfg.get("model") or {}
    if not mcfg.get("enabled", True) or not mcfg.get("auto_fallback", True):
        return []
    reasons: list[str] = []
    records = list(getattr(extraction, "records", None) or [])
    if not records:
        reasons.append("no_records")
    else:
        low_thr = float(mcfg.get("fallback_confidence", 0.80))
        low = 0
        for r in records:
            fvs = [r.fields.get(f) for f in _FIELDS]
            if any(fv is not None and (fv.raw or "").strip()
                   and fv.confidence < low_thr for fv in fvs):
                low += 1
        ratio = float(ocfg.get("review_low_ratio", 0.25))
        if low / max(1, len(records)) >= ratio:
            reasons.append("low_confidence")
    diag = getattr(extraction, "diagnostics", None) or {}
    if bool(ocfg.get("review_on_no_grid", True)) and (diag.get("no_grid_pages") or []):
        reasons.append("no_grid")
    if bool(ocfg.get("review_on_no_header", True)) and (diag.get("no_header_pages") or []):
        reasons.append("no_header")
    if bool(ocfg.get("review_on_column_risk", True)) and (diag.get("column_risk_pages") or []):
        reasons.append("column_risk")
    if diag.get("failed_pages") or []:
        reasons.append("failed_segment")
    return reasons


def _risk_pages(diag: dict) -> list[int]:
    pages: list[int] = []
    for key in ("no_grid_pages", "no_header_pages", "column_risk_pages", "failed_pages"):
        for p in (diag or {}).get(key) or []:
            try:
                ip = int(p)
            except (TypeError, ValueError):
                continue
            if ip not in pages:
                pages.append(ip)
    return pages


def _downgrade_ocr_fields(records, warn: float, note: str,
                          only_pages=None, always_all: bool = False) -> int:
    """把本地 OCR 字段降级为待确认（仅 source=="ocr" 字段）；返回受影响字段数。"""
    affected = 0
    page_set = set(only_pages or [])
    for rec in records or []:
        if rec.source == "text":
            continue
        if not always_all:
            if rec.page is None or int(rec.page) not in page_set:
                continue
        changed = False
        for fv in (rec.fields or {}).values():
            if fv.source != "ocr":
                continue
            fv.confidence = min(fv.confidence, warn)
            if not (fv.raw or "").strip() and fv.valid is not False:
                continue
            _add_note(fv, note)
            affected += 1
            changed = True
        if changed:
            _recompute_record_confidence(rec)
    return affected


def _recompute_root(extraction) -> None:
    fields = [fv for r in (extraction.records or [])
              for fv in (r.fields or {}).values() if (fv.raw or "").strip()]
    sources = {fv.source for fv in fields}
    if "ocr" in sources:
        extraction.source = "ocr"
    elif "model" in sources:
        extraction.source = "model"
    elif "text" in sources:
        extraction.source = "text"
    confs = [r.confidence for r in (extraction.records or []) if r.confidence > 0]
    extraction.confidence = sum(confs) / len(confs) if confs else 0.0


def review_extraction(base, path, cfg: dict | None = None, gateway=None,
                      dpi: int = 300, progress=None, reasons=None):
    """Qwen 复核/兜底入口：按触发原因对本地 OCR 结果做结构化重读与交叉校验。

    Qwen 不可用（gateway=None / model.enabled=false / 全部失败 / 无有效结果）时：
    - always：所有 ocr 字段降为 0.60 + note，并写 diagnostics["qwen_review"].error；
    - 非 always：仅风险页上的 ocr 字段降为 0.60 + note，其余保持原结果。
    """
    cfg = cfg or load_config()
    if base is None or not _has_ocr_source(base):
        return base
    ocfg = cfg.get("ocr") or {}
    mcfg = cfg.get("model") or {}
    always = bool(ocfg.get("always_crosscheck", False))
    if reasons is None:
        reasons = qwen_review_reasons(base, cfg)
    reasons = list(reasons or [])
    if not reasons:
        return base
    _confirmed, warn, _invalid = _conf(cfg)
    base.diagnostics = dict(base.diagnostics or {})
    base.diagnostics_extra = dict(base.diagnostics_extra or {})
    risky = _risk_pages(base.diagnostics)

    def _write_diag(d: dict) -> None:
        base.diagnostics["qwen_review"] = d
        base.diagnostics_extra["qwen_review"] = d

    unavailable = None
    if gateway is None:
        unavailable = "未配置模型网关"
    elif not mcfg.get("enabled", True):
        unavailable = "模型已禁用"
    units: list[dict] = []
    qres = None
    if unavailable is None:
        try:
            units = render_review_units(path, dpi, cfg,
                                        ocr_units=base.diagnostics.get("units"))
        except Exception as e:
            units = []
            unavailable = f"复核图像渲染失败：{type(e).__name__}: {e}"
        if unavailable is None and not units:
            unavailable = "没有可复核的扫描单元"
    if unavailable is None:
        try:
            qres = read_qwen_units(gateway, units, headers_hint=base.headers,
                                   cfg=cfg, progress=progress)
        except Exception as e:
            qres = None
            unavailable = f"Qwen 复核调用异常：{type(e).__name__}: {e}"
        if unavailable is None and not qres.get("records"):
            detail = "；".join((qres.get("errors") or [])[:2])
            unavailable = "Qwen 未返回有效结果" + (f"（{detail}）" if detail else "")

    if unavailable is None:
        try:
            stats = crosscheck_ocr_with_qwen(
                base.records, qres.get("records") or [], cfg, always=always,
                risky_pages=risky, base_headers=base.headers,
                base_field_map=base.field_map,
                qwen_headers=qres.get("headers") or [])
        except Exception as e:
            unavailable = f"Qwen 交叉校验异常：{type(e).__name__}: {e}"
        else:
            _recompute_root(base)
            _write_diag({
                "triggered": True, "reasons": reasons, "always": always,
                "available": True, "error": None,
                "units": len(units), "units_ok": qres.get("units_ok", 0),
                "units_error": qres.get("units_error", 0),
                "errors": qres.get("errors") or [],
                "headers": qres.get("headers") or [],
                "risky_pages": risky, "stats": stats,
            })
            return base

    # ---- Qwen 不可用 / 全部失败：禁止静默放行
    affected = 0
    if always:
        note = f"Qwen 交叉校验不可用（{unavailable}），已降级待确认"
        affected = _downgrade_ocr_fields(base.records, warn, note, always_all=True)
    elif risky:
        affected = _downgrade_ocr_fields(
            base.records, warn, "风险页未完成 Qwen 交叉校验，已降级待确认",
            only_pages=risky, always_all=False)
    _recompute_root(base)
    _write_diag({
        "triggered": True, "reasons": reasons, "always": always,
        "available": False, "error": unavailable,
        "units": len(units),
        "units_ok": (qres or {}).get("units_ok", 0),
        "units_error": (qres or {}).get("units_error", 0),
        "errors": ((qres or {}).get("errors") or []) or [unavailable],
        "headers": (qres or {}).get("headers") or [],
        "risky_pages": risky, "stats": None, "downgraded_fields": affected,
    })
    return base
