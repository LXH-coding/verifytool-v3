"""Windows VC 运行库冲突修复（自 v1 src/crt_fix.py 迁移）。

某些安装程序（如 QQ）会把旧版 VC 运行库 DLL 放进 python.exe 同目录；
Windows 按「程序目录优先」解析 DLL，导致 onnxruntime 初始化失败
（WinError 1114）。在导入 onnxruntime / rapidocr 之前，用完整路径把
System32 的新版运行库预载进进程占名即可。

⚠️ 打包版（frozen）应由发布包自带新版 CRT（构建脚本覆盖），因此 frozen 下
不调用 preload（否则会先载入目标机 System32 的旧版本）。
"""
import ctypes
import os

_CRT_DLLS = (
    "msvcp140.dll",
    "msvcp140_1.dll",
    "msvcp140_2.dll",
    "vcruntime140.dll",
    "vcruntime140_1.dll",
    "concrt140.dll",
)

_loaded = False


def preload():
    """预加载 System32 的新版 VC 运行库（幂等，可重复调用）。"""
    global _loaded
    if _loaded:
        return
    sys32 = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "System32")
    for name in _CRT_DLLS:
        path = os.path.join(sys32, name)
        if os.path.isfile(path):
            try:
                ctypes.WinDLL(path)
            except OSError:
                pass
    _loaded = True
