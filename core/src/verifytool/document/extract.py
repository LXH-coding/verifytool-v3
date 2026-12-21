"""文档解析主流程（v3）：规则/文本层 → MinerU OCR 文本 + Qwen 结构化 → 确定性交叉校验。

流程：
1. 文本层 PDF：保持 pdfplumber 确定性解析（source=text）；
2. 图片 / 扫描件 PDF：Pillow/PyMuPDF 渲染 → 按行带切段（``source.split_page_segments``）
   → 每段并行调用 Qwen（表头 + 行 JSON）与 MinerU（纯文本 OCR）；
3. 交叉校验（``_crosscheck_records``）：Qwen 的姓名/账号/金额必须在 MinerU 文本行中
   以完整 token 命中（支持识别「交易笔数 1 + 8300.00 → 18300.00」这类相邻列粘连）：
   - 命中 → confidence=0.90、source=mineru；
   - 未命中/冲突 → 降级 confidence=0.60（比对层进入「待确认」，不直接判差异）；
   - 校验失败 → confidence=0.40、valid=False（拒收）；
   - MinerU 整段失败 → 保留 Qwen 结果（source=model，确定性校验通过的 0.90）。
4. 聚合：表头/列定义取自首个可用段；续页/续段沿用列定义；跳过重复表头；
   「合计/小计」行 → declared_total 并停止该段；空行/非人员行过滤；相邻段去重。
"""
from __future__ import annotations

import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

from ..config import load_config
from ..model.http_gateway import make_gateway
from ..models import Extraction, FieldValue, Record
from ..normalize.text import clean_ocr_text, normalize_digits, normalize_name, parse_amount
from ..parsers import kinds
from ..parsers.header_map import dedupe_headers, field_indices, header_score
from ..record_rules import is_record_row
from ..validators.fields import field_validation, validate_field
from . import agent, mineru
from .source import (
    cap_image_size, guard_no_whole_long_image, open_image, render_page, split_in_half,
    split_page_segments, to_data_url,
)

logger = logging.getLogger("verifytool.document")


# ================================================================ 通用字段构造

def _conf(cfg: dict) -> tuple[float, float, float]:
    mcfg = cfg.get("model") or {}
    return (float(mcfg.get("confidence_confirmed", 0.90)),
            float(mcfg.get("confidence_warn", 0.60)),
            float(mcfg.get("confidence_invalid", 0.40)))


def _make_field(field: str, raw, cfg: dict, source: str = "model",
                confidence: float | None = None) -> FieldValue:
    raw = "" if raw is None else str(raw)
    confirmed, _warn, invalid = _conf(cfg)
    valid, normalized, notes = validate_field(field, raw, cfg)
    if confidence is None:
        if valid is False:
            confidence = invalid
        elif raw.strip():
            confidence = confirmed
        else:
            confidence = 0.0
    return FieldValue(raw=raw, normalized=normalized if normalized is not None else "",
                      source=source, confidence=confidence, valid=valid, notes=list(notes))


def _row_field_hits(row_texts, cfg: dict) -> set[str]:
    fields_cfg = cfg.get("fields") or {}
    hits = set()
    for text in row_texts or []:
        if not text:
            continue
        for field, fcfg in fields_cfg.items():
            if any(kw in text or text in kw for kw in (fcfg.get("aliases") or [])):
                hits.add(field)
                break
    return hits


# ================================================================ 文本层 PDF（确定性）

def _extract_text_page(pno, plumber_page, cfg, prior=None, diag=None):
    """pdfplumber 文本层单页解析（沿用 v2 逻辑，source=text，confidence=1.0）。"""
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
        field_col = field_indices(headers, cfg)
    ncol = len(headers)
    intervals = [(i * 100, i * 100 + 99) for i in range(ncol)]
    columns = [{"idx": i, "interval": intervals[i],
                "header": headers[i] or f"第{i + 1}列"} for i in range(ncol)]

    rows, total_fv = [], None
    for ri, r in enumerate(body):
        cols = {columns[i]["header"]: (r[i] if i < len(r) else "") for i in range(ncol)}
        if any("合计" in str(v) for v in r):
            ai = field_col.get("amount")
            if ai is not None and ai < len(r):
                total_fv = _make_field("amount", r[ai], cfg, "text", 1.0)
            if diag is not None:
                diag["skipped_after_total"] = diag.get("skipped_after_total", 0) + sum(
                    1 for rest in body[ri + 1:] if any(str(c).strip() for c in rest))
            break
        fields = {}
        for field, i in field_col.items():
            val = r[i] if (i is not None and i < len(r)) else ""
            fields[field] = _make_field(field, val, cfg, "text", 1.0)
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


