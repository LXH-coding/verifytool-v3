"""记录行判定规则（自 v1 pdf_ocr.is_record_row / _account_looks_real 迁移）。"""
from __future__ import annotations

import re

from .config import load_config
from .normalize.text import clean_ocr_text, normalize_digits


def is_record_row(record, cfg: dict | None = None) -> bool:
    """这一行是不是一条人员/付款记录。

    - 姓名或账号至少有一个才算记录（姓名是小计/合计标签不算）；
    - 账号必须至少含 N 位连续数字才算「像账号」；
    - **有姓名/账号但金额没读出来的行必须保留**（读到了人、没读到钱 → 显示为差异）。
    """
    cfg = cfg or load_config()
    labels = cfg.get("non_person_labels") or (
        "小计", "合计", "总计", "累计", "本页合计", "本页小计", "总合计", "总计金额")
    name_fv = record.fields.get("name")
    name = clean_ocr_text((name_fv.normalized or name_fv.raw) if name_fv else "")
    if name and any(lab in name for lab in labels):
        return False
    acc_fv = record.fields.get("account")
    digits = normalize_digits(acc_fv.raw if acc_fv else "")
    min_digits = int(cfg.get("record_min_account_digits", 4))
    has_account = re.search(rf"\d{{{min_digits},}}", digits) is not None
    return bool(name or has_account)
