"""记录对齐：以文件1（被核对侧）为主体，记录键优先；姓名兜底；无键按行号并提示风险。

返回 ``{"pairs": [(i1, i2|None), ...], "pair_methods": [...], "unmatched2": [...],
"mode": "keyed"|"row_order", "key_fields": [...], "warnings": [...], "duplicates": {...}}``。
- ``pairs`` 按文件1 记录顺序排列，每条文件1 记录最多配对一条文件2 记录；
- 记录键匹配后，剩余文件1 记录可按归一化姓名（重名时用金额消歧）做二次兜底配对；
- 文件2 未配上的记录放在 ``unmatched2``，不计入问题。
"""
from __future__ import annotations

from ..config import load_config
from ..normalize.text import clean_ocr_text, normalize_digits, normalize_name, parse_amount


def _key_value(rec, field: str) -> str:
    fv = rec.fields.get(field)
    raw = fv.raw if fv else ""
    if field == "account":
        return normalize_digits(raw)
    if field == "name":
        return normalize_name(raw)
    if field == "amount":
        v = parse_amount(raw)
        return "" if v is None else str(v)
    return clean_ocr_text(raw)


def record_key_of(rec, key_fields: list[str]) -> tuple:
    return tuple(_key_value(rec, f) for f in key_fields)


def _name_of(rec) -> str:
    fv = rec.fields.get("name")
    return normalize_name(fv.raw if fv else "")


def _amount_of(rec):
    fv = rec.fields.get("amount")
    return parse_amount(fv.raw if fv else "")


def align_records(records1: list, records2: list, key_fields: list[str] | None = None,
                  cfg: dict | None = None) -> dict:
    """对齐 file1（明细/被查找侧）与 file2（基准侧）记录。"""
    cfg = cfg or load_config()
    key_fields = list(key_fields or (cfg.get("alignment") or {}).get("record_key") or [])
    warnings: list[str] = []
    duplicates: dict[str, list] = {}
    n1, n2 = len(records1), len(records2)

    if key_fields:
        keyed1: dict[tuple, list[int]] = {}
        usable = False
        for i, rec in enumerate(records1):
            k = record_key_of(rec, key_fields)
            if any(x for x in k):
                usable = True
            keyed1.setdefault(k, []).append(i)
        keyed2: dict[tuple, list[int]] = {}
        usable2 = False
        for j, rec in enumerate(records2):
            k = record_key_of(rec, key_fields)
            if any(x for x in k):
                usable2 = True
            keyed2.setdefault(k, []).append(j)
        if usable and usable2:
            pairs: list[tuple] = [(i, None) for i in range(n1)]
            methods: list[str] = ["key"] * n1
            used2: set[int] = set()
            for i, rec in enumerate(records1):
                k = record_key_of(rec, key_fields)
                cand = [j for j in keyed2.get(k, []) if j not in used2]
                if cand:
                    j = cand[0]
                    used2.add(j)
                    pairs[i] = (i, j)
            for k, idxs in keyed1.items():
                if any(x for x in k) and (len(idxs) > 1 or len(keyed2.get(k, [])) > 1):
                    duplicates[str(k)] = idxs
            if duplicates:
                warnings.append(
                    f"记录键 {key_fields} 存在重复值：{list(duplicates.keys())[:3]}…，"
                    "重复键的记录按顺序配对，请人工复核")

            # 二次兜底：记录键没配上的文件1 记录，按姓名配对；重名时用金额消歧
            remaining2 = [j for j in range(n2) if j not in used2]
            if remaining2:
                by_name: dict[str, list[int]] = {}
                for j in remaining2:
                    nm = _name_of(records2[j])
                    if nm:
                        by_name.setdefault(nm, []).append(j)
                used2_sec: set[int] = set()
                ambiguous: list[str] = []
                for i, rec in enumerate(records1):
                    if pairs[i][1] is not None:
                        continue
                    nm = _name_of(rec)
                    if not nm:
                        continue
                    cand = [j for j in by_name.get(nm, []) if j not in used2_sec]
                    if not cand:
                        continue
                    if len(cand) > 1:
                        amt = _amount_of(rec)
                        if amt is not None:
                            cand = [j for j in cand if _amount_of(records2[j]) == amt]
                    if len(cand) == 1:
                        j = cand[0]
                        used2_sec.add(j)
                        pairs[i] = (i, j)
                        methods[i] = "name"
                    else:
                        if nm not in ambiguous:
                            ambiguous.append(nm)
                if ambiguous:
                    warnings.append(
                        f"有重名记录未能按姓名兜底配对（{('、'.join(ambiguous[:3]))}"
                        f"{'…' if len(ambiguous) > 3 else ''}），请人工复核")

            unmatched2 = [j for j in range(n2) if j not in used2 and j not in used2_sec]
            return {"pairs": pairs, "pair_methods": methods, "unmatched2": unmatched2,
                    "mode": "keyed", "key_fields": key_fields,
                    "warnings": warnings, "duplicates": duplicates}

        warnings.append(
            f"已配置记录键 {key_fields}，但数据中该键为空，无法按键对齐；"
            "已回退为按行号对齐，行序变化会导致误配，请人工核对")
        key_fields = []

    warnings.append(
        "未配置记录键（record_key）：按行号对齐；两表行序不一致（如一侧多了/少了行）"
        "会导致整段错配，请在核对前确认行序一致或配置记录键")
    pairs = [(i, i if i < n2 else None) for i in range(n1)]
    methods = ["row_order"] * n1
    unmatched2 = list(range(n1, n2))
    return {"pairs": pairs, "pair_methods": methods, "unmatched2": unmatched2,
            "mode": "row_order", "key_fields": [],
            "warnings": warnings, "duplicates": {}}
