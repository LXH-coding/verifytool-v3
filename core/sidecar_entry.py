"""PyInstaller 打包入口：以 stdio JSON-lines serve 模式运行 sidecar。"""
import sys

from verifytool.cli import main

if __name__ == "__main__":
    sys.exit(main(["serve"]))
