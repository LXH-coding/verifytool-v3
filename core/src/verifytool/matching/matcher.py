"""匹配引擎（v2）：字段映射应用 + 对齐 + 逐字段比对 + 低置信降级。

与 v1 的差异（v2 硬约束）：
- 每条记录字段是 FieldValue（带 source/confidence/normalized/valid）；
- 低置信字段（< thresholds.confidence_low）**不判「差异」**，降级为「待确认」(pending)；
- 记录对齐优先配置记录键（aligner）；无主键按行号对齐，不匹配项进「疑似」并提示风险；
- 无主键模式下未配上/多出的行也标记风险说明。
"""
from __future__ import annotations

from decimal import Decimal

from ..config import load_config
from ..models import CompareItem, CompareResult, Extraction, FieldValue, Record
from ..normalize.text import clean_ocr_text, normalize_digits, normalize_name, parse_amount, ratio
from ..validators.fields import validate_field
from .aligner import align_records, record_key_of

COMPARE_FIELDS = ("name", "account", "amount")
_FIELD_LABELS = {"name": "姓名", "account": "账号", "amount": "金额"}
_REVIEW_CONFIRM_MARKS = ("已降级待确认",)


def _review_needs_confirm(fv: FieldValue | None) -> bool:
    """带「已降级待确认」标记的字段（即使两文件值一致也需人工确认）。"""
    if fv is None or not (fv.raw or "").strip():
        return False
    return any(mark in (n or "") for n in (fv.notes or [])
               for mark in _REVIEW_CONFIRM_MARKS)


def _effective_map(ext: Extraction, mapping: dict | None) -> dict:
    """把 mapping（{field: col} 或 None）与 Extraction.field_map 合并成有效映射。"""
    eff = dict(ext.field_map or {})
    if mapping:
        for f in set(mapping) | set(eff):
            if f in mapping:
                eff[f] = mapping.get(f)
    return eff


def apply_mapping(ext: Extraction, mapping: dict | None = None, cfg: dict | None = None) -> Extraction:
    """按（覆盖的）字段映射重建记录字段；未传 mapping 时沿用 Extraction.field_map。"""
    cfg = cfg or load_config()
    eff = _effective_map(ext, mapping)
    new_records = []
    for rec in ext.records:
        old_fields = rec.fields or {}
        fields = dict(old_fields)
        col_conf = rec.meta.get("col_conf") or {}
        for field in COMPARE_FIELDS:
            col = eff.get(field)
            if not col:
                fields[field] = FieldValue(raw="", normalized="", source=rec.source,
                                           confidence=0.0, valid=None,
                                           notes=["该字段未映射到列"])
                continue
            if col == ext.field_map.get(field) and field in old_fields:
                # 自动映射未变：保留已抽取（可能是精识）得到的字段值/置信度/normalized
                fields[field] = old_fields[field]
                continue
            raw = rec.raw_cols.get(col, "")
            conf = col_conf.get(col)
            if conf is None:
                conf = rec.confidence if rec.source == "ocr" else 1.0
            valid, normalized, notes = validate_field(field, raw, cfg)
            fields[field] = FieldValue(raw=raw, normalized=normalized or "",
                                       source=(rec.source or ext.source or "rule"),
                                       confidence=float(conf or 0.0), valid=valid,
                                       notes=list(notes))
        new_records.append(Record(
            row_no=rec.row_no, page=rec.page, src_file=rec.src_file, fields=fields,
            source=rec.source, confidence=rec.confidence,
            raw_cols=rec.raw_cols, meta=rec.meta,
        ))
    out = Extraction.from_dict(ext.to_dict())
    out.field_map = eff
    out.records = new_records
    return out


def _norm(field: str, fv: FieldValue | None):
    raw = fv.raw if fv else ""
    if field == "name":
        return normalize_name(raw)
    if field == "account":
        return normalize_digits(raw)
    if field == "amount":
        return parse_amount(raw)
    return clean_ocr_text(raw)


