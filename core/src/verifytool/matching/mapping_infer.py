"""自动推断字段映射（姓名 / 账号 / 金额）。

分层策略（配置驱动）：
1. 表头别名线索（复用 parsers.header_map 的别名/排除/强命中规则）；
2. 列内容特征（确定性格式判断：姓名形态、账号位数、金额可解析、序号列排除）；
3. 两侧同值交集（同一列在文件1/文件2 都出现相同姓名/账号/金额）；
4. 综合打分并一对一分配（每列只映射一个字段）；
5. 歧义/低置信槽位可选调用内网模型兜底（结果仍须是两侧真实存在的列名）。

输出 ``{file1, file2, confidence, sources, evidence, used_ai, ai_error}``；
source 取值：auto（内容/交集推断）、header（仅表头别名回退）、ai、none。
"""
from __future__ import annotations

import re
from decimal import Decimal

from ..config import load_config
from ..normalize.text import clean_ocr_text, normalize_digits, normalize_name, parse_amount
from ..parsers.header_map import field_column_scores, field_indices

FIELDS = ("name", "account", "amount")
_LABEL = {"name": "姓名", "account": "账号", "amount": "金额"}
_SEQ_HEADER_ALIASES = ("序号",)


def _pct(v: float) -> str:
    return f"{round(max(0.0, min(1.0, v)) * 100)}%"


def _columns_of(ext) -> list[str]:
    cols = [c for c in (ext.headers or []) if c]
    if not cols:
        seen: list[str] = []
        for r in ext.records or []:
            for k in (r.raw_cols or {}):
                if k and k not in seen:
                    seen.append(k)
        cols = seen
    return cols


def _sample_columns(ext, cols, limit):
    """每列采样前 limit 条非空值 + 完整度。"""
    out = {}
    records = list(ext.records or [])
    total = len(records)
    for col in cols:
        vals: list[str] = []
        non_empty = 0
        for r in records:
            raw = (r.raw_cols or {}).get(col, "")
            s = str(raw).strip() if raw is not None else ""
            if not s:
                continue
            non_empty += 1
            if len(vals) < limit:
                vals.append(s)
        out[col] = {"values": vals, "completeness": (non_empty / total if total else 0.0),
                    "non_empty": non_empty}
    return out


def _name_like(v: str, cfg: dict) -> bool:
    icfg = cfg.get("inference") or {}
    t = normalize_name(v)
    if not t:
        return False
    lo = int(icfg.get("name_min_len", 2))
    hi = int(icfg.get("name_max_len", 6))
    if not (lo <= len(t) <= hi):
        return False
    if not re.fullmatch(r"[\u4e00-\u9fffA-Za-z·•]+", t):
        return False
    if any(x and x in t for x in (icfg.get("name_exclude_values") or [])):
        return False
    return True


def _account_like(v: str, cfg: dict) -> bool:
    vcfg = ((cfg.get("validation") or {}).get("account") or {})
    lo, hi = int(vcfg.get("min_len", 14)), int(vcfg.get("max_len", 22))
    digits = normalize_digits(v)
    if not (lo <= len(digits) <= hi):
        return False
    cleaned = clean_ocr_text(v)
    if not cleaned:
        return False
    allowed = re.sub(r"[0-9\s\-]", "", cleaned)
    return len(allowed) <= max(2, int(len(cleaned) * 0.25))


def _amount_like(v: str, cfg: dict) -> bool:
    icfg = cfg.get("inference") or {}
    cleaned = clean_ocr_text(v)
    parsed = parse_amount(cleaned)
    if parsed is None:
        return False
    digits = normalize_digits(cleaned)
    if len(digits) > int(icfg.get("amount_max_digits", 12)):
        return False
    vcfg = ((cfg.get("validation") or {}).get("amount") or {})
    lo = Decimal(str(vcfg.get("min", -100000000)))
    hi = Decimal(str(vcfg.get("max", 100000000)))
    if parsed < lo or parsed > hi:
        return False
    return True


def _seq_like(values: list[str]) -> bool:
    if len(values) < 3:
        return False
    ints = []
    for v in values:
        t = clean_ocr_text(v)
        if not re.fullmatch(r"\d{1,6}", t):
            return False
        ints.append(int(t))
    if len(set(ints)) != len(ints):
        return False
    return all(b == a + 1 for a, b in zip(ints, ints[1:]))


def _is_seq_header(col: str) -> bool:
    return any(k in (col or "") for k in _SEQ_HEADER_ALIASES)


