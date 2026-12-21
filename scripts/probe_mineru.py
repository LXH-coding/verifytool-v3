"""探测内网 MinerU OpenAI 兼容接口的真实行为（M0，结果决定默认 prompt 与参数）。

用法：python scripts/probe_mineru.py --image <表格截图或页面渲染图> [--model MinerU2.5-Pro-1.2B]

验证项：
- GET /v1/models 是否可列出模型；
- 单轮单图 image_url(data URL) 非流式调用、finish_reason、usage；
- max_completion_tokens 与 max_tokens 哪个被接受；
- 短任务提示（Table Recognition:）与显式中文指令的输出差异（Markdown / HTML）；
- stream=true 时的 SSE 格式；
- 输出是否为可解析表格。

密钥只从 model_defaults.json 读取，脚本任何输出都不含密钥。
报告写到 results/probe/report.json（已 gitignore）。
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "core", "src"))

from verifytool.config import load_model_defaults  # noqa: E402

PROMPTS = {
    "short": "Table Recognition:",
    "md": (
        "请完整识别图片中的表格，按原行列输出为 Markdown 管道表格。"
        "要求：保留全部数据行与原始单元格文本（数字不要改写、不要补零、不要合并相邻列）；"
        "空单元格留空；不要输出表格以外的解释文字。"
    ),
    "html": (
        "请完整识别图片中的表格，输出为 HTML <table>。"
        "要求：保留全部数据行与原始单元格文本（数字不要改写、不要合并相邻列）；"
        "空单元格留空；不要输出表格以外的解释文字。"
    ),
}


def _endpoint(base_url: str) -> str:
    url = (base_url or "").strip().rstrip("/")
    if url.endswith("/chat/completions"):
        return url
    if url.endswith("/v1"):
        return url + "/chat/completions"
    return url + "/v1/chat/completions"


def _models_url(chat_url: str) -> str:
    return chat_url[: -len("/chat/completions")] + "/models"


def load_image(path: str, max_side: int | None) -> tuple[str, tuple[int, int]]:
    with open(path, "rb") as f:
        raw = f.read()
    size = (0, 0)
    data = raw
    if max_side:
        from PIL import Image
        im = Image.open(io.BytesIO(raw))
        size = im.size
        if max(im.size) > max_side:
            ratio = max_side / max(im.size)
            im = im.convert("RGB").resize(
                (max(1, int(im.size[0] * ratio)), max(1, int(im.size[1] * ratio))),
                Image.LANCZOS)
            buf = io.BytesIO()
            im.save(buf, format="PNG", optimize=True)
            data = buf.getvalue()
            size = im.size
    else:
        try:
            from PIL import Image
            with Image.open(io.BytesIO(raw)) as im:
                size = im.size
        except Exception:
            pass
    b64 = base64.b64encode(data).decode("ascii")
    return "data:image/png;base64," + b64, size


def post(url: str, headers: dict, payload: dict, timeout: float) -> dict:
    t0 = time.time()
    req = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers, method="POST")
    sse_text = []
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            ctype = resp.headers.get("Content-Type", "")
            status = resp.status
        if "text/event-stream" in ctype:
            sse_text = body
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode("utf-8", errors="replace")
        except Exception:
            detail = ""
        return {"ok": False, "status": e.code, "elapsed": round(time.time() - t0, 2),
                "error": re.sub(r"(Bearer\s+)\S+", r"\1***", detail[:600])}
    except Exception as e:
        return {"ok": False, "status": None, "elapsed": round(time.time() - t0, 2),
                "error": f"{type(e).__name__}: {e}"}
    out = {"ok": True, "status": status, "elapsed": round(time.time() - t0, 2),
           "content_type": ctype}
    if isinstance(sse_text, str):
        content, finish, usage, chunks = "", None, None, 0
        for line in sse_text.splitlines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                continue
            try:
                obj = json.loads(data)
            except Exception:
                continue
            chunks += 1
            for ch in obj.get("choices") or []:
                delta = ch.get("delta") or {}
                c = delta.get("content")
                if isinstance(c, str):
                    content += c
                elif isinstance(c, list):
                    content += "".join(p.get("text", "") for p in c if isinstance(p, dict))
                if ch.get("finish_reason"):
                    finish = ch["finish_reason"]
            if obj.get("usage"):
                usage = obj["usage"]
        out.update(stream_chunks=chunks, finish_reason=finish, usage=usage, content=content)
    else:
        try:
            obj = json.loads(body)
        except Exception:
            out["raw_body"] = body[:800]
            return out
        if obj.get("error"):
            out["error_body"] = obj["error"]
            return out
        choice = ((obj.get("choices") or [{}])[0] or {})
        msg = choice.get("message") or {}
        content = msg.get("content") or ""
        if isinstance(content, list):
            content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
        out.update(finish_reason=choice.get("finish_reason"),
                   usage=obj.get("usage"), model=obj.get("model"), content=content)
    return out


def shape(content: str) -> dict:
    return {
        "len": len(content or ""),
        "md_rows": len(re.findall(r"^\s*\|.*\|\s*$", content or "", flags=re.M)),
        "has_html_table": "<table" in (content or "").lower(),
        "has_code_fence": "```" in (content or ""),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--image", required=True)
    ap.add_argument("--model", default=None)
    ap.add_argument("--base-url", default=None)
    ap.add_argument("--max-side", type=int, default=2400,
                    help="图片最长边上限（0=原样发送）")
    ap.add_argument("--timeout", type=float, default=300)
    ap.add_argument("--cases", default="models,short,short_mct,md,html,stream",
                    help="逗号分隔：models,short,short_mct,md,html,stream")
    ap.add_argument("--out", default=os.path.join(ROOT, "results", "probe"))
    args = ap.parse_args()

    d = load_model_defaults()
    base = args.base_url or d.get("base_url") or ""
    key = d.get("api_key") or ""
    model = args.model or d.get("mineru_model") or ""
    if not base or not model:
        print("缺少 base_url / mineru_model（model_defaults.json）")
        return 2
    chat = _endpoint(base)
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    data_url, size = load_image(args.image, args.max_side or None)
    os.makedirs(args.out, exist_ok=True)
    report = {"model": model, "endpoint": chat, "image": args.image,
              "image_size": size, "payload_kb": round(len(data_url) / 1024)}
    print(f"[probe] model={model} endpoint={chat} image={size} payload={report['payload_kb']}KB")

    cases = [c.strip() for c in args.cases.split(",") if c.strip()]
    for name in cases:
        res: dict
        if name == "models":
            req = urllib.request.Request(_models_url(chat), headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    obj = json.loads(resp.read().decode("utf-8", errors="replace"))
                ids = [m.get("id") for m in (obj.get("data") or []) if isinstance(m, dict)]
                res = {"ok": True, "models": ids}
            except urllib.error.HTTPError as e:
                res = {"ok": False, "status": e.code}
            except Exception as e:
                res = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        else:
            prompt_key = {"short": "short", "short_mct": "short", "md": "md",
                          "html": "html", "stream": "short"}[name]
            payload = {
                "model": model,
                "messages": [{"role": "user", "content": [
                    {"type": "image_url", "image_url": {"url": data_url}},
                    {"type": "text", "text": PROMPTS[prompt_key]},
                ]}],
                "stream": name == "stream",
                "temperature": 0,
            }
            if name == "short_mct":
                payload["max_completion_tokens"] = 4096
            else:
                payload["max_tokens"] = 4096
            res = post(chat, headers, payload, args.timeout)
            if res.get("ok"):
                res["shape"] = shape(res.get("content") or "")
        report[name] = res
        shown = dict(res)
        if "content" in shown:
            shown["content"] = shown["content"][:500]
        print(f"\n=== {name} ===")
        print(json.dumps(shown, ensure_ascii=False, indent=2))
        with open(os.path.join(args.out, f"{name}.md"), "w", encoding="utf-8") as f:
            f.write(res.get("content") or "")

    path = os.path.join(args.out, "report.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print(f"\n[probe] report -> {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
