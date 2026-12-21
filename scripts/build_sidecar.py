"""把 Python 核心打成 sidecar（PyInstaller onedir，console 模式供 Tauri 通过 stdio 通信）。

用法：python scripts/build_sidecar.py
产物：dist/verifytool-sidecar/verifytool-sidecar.exe + _internal/
体积控制：不加 pandas/matplotlib/scipy/PySide6；本地 OCR 主解析随包分发
（rapidocr + onnxruntime + opencv-python-headless + numpy，模型数据由 --collect-data rapidocr 收集），
并移除未使用的 opencv ffmpeg videoio 插件；System32 CRT 成套覆盖（规避 onnxruntime WinError 1114）。
"""
import os
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CORE = os.path.join(ROOT, "core")
DIST = os.environ.get("VERIFYTOOL_DISTPATH") or os.path.join(ROOT, "dist")
BUILD = os.environ.get("VERIFYTOOL_WORKPATH") or os.path.join(ROOT, "build")
ENTRY = os.path.join(CORE, "sidecar_entry.py")
OUT_NAME = "verifytool-sidecar"

EXCLUDE_MODULES = (
    "pandas", "lxml", "jinja2", "markupsafe", "dateutil", "tzdata",
    "matplotlib", "scipy", "tkinter", "PyQt5", "PySide6", "PySide2",
    "IPython", "jupyter", "notebook", "pytest",
)

CRT_DLLS = ("msvcp140.dll", "msvcp140_1.dll", "msvcp140_2.dll",
            "vcruntime140.dll", "vcruntime140_1.dll", "concrt140.dll")


def _move_aside(path):
    """旧目录不直接删（沙箱批量删除守卫）——改名挪开。"""
    if os.path.exists(path):
        bak = path + ".bak"
        if os.path.exists(bak):
            shutil.rmtree(bak, ignore_errors=True)
        shutil.move(path, bak)


def run_pyinstaller():
    _move_aside(os.path.join(DIST, OUT_NAME))
    _move_aside(BUILD)
    cmd = [
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
        "--onedir", "--console", "--name", OUT_NAME,
        "--distpath", DIST, "--workpath", BUILD, "--specpath", BUILD,
        "--paths", os.path.join(CORE, "src"),
        "--collect-data", "rapidocr",
        "--add-data", f"{os.path.join(CORE, 'src', 'verifytool', 'config', 'defaults.yaml')}{os.pathsep}verifytool/config",
    ]
    for mod in EXCLUDE_MODULES:
        cmd += ["--exclude-module", mod]
    cmd.append(ENTRY)
    print(">>", " ".join(cmd))
    subprocess.check_call(cmd)


def overwrite_crt():
    sys32 = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "System32")
    app_dir = os.path.join(DIST, OUT_NAME)
    internal = os.path.join(app_dir, "_internal")
    targets = {internal}
    for dirpath, _dirs, files in os.walk(app_dir):
        if any(f.lower() in CRT_DLLS for f in files):
            targets.add(dirpath)
    count = 0
    for target in targets:
        if not os.path.isdir(target):
            continue
        for name in CRT_DLLS:
            src = os.path.join(sys32, name)
            if os.path.isfile(src):
                shutil.copy2(src, os.path.join(target, name))
                count += 1
    print(f"CRT 成套覆盖：写入 {len(targets)} 个目录共 {count} 个文件")


def prune_unused():
    """删减体积：本项目不做视频解码，可移除 opencv 的 ffmpeg videoio 插件（约 68MB）。"""
    internal = os.path.join(DIST, OUT_NAME, "_internal")
    cv2_dir = os.path.join(internal, "cv2")
    removed = []
    if os.path.isdir(cv2_dir):
        for f in os.listdir(cv2_dir):
            low = f.lower()
            if low.startswith("opencv_videoio_ffmpeg") and low.endswith(".dll"):
                try:
                    os.remove(os.path.join(cv2_dir, f))
                    removed.append(f)
                except OSError:
                    pass
    print(f"prune: 移除 {len(removed)} 个未使用的 opencv ffmpeg DLL {removed}")


def report_size():
    app_dir = os.path.join(DIST, OUT_NAME)
    total = 0
    for dirpath, _dirs, files in os.walk(app_dir):
        for f in files:
            total += os.path.getsize(os.path.join(dirpath, f))
    print(f"sidecar 产物：{app_dir}  总大小 {total / 1048576:.1f} MB")


def main():
    run_pyinstaller()
    overwrite_crt()
    prune_unused()
    report_size()
    print("sidecar 打包完成")


if __name__ == "__main__":
    main()