class _ColumnProfile:
    def __init__(self, name: str, values: list[str], completeness: float, cfg: dict,
                 header: dict):
        self.name = name
        self.values = values
        self.completeness = completeness
        self.header = header  # {field: {"score", "alias", "aggregate"}}
        self.content = {f: 0.0 for f in FIELDS}
        self.sets = {f: set() for f in FIELDS}
        self.raw_overlap = {f: 0.0 for f in FIELDS}
        n = len(values)
        if n == 0:
            return
        cf = 0.25 + 0.75 * completeness
        name_hits = sum(1 for v in values if _name_like(v, cfg))
        acc_hits = sum(1 for v in values if _account_like(v, cfg))
        amt_hits = sum(1 for v in values if _amount_like(v, cfg))
        seq = _seq_like(values)
        name_ratio = name_hits / n
        acc_ratio = acc_hits / n
        amt_ratio = amt_hits / n
        if seq:
            amt_ratio *= 0.05
        if _is_seq_header(name):
            amt_ratio *= 0.1
            acc_ratio *= 0.1
        self.content["name"] = round(name_ratio * cf, 4)
        self.content["account"] = round(acc_ratio * cf, 4)
        self.content["amount"] = round(amt_ratio * cf, 4)
        self.seq_like = seq

        for v in values:
            if _name_like(v, cfg):
                self.sets["name"].add(normalize_name(v))
            if _account_like(v, cfg):
                self.sets["account"].add(normalize_digits(v))
            if _amount_like(v, cfg):
                a = parse_amount(v)
                if a is not None:
                    self.sets["amount"].add(str(a))


def _overlap(profile1: _ColumnProfile, profile2: _ColumnProfile, field: str):
    a, b = profile1.sets[field], profile2.sets[field]
    if not a or not b:
        return 0.0, 0
    inter = len(a & b)
    if not inter:
        return 0.0, 0
    raw = inter / min(len(a), len(b))
    size_factor = min(1.0, min(len(a), len(b)) / 2.0)
    return raw * size_factor, inter


def _pair_score(p1: _ColumnProfile, p2: _ColumnProfile, field: str, cfg: dict) -> tuple[float, dict]:
    icfg = cfg.get("inference") or {}
    w_ov = float(icfg.get(f"overlap_weight_{field}", 0.9 if field != "amount" else 0.35))
    c = (p1.content.get(field, 0.0) + p2.content.get(field, 0.0)) / 2.0
    h1 = p1.header.get(field, {}).get("score", 0.0)
    h2 = p2.header.get(field, {}).get("score", 0.0)
    if field == "amount":
        if p1.header.get(field, {}).get("aggregate"):
            h1 *= 0.25
        if p2.header.get(field, {}).get("aggregate"):
            h2 *= 0.25
    h = (h1 + h2) / 2.0
    ov_raw, inter = _overlap(p1, p2, field)
    if field == "amount":
        score = 0.65 * c + 0.40 * h + w_ov * ov_raw
    else:
        score = 0.55 * c + 0.35 * h + w_ov * ov_raw
    return score, {"c": c, "h": h, "h1": h1, "h2": h2, "ov": ov_raw, "inter": inter}


def _evidence_text(field: str, p1: _ColumnProfile, p2: _ColumnProfile,
                   info: dict, cfg: dict) -> str:
    parts = []
    if info["h1"] > 0 or info["h2"] > 0:
        a1 = p1.header.get(field, {}).get("alias") or "—"
        a2 = p2.header.get(field, {}).get("alias") or "—"
        parts.append(f"表头线索：「{p1.name}」≈{a1} / 「{p2.name}」≈{a2}")
    if info["c"] >= 0.35:
        parts.append(f"内容格式：{_LABEL[field]}特征 文件1 {_pct(p1.content.get(field, 0.0))} / "
                     f"文件2 {_pct(p2.content.get(field, 0.0))}")
    if info["inter"] > 0:
        parts.append(f"两侧有 {info['inter']} 个相同值（重合 {_pct(info['ov'])}）")
    if not parts:
        parts.append("表头与内容均无明显特征")
    return "；".join(parts)


def _header_fallback(cols: list[str], cfg: dict) -> dict[str, int | None]:
    fi = field_indices(cols, cfg)
    out = {}
    for f in FIELDS:
        i = fi.get(f)
        out[f] = i if (i is not None and 0 <= i < len(cols)) else None
    return out


def _sample_dict(profile: _ColumnProfile) -> list[str]:
    return profile.values[:3]