# ================================================================ 交叉校验

def _is_cjk(ch: str) -> bool:
    return bool(ch) and ("\u4e00" <= ch <= "\u9fff")


def _name_hit(name: str, line: str) -> str | None:
    if not name or len(name) < 2:
        return None
    n = len(name)
    idx = 0
    while True:
        pos = line.find(name, idx)
        if pos < 0:
            return None
        before = line[pos - 1] if pos > 0 else ""
        after = line[pos + n] if pos + n < len(line) else ""
        if not _is_cjk(before) and not _is_cjk(after):
            return "ok"
        idx = pos + 1


def _account_hit(acct: str, line: str) -> str | None:
    if not acct or len(acct) < 8:
        return None
    n = len(acct)
    idx = 0
    while True:
        pos = line.find(acct, idx)
        if pos < 0:
            return None
        after = line[pos + n] if pos + n < len(line) else ""
        # 前面的列常是纯数字（序号/预填单号），不要求前边界；后面若还是数字则可能是
        # 账号与下一数值列粘连，无法确认 → 降级待确认。
        if not after.isdigit():
            return "ok"
        idx = pos + 1


def _amount_pattern(val: Decimal) -> str:
    s = format(val.normalize(), "f")
    if "." in s:
        ip, dp = s.split(".", 1)
        return re.escape(ip) + r"\." + re.escape(dp) + r"0*"
    return re.escape(s) + r"(?:\.0+)?"


def _after_amount_ok(tail: str) -> bool:
    """金额后面允许：行尾/非数字/日期粘连（MinerU 纯文本会把日期列直接粘在金额后）。"""
    if not tail:
        return True
    if tail[:1].isdigit():
        return bool(re.match(r"^\d{4}[-/.]\d{1,2}[-/.]\d{1,2}", tail))
    if tail[:1] in ".," and tail[1:2].isdigit():
        return False
    return True


def _amount_hit(amount: Decimal, line: str, small_vals: list[str]) -> str | None:
    """金额命中：完整 token → ok；被相邻小整数列（交易笔数等）粘连前缀 → merged。"""
    pat = _amount_pattern(amount)
    rx = re.compile(pat)
    for m in rx.finditer(line):
        start, end = m.span()
        tail = line[end:]
        if not _after_amount_ok(tail):
            continue
        before = line[start - 1] if start > 0 else ""
        if not before.isdigit():
            return "ok"
        # 前一位是数字：取前缀连续数字串，若尾部等于其它数值列（1~4 位小整数）→ 粘连
        j = start
        while j > 0 and line[j - 1].isdigit():
            j -= 1
        prefix = line[j:start]
        if prefix and any(prefix == c or prefix.endswith(c) for c in small_vals):
            return "merged"
    return None


def _small_column_values(record: Record, cfg: dict) -> list[str]:
    """记录里除长数字（账号）以外的小整数/计数值（用于识别 MinerU 相邻列粘连）。"""
    vals = []
    for v in (record.raw_cols or {}).values():
        c = clean_ocr_text(v or "")
        if c.isdigit() and 1 <= len(c) <= 4:
            vals.append(c)
    return vals


def _line_verdicts(record: Record, line: str, cfg: dict) -> dict:
    fields = record.fields or {}
    out: dict[str, str | None] = {}
    fv_name = fields.get("name")
    name = normalize_name(fv_name.raw) if (fv_name and fv_name.valid is not False) else ""
    if name:
        out["name"] = _name_hit(name, line)
    fv_acc = fields.get("account")
    acct = normalize_digits(fv_acc.raw) if (fv_acc and fv_acc.valid is not False) else ""
    if acct:
        out["account"] = _account_hit(acct, line)
    fv_amt = fields.get("amount")
    amt_raw = fv_amt.raw if (fv_amt and fv_amt.valid is not False) else ""
    amt_val = parse_amount(amt_raw) if amt_raw else None
    if amt_val is not None:
        out["amount"] = _amount_hit(amt_val, line, _small_column_values(record, cfg))
    return out


