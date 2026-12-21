"""等待日志文件出现完成标记或错误（cmd 下替代 sleep 循环）。"""
import io
import sys
import time

path = sys.argv[1]
needle = sys.argv[2] if len(sys.argv) > 2 else "完成"
timeout = int(sys.argv[3]) if len(sys.argv) > 3 else 600
start = time.time()
last = ""
while time.time() - start < timeout:
    try:
        s = io.open(path, encoding="utf-8", errors="replace").read()
    except OSError:
        s = ""
    last = s
    if needle in s or "Traceback (most recent call last)" in s or "\nERROR: " in s:
        break
    time.sleep(2)
print(last[-2000:])