def infer_mapping(ext1, ext2, cfg: dict | None = None, gateway=None,
                  use_ai: bool = False) -> dict:
    """根据两份 Extraction 推断字段映射（本地确定性 + 可选 AI 兜底）。"""
    cfg = cfg or load_config()
    icfg = cfg.get("inference") or {}
    sample_limit = int(icfg.get("sample_rows", 200))
    min_score = float(icfg.get("min_pair_score", 0.55))
    auto_conf = float(icfg.get("auto_confidence", 0.55))

    cols1, cols2 = _columns_of(ext1), _columns_of(ext2)
    samples1 = _sample_columns(ext1, cols1, sample_limit)
    samples2 = _sample_columns(ext2, cols2, sample_limit)
    hs1 = field_column_scores(cols1, cfg)
    hs2 = field_column_scores(cols2, cfg)
    prof1 = {c: _ColumnProfile(c, samples1[c]["values"], samples1[c]["completeness"], cfg,
                               {f: (hs1.get(f) or [{}] * len(cols1))[i]
                                for f in FIELDS})
             for i, c in enumerate(cols1)}
    prof2 = {c: _ColumnProfile(c, samples2[c]["values"], samples2[c]["completeness"], cfg,
                               {f: (hs2.get(f) or [{}] * len(cols2))[i]
                                for f in FIELDS})
             for i, c in enumerate(cols2)}

    candidates = []
    for field in FIELDS:
        for c1 in cols1:
            for c2 in cols2:
                s, info = _pair_score(prof1[c1], prof2[c2], field, cfg)
                if s >= min_score:
                    candidates.append((s, field, c1, c2, info))
    candidates.sort(key=lambda x: x[0], reverse=True)

    chosen: dict[str, dict] = {}
    used1: set[str] = set()
    used2: set[str] = set()
    for s, field, c1, c2, info in candidates:
        if field in chosen or c1 in used1 or c2 in used2:
            continue
        conf = max(0.0, min(1.0, s / 1.6))
        chosen[field] = {
            "c1": c1, "c2": c2, "score": s, "confidence": conf, "info": info,
            "source": "auto" if conf >= auto_conf else "header",
        }
        used1.add(c1)
        used2.add(c2)

    # 表头别名回退（未命中的字段，按侧独立）
    fb1 = _header_fallback(cols1, cfg)
    fb2 = _header_fallback(cols2, cfg)
    out = {
        "file1": {f: None for f in FIELDS},
        "file2": {f: None for f in FIELDS},
        "confidence": {"file1": {f: 0.0 for f in FIELDS},
                       "file2": {f: 0.0 for f in FIELDS}},
        "sources": {"file1": {f: "none" for f in FIELDS},
                    "file2": {f: "none" for f in FIELDS}},
        "evidence": {"file1": {f: "" for f in FIELDS},
                     "file2": {f: "" for f in FIELDS}},
        "used_ai": False,
        "ai_error": None,
    }
    for f in FIELDS:
        if f in chosen:
            ch = chosen[f]
            c1, c2 = ch["c1"], ch["c2"]
            ev = _evidence_text(f, prof1[c1], prof2[c2], ch["info"], cfg)
            if ch["source"] == "auto":
                out["file1"][f], out["file2"][f] = c1, c2
                out["confidence"]["file1"][f] = out["confidence"]["file2"][f] = round(ch["confidence"], 3)
                out["sources"]["file1"][f] = out["sources"]["file2"][f] = "auto"
                out["evidence"]["file1"][f] = out["evidence"]["file2"][f] = ev
            else:
                # 评分不足自动采纳，但保留表头单侧线索供回退
                pass
    # 低置信/未命中的槽位：按侧用表头别名回退
    for side, cols, fb in (("file1", cols1, fb1), ("file2", cols2, fb2)):
        for f in FIELDS:
            if out["sources"][side][f] != "none":
                continue
            i = fb.get(f)
            if i is None:
                continue
            col = cols[i]
            # 避免把已被其它字段自动占用的列重复映射
            other = [x for ff, x in out[side].items() if ff != f and x]
            if col in other:
                continue
            out[side][f] = col
            out["confidence"][side][f] = 0.45
            out["sources"][side][f] = "header"
            out["evidence"][side][f] = f"表头命中「{col}」"

    # AI 兜底：仅低置信/未命中的槽位
    low = [(side, f) for side in ("file1", "file2") for f in FIELDS
           if out["confidence"][side][f] < auto_conf]
    if use_ai and gateway is not None and low:
        from ..extractors.model_extractor import suggest_mapping
        try:
            for side, cols, profs, fb in (("file1", cols1, prof1, fb1), ("file2", cols2, prof2, fb2)):
                side_low = [f for s, f in low if s == side]
                if not side_low:
                    continue
                samples = {c: _sample_dict(profs[c]) for c in cols}
                sugg = suggest_mapping(gateway, cols, cfg, samples=samples)
                used_cols = {x for ff, x in out[side].items() if x and ff not in side_low}
                for f in side_low:
                    col = sugg.get(f)
                    if not col or col not in cols or col in used_cols:
                        continue
                    # 用表头/内容线索给 AI 结果一个可解释的置信度
                    out[side][f] = col
                    out["confidence"][side][f] = 0.55
                    out["sources"][side][f] = "ai"
                    out["evidence"][side][f] = f"内网模型建议「{col}」（已通过列名校验）"
                    used_cols.add(col)
                out["used_ai"] = True
        except Exception as e:  # 模型失败不影响本地结果
            out["ai_error"] = f"{type(e).__name__}: {e}"
    return out