def _crosscheck_records(records: list[Record], mineru_lines: list[str], cfg: dict) -> dict:
    """对 Qwen 结构化记录做 MinerU 纯文本交叉校验（就地更新字段置信度/来源/notes）。"""
    confirmed_thr, warn_thr, _invalid = _conf(cfg)
    stats = {"checked": 0, "confirmed": 0, "merged": 0, "downgraded": 0,
             "records_confirmed": 0, "records_downgraded": 0}
    plain_lines = [clean_ocr_text(ln) for ln in (mineru_lines or []) if ln and ln.strip()]
    if not plain_lines:
        return stats
    for rec in records:
        stats["checked"] += 1
        best = None  # (score, verdicts)
        name_fv = rec.fields.get("name")
        acc_fv = rec.fields.get("account")
        has_name = bool(name_fv is not None and name_fv.raw.strip()
                        and name_fv.valid is not False)
        has_acc = bool(acc_fv is not None and acc_fv.raw.strip()
                       and acc_fv.valid is not False)
        for line in plain_lines:
            verdicts = _line_verdicts(rec, line, cfg)
            score = (3 if verdicts.get("account") else 0) + \
                    (2 if verdicts.get("name") else 0) + \
                    (1 if verdicts.get("amount") else 0)
            # 必须由账号或姓名锚定；两者都没有时才允许金额锚定
            if has_name or has_acc:
                has_anchor = bool(verdicts.get("account") or verdicts.get("name"))
            else:
                has_anchor = bool(verdicts.get("amount"))
            if has_anchor and score > 0 and (best is None or score > best[0]):
                best = (score, verdicts)
        verdicts = best[1] if best else {}
        any_ok = False
        any_down = False
        for field in ("name", "account", "amount"):
            fv = rec.fields.get(field)
            if fv is None or fv.valid is False or not fv.raw.strip():
                continue
            v = verdicts.get(field)
            if v in ("ok", "merged"):
                fv.confidence = max(fv.confidence, confirmed_thr)
                fv.source = "mineru"
                note = ("MinerU 文本校验一致" if v == "ok"
                        else "MinerU 文本与相邻列粘连，已按结构化列拆分校验一致")
                if note not in fv.notes:
                    fv.notes.append(note)
                stats["confirmed"] += 1
                if v == "merged":
                    stats["merged"] += 1
                any_ok = True
            else:
                fv.confidence = min(fv.confidence, warn_thr)
                note = "MinerU 文本未命中或无法确认，已降级待确认"
                if note not in fv.notes:
                    fv.notes.append(note)
                stats["downgraded"] += 1
                any_down = True
        vals = [rec.fields[f].confidence for f in ("name", "account", "amount")
                if rec.fields.get(f) and rec.fields[f].raw.strip()]
        rec.confidence = sum(vals) / len(vals) if vals else 0.0
        rec.source = "mineru" if any(
            rec.fields.get(f) and rec.fields[f].source == "mineru"
            for f in ("name", "account", "amount")) else "model"
        if any_ok and not any_down:
            stats["records_confirmed"] += 1
        elif any_down:
            stats["records_downgraded"] += 1
    return stats


# ================================================================ 单段处理（模型调用）

def _looks_like_timeout(err: str) -> bool:
    t = (err or "").lower()
    return ("timed out" in t) or ("timeout" in t) or ("超时" in t)


def _merge_mineru_halves(gateway, img, cfg, page, depth):
    """把图对半切开分别识别 MinerU 并合并文本（输出截断 finish_reason=length 时重试用）。"""
    halves = split_in_half(img)
    if len(halves) < 2:
        return None
    lines, texts, usages, elapsed = [], [], [], 0.0
    truncated_any = False
    for h in halves:
        sub, err = _run_mineru_with_split(gateway, h, cfg, page, depth + 1)
        if err or not sub:
            continue
        lines.extend(sub.get("lines") or [])
        texts.append(sub.get("text") or "")
        usages.append(sub.get("usage") or {})
        elapsed += float(sub.get("elapsed") or 0)
        truncated_any = truncated_any or bool(sub.get("truncated"))
    if not lines:
        return None
    return {
        "text": "\n".join(texts), "lines": lines,
        "finish_reason": "length" if truncated_any else "stop",
        "truncated": truncated_any, "usage": usages[-1] if usages else {},
        "model": None, "elapsed": round(elapsed, 2), "page": page,
        "image": None, "split_retry": True, "split_truncated": truncated_any,
    }


