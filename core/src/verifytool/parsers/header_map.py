"""表头 → 字段映射（配置驱动；自 v1 pdf_ocr._field_indices / excel_reader.pick_field_columns 合并）。

择优维度（从高到低）：**强命中 > 汇总口径 > 关键词长度 > 靠后的列**。
- 强命中：关键词与列名互为子串（含去括号变体）；
- 长关键词（>=4 字）只认强命中，不做模糊（避免「工程名称≈客户名称」误撞）；
- 短关键词允许模糊（阈值来自配置 thresholds.ocr_header_fuzzy）；
- 金额列的「合计/小计/总计」列名精确相等时，汇总口径优先。
"""
from __future__ import annotations

import re

from ..config import load_config
from ..normalize.text import ratio


def _header_variants(header: str) -> list[str]:
    out = [header]
    condensed = re.sub(r"[（(][^（）()]*[）)]", "", header).strip()
    if condensed and condensed != header:
        out.append(condensed)
    return out


def field_indices(headers: list[str], cfg: dict | None = None) -> dict[str, int | None]:
    cfg = cfg or load_config()
    fields = cfg.get("fields") or {}
    aggregate_kws = set(cfg.get("aggregate_amount_keywords") or [])
    fuzzy_min = float((cfg.get("thresholds") or {}).get("ocr_header_fuzzy", 0.45))

    field_col: dict[str, int | None] = {}
    for field, fcfg in fields.items():
        kws = fcfg.get("aliases") or []
        excludes = fcfg.get("exclude") or []
        best_i, best_key = None, (-1, -1, -1)
        for i, h in enumerate(headers):
            if not h:
                continue
            if any(x in h for x in excludes):
                continue
            variants = _header_variants(h)
            strong_only = bool(fcfg.get("strong_only"))
            for kw in kws:
                strong = any(kw in v or v in kw for v in variants)
                if not strong and (len(kw) >= 4 or strong_only):
                    continue
                score = max(ratio(v, kw) for v in variants)
                if strong:
                    score = max(score, 0.9)
                if score < fuzzy_min:
                    continue
                aggregate = 0
                if field == "amount" and kw in aggregate_kws:
                    if any(v.strip() == kw for v in variants):
                        aggregate = 1
                key = (1 if strong else 0, aggregate, len(kw))
                if key >= best_key:
                    best_i, best_key = i, key
        field_col[field] = best_i
    return field_col


def field_names_from_indices(headers: list[str], field_col: dict[str, int | None]) -> dict[str, str | None]:
    out = {}
    for field, i in (field_col or {}).items():
        out[field] = headers[i] if (i is not None and 0 <= i < len(headers)) else None
    return out


def field_column_scores(headers: list[str], cfg: dict | None = None) -> dict[str, list[dict]]:
    """每列对各字段的表头匹配分（供自动映射推断使用；规则与 field_indices 一致）。

    返回 ``{field: [{"score": 0~1, "alias": 命中别名或 None, "aggregate": bool}, ...]}``。
    """
    cfg = cfg or load_config()
    fields = cfg.get("fields") or {}
    aggregate_kws = set(cfg.get("aggregate_amount_keywords") or [])
    fuzzy_min = float((cfg.get("thresholds") or {}).get("ocr_header_fuzzy", 0.45))
    out: dict[str, list[dict]] = {}
    for field, fcfg in fields.items():
        kws = fcfg.get("aliases") or []
        excludes = fcfg.get("exclude") or []
        strong_only = bool(fcfg.get("strong_only"))
        rows = []
        for h in headers:
            best = {"score": 0.0, "alias": None, "aggregate": False}
            if not h or any(x in h for x in excludes):
                rows.append(best)
                continue
            variants = _header_variants(h)
            for kw in kws:
                strong = any(kw in v or v in kw for v in variants)
                if not strong and (len(kw) >= 4 or strong_only):
                    continue
                score = max(ratio(v, kw) for v in variants)
                if strong:
                    score = max(score, 0.9)
                if score < fuzzy_min:
                    continue
                aggregate = bool(
                    field == "amount" and kw in aggregate_kws
                    and any(v.strip() == kw for v in variants))
                if score > best["score"]:
                    best = {"score": float(score), "alias": kw, "aggregate": aggregate}
                elif score == best["score"] and aggregate and not best["aggregate"]:
                    best = {"score": float(score), "alias": kw, "aggregate": True}
            rows.append(best)
        out[field] = rows
    return out


def header_score(cells_text: list[str], cfg: dict | None = None) -> int:
    """某行像「表头行」的程度：命中字段关键词的单元格数（表格解析定位表头用）。"""
    cfg = cfg or load_config()
    fields = cfg.get("fields") or {}
    score = 0
    for text in cells_text:
        if not text or len(text) > 15:
            continue
        for fcfg in fields.values():
            kws = fcfg.get("aliases") or []
            if any(kw in text for kw in kws):
                score += 1
                break
    return score


def dedupe_headers(headers: list[str]) -> list[str]:
    """列名去重：空列名补「第N列」，重名加「#列号」后缀。"""
    out, seen = [], set()
    for i, h in enumerate(headers):
        name = h or f"第{i + 1}列"
        if name in seen:
            name = f"{name}#{i + 1}"
        seen.add(name)
        out.append(name)
    return out
