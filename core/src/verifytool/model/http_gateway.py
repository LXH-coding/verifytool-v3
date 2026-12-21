"""OpenAI 兼容 Chat Completions HTTP 客户端（stdlib urllib，零额外依赖）。

- 双模型：``target="mineru"`` → MinerU2.5-Pro-1.2B；``target="agent"`` → Qwen3.8-27B；
- 端点/密钥/模型名默认来自内置 model_defaults.json（gitignore，随安装包分发），
  支持环境变量覆盖（VERIFYTOOL_MODEL_BASE_URL / VERIFYTOOL_MODEL_API_KEY /
  VERIFYTOOL_MODEL_NAME / VERIFYTOOL_MINERU_MODEL）；
- MinerU 使用 ``max_completion_tokens``（官方推荐），若服务端不支持自动回退
  ``max_tokens``；兼容 SSE 流式响应（自动汇总 content/finish_reason/usage）；
- 视觉消息使用 image_url + data URL（base64 图片）；错误信息不含 API Key。
"""
from __future__ import annotations

import json
import os
import socket
import time
import urllib.error
import urllib.request

from ..config import load_config, load_model_defaults
from .gateway import ModelError, ModelGateway


def resolve_endpoint(base_url: str) -> str:
    """把配置里的 Base URL 规整成 /chat/completions 完整地址。"""
    url = (base_url or "").strip().rstrip("/")
    if not url:
        return ""
    if url.endswith("/chat/completions"):
        return url
    if url.endswith("/v1"):
        return url + "/chat/completions"
    return url + "/v1/chat/completions"


def _content_text(content) -> str:
    if isinstance(content, list):
        return "".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
    return "" if content is None else str(content)


def _parse_sse(body: str) -> dict:
    """汇总 SSE chat.completion.chunk 行 → 非流式同构结果。"""
    content, finish, usage, model = [], None, None, None
    for line in (body or "").splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            obj = json.loads(data)
        except Exception:
            continue
        if obj.get("model"):
            model = obj["model"]
        for ch in obj.get("choices") or []:
            delta = ch.get("delta") or ch.get("message") or {}
            c = delta.get("content")
            if isinstance(c, str):
                content.append(c)
            elif isinstance(c, list):
                content.append(_content_text(c))
            if ch.get("finish_reason"):
                finish = ch["finish_reason"]
        if obj.get("usage"):
            usage = obj["usage"]
    return {"content": "".join(content), "finish_reason": finish,
            "usage": usage or {}, "model": model}