def _run_mineru_with_split(gateway, img, cfg, page, depth=0):
    """调用 MinerU；finish_reason=length（截断）时把图对半切开重试并合并文本。

    超时不在此重试（超时重试代价大且易放大排队；由聚合层按 Qwen 结果 + 降级待确认处理）。
    """
    try:
        res = mineru.recognize_image(gateway, img, cfg=cfg, page=page)
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"
    if not res.get("truncated") or depth >= 1:
        if res.get("truncated"):
            res["split_truncated"] = True
        return res, None
    merged = _merge_mineru_halves(gateway, img, cfg, page, depth)
    if merged is None:
        res["split_truncated"] = True
        return res, None
    merged["model"] = res.get("model")
    return merged, None


def _run_agent_with_split(gateway, img, headers_hint, cfg, page, depth=0):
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
            sub, _e2 = _run_agent_with_split(gateway, h, hint, cfg, page, depth + 1)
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


def _fallback_from_mineru_plain(lines: list[str], headers_hint, cfg: dict, page: int):
    """Qwen 结构化失败时的兜底：仅当 MinerU 文本行按空白切分后列数与已知表头一致。"""
    from ..model.gateway import ModelError
    hint = list(headers_hint or [])
    if not hint:
        raise ModelError("Qwen 结构化失败，且无已知表头，MinerU 纯文本无法可靠分列")
    _confirmed, warn_thr, _invalid = _conf(cfg)
    field_col = field_indices(hint, cfg)
    field_names = {f: (hint[i] if i is not None and i < len(hint) else None)
                   for f, i in field_col.items()}
    rows: list[Record] = []
    for line in lines or []:
        toks = line.split()
        if len(toks) != len(hint):
            continue
        raw_cols = {hint[i]: toks[i] for i in range(len(hint))}
        if _looks_like_header_row({"raw_cols": raw_cols}, hint, cfg):
            continue
        fields = {}
        for field, hdr in field_names.items():
            raw = raw_cols.get(hdr, "") if hdr else ""
            v = field_validation(field, raw, cfg)
            if v["valid"] is False:
                fields[field] = FieldValue(raw=raw, normalized=v["normalized"],
                                           source="mineru", confidence=warn_thr,
                                           valid=False, notes=list(v["notes"]))
            else:
                fields[field] = FieldValue(raw=raw, normalized=v["normalized"],
                                           source="mineru",
                                           confidence=warn_thr if raw.strip() else 0.0,
                                           valid=v["valid"],
                                           notes=["MinerU 纯文本分列（未经结构化模型复核）"])
        confs = [fields[f].confidence for f in ("name", "account", "amount")
                 if fields.get(f) and fields[f].raw.strip()]
        rows.append(Record(row_no=len(rows) + 1, page=page, fields=fields,
                           source="mineru",
                           confidence=(sum(confs) / len(confs) if confs else 0.0),
                           raw_cols=raw_cols))
    if not rows:
        raise ModelError("Qwen 结构化失败；MinerU 纯文本行列数与已知表头不一致，无法分列")
    return Extraction(path="", kind="image", headers=hint, field_map=field_names,
                      records=rows, pages=1, source="mineru",
                      confidence=(sum(r.confidence for r in rows if r.confidence > 0)
                                  / max(1, len(rows))),
                      diagnostics={"fallback": "mineru_plain", "rows": len(rows)})