def _equal(field: str, a: FieldValue | None, b: FieldValue | None) -> bool:
    va, vb = _norm(field, a), _norm(field, b)
    if field == "amount":
        if va is None and vb is None:
            return True
        if va is None or vb is None:
            return False
        return abs(va - vb) <= Decimal("0.005")
    return va == vb


def _sim(field: str, a: FieldValue | None, b: FieldValue | None) -> float:
    va, vb = _norm(field, a), _norm(field, b)
    if field == "amount":
        if va is None or vb is None:
            return 0.4 if (va is not None or vb is not None) else 0.0
        return 1.0 if abs(va - vb) <= Decimal("0.005") else 0.0
    va = "" if va is None else str(va)
    vb = "" if vb is None else str(vb)
    if not va or not vb:
        return 0.4 if (va or vb) else 0.0
    if va == vb:
        return 1.0
    if field == "account" and len(va) >= 6 and len(vb) >= 6 and (
            va.startswith(vb) or vb.startswith(va)
            or va.endswith(vb) or vb.endswith(va)):
        return 0.7
    return ratio(va, vb)


def _pair_score(r1: Record, r2: Record) -> float:
    acc = _sim("account", r1.fields.get("account"), r2.fields.get("account"))
    name = _sim("name", r1.fields.get("name"), r2.fields.get("name"))
    amt = _sim("amount", r1.fields.get("amount"), r2.fields.get("amount"))
    return round(0.5 * acc + 0.3 * name + 0.2 * amt, 3)


def _amount_total(records: list[Record]) -> Decimal:
    total = Decimal("0")
    for r in records:
        fv = r.fields.get("amount")
        v = parse_amount(fv.raw if fv else "")
        if v is not None:
            total += v
    return total


