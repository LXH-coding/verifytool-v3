"""检查内网双模型端点连通性（MinerU 文档解析 / Qwen 视觉助手）。

用法：python scripts/check_model.py
只打印状态/延迟/模型名/端点，不输出 API Key。
"""
from __future__ import annotations

import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "core", "src"))

from verifytool.model.http_gateway import HttpGateway  # noqa: E402


def main() -> int:
    gw = HttpGateway()
    print(f"endpoint: {gw.base_url}")
    ok_all = True
    for target, model in (("mineru", gw.mineru_model), ("agent", gw.agent_model)):
        t0 = time.time()
        try:
            r = gw.complete([{"role": "user", "content": "ping"}], target=target,
                            max_tokens=1, temperature=0)
            print(f"[{target}] OK  {round(time.time() - t0, 2)}s  model={r.get('model') or model}  "
                  f"finish={r.get('finish_reason')}  usage={r.get('usage')}")
        except Exception as e:
            ok_all = False
            print(f"[{target}] FAIL {round(time.time() - t0, 2)}s  model={model}  {type(e).__name__}: {e}")
    return 0 if ok_all else 1


if __name__ == "__main__":
    raise SystemExit(main())
