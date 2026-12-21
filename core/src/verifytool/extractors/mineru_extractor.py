"""文档抽取器注册入口（MinerU OCR 文本 + Qwen 结构化双通道 → Extraction）。"""
from __future__ import annotations

from ..document.extract import extract_document
from ..registry import EXTRACTORS


@EXTRACTORS.register("mineru")
def extract_mineru(path, cfg=None, dpi=300, progress=None, gateway=None):
    return extract_document(path, cfg=cfg, gateway=gateway, dpi=dpi, progress=progress)
