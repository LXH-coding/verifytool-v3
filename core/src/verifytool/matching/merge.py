"""多份来源聚合（自 v1 source_merge.py 迁移，适配 v2 Extraction）。

行结构仍是 Record（fields 为 FieldValue，raw_cols 为列名→文本）。
- 列定义与自动映射以第一份非空为准；
- 各份声明合计收集后由 format_declared_total 给出带完整度标注的总计；
- 每份的来源标签（src_file）保留，重名自动加序号。
"""
from __future__ import annotations

import os
from decimal import Decimal

from ..models import Extraction, FieldValue, Record
from ..normalize.text import clean_ocr_text, parse_amount
from ..parsers.header_map import dedupe_headers


def _unique_labels(paths):
    labels, seen = [], {}
    for p in paths:
        base = os.path.basename(p) or p
        if base in seen:
            seen[base] += 1
            base = f"{base} ({seen[base]})"
        else:
            seen[base] = 1
        labels.append(base)
    return labels


def resolve_col(src_headers, base_headers, mapped_name):
    """在某个来源的列名表里解析映射列名：精确 → 去空白 → 同列位兜底 → None。"""
    if not mapped_name:
        return None
    if mapped_name in src_headers:
        return mapped_name
    key = clean_ocr_text(mapped_name)
    for h in src_headers:
        if clean_ocr_text(h) == key:
            return h
    if mapped_name in base_headers:
        i = base_headers.index(mapped_name)
        if i < len(src_headers):
            return src_headers[i]
    return None


def format_declared_total(declared_totals):
    """总合计文案（多份时标注识别完整度，避免漏识别被静默低估）。"""
    if not declared_totals:
        return None
    if len(declared_totals) == 1:
        return declared_totals[0]
    nums = [parse_amount(t) for t in declared_totals]
    hits = [i for i, v in enumerate(nums) if v is not None]
    if not hits:
        return None
    total = sum((nums[i] for i in hits), Decimal("0"))
    if len(hits) == len(nums):
        return f"{total}（{len(nums)}/{len(nums)} 份）"
    miss = "、".join(f"第{i + 1}份" for i in range(len(nums)) if i not in hits)
    return f"{total}（{len(hits)}/{len(nums)} 份，{miss}未识别到合计行，已忽略）"


def merge_extractions(extractions: list[Extraction], cfg: dict | None = None) -> Extraction:
    """把同侧多份 Extraction 纵向拼成一个逻辑源。"""
    assert extractions, "merge 至少需要一份来源"
    exts = list(extractions)
    labels = _unique_labels([e.path for e in exts])

    base_headers = []
    for e in exts:
        if e.headers:
            base_headers = dedupe_headers(list(e.headers))
            break

    merged_records: list[Record] = []
    sources = []
    component_diags = []
    declared_raws: list[str] = []
    any_ocr = any(e.source == "mineru" for e in exts)
    any_model = any(e.source in ("mineru", "model") for e in exts)
    total_pages = 0

    for e, label in zip(exts, labels):
        src_headers = dedupe_headers(list(e.headers or []))
        for rec in e.records:
            # 列名归一到 base_headers（方便映射与展示）
            new_cols = {}
            if src_headers and base_headers and src_headers != base_headers:
                for bh in base_headers:
                    actual = resolve_col(src_headers, base_headers, bh)
                    new_cols[bh] = rec.raw_cols.get(actual, "") if actual else ""
            else:
                new_cols = dict(rec.raw_cols or {})
            meta = dict(rec.meta or {})
            meta["src"] = label
            merged_records.append(Record(
                row_no=0, page=rec.page, src_file=label, fields=rec.fields,
                source=rec.source, confidence=rec.confidence,
                raw_cols=new_cols, meta=meta,
            ))
        total_pages += int(e.pages or 0)
        comp_diag = dict(e.diagnostics or {})
        comp_diag["_source_label"] = label
        component_diags.append(comp_diag)
        dt = e.declared_total
        if dt is not None and (dt.raw or dt.normalized):
            declared_raws.append(dt.raw or dt.normalized)
        sources.append({
            "label": label, "path": e.path, "kind": e.kind,
            "sheet": e.sheet_name, "rows": len(e.records),
            "pages": e.pages, "declared_total": (dt.raw if dt else None),
        })

    for i, r in enumerate(merged_records, start=1):
        r.row_no = i

    declared = None
    text_total = format_declared_total(declared_raws)
    if text_total is not None:
        declared = FieldValue(raw=text_total, normalized=text_total,
                              source=("mineru" if any_ocr else
                                      ("model" if any_model else "rule")),
                              confidence=1.0, valid=None)
    confs = [r.confidence for r in merged_records if r.confidence > 0]
    return Extraction(
        path=exts[0].path, kind=exts[0].kind, sheet_name=exts[0].sheet_name,
        headers=base_headers,
        field_map=dict(exts[0].field_map or {}),
        records=merged_records,
        declared_total=declared,
        pages=total_pages or 1,
        source=("mineru" if any_ocr else exts[0].source),
        confidence=(sum(confs) / len(confs) if confs else 0.0),
        diagnostics={
            "components": component_diags,
            "sources": sources,
        },
        diagnostics_extra={"sources": sources},
    )
