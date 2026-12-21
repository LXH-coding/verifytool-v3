"""模型网关接口与 JSON 输出解析。"""
from __future__ import annotations

import json
import re


class ModelError(RuntimeError):
    """模型调用失败（连接/超时/HTTP 错误/无法解析）。"""


class ModelGateway:
    """模型网关协议。实现类提供 ``complete(messages, **kw) -> dict``。"""

    def complete(self, messages: list[dict], **kwargs) -> dict:
        raise NotImplementedError


def parse_json_content(content: str):
    """从模型返回文本中解析 JSON（容忍 ```json 代码块与前后说明文字）。"""
    text = (content or "").strip()
    if not text:
        raise ModelError("模型返回为空")
    # 去掉 markdown 代码围栏
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S | re.I)
    if m:
        text = m.group(1).strip()
    try:
        return json.loads(text)
    except Exception:
        pass
    # 尝试截取最外层 {} 或 []
    for open_ch, close_ch in (("{", "}"), ("[", "]")):
        i, j = text.find(open_ch), text.rfind(close_ch)
        if i != -1 and j > i:
            try:
                return json.loads(text[i:j + 1])
            except Exception:
                continue
    raise ModelError(f"模型返回不是有效 JSON：{text[:200]!r}")
