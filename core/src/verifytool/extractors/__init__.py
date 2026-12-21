"""抽取器包：规则 / 文档（MinerU+Qwen） / 模型三类抽取器注册（`registry.EXTRACTORS`）。"""
from . import rule_extractor  # noqa: F401
from . import mineru_extractor  # noqa: F401
from . import model_extractor  # noqa: F401  (仅注册入口，模型调用由编排层注入)

__all__ = ["rule_extractor", "mineru_extractor", "model_extractor"]
