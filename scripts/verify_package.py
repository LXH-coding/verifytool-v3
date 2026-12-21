"""v3 发布产物与 NSIS 安装校验（含本地 OCR 依赖与冻结 sidecar 冒烟）。

用法：
    python scripts/verify_package.py [--release-dir release/v3.0.2] [--no-install]

校验项：
1. 发布目录含 `*-setup.exe`、`SHA256SUMS`、`latest.json`；
2. `latest.json` 版本 == tauri.conf.json 版本；ed25519 签名（内置公钥）验签通过；
3. 安装包 SHA-256 == 签名清单 == latest.json assets.sha256；安装包大小合理（> 80MB，含本地 OCR 依赖）；
4. 可选：NSIS 静默安装到临时目录（`/S /D=...`，用户级无需管理员），校验目录结构
   （exe / sidecar/verifytool-sidecar.exe / resources/model_defaults.json /
   resources/update_defaults.json），校验 exe CompanyName 与卸载注册表 Publisher=刘旭辉，
   并确认冻结 sidecar 包含本地 OCR 依赖
   （rapidocr/onnxruntime/cv2/numpy）与 rapidocr 模型文件（PP-OCRv6_det_small.onnx /
   PP-OCRv6_rec_small.onnx / ch_ppocr_mobile_v2.0_cls_mobile.onnx）；
5. 运行冻结 sidecar：ping 返回 tauri.conf.json 版本（3.0.2）、model_info 仅 Qwen 配置且不含明文 Key；
6. 运行静默卸载并清理临时目录。
"""
from __future__ import annotations

import argparse
import base64
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OK: list[str] = []
FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    (OK if cond else FAILED).append(name)
    print(("  ✓ " if cond else "  ✘ ") + name + (f"  [{detail}]" if detail else ""))


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def embedded_public_key_hex() -> str:
    text = open(os.path.join(ROOT, "src-tauri", "src", "update.rs"), encoding="utf-8").read()
    m = re.search(r'UPDATE_PUBLIC_KEY_HEX\s*:\s*&str\s*=\s*"([0-9a-fA-F]{64})"', text)
    if not m:
        raise SystemExit("无法读取内置更新公钥")
    return m.group(1).lower()


def verify_feed(release_dir: str) -> dict:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    version = str(json.load(open(os.path.join(ROOT, "src-tauri", "tauri.conf.json"), encoding="utf-8"))["version"])
    print("[1] 发布产物与签名")
    installers = sorted(glob.glob(os.path.join(release_dir, "*-setup.exe")))
    check("存在 NSIS 安装包 *-setup.exe", bool(installers), str([os.path.basename(p) for p in installers]))
    check("存在 latest.json", os.path.isfile(os.path.join(release_dir, "latest.json")))
    check("存在 SHA256SUMS", os.path.isfile(os.path.join(release_dir, "SHA256SUMS")))
    if not installers or not os.path.isfile(os.path.join(release_dir, "latest.json")):
        return {"ok": False}
    installer = installers[0]
    feed = json.load(open(os.path.join(release_dir, "latest.json"), encoding="utf-8"))
    check("latest.json 版本一致", feed.get("version") == version, f"{feed.get('version')} vs {version}")
    signed = feed.get("signed") or {}
    sums_text = signed.get("sums") or ""
    sig_b64 = signed.get("sig") or ""
    pub = Ed25519PublicKey.from_public_bytes(bytes.fromhex(embedded_public_key_hex()))
    ok_sig = False
    try:
        msg = f"app release {feed.get('version')}\n{sums_text}".encode("utf-8")
        pub.verify(base64.b64decode(sig_b64), msg)
        ok_sig = True
    except Exception as e:
        detail = str(e)[:80]
    check("ed25519 签名验证通过", ok_sig, "" if ok_sig else detail)
    digest = sha256_file(installer)
    sums = {}
    for line in sums_text.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2:
            sums[parts[1].strip().lstrip("*")] = parts[0].lower()
    name = os.path.basename(installer)
    check("SHA256SUMS 覆盖安装包且哈希一致", sums.get(name) == digest, f"{sums.get(name)} vs {digest}")
    asset = (feed.get("assets") or {}).get(name) or {}
    check("latest.json assets 哈希与签名清单一致", (asset.get("sha256") or "").lower() == digest)
    disk_sums = open(os.path.join(release_dir, "SHA256SUMS"), encoding="utf-8").read()
    check("SHA256SUMS 文件内容与签名清单一致", disk_sums.strip() == sums_text.strip())
    size_mb = os.path.getsize(installer) / 1048576
    check("安装包大小合理（> 80MB，含本地 OCR 依赖）", size_mb > 80, f"{size_mb:.1f} MB")
    return {"ok": ok_sig and sums.get(name) == digest, "installer": installer, "feed": feed, "version": version}