def _run_unit(unit: dict, headers_hint, cfg: dict, gateway, ai_pool) -> dict:
    """处理一个图像段：Qwen 结构化 + MinerU OCR 文本（并行）→ 交叉校验。"""
    page = int(unit.get("page") or 1)
    seg_idx = int(unit.get("index") or 1)
    img = unit["img"]
    want_mineru = bool((cfg.get("mineru") or {}).get("enabled", True))
    agent_fut = ai_pool.submit(_run_agent_with_split, gateway, img, headers_hint, cfg, page)
    mineru_fut = (ai_pool.submit(_run_mineru_with_split, gateway, img, cfg, page)
                  if want_mineru else None)
    agent_ext, agent_err = agent_fut.result()
    mineru_res, mineru_err = (mineru_fut.result() if mineru_fut is not None else (None, None))
    diag = {
        "page": page, "seg": seg_idx, "y0": unit.get("y0"), "y1": unit.get("y1"),
        "agent": {"ok": agent_ext is not None, "error": agent_err,
                  "model": (agent_ext.diagnostics or {}).get("model") if agent_ext else None,
                  "usage": (agent_ext.diagnostics or {}).get("usage") if agent_ext else None,
                  "elapsed": (agent_ext.diagnostics or {}).get("elapsed") if agent_ext else None,
                  "format": (agent_ext.diagnostics or {}).get("format") if agent_ext else None,
                  "rows": len(agent_ext.records) if agent_ext else 0},
        "mineru": {"ok": mineru_res is not None, "error": mineru_err,
                   "model": (mineru_res or {}).get("model"),
                   "usage": (mineru_res or {}).get("usage"),
                   "elapsed": (mineru_res or {}).get("elapsed"),
                   "truncated": bool((mineru_res or {}).get("truncated")),
                   "split_retry": bool((mineru_res or {}).get("split_retry")),
                   "lines": len((mineru_res or {}).get("lines") or [])},
        "crosscheck": None,
    }
    if agent_ext is None and mineru_res and headers_hint and \
            bool((cfg.get("mineru") or {}).get("crosscheck", True)):
        try:
            agent_ext = _fallback_from_mineru_plain(mineru_res.get("lines") or [],
                                                    headers_hint, cfg, page)
            agent_err = None
            diag["agent"]["fallback"] = "mineru_plain"
        except Exception as e:
            diag["agent"]["fallback_error"] = f"{type(e).__name__}: {e}"
    if agent_ext is not None:
        if mineru_res and (mineru_res.get("lines") or []) and \
                bool((cfg.get("mineru") or {}).get("crosscheck", True)):
            stats = _crosscheck_records(agent_ext.records, mineru_res["lines"], cfg)
            agent_ext.diagnostics = dict(agent_ext.diagnostics or {})
            agent_ext.diagnostics["crosscheck"] = stats
            diag["crosscheck"] = stats
            if agent_ext.records:
                agent_ext.source = ("mineru" if any(r.source == "mineru"
                                                    for r in agent_ext.records)
                                    else "model")
        elif mineru_res is None and agent_ext.records:
            # MinerU 未返回可用文本（超时/失败）：没有第二来源交叉校验，
            # 按确定性置信度策略把 Qwen 字段降级为「待确认」（不会静默当作高置信/直接判差异）。
            _confirmed, warn_thr, _invalid = _conf(cfg)
            no_crosscheck = bool((cfg.get("mineru") or {}).get("crosscheck", True))
            for r in agent_ext.records:
                for f in ("name", "account", "amount"):
                    fv = r.fields.get(f)
                    if fv is not None and fv.raw.strip() and fv.valid is not False:
                        if no_crosscheck:
                            fv.confidence = min(fv.confidence, warn_thr)
                            note = "MinerU 未返回可用文本（超时/失败），未交叉校验，已降级待确认"
                        else:
                            note = "MinerU 未返回可用文本，采用 Qwen 结构化结果"
                        if note not in fv.notes:
                            fv.notes.append(note)
                vals = [r.fields[f].confidence for f in ("name", "account", "amount")
                        if r.fields.get(f) and r.fields[f].raw.strip()]
                r.confidence = sum(vals) / len(vals) if vals else r.confidence
        diag["headers"] = list(agent_ext.headers or [])
        diag["rows"] = len(agent_ext.records)
    return {
        "page": page, "seg": seg_idx, "y0": unit.get("y0"), "y1": unit.get("y1"),
        "headers": list(agent_ext.headers or []) if agent_ext else [],
        "field_map": dict(agent_ext.field_map or {}) if agent_ext else {},
        "records": list(agent_ext.records or []) if agent_ext else [],
        "error": None if agent_ext is not None else (agent_err or mineru_err or "解析失败"),
        "diag": diag,
    }


# ================================================================ 聚合辅助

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


def _canonical_records(records, page_cols, page_field_col, ref_cols, ref_field_names):
    """把各段 Record.raw_cols 归一到对外列名（关键字段按字段语义，其余按列位）。"""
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


def _segment_image_units(img, page_no: int, cfg: dict) -> list[dict]:
    segs = split_page_segments(img, cfg)
    units = []
    for i, seg in enumerate(segs, start=1):
        units.append({"img": seg["img"], "page": page_no, "index": i,
                      "y0": seg.get("y0", 0), "y1": seg.get("y1", 0)})
    return units


# ================================================================ 主入口

