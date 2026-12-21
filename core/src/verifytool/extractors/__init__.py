"""抽取器包：规则 / 本地 OCR / Qwen 模型三类抽取器注册（`registry.EXTRACTORS`）。"""
from . import rule_extractor  # noqa: F401
from . import ocr_extractor  # noqa: F401  (延迟导入 ocr.extract，不加载 cv2/numpy)
from . import model_extractor  # noqa: F401  (仅注册入口，模型调用由编排层注入)

__all__ = ["rule_extractor", "ocr_extractor", "model_extractor"]
