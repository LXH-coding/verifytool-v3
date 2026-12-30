"""本地 OCR 质量守卫：风险页 / 歧义字段降级待确认（替代原内网模型复核）。

规则（纯确定性，不依赖模型）：
- 页级风险：`ocr/extract.py` 诊断出的 no_grid / no_header / column_risk / failed
  页面，其 OCR 字段置信度封顶 `thresholds.confidence_warn`（默认 0.60）并追加
  「已降级待确认」note，进入匹配层的「待确认」状态（不静默放行）；
- 单格歧义：单元格 2x 精识 / 行带兜底 / 3x 复核候选互异时，同样封顶降级。
"""
from __future__ import annotations

from ..models import FieldValue

_FIELDS = ("name", "account", "amount")
AMBIGUOUS_NOTE = "多次识别候选不一致，已降级待确认"


def _warn(cfg: dict | None) -> float:
    return float(((cfg or {}).get("thresholds") or {}).get("confidence_warn", 0.60))


def _add_note(fv: FieldValue, note: str) -> None:
    fv.notes = list(fv.notes or [])
    if note not in fv.notes:
        fv.notes.append(note)


def _recompute_record_confidence(rec) -> None:
    vals = [rec.fields[f].confidence for f in _FIELDS
            if rec.fields.get(f) is not None and (rec.fields[f].raw or "").strip()]
    rec.confidence = sum(vals) / len(vals) if vals else 0.0


def _recompute_root(extraction) -> None:
    fields = [fv for r in (extraction.records or [])
              for fv in (r.fields or {}).values() if (fv.raw or "").strip()]
    sources = {fv.source for fv in fields}
    if "ocr" in sources:
        extraction.source = "ocr"
    elif "text" in sources:
        extraction.source = "text"
    confs = [r.confidence for r in (extraction.records or []) if r.confidence > 0]
    extraction.confidence = sum(confs) / len(confs) if confs else 0.0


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


def _downgrade_ocr_fields(records, warn: float, note: str, only_pages=None) -> int:
    """把本地 OCR 字段降级为待确认（仅 source=="ocr" 字段）；返回受影响字段数。"""
    affected = 0
    page_set = set(only_pages or [])
    for rec in records or []:
        if rec.source == "text":
            continue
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


def downgrade_field(fv: FieldValue, cfg: dict | None, note: str) -> None:
    """单字段降级：置信度封顶 warn + 追加 note（供单元格歧义使用）。"""
    fv.confidence = min(float(fv.confidence or 0.0), _warn(cfg))
    _add_note(fv, note)


def apply_local_quality_guard(extraction, cfg: dict | None = None) -> None:
    """对风险页的 OCR 字段做确定性降级，并把结论写入 diagnostics["quality_guard"]。"""
    if extraction is None:
        return
    diag = extraction.diagnostics or {}
    risky = _risk_pages(diag)
    if not risky:
        return
    warn = _warn(cfg)
    risk_flags = diag.get("risk_flags") or {}
    affected = 0
    for page in risky:
        flags = risk_flags.get(page)
        if flags is None:
            flags = risk_flags.get(str(page)) or []
        label = "/".join(str(f) for f in flags) if flags else "risk"
        note = f"本地 OCR 风险页（{label}）未经复核，已降级待确认"
        affected += _downgrade_ocr_fields(extraction.records, warn, note,
                                          only_pages=[page])
    _recompute_root(extraction)
    extraction.diagnostics = dict(diag)
    extraction.diagnostics["quality_guard"] = {
        "triggered": bool(affected),
        "risky_pages": risky,
        "risk_flags": {str(k): v for k, v in risk_flags.items()},
        "downgraded_fields": affected,
    }
