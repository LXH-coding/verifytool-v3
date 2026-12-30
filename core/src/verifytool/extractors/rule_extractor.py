"""规则抽取器：把解析器输出的原始 table Document 转成统一 Extraction。

表格值是确定性读取（source=rule, confidence=1.0）；
字段自动映射走配置驱动的 header_map.field_indices；校验走 validators。
"""
from __future__ import annotations

from ..config import load_config
from ..models import Extraction, FieldValue, Record, Sheet
from ..normalize.text import normalize_digits
from ..parsers.header_map import dedupe_headers, field_indices
from ..registry import EXTRACTORS
from ..validators.fields import field_validation


def _is_template_meta_row(values: list[str], headers: list[str], field_col: dict,
                          cfg: dict) -> bool:
    """识别表格模板里的「说明行 / 示例行」等非业务数据行，避免混进核对或合计。"""
    cfg_meta = cfg.get("template_meta_row_markers") or {}
    seq_words = cfg_meta.get("seq_markers") or ("说明", "示例")
    acc_prefixes = cfg_meta.get("account_prefixes") or ("必填项", "填写")
    seq_i = field_col.get("seq")
    if seq_i is None:
        seq_i = 0 if headers else None
    if seq_i is not None and seq_i < len(values):
        sv = (values[seq_i] or "").strip()
        if any(w in sv for w in seq_words):
            return True
    acc_i = field_col.get("account")
    if acc_i is not None and acc_i < len(values):
        av = (values[acc_i] or "").strip()
        digits = normalize_digits(av)
        # 账号列写“必填项：…/填写…”且不足 6 位数字 → 模板填写说明行（真实账号至少 6 位）
        if av and len(digits) < 6 and any(av.startswith(p) for p in acc_prefixes):
            return True
    return False


def _rule_field(field: str, raw: str, cfg: dict) -> FieldValue:
    v = field_validation(field, raw, cfg)
    return FieldValue(raw=raw, normalized=v["normalized"], source="rule",
                      confidence=1.0, valid=v["valid"], notes=v["notes"])


@EXTRACTORS.register("rule")
def extract_document(doc, sheet_name: str | None = None, cfg: dict | None = None) -> Extraction:
    """Document(table) → Extraction（某一张 sheet）。"""
    cfg = cfg or load_config()
    sheets = doc.sheets if hasattr(doc, "sheets") else (doc.get("sheets") or [])
    if not sheets:
        raise ValueError(f"{doc.path or ''} 中没有可用的工作表")
    sheet = None
    if sheet_name:
        for s in sheets:
            if s.name == sheet_name:
                sheet = s
                break
        if sheet is None:
            sheet = sheets[0]
    else:
        sheet = sheets[0]

    headers = dedupe_headers(list(sheet.headers or []))
    field_col = field_indices(headers, cfg)
    field_names = {f: (headers[i] if (i is not None and 0 <= i < len(headers)) else None)
                   for f, i in field_col.items()}

    records = []
    for r in sheet.rows or []:
        values = list(r.get("values") or [])
        if len(values) < len(headers):
            values += [""] * (len(headers) - len(values))
        if _is_template_meta_row(values, headers, field_col, cfg):
            continue
        raw_cols = {headers[i]: values[i] for i in range(len(headers))}
        fields = {}
        for field, i in field_col.items():
            raw = values[i] if (i is not None and i < len(values)) else ""
            fields[field] = _rule_field(field, raw, cfg)
        confs = [fields[f].confidence for f in ("name", "account", "amount")
                 if fields.get(f) and fields[f].raw.strip()]
        records.append(Record(
            row_no=int(r.get("row") or len(records) + 1),
            page=None, src_file=str(getattr(doc, "path", "")),
            fields=fields, source="rule",
            confidence=(sum(confs) / len(confs) if confs else 1.0),
            raw_cols=raw_cols, meta={"sheet": sheet.name},
        ))

    return Extraction(
        path=str(getattr(doc, "path", "")), kind="table", sheet_name=sheet.name,
        headers=headers, field_map=field_names, records=records,
        declared_total=None, pages=1, source="rule", confidence=1.0,
        diagnostics=dict(sheet.diagnostics or {}),
    )
