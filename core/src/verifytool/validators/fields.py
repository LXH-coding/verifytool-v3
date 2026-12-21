"""确定性校验层：金额 / 账号 / 身份证 / 日期 / 单号。

关键约束：模型（model）输出必须走同一套校验器，校验不通过即拒收；
确定性校验失败（valid=False）的结果不得被低置信模型结果覆盖。
"""
from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal

from ..normalize.text import clean_ocr_text, normalize_digits, normalize_name, parse_amount

# 18 位身份证校验码权重与映射
_ID_WEIGHTS = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
_ID_CHECK = "10X98765432"


def validate_amount(text, cfg=None) -> tuple[bool, str, list[str]]:
    """金额校验：可解析为 Decimal，并在配置范围内。"""
    notes: list[str] = []
    raw = "" if text is None else str(text)
    val = parse_amount(raw)
    if val is None:
        if raw.strip():
            notes.append(f"金额无法解析：{raw!r}")
        return False, "", notes
    vcfg = ((cfg or {}).get("validation") or {}).get("amount") or {}
    lo = vcfg.get("min")
    hi = vcfg.get("max")
    if lo is not None and val < Decimal(str(lo)):
        return False, str(val), [f"金额小于下限 {lo}：{val}"]
    if hi is not None and val > Decimal(str(hi)):
        return False, str(val), [f"金额大于上限 {hi}：{val}"]
    return True, str(val), notes


def validate_account(text, cfg=None) -> tuple[bool, str, list[str]]:
    """账号校验：数字长度区间 + 至少 N 位连续数字。"""
    notes: list[str] = []
    digits = normalize_digits(text)
    vcfg = ((cfg or {}).get("validation") or {}).get("account") or {}
    lo = int(vcfg.get("min_len", 14))
    hi = int(vcfg.get("max_len", 22))
    consec = int(vcfg.get("min_consecutive_digits", 4))
    if not digits:
        if clean_ocr_text(text or ""):
            notes.append("账号中未识别出数字")
        return False, "", notes
    if len(digits) < lo or len(digits) > hi:
        notes.append(f"账号位数异常：{len(digits)} 位（应为 {lo}~{hi} 位）")
        return False, digits, notes
    if not re.search(rf"\d{{{consec},}}", digits):
        notes.append(f"账号缺少连续 {consec} 位数字")
        return False, digits, notes
    return True, digits, notes


def validate_id_card(text) -> tuple[bool, str, list[str]]:
    """18 位身份证校验：长度、出生日期、校验码。"""
    notes: list[str] = []
    s = clean_ocr_text(text or "").upper()
    if len(s) != 18 or not re.fullmatch(r"\d{17}[\dX]", s):
        if s:
            notes.append("身份证号格式不是 18 位")
        return False, s, notes
    birth = s[6:14]
    try:
        datetime.strptime(birth, "%Y%m%d")
    except ValueError:
        return False, s, ["身份证出生日期无效"]
    total = sum(int(s[i]) * _ID_WEIGHTS[i] for i in range(17))
    expect = _ID_CHECK[total % 11]
    if s[17] != expect:
        notes.append("身份证校验码不匹配")
        return False, s, notes
    return True, s, notes


def validate_date(text, cfg=None) -> tuple[bool, str, list[str]]:
    """日期校验：按配置格式列表解析。"""
    notes: list[str] = []
    s = clean_ocr_text(text or "")
    if not s:
        return False, "", notes
    formats = (((cfg or {}).get("validation") or {}).get("date") or {}).get(
        "formats") or ["%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d", "%Y年%m月%d日", "%Y%m%d"]
    for fmt in formats:
        try:
            dt = datetime.strptime(s, fmt)
            return True, dt.strftime("%Y-%m-%d"), notes
        except ValueError:
            continue
    notes.append(f"日期无法解析：{s!r}")
    return False, s, notes


def validate_doc_no(text, pattern: str | None = None) -> tuple[bool, str, list[str]]:
    """单号校验：可配置正则；默认接受非空且不含空白。"""
    s = clean_ocr_text(text or "")
    if not s:
        return False, s, []
    if pattern:
        if re.fullmatch(pattern, s):
            return True, s, []
        return False, s, [f"单号格式不匹配 {pattern}：{s!r}"]
    return True, s, []


def normalize_field_value(field: str, raw: str) -> str:
    """按字段类型做归一化（供比对与导出使用）。"""
    if field == "name":
        return normalize_name(raw)
    if field == "account":
        return normalize_digits(raw)
    if field == "amount":
        v = parse_amount(raw)
        return "" if v is None else str(v)
    if field in ("id_card", "seq"):
        return normalize_digits(raw)
    return clean_ocr_text(raw or "")


def validate_field(field: str, raw: str, cfg=None) -> tuple[bool | None, str, list[str]]:
    """按字段名分派确定性校验。返回 (valid, normalized, notes)。

    - 金额/账号：返回 valid 与规范归一化值；
    - 身份证/日期/单号：按字段名（id_card/date/doc_no）校验；
    - 姓名等其它字段：valid=None，只做归一化。
    """
    if field == "amount":
        return validate_amount(raw, cfg)
    if field == "account":
        return validate_account(raw, cfg)
    if field == "id_card":
        return validate_id_card(raw)
    if field == "date":
        return validate_date(raw, cfg)
    if field == "doc_no":
        return validate_doc_no(raw)
    if field in ("name", "seq"):
        return None, normalize_field_value(field, raw), []
    return None, normalize_field_value(field, raw), []


def field_validation(field: str, raw: str, cfg=None) -> dict:
    """返回可直接写入 FieldValue 的校验信息 dict。"""
    valid, normalized, notes = validate_field(field, raw, cfg)
    return {"valid": valid, "normalized": normalized, "notes": notes}
