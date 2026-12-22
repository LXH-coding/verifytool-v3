"""抽取器包：规则 / 本地 OCR 两类抽取器注册（`registry.EXTRACTORS`）。"""
from . import rule_extractor  # noqa: F401
from . import ocr_extractor  # noqa: F401  (延迟导入 ocr.extract，不加载 cv2/numpy)

__all__ = ["rule_extractor", "ocr_extractor"]