def extract_document(path, cfg: dict | None = None, gateway=None, dpi: int = 300,
                     progress=None, source_type=None) -> Extraction:
    """PDF / 图片 → Extraction（文本层走 pdfplumber；扫描件/图片走 MinerU+Qwen 双通道）。"""
    cfg = cfg or load_config()
    if gateway is None:
        gateway = make_gateway(cfg)
    if gateway is None:
        raise ValueError("PDF/图片解析需要内网模型（MinerU / Qwen），未配置模型网关")

    def report(msg):
        if progress:
            progress(msg)

    dcfg = cfg.get("document") or {}
    render_dpi = int(dpi or dcfg.get("render_dpi", 300))
    is_img = kinds.is_image(path)
    name = os.path.basename(str(path))
    name_hint = f"「{name}」"

    text_units = []   # [(records, columns, field_col)] / (rows, total, cols, fcol)
    scan_units = []   # [{img, page, index, y0, y1}]
    page_diags = []
    declared_total = None
    total_pages = 1

    # ---------------- 1) 拆分为「文本层页」与「扫描段」
    if is_img:
        report("正在读取图片并切分…")
        img = open_image(path)
        img = cap_image_size(img, int(dcfg.get("image_max_side", 6000)))
        scan_units = _segment_image_units(img, 1, cfg)
        total_pages = 1
    else:
        import pymupdf
        doc = pymupdf.open(path)
        try:
            total_pages = len(doc)
            for pno, page in enumerate(doc):
                report(f"正在处理第 {pno + 1}/{len(doc)} 页…")
                text_len = len(page.get_text().strip())
                if text_len >= 30:
                    text_units.append(("text", pno))
                else:
                    img = render_page(page, render_dpi)
                    img = cap_image_size(img, int(dcfg.get("image_max_side", 6000)))
                    for u in _segment_image_units(img, pno + 1, cfg):
                        scan_units.append(u)
        finally:
            try:
                doc.close()
            except Exception:
                pass

    # ---------------- 2) 文本层页（pdfplumber 确定性解析）
    all_text_units = []
    if text_units:
        import pdfplumber
        plumber_doc = None
        prior = None
        try:
            plumber_doc = pdfplumber.open(path)
            for _kind, pno in text_units:
                page_diag = {}
                rows, total, cols, fcol = _extract_text_page(
                    pno, plumber_doc.pages[pno], cfg, prior, page_diag)
                page_diags.append(dict(page=pno + 1, source="text", **page_diag))
                all_text_units.append((rows, cols or [], fcol or {}))
                if cols and any(v is not None for v in (fcol or {}).values()):
                    prior = {"columns": cols, "field_col": fcol}
                if total is not None:
                    declared_total = total
        finally:
            if plumber_doc is not None:
                try:
                    plumber_doc.close()
                except Exception:
                    pass

    # ---------------- 3) 扫描件/图片段：MinerU + Qwen 双通道
    scan_results = []
    if scan_units:
        concurrency = max(1, int(dcfg.get("concurrency", 3)))
        ai_pool = ThreadPoolExecutor(max_workers=max(4, concurrency * 2),
                                     thread_name_prefix="vt-ai")
        unit_pool = ThreadPoolExecutor(max_workers=concurrency,
                                       thread_name_prefix="vt-unit")
        try:
            report(f"正在解析（MinerU + Qwen），共 {len(scan_units)} 段…")
            first = scan_units[0]
            r0 = _run_unit(first, None, cfg, gateway, ai_pool)
            scan_results.append(r0)
            ref_headers_hint = r0.get("headers") or None
            done = [1]
            if len(scan_units) > 1:
                report(f"正在解析（MinerU + Qwen），已完成 1/{len(scan_units)} 段…")
            futs = []
            for u in scan_units[1:]:
                futs.append(unit_pool.submit(_run_unit, u, ref_headers_hint, cfg,
                                             gateway, ai_pool))

            def _on_done(_f):
                done[0] += 1
                try:
                    report(f"正在解析（MinerU + Qwen），已完成 {done[0]}/{len(scan_units)} 段…")
                except Exception:
                    pass

            for f in futs:
                f.add_done_callback(_on_done)
            for f in futs:
                scan_results.append(f.result())
        finally:
            unit_pool.shutdown(wait=True)
            ai_pool.shutdown(wait=True)

    # ---------------- 4) 汇总各段 → 最终 Extraction
    if not text_units and not scan_units:
        raise ValueError(f"{name_hint} 没有可解析的页面")

    # 统一结果项：{"headers","field_map","records","diag","page"}
    units_out: list[dict] = []
    for rows, cols, fcol in all_text_units:
        col_names = [c["header"] for c in cols] if cols else []
        fmap = {f: (col_names[i] if i is not None and i < len(col_names) else None)
                for f, i in (fcol or {}).items()}
        units_out.append({"headers": col_names, "field_map": fmap, "records": rows,
                          "diag": {"source": "text"}, "page": rows[0].page if rows else 1})
    scan_errs = []
    for r in scan_results:
        units_out.append(r)
        page_diags.append(r["diag"])
        if r.get("error"):
            scan_errs.append(f"第{r.get('page')}页/段{r.get('seg')}: {r['error']}")

    # 参考表头：优先首个有字段映射的段；否则首个有表头的段
    ref = None
    for u in units_out:
        fmap = u.get("field_map") or {}
        if u.get("headers") and any(v is not None for v in fmap.values()):
            ref = u
            break
    if ref is None:
        for u in units_out:
            if u.get("headers"):
                ref = u
                break
    if ref is None:
        detail = "；".join(scan_errs[:2]) if scan_errs else "未识别到表头行"
        raise ValueError(
            f"{name_hint} 未识别到表头行（需包含 姓名/账号/金额 等表头字样）。{detail}")

    ref_cols = dedupe_headers([str(h) for h in (ref.get("headers") or [])])
    ref_fmap_raw = ref.get("field_map") or {}
    # 按最终列名重建 field_map
    ref_field_names = {f: (v if v in ref_cols else None) for f, v in ref_fmap_raw.items()}
    if not any(v is not None for v in ref_field_names.values()):
        idxs = field_indices(ref_cols, cfg)
        ref_field_names = {f: (ref_cols[i] if i is not None and i < len(ref_cols) else None)
                           for f, i in idxs.items()}

    all_rows: list[Record] = []
    prev_tail: list[tuple] = []
    stats = {"dropped_rows": 0, "non_person_rows": 0, "skipped_after_total": 0,
             "repeat_headers": 0}
    for u in units_out:
        u_cols = [str(h) for h in (u.get("headers") or [])]
        u_fmap = u.get("field_map") or {}
        u_field_col = {f: (u_cols.index(h) if h in u_cols else None)
                       for f, h in u_fmap.items()}
        records = _canonical_records(list(u.get("records") or []), u_cols,
                                     u_field_col, ref_cols, ref_field_names)
        unit_tail: list[tuple] = []
        for ri, rec in enumerate(records):
            if _is_total_row(rec, cfg):
                amt_col = ref_field_names.get("amount")
                raw_amt = (rec.raw_cols or {}).get(amt_col, "") if amt_col else ""
                if not raw_amt:
                    for v in (rec.raw_cols or {}).values():
                        if parse_amount(v) is not None and clean_ocr_text(v):
                            raw_amt = v
                            break
                if raw_amt and clean_ocr_text(raw_amt):
                    total_fv = _make_field("amount", raw_amt, cfg,
                                           rec.source or "model")
                    if total_fv.valid is not False:
                        declared_total = total_fv
                stats["skipped_after_total"] += sum(
                    1 for r2 in records[ri + 1:] if any((r2.raw_cols or {}).values()))
                break
            if _looks_like_header_row(rec, ref_cols, cfg):
                stats["repeat_headers"] += 1
                if u.get("diag") is not None:
                    u["diag"]["repeat_headers"] = u["diag"].get("repeat_headers", 0) + 1
                continue
            if not is_record_row(rec, cfg):
                amt = rec.fields.get("amount")
                if amt is not None and amt.raw.strip():
                    stats["non_person_rows"] += 1
                else:
                    stats["dropped_rows"] += 1
                continue
            sig = _sig_parts(rec)
            if any(_is_overlap_dup(sig, s) for s in prev_tail):
                continue
            unit_tail.append(sig)
            all_rows.append(rec)
        prev_tail = unit_tail[-3:]

    if not all_rows:
        detail = "；".join(scan_errs[:2]) if scan_errs else ""
        raise ValueError(
            f"{name_hint} 没有提取到任何数据行，请确认文件内容或图像/扫描质量"
            + (f"（{detail}）" if detail else ""))

    for i, r in enumerate(all_rows, start=1):
        r.row_no = i
        r.src_file = str(path)
    sources = {r.source for r in all_rows}
    if any(r.fields.get(f) is not None and r.fields[f].source == "mineru"
           for r in all_rows for f in ("name", "account", "amount")):
        source = "mineru"
    elif sources == {"text"}:
        source = "text"
    else:
        source = "model" if ("model" in sources or "mineru" in sources) else (
            all_rows[0].source or "model")
    confs = [r.confidence for r in all_rows if r.confidence > 0]
    ext_confidence = sum(confs) / len(confs) if confs else 0.0

    # 汇总 MinerU/Qwen 统计
    agg_mineru = {"segments_ok": 0, "segments_error": 0, "confirmed": 0,
                  "merged": 0, "downgraded": 0}
    agg_agent = {"segments_ok": 0, "segments_error": 0}
    for r in scan_results:
        d = r.get("diag") or {}
        if (d.get("agent") or {}).get("ok"):
            agg_agent["segments_ok"] += 1
        else:
            agg_agent["segments_error"] += 1
        if (d.get("mineru") or {}).get("ok"):
            agg_mineru["segments_ok"] += 1
        else:
            agg_mineru["segments_error"] += 1
        cc = d.get("crosscheck") or {}
        agg_mineru["confirmed"] += int(cc.get("confirmed", 0))
        agg_mineru["merged"] += int(cc.get("merged", 0))
        agg_mineru["downgraded"] += int(cc.get("downgraded", 0))

    report("提取完成")
    return Extraction(
        path=str(path), kind=("image" if is_img else "pdf"),
        headers=ref_cols, field_map=ref_field_names, records=all_rows,
        declared_total=declared_total, pages=(total_pages if not is_img else len(scan_units) or 1),
        source=source, confidence=ext_confidence,
        diagnostics={
            "pages": page_diags,
            "segments": len(scan_units),
            "empty_pages": [d.get("page") for d in page_diags
                            if d.get("rows") == 0 and d.get("source") != "text"],
            "dropped_rows": stats["dropped_rows"],
            "non_person_rows": stats["non_person_rows"],
            "skipped_after_total": stats["skipped_after_total"],
            "repeat_headers": stats["repeat_headers"],
            "mineru": agg_mineru,
            "agent": agg_agent,
            "errors": scan_errs,
        },
    )


