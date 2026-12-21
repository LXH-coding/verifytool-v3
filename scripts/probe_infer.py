"""探查：自动映射推断在真实夹具上的结果（调试用）。"""
import os
import sys
import time

V2 = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(V2, "core", "src"))
V1 = os.path.join(os.path.dirname(V2), "课酬支付信息核对")

from verifytool import service  # noqa: E402


def main():
    xlsx = os.path.join(V1, "8067课酬支付-吴美贤36290.xlsx")
    pdf = os.path.join(V1, "9月外聘教师酬金明细表1-36290.pdf")
    t0 = time.time()
    res = service.infer_mapping_files([pdf], [xlsx], use_ai=False,
                                      progress=lambda m: print("  ...", m))
    print(f"elapsed {time.time() - t0:.1f}s")
    for k in ("file1", "file2", "sources", "confidence", "evidence", "used_ai", "ai_error"):
        print(k, "=", res.get(k))


if __name__ == "__main__":
    main()