def rpc_ping(exe: str, cwd: str) -> dict:
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    proc = subprocess.Popen([exe, "serve"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, encoding="utf-8",
                            bufsize=1, cwd=cwd, env=env)

    def call(mid, method, params=None):
        proc.stdin.write(json.dumps({"id": mid, "method": method, "params": params or {}},
                                    ensure_ascii=False) + "\n")
        proc.stdin.flush()
        while True:
            line = proc.stdout.readline()
            if not line:
                raise RuntimeError("sidecar 无响应")
            msg = json.loads(line)
            if "event" in msg and "id" not in msg:
                continue
            return msg

    try:
        out = {"ping": call("1", "ping"), "model_info": call("2", "model_info")}
        try:
            call("9", "shutdown")
            proc.wait(timeout=10)
        except Exception:
            pass
        return out
    finally:
        if proc.poll() is None:
            proc.kill()


def verify_install(installer: str) -> None:
    print("[2] NSIS 静默安装（用户级，临时目录）")
    base = os.path.join(ROOT, "results", "_pkg_install_test")
    if os.path.isdir(base):
        shutil.rmtree(base, ignore_errors=True)
    install_dir = os.path.join(base, "app dir")
    os.makedirs(install_dir, exist_ok=True)
    cmd = f'"{installer}" /S /D={install_dir}'
    r = subprocess.run(cmd, shell=True, timeout=300)
    time.sleep(1.0)
    check("静默安装退出码 0", r.returncode == 0, str(r.returncode))
    exe_candidates = [p for p in glob.glob(os.path.join(install_dir, "*.exe"))
                      if "uninstall" not in os.path.basename(p).lower()]
    check("安装目录存在主程序 exe", bool(exe_candidates), str([os.path.basename(p) for p in exe_candidates]))
    if exe_candidates:
        ps_cmd = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
                  f"(Get-Item -LiteralPath '{exe_candidates[0]}').VersionInfo.CompanyName")
        ps = subprocess.run(["powershell", "-NoProfile", "-Command", ps_cmd],
                            capture_output=True, text=True, encoding="utf-8",
                            errors="replace", timeout=30)
        company = ps.stdout.strip()
        check("主程序 CompanyName 发布者为刘旭辉", company == "刘旭辉", company or ps.stderr.strip()[:80])
    pub = ""
    try:
        import winreg
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(hive, r"Software\Microsoft\Windows\CurrentVersion\Uninstall\通用核对工具") as k:
                    pub, _ = winreg.QueryValueEx(k, "Publisher")
                    break
            except OSError:
                continue
    except Exception as e:
        pub = f"err:{e}"
    check("卸载注册表 Publisher 为刘旭辉", pub == "刘旭辉", str(pub))
    sidecar = os.path.join(install_dir, "sidecar", "verifytool-sidecar.exe")
    check("sidecar 目录存在", os.path.isfile(sidecar))
    check("resources/model_defaults.json 已打包", os.path.isfile(os.path.join(install_dir, "resources", "model_defaults.json")))
    check("resources/update_defaults.json 已打包", os.path.isfile(os.path.join(install_dir, "resources", "update_defaults.json")))
    internal = os.path.join(install_dir, "sidecar", "_internal")
    top_entries = set()
    if os.path.isdir(internal):
        top_entries = {n.lower() for n in os.listdir(internal)}
    missing_ocr = [k for k in ("rapidocr", "onnxruntime", "cv2", "numpy") if k not in top_entries]
    check("冻结 sidecar 含本地 OCR 依赖（rapidocr/onnxruntime/cv2/numpy）", not missing_ocr,
          f"缺少 {missing_ocr}" if missing_ocr else "")
    ocr_models = [
        "PP-OCRv6_det_small.onnx",
        "PP-OCRv6_rec_small.onnx",
        "ch_ppocr_mobile_v2.0_cls_mobile.onnx",
    ]
    models_dir = os.path.join(internal, "rapidocr", "models")
    missing_models = [m for m in ocr_models if not os.path.isfile(os.path.join(models_dir, m))]
    check("冻结 sidecar 含 rapidocr PP-OCRv6 模型文件", not missing_models,
          f"缺少 {missing_models}" if missing_models else "")
    expected_version = str(json.load(open(os.path.join(ROOT, "src-tauri", "tauri.conf.json"),
                                          encoding="utf-8"))["version"])
    try:
        res = rpc_ping(sidecar, os.path.dirname(sidecar))
        ping = res["ping"]
        mi = res["model_info"]
        check(f"冻结 sidecar ping 返回 {expected_version}", bool(ping.get("ok")) and
              (ping.get("result") or {}).get("version") == expected_version, str(ping)[:100])
        mi_result = mi.get("result") or {}
        mi_dump = json.dumps(mi, ensure_ascii=False).lower()
        no_plain_key = "api_key" not in mi_dump.replace("has_api_key", "")
        check("model_info 仅 Qwen 配置（agent_model，无 mineru_model）且不含明文 Key",
              bool(mi.get("ok")) and no_plain_key
              and bool(mi_result.get("agent_model"))
              and "mineru_model" not in mi_result, str(mi_result)[:120])
    except Exception as e:
        check("冻结 sidecar RPC 冒烟", False, str(e)[:120])
        mi = {}
    # 卸载
    uninst = [p for p in glob.glob(os.path.join(install_dir, "*ninstall*.exe"))]
    check("存在卸载程序", bool(uninst), str([os.path.basename(p) for p in uninst]))
    if uninst:
        subprocess.run(f'"{uninst[0]}" /S', shell=True, timeout=120)
        time.sleep(1.5)
        def _main_exes():
            return [p for p in glob.glob(os.path.join(install_dir, "*.exe"))
                    if "uninstall" not in os.path.basename(p).lower()]
        for _ in range(20):
            if not _main_exes() and not os.path.isfile(sidecar):
                break
            time.sleep(0.5)
        remaining = [os.path.basename(p) for p in _main_exes()]
        if os.path.isfile(sidecar):
            remaining.append("sidecar/verifytool-sidecar.exe")
        check("静默卸载已移除主程序与 sidecar（仅允许残留卸载程序/空目录）", not remaining, str(remaining))
    size = sum(os.path.getsize(os.path.join(dp, f)) for dp, _dn, fn in os.walk(install_dir) for f in fn
               if os.path.isfile(os.path.join(dp, f)))
    print(f"  安装目录大小：{size / 1048576:.1f} MB")
    shutil.rmtree(base, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--release-dir", default=None)
    ap.add_argument("--no-install", action="store_true")
    args = ap.parse_args()
    release_dir = args.release_dir
    if not release_dir:
        conf = json.load(open(os.path.join(ROOT, "src-tauri", "tauri.conf.json"), encoding="utf-8"))
        pref = os.path.join(ROOT, "release", f"v{conf.get('version')}")
        if os.path.isdir(pref):
            release_dir = pref
        else:
            cands = sorted(glob.glob(os.path.join(ROOT, "release", "v*")), key=os.path.getmtime, reverse=True)
            if not cands:
                raise SystemExit("未找到 release/v* 目录（先运行 scripts/build_release.py）")
            release_dir = cands[0]
    res = verify_feed(release_dir)
    if args.no_install:
        print("跳过静默安装校验")
    elif res.get("installer"):
        verify_install(res["installer"])
    print(f"\n共 {len(OK) + len(FAILED)} 项，通过 {len(OK)} 项")
    if FAILED:
        print("失败：" + "；".join(FAILED))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
