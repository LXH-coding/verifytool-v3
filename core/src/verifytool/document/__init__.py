"""文档解析包（v3）：Pillow/PyMuPDF 渲染切段 + Qwen 结构化复核/兜底。

本地 OCR（``verifytool.ocr``，RapidOCR + OpenCV 版面几何）是图片/扫描件 PDF 的
主解析路径；本包提供 Qwen 按段结构化重读与交叉校验（``review``）、表格内容解析
（``table_parse``）、模型结构化抽取（``agent``）与图像渲染/切段（``source``）。
"""
from __future__ import annotations

from . import source  # noqa: F401
from . import table_parse  # noqa: F401
from . import agent  # noqa: F401
from . import review  # noqa: F401

__all__ = ["source", "table_parse", "agent", "review"]
