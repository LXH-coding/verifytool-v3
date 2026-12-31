"""构建 v3 发布产物：sidecar → 前端 → Tauri NSIS 安装包 → SHA256SUMS → ed25519 签名 latest.json。

用法（仓库根目录）：
    python scripts/build_release.py [--notes "更新说明"] [--notes-file notes.md]
                                    [--skip-sidecar] [--skip-frontend] [--skip-tauri]
                                    [--installer <已有安装包路径>] [--out-dir release/v3.1.3]
                                    [--repo owner/name] [--key .secrets/update_ed25519_private.pem]

产物（默认 `release/v<version>/`）：
- verifytool_<version>_x64-setup.exe（NSIS 用户级安装包，仅此一种安装形态；Tauri 构建产物原名
  通用核对工具_<version>_x64-setup.exe，因 GitHub Releases 会将非 ASCII 资产名替换为下划线，发布时转为 ASCII 资产名）
- SHA256SUMS
- latest.json（含 version/notes/url/assets/signed{sums,sig}）

密钥：
- 公钥内置在 `src-tauri/src/update.rs` 的 `UPDATE_PUBLIC_KEY_HEX`（构建时会校验私钥推导出的公钥一致）；
- 私钥默认读取 `.secrets/update_ed25519_private.pem`（gitignored），也支持 `UPDATE_SIGNING_KEY_PATH`
  或 `UPDATE_SIGNING_KEY_B64`（PEM / PKCS8 DER / 32 字节 seed 的 Base64，CI secret 用）。
- 脚本任何输出都不含私钥、模型 Key 或任何凭据（公开仓客户端默认免 Token 更新）。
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
import urllib.parse
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

try:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
except Exception as e:  # pragma: no cover
    raise SystemExit(f"需要 cryptography 库来签名更新清单：{e}")


def log(msg: str) -> None:
    print(f"[build_release] {msg}", flush=True)


def load_private_key(path: str | None) -> Ed25519PrivateKey:
    data = None
    if path and os.path.isfile(path):
        data = open(path, "rb").read()
    elif os.environ.get("UPDATE_SIGNING_KEY_B64"):
        data = base64.b64decode(os.environ["UPDATE_SIGNING_KEY_B64"])
    elif os.environ.get("UPDATE_SIGNING_KEY_PATH") and os.path.isfile(os.environ["UPDATE_SIGNING_KEY_PATH"]):
        data = open(os.environ["UPDATE_SIGNING_KEY_PATH"], "rb").read()
    if not data:
        raise SystemExit("找不到更新签名私钥（请提供 --key 或 UPDATE_SIGNING_KEY_PATH / UPDATE_SIGNING_KEY_B64）")
    raw = data.strip()
    if raw.startswith(b"-----BEGIN"):
        key = serialization.load_pem_private_key(raw, password=None)
    else:
        try:
            der = base64.b64decode(raw)
        except Exception:
            der = b""
        if len(der) == 32:
            key = Ed25519PrivateKey.from_private_bytes(der)
        elif der:
            try:
                key = serialization.load_der_private_key(der, password=None)
            except Exception:
                key = Ed25519PrivateKey.from_private_bytes(der[:32])
        else:
            key = Ed25519PrivateKey.from_private_bytes(raw[:32])
    if not isinstance(key, Ed25519PrivateKey):
        raise SystemExit("更新签名私钥不是 ed25519 私钥")
    return key


def embedded_public_key_hex() -> str:
    path = os.path.join(ROOT, "src-tauri", "src", "update.rs")
    text = open(path, encoding="utf-8").read()
    m = re.search(r'UPDATE_PUBLIC_KEY_HEX\s*:\s*&str\s*=\s*"([0-9a-fA-F]{64})"', text)
    if not m:
        raise SystemExit("无法从 src-tauri/src/update.rs 读取 UPDATE_PUBLIC_KEY_HEX")
    return m.group(1).lower()


def public_key_hex(key: Ed25519PrivateKey) -> str:
    pub = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return pub.hex()


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def run(cmd: list[str], cwd: str | None = None, env: dict | None = None) -> None:
    log(">> " + " ".join(cmd))
    subprocess.check_call(cmd, cwd=cwd or ROOT, env=env)


def cargo_env() -> dict:
    env = dict(os.environ)
    if shutil.which("cargo", path=env.get("PATH", "")):
        return env
    candidates = [r"D:\rust\cargo\bin", os.path.expanduser("~/.cargo/bin")]
    for c in candidates:
        if os.path.isdir(c):
            env["PATH"] = c + os.pathsep + env.get("PATH", "")
            break
    if os.path.isdir(r"D:\rust\rustup") and "RUSTUP_HOME" not in env:
        env["RUSTUP_HOME"] = r"D:\rust\rustup"
    if os.path.isdir(r"D:\rust\cargo") and "CARGO_HOME" not in env:
        env["CARGO_HOME"] = r"D:\rust\cargo"
    return env


def read_version() -> str:
    conf = json.load(open(os.path.join(ROOT, "src-tauri", "tauri.conf.json"), encoding="utf-8"))
    return str(conf["version"])


def read_repo() -> str:
    p = os.path.join(ROOT, "src-tauri", "resources", "update_defaults.json")
    try:
        d = json.load(open(p, encoding="utf-8"))
        owner, name = d.get("repo_owner"), d.get("repo_name")
        if owner and name:
            return f"{owner}/{name}"
    except Exception:
        pass
    return "LXH-coding/verifytool-v3"


def build_sidecar() -> None:
    run([sys.executable, os.path.join(ROOT, "scripts", "build_sidecar.py")])


def build_frontend() -> None:
    npm = "npm.cmd" if os.name == "nt" else "npm"
    run([npm, "--prefix", os.path.join(ROOT, "frontend"), "run", "build"])


def build_tauri() -> None:
    npm = "npm.cmd" if os.name == "nt" else "npm"
    run([npm, "run", "tauri:bundle"], env=cargo_env())


def find_installer(version: str) -> str:
    base = os.path.join(ROOT, "src-tauri", "target", "release", "bundle", "nsis")
    cands = [p for p in glob.glob(os.path.join(base, "*.exe")) if p.lower().endswith("-setup.exe")]
    if not cands:
        raise SystemExit(f"未找到 NSIS 安装包（{base}/*-setup.exe）")
    cands.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    ver_tok = f"_{version}_"
    for p in cands:
        if ver_tok in os.path.basename(p):
            return p
    return cands[0]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--version", default=None)
    ap.add_argument("--notes", default=None)
    ap.add_argument("--notes-file", default=None)
    ap.add_argument("--skip-sidecar", action="store_true")
    ap.add_argument("--skip-frontend", action="store_true")
    ap.add_argument("--skip-tauri", action="store_true")
    ap.add_argument("--installer", default=None, help="复用已有 NSIS 安装包（跳过全部构建）")
    ap.add_argument("--out-dir", default=None)
    ap.add_argument("--repo", default=None)
    ap.add_argument("--key", default=None)
    args = ap.parse_args()

    version = (args.version or read_version()).strip().lstrip("vV")
    key_path = args.key or os.path.join(ROOT, ".secrets", "update_ed25519_private.pem")
    key = load_private_key(key_path)
    pub_hex = public_key_hex(key)
    expected = embedded_public_key_hex()
    if pub_hex != expected:
        raise SystemExit(
            "签名私钥与源码内置公钥不匹配：请确认使用同一密钥对（公钥在 src-tauri/src/update.rs）")

    if args.installer:
        installer = args.installer
    elif args.skip_tauri:
        installer = find_installer(version)
    else:
        if not args.skip_sidecar:
            build_sidecar()
        if not args.skip_frontend:
            build_frontend()
        build_tauri()
        installer = find_installer(version)
    if not os.path.isfile(installer):
        raise SystemExit(f"安装包不存在：{installer}")
    # GitHub Releases 会把非 ASCII 资产名替换为下划线，发布资产统一使用 ASCII 文件名
    filename = f"verifytool_{version}_x64-setup.exe"
    log(f"v{version} 安装包：{os.path.basename(installer)} -> {filename}（{os.path.getsize(installer) / 1048576:.1f} MB）")

    out_dir = args.out_dir or os.path.join(ROOT, "release", f"v{version}")
    os.makedirs(out_dir, exist_ok=True)
    # 清理旧版本命名残留的安装包，避免校验/上传歧义
    for old in glob.glob(os.path.join(out_dir, "*-setup.exe")):
        if os.path.basename(old) != filename:
            try:
                os.remove(old)
            except OSError:
                pass
    out_installer = os.path.join(out_dir, filename)
    if os.path.abspath(installer) != os.path.abspath(out_installer):
        shutil.copy2(installer, out_installer)
    digest = sha256_file(out_installer)
    size = os.path.getsize(out_installer)

    sums_text = f"{digest}  {filename}\n"
    with open(os.path.join(out_dir, "SHA256SUMS"), "w", encoding="utf-8", newline="\n") as f:
        f.write(sums_text)

    msg = f"app release {version}\n{sums_text}".encode("utf-8")
    sig_b64 = base64.b64encode(key.sign(msg)).decode("ascii")

    notes = args.notes or ""
    if not notes and args.notes_file and os.path.isfile(args.notes_file):
        notes = open(args.notes_file, encoding="utf-8").read().strip()
    if not notes:
        notes = f"通用核对工具 v{version}"

    repo = args.repo or read_repo()
    quoted = urllib.parse.quote(filename)
    gh_url = f"https://github.com/{repo}/releases/download/v{version}/{quoted}"
    feed = {
        "version": version,
        "notes": notes,
        "published_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "url": gh_url,
        "html_url": f"https://github.com/{repo}/releases/tag/v{version}",
        "assets": {
            filename: {
                "url": gh_url,
                "github": gh_url,
                "size": size,
                "sha256": digest,
            }
        },
        "signed": {"sums": sums_text, "sig": sig_b64},
    }
    feed_path = os.path.join(out_dir, "latest.json")
    with open(feed_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(feed, f, ensure_ascii=False, indent=2)

    # 自检：重新读取并按内置公钥验签 + 哈希比对
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    feed2 = json.load(open(feed_path, encoding="utf-8"))
    signed = feed2["signed"]
    pub = Ed25519PublicKey.from_public_bytes(bytes.fromhex(expected))
    verify_msg = f"app release {feed2['version']}\n{signed['sums']}".encode("utf-8")
    pub.verify(base64.b64decode(signed["sig"]), verify_msg)
    if sha256_file(out_installer) != feed2["assets"][filename]["sha256"]:
        raise SystemExit("自检失败：安装包哈希与 latest.json 不一致")
    log(f"SHA-256：{digest}")
    log(f"产物目录：{out_dir}")
    log("文件：" + "，".join(sorted(os.listdir(out_dir))))
    log("签名校验自检通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
