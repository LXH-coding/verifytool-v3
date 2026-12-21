"""文本规整与比对工具（自 v1 textutil.py 迁移）。

功能：OCR 文本清洗、字段归一化（姓名/数字/金额）、相似度。
"""
import re
import unicodedata
from decimal import Decimal, InvalidOperation
from difflib import SequenceMatcher

# OCR 把数字误读成字母的常见混淆映射（仅用于账号/金额等纯数字字段）
_DIGIT_CONFUSION = str.maketrans({
    "O": "0", "o": "0", "Q": "0", "D": "0",
    "l": "1", "I": "1", "i": "1", "|": "1", "!": "1", "L": "1",
    "Z": "2", "z": "2",
    "S": "5", "s": "5",
    "G": "6", "b": "6",
    "B": "8",
    "g": "9", "q": "9",
    "T": "7", "t": "7",
})

_SPACE_RE = re.compile(r"[\s\u3000]+")


def full_to_half(text):
    """全角字符转半角（NFKC 同时处理全角数字、字母、空格）。"""
    return unicodedata.normalize("NFKC", text or "")


def clean_ocr_text(text):
    """OCR 文本通用清洗：全角转半角、去所有空白（表格单元格里空格都是噪声）。"""
    return _SPACE_RE.sub("", full_to_half(text or ""))


def normalize_name(text):
    """姓名归一化：去空格、全角转半角。"""
    return clean_ocr_text(text)


def normalize_digits(text):
    """归一化为纯数字串：混淆字母映射后只保留 0-9。"""
    cleaned = full_to_half(text or "").translate(_DIGIT_CONFUSION)
    return re.sub(r"\D", "", cleaned)


def parse_amount(text):
    """解析金额文本为 Decimal，失败返回 None。容忍千分位、货币符号、单位。"""
    cleaned = clean_ocr_text(text)
    cleaned = re.sub(r"[¥￥元,，]", "", cleaned)
    cleaned = re.sub(r"[^0-9.\-]", "", cleaned)
    if not cleaned or cleaned in {"-", ".", "-."}:
        return None
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return None


def ratio(a, b):
    """0~1 相似度。"""
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def fuzzy_match(text, keywords, threshold=0.45):
    """返回 text 与关键词列表的最佳匹配（命中返回关键词，否则 None）。"""
    best_kw, best_score = None, 0.0
    for kw in keywords:
        score = ratio(text, kw)
        if kw in text or text in kw:
            score = max(score, 0.9)
        if score > best_score:
            best_kw, best_score = kw, score
    return best_kw if best_score >= threshold else None
