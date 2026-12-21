"""文档解析包（v3）：Pillow/PyMuPDF 渲染切段 + MinerU OCR + Qwen 结构化交叉校验。

替代 v2 的本地 OCR（rapidocr/onnxruntime/opencv/numpy）全部实现。
"""
from __future__ import annotations

from . import source  # noqa: F401
from . import table_parse  # noqa: F401
from . import agent  # noqa: F401
from . import mineru  # noqa: F401

__all__ = ["source", "table_parse", "agent", "mineru", "extract"]