class HttpGateway(ModelGateway):
    """直接 HTTP 调用模型接口（调试/测试/CLI 用；桌面端由 Rust 客户端承担）。"""

    def __init__(self, base_url=None, api_key=None, model=None,
                 timeout=None, max_retries=None, max_tokens=None,
                 mineru_model=None, agent_model=None, mineru_timeout=None):
        defaults = load_model_defaults()
        cfg = load_config()
        mcfg = cfg.get("model") or {}
        mincfg = cfg.get("mineru") or {}
        self.base_url = resolve_endpoint(
            base_url or os.environ.get("VERIFYTOOL_MODEL_BASE_URL")
            or defaults.get("base_url") or "")
        self.api_key = (api_key or os.environ.get("VERIFYTOOL_MODEL_API_KEY")
                        or defaults.get("api_key") or "")
        agent = (agent_model or model or os.environ.get("VERIFYTOOL_MODEL_NAME")
                 or defaults.get("agent_model") or defaults.get("model") or "")
        self.agent_model = agent
        self.mineru_model = (mineru_model or os.environ.get("VERIFYTOOL_MINERU_MODEL")
                             or defaults.get("mineru_model") or agent)
        self.model = agent  # 向后兼容旧字段
        self.timeout = float(timeout if timeout is not None else (
            defaults.get("timeout_seconds") or mcfg.get("timeout_seconds") or 90))
        self.mineru_timeout = float(mineru_timeout if mineru_timeout is not None else (
            defaults.get("mineru_timeout_seconds") or mincfg.get("timeout_seconds") or 180))
        self.max_retries = int(max_retries if max_retries is not None else (
            mcfg.get("max_retries") or 1))
        self.max_tokens = int(max_tokens if max_tokens is not None else (
            defaults.get("max_tokens") or mcfg.get("max_tokens") or 4096))

    def _model_for(self, target: str) -> str:
        return self.mineru_model if target == "mineru" else self.agent_model

    def _mask(self, text: str) -> str:
        if self.api_key and self.api_key in text:
            return text.replace(self.api_key, "***")
        return text

    def _post(self, payload: dict, timeout: float, target: str) -> dict:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        t0 = time.time()
        req = urllib.request.Request(self.base_url, data=data, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            ctype = (resp.headers.get("Content-Type") or "").lower()
        if "text/event-stream" in ctype or body.lstrip().startswith("data:"):
            obj = _parse_sse(body)
            obj.update(elapsed=round(time.time() - t0, 2), target=target)
            return obj
        obj = json.loads(body)
        if isinstance(obj, dict) and obj.get("error"):
            err = obj["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            raise ModelError(self._mask(f"模型接口返回错误：{msg}"))
        choice = ((obj.get("choices") or [{}])[0] or {})
        msg = choice.get("message") or {}
        return {
            "content": _content_text(msg.get("content")),
            "finish_reason": choice.get("finish_reason"),
            "usage": obj.get("usage") or {},
            "model": obj.get("model") or payload.get("model"),
            "elapsed": round(time.time() - t0, 2),
            "target": target,
            "raw": obj,
        }

    def complete(self, messages: list[dict], **kwargs) -> dict:
        target = str(kwargs.get("target") or "agent")
        model_name = self._model_for(target)
        if not self.base_url or not model_name:
            raise ModelError("未配置模型端点（model_defaults.json 缺少 base_url / 模型名）")
        max_tokens = int(kwargs.get("max_tokens", self.max_tokens))
        timeout = self.mineru_timeout if target == "mineru" else self.timeout
        payload = {
            "model": model_name,
            "messages": messages,
            "temperature": kwargs.get("temperature", 0),
            "stream": bool(kwargs.get("stream", False)),
        }
        for k in ("presence_penalty", "frequency_penalty", "top_p", "seed"):
            if kwargs.get(k) is not None:
                payload[k] = kwargs[k]
        if target == "mineru":
            payload["max_completion_tokens"] = max_tokens
        else:
            payload["max_tokens"] = max_tokens

        last: ModelError | None = None
        swapped = False
        for attempt in range(self.max_retries + 1):
            try:
                return self._post(payload, timeout, target)
            except urllib.error.HTTPError as e:
                try:
                    detail = self._mask(e.read().decode("utf-8", errors="replace")[:300])
                except Exception:
                    detail = ""
                # 参数不兼容（如 max_completion_tokens / max_tokens 字段名）→ 自动换字段重试
                if e.code == 400 and not swapped:
                    if "max_completion_tokens" in payload:
                        payload.pop("max_completion_tokens", None)
                        payload["max_tokens"] = max_tokens
                        swapped = True
                        continue
                    if "max_tokens" in payload:
                        payload.pop("max_tokens", None)
                        payload["max_completion_tokens"] = max_tokens
                        swapped = True
                        continue
                last = ModelError(f"模型接口返回 HTTP {e.code}：{detail}")
                if 400 <= e.code < 500 and e.code != 429:
                    break
            except urllib.error.URLError as e:
                reason = getattr(e, "reason", e)
                last = ModelError(f"模型接口连接失败：{reason}（{self.base_url}）")
                if isinstance(reason, (TimeoutError, socket.timeout)):
                    break  # 超时重试代价大（单次推理可能数十秒），交给上层切分/兜底
            except ModelError as e:
                last = ModelError(self._mask(str(e)))
            except Exception as e:  # 超时 / JSON 解析失败等
                last = ModelError(self._mask(f"模型接口调用失败：{type(e).__name__}: {e}"))
                if isinstance(e, (TimeoutError, socket.timeout)) or "timed out" in str(e):
                    break
            if attempt < self.max_retries:
                time.sleep(0.8 * (attempt + 1))
        raise last or ModelError("模型接口调用失败")


def make_gateway(cfg: dict | None = None, gateway=None):
    """返回可用网关：外部注入优先，其次 HTTP（内置默认配置）。"""
    if gateway is not None:
        return gateway
    return HttpGateway()
