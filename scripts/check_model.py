"""检查内网 Qwen 模型端点连通性（表格结构化 / 复核 / 兜底）。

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
    t0 = time.time()
    try:
        r = gw.complete([{"role": "user", "content": "ping"}], target="agent",
                        max_tokens=1, temperature=0)
        print(f"[agent] OK  {round(time.time() - t0, 2)}s  model={r.get('model') or gw.agent_model}  "
              f"finish={r.get('finish_reason')}  usage={r.get('usage')}")
        return 0
    except Exception as e:
        print(f"[agent] FAIL {round(time.time() - t0, 2)}s  model={gw.agent_model}  {type(e).__name__}: {e}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
