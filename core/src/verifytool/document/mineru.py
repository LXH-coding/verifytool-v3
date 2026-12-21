"""MinerU 文档解析客户端（OpenAI 兼容 /v1/chat/completions，经 ModelGateway target=mineru）。

实测（内网 MinerU2.5-Pro-1.2B）：
- 单轮单图：user content = [image_url(data URL), text(prompt)]；
- 官方任务提示为 ``"\\nTable Recognition:"``（带前导换行），采样参数
  temperature=0、presence_penalty=1.0、frequency_penalty=0.005；
- 该部署只返回「每行纯文本、单元格直接粘连」的 OCR 文本，不返回 Markdown/HTML/OTSL，
  因此文本不直接作为结构化结果，而是交给交叉校验 / 兜底使用；
- ``finish_reason == "length"`` 表示输出被截断，调用方需把图片再对半切开重试。
"""
from __future__ import annotations

from ..config import load_config
from ..model.gateway import ModelError
from .source import guard_no_whole_long_image, to_data_url

DEFAULT_SYSTEM_PROMPT = "You are a helpful assistant."
DEFAULT_PROMPT = "\nTable Recognition:"


def _content_text(resp: dict) -> str:
    content = resp.get("content")
    if isinstance(content, list):
        return "".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
    return "" if content is None else str(content)


def recognize_image(gateway, img, cfg: dict | None = None, page: int = 1,
                    prompt: str | None = None) -> dict:
    """调用 MinerU 识别一张图（已切段）→ ``{text, lines, finish_reason, truncated, ...}``。"""
    cfg = cfg or load_config()
    mcfg = cfg.get("mineru") or {}
    if not mcfg.get("enabled", True):
        raise ModelError("MinerU 已禁用（配置 mineru.enabled=false）")
    if gateway is None:
        raise ModelError("未提供模型网关（ModelGateway），无法调用 MinerU")
    guard_no_whole_long_image(img, cfg, what="MinerU")
    dcfg = cfg.get("document") or {}
    max_side = int(dcfg.get("segment_max_side", 2400))
    max_bytes = int((cfg.get("limits") or {}).get("model_segment_max_bytes", 9 * 1024 * 1024))
    data_url, meta = to_data_url(img, max_side=max_side, max_bytes=max_bytes)
    sys_prompt = str(mcfg.get("system_prompt", DEFAULT_SYSTEM_PROMPT))
    text_prompt = str(prompt if prompt is not None else (mcfg.get("prompt") or DEFAULT_PROMPT))
    messages = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": data_url}},
            {"type": "text", "text": text_prompt},
        ]},
    ]
    kwargs = {
        "target": "mineru",
        "max_tokens": int(mcfg.get("max_tokens", 4096)),
        "temperature": float(mcfg.get("temperature", 0.0)),
    }
    if mcfg.get("presence_penalty") is not None:
        kwargs["presence_penalty"] = float(mcfg["presence_penalty"])
    if mcfg.get("frequency_penalty") is not None:
        kwargs["frequency_penalty"] = float(mcfg["frequency_penalty"])
    resp = gateway.complete(messages, **kwargs)
    if not isinstance(resp, dict):
        raise ModelError("MinerU 网关返回格式异常")
    content = _content_text(resp)
    finish = resp.get("finish_reason")
    lines = [ln.strip() for ln in content.splitlines() if ln.strip()]
    return {
        "text": content,
        "lines": lines,
        "finish_reason": finish,
        "truncated": finish == "length",
        "usage": resp.get("usage") or {},
        "model": resp.get("model") or "",
        "elapsed": resp.get("elapsed"),
        "image": meta,
        "page": page,
    }