def compare_extractions(ext1: Extraction, ext2: Extraction, mapping: dict | None = None,
                        cfg: dict | None = None, record_key: list[str] | None = None
                        ) -> CompareResult:
    """比对两份 Extraction。

    ext1 = 文件1（明细表 / 被查找侧）；ext2 = 文件2（基准侧）。
    mapping 可为:
    - None：两侧各自用 Extraction.field_map；
    - {"field": col}：两侧共用一个映射覆盖；
    - {"file1": {...}, "file2": {...}}：分侧覆盖。
    """
    cfg = cfg or load_config()
    if mapping and ("file1" in mapping or "file2" in mapping):
        m1, m2 = mapping.get("file1"), mapping.get("file2")
    else:
        m1 = m2 = mapping
    e1 = apply_mapping(ext1, m1, cfg)
    e2 = apply_mapping(ext2, m2, cfg)

    key_fields = record_key
    if key_fields is None:
        key_fields = (cfg.get("alignment") or {}).get("record_key") or []
    align = align_records(e1.records, e2.records, key_fields, cfg)
    mode = align["mode"]
    low_thr = float((cfg.get("thresholds") or {}).get("confidence_low", 0.80))
    pair_methods = align.get("pair_methods") or ["key"] * len(align["pairs"])

    items: list[CompareItem] = []
    ok = diff = pending = suspect = unmatched = 0
    secondary = 0
    for (i1, i2), method in zip(align["pairs"], pair_methods):
        if i1 is None:
            continue
        r1 = e1.records[i1]
        r2 = e2.records[i2] if i2 is not None else None

        if r2 is None:
            # 文件1 有、文件2 中找不到对应记录（文件1 主体视角下的「对不上」）
            unmatched += 1
            reason = "文件2 中未找到匹配记录"
            if align.get("key_fields"):
                kv = record_key_of(r1, align["key_fields"])
                if any(kv):
                    reason += f"（记录键 {kv}）"
            if mode == "row_order":
                reason += "；按行号对齐，文件2 行数不足"
            else:
                reason += "，姓名兜底也未找到唯一对应记录"
            items.append(CompareItem(status="unmatched", reason=reason, score=0.0,
                                     pair_method=method, file1=r1))
            continue
        if method == "name":
            secondary += 1

        reasons: list[str] = []
        diff_fields: dict[str, dict] = {}
        any_low = False
        for field in COMPARE_FIELDS:
            fv1 = r1.fields.get(field)
            fv2 = r2.fields.get(field)
            if _equal(field, fv1, fv2):
                c1 = fv1.confidence if fv1 else 0.0
                c2 = fv2.confidence if fv2 else 0.0
                if (min(c1, c2) < low_thr
                        and (_review_needs_confirm(fv1) or _review_needs_confirm(fv2))):
                    any_low = True
                    c_reason = (f"{_FIELD_LABELS[field]}值与文件2一致，但本地 OCR 字段"
                                "已降级待确认（风险页/歧义），需人工确认")
                    reasons.append(c_reason)
                    diff_fields[field] = {
                        "file1": fv1.to_dict() if fv1 else FieldValue().to_dict(),
                        "file2": fv2.to_dict() if fv2 else FieldValue().to_dict(),
                        "low_confidence": True,
                        "mismatch": False,
                        "reason": c_reason,
                    }
                continue
            raw1 = fv1.raw if fv1 else ""
            raw2 = fv2.raw if fv2 else ""
            if field == "account":
                reason = f"账号不一致：文件1「{raw1}」 / 文件2「{raw2}」"
            elif field == "amount":
                v1 = parse_amount(raw1)
                v2 = parse_amount(raw2)
                if (v1 is None) != (v2 is None):
                    reason = f"金额缺失：文件1「{raw1}」 / 文件2「{raw2}」"
                else:
                    reason = f"金额不一致：文件1「{raw1}」 / 文件2「{raw2}」"
            else:
                reason = f"姓名不一致：文件1「{raw1}」 / 文件2「{raw2}」"
            c1 = fv1.confidence if fv1 else 0.0
            c2 = fv2.confidence if fv2 else 0.0
            low = min(c1, c2) < low_thr
            any_low = any_low or low
            reasons.append(reason)
            diff_fields[field] = {
                "file1": fv1.to_dict() if fv1 else FieldValue().to_dict(),
                "file2": fv2.to_dict() if fv2 else FieldValue().to_dict(),
                "low_confidence": bool(low),
                "mismatch": True,
                "reason": reason,
            }

        score = _pair_score(r1, r2)
        if not reasons:
            status = "ok"
            ok += 1
            reason_text = ""
        elif any_low:
            status = "pending"
            pending += 1
            reason_text = (f"低置信字段（阈值 {low_thr:.2f}），不直接判差异，请人工确认："
                           + "；".join(reasons))
        elif mode == "row_order":
            status = "suspect"
            suspect += 1
            reason_text = ("按行号对齐（未配置记录键），配对可能有误，请人工复核："
                           + "；".join(reasons))
        else:
            status = "diff"
            diff += 1
            reason_text = "；".join(reasons)

        if method == "name" and reasons:
            reason_text = "按姓名兜底配对（记录键不一致），请复核：" + reason_text

        items.append(CompareItem(
            status=status, reason=reason_text, score=score,
            row_file2=r2.row_no, file1=r1, file2=r2, diff_fields=diff_fields,
            pair_method=method,
        ))

    t1, t2 = _amount_total(e1.records), _amount_total(e2.records)
    file2_only = len(align.get("unmatched2") or [])
    total = ok + diff + pending + suspect + unmatched
    summary = {
        "total": total,
        "ok": ok, "diff": diff, "pending": pending, "suspect": suspect,
        "unmatched": unmatched, "file2_only": file2_only,
        "file1_amount_total": str(t1),
        "file2_amount_total": str(t2),
    }
    diagnostics = {
        "alignment": {
            "mode": mode, "key_fields": align.get("key_fields") or [],
            "warnings": align.get("warnings") or [],
            "duplicates": align.get("duplicates") or {},
            "secondary_pairs": secondary,
            "file2_only": file2_only,
        },
        "confidence_low_threshold": low_thr,
        "mapping": {"file1": e1.field_map, "file2": e2.field_map},
    }
    return CompareResult(items=items, summary=summary, diagnostics=diagnostics,
                         meta={"files": [e1.path, e2.path]})
