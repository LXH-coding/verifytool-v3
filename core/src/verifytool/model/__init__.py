"""模型兜底层：OpenAI 兼容 Chat Completions 客户端（视觉多模态）。

配置（base_url / api_key / model）来自内置的 model_defaults.json（gitignore），
桌面端由 Rust 持有真实 HTTP 客户端并通过 sidecar 协议桥接；本包提供：
- ModelGateway 接口；
- HttpGateway（stdlib urllib 实现，供调试/测试/无 Tauri 场景）；
- prompts / JSON 解析与确定性校验适配。
"""
from .gateway import ModelGateway, ModelError, parse_json_content  # noqa: F401
from .http_gateway import HttpGateway, make_gateway  # noqa: F401

__all__ = ["ModelGateway", "ModelError", "parse_json_content",
           "HttpGateway", "make_gateway"]