def extract_document_headers(path, dpi: int = 300, cfg: dict | None = None,
                             gateway=None, progress=None) -> dict:
    """快速表头预识别（PDF/图片）：只解析首个可用页/段，返回 columns/field_col。"""
    cfg = cfg or load_config()
    if gateway is None:
        gateway = make_gateway(cfg)
    is_img = kinds.is_image(path)
    if not is_img:
        import pymupdf
        import pdfplumber
        doc = pymupdf.open(path)
        try:
            npages = min(len(doc), 3)
            text_pages, scan_pages = [], []
            for pno in range(npages):
                if len(doc[pno].get_text().strip()) >= 30:
                    text_pages.append(pno)
                else:
                    scan_pages.append(pno)
            if text_pages:
                with pdfplumber.open(path) as pdoc:
                    prior = None
                    for pno in text_pages:
                        rows, _total, cols, fcol = _extract_text_page(
                            pno, pdoc.pages[pno], cfg, prior)
                        names = [c["header"] for c in (cols or [])]
                        fmap = {f: (names[i] if i is not None and i < len(names) else None)
                                for f, i in (fcol or {}).items()}
                        if _row_field_hits(names, cfg) and len(_row_field_hits(names, cfg)) >= 2:
                            return {"columns": names, "field_col": fmap}
                        prior = {"columns": cols, "field_col": fcol} if cols else prior
            if scan_pages and gateway is not None:
                img = render_page(doc[scan_pages[0]], int(dpi or 300))
                img = cap_image_size(img, int((cfg.get("document") or {}).get("image_max_side", 6000)))
                segs = split_page_segments(img, cfg)
                if segs:
                    ext = agent.reread_table_image(gateway, segs[0]["img"], cfg=cfg, page=1)
                    names = dedupe_headers(list(ext.headers or []))
                    names = [str(h) for h in names]
                    fmap = {f: (names[i] if i is not None and i < len(names) else None)
                            for f, i in field_indices(names, cfg).items()}
                    return {"columns": names, "field_col": fmap}
        finally:
            try:
                doc.close()
            except Exception:
                pass
        return {"columns": [], "field_col": {}}

    img = open_image(path)
    img = cap_image_size(img, int((cfg.get("document") or {}).get("image_max_side", 6000)))
    segs = split_page_segments(img, cfg)
    if not segs:
        return {"columns": [], "field_col": {}}
    ext = agent.reread_table_image(gateway, segs[0]["img"], cfg=cfg, page=1)
    names = [str(h) for h in dedupe_headers(list(ext.headers or []))]
    fmap = {f: (names[i] if i is not None and i < len(names) else None)
            for f, i in field_indices(names, cfg).items()}
    return {"columns": names, "field_col": fmap}
