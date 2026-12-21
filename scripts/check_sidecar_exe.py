"""测试冻结版 sidecar exe（PyInstaller 产物）的 RPC：ping + 真实本地 OCR 表头（离线可跑）。"""
import json
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXE = os.path.join(ROOT, "dist", "verifytool-sidecar", "verifytool-sidecar.exe")
V1 = os.path.join(os.path.dirname(ROOT), "课酬支付信息核对")
PDF = os.path.join(V1, "9月外聘教师酬金明细表1-36290.pdf")


def main():
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    proc = subprocess.Popen([EXE, "serve"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, encoding="utf-8",
                            bufsize=1, cwd=os.path.dirname(EXE), env=env)

    def call(mid, method, params=None):
        proc.stdin.write(json.dumps({"id": mid, "method": method, "params": params or {}},
                                    ensure_ascii=False) + "\n")
        proc.stdin.flush()
        while True:
            line = proc.stdout.readline()
            if not line:
                raise RuntimeError("no response; stderr=" + proc.stderr.read()[-600:])
            msg = json.loads(line)
            if "event" in msg and "id" not in msg:
                continue
            return msg

    try:
        t0 = time.time()
        r = call("1", "ping")
        print("ping:", r, "%.1fs" % (time.time() - t0))
        t0 = time.time()
        r = call("2", "headers", {"path": PDF, "dpi": 300})
        print("headers ok=%s field_col=%s (%.1fs)" % (
            r.get("ok"), (r.get("result") or {}).get("field_col"), time.time() - t0))
        if not r.get("ok"):
            print("error:", r.get("error"))
        call("9", "shutdown")
        proc.wait(timeout=15)
        print("exit:", proc.returncode)
        return 0 if r.get("ok") else 1
    finally:
        if proc.poll() is None:
            proc.kill()


if __name__ == "__main__":
    sys.exit(main())
