"""发布 v3 到 GitHub 私有仓库 Releases（使用本机 gh CLI 登录态，不读取/打印内置只读 Token）。

用法：
    python scripts/publish_release.py --version 3.0.2 [--repo LXH-coding/verifytool-v3]
                                      [--release-dir release/v3.0.2] [--notes-file notes.md] [--draft]

上传文件：release_dir 下的 `*-setup.exe`、`latest.json`、`SHA256SUMS`。
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def log(msg: str) -> None:
    print(f"[publish_release] {msg}", flush=True)


def find_gh() -> str:
    p = shutil.which("gh")
    if p:
        return p
    for cand in (r"C:\Users\admin\AppData\Local\Programs\GitHub CLI\gh.exe",
                 os.path.expanduser(r"~\AppData\Local\Programs\GitHub CLI\gh.exe")):
        if os.path.isfile(cand):
            return cand
    raise SystemExit("找不到 gh CLI（请先安装 GitHub CLI 并 gh auth login）")


def read_repo() -> str:
    p = os.path.join(ROOT, "src-tauri", "resources", "update_defaults.json")
    try:
        d = json.load(open(p, encoding="utf-8"))
        if d.get("repo_owner") and d.get("repo_name"):
            return f"{d['repo_owner']}/{d['repo_name']}"
    except Exception:
        pass
    return "LXH-coding/verifytool-v3"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--version", default=None)
    ap.add_argument("--repo", default=None)
    ap.add_argument("--release-dir", default=None)
    ap.add_argument("--notes-file", default=None)
    ap.add_argument("--title", default=None)
    ap.add_argument("--draft", action="store_true")
    ap.add_argument("--prerelease", action="store_true")
    args = ap.parse_args()

    if not args.version:
        conf = json.load(open(os.path.join(ROOT, "src-tauri", "tauri.conf.json"), encoding="utf-8"))
        version = str(conf["version"])
    else:
        version = args.version.strip().lstrip("vV")
    repo = args.repo or read_repo()
    release_dir = args.release_dir or os.path.join(ROOT, "release", f"v{version}")
    for name in ("latest.json", "SHA256SUMS"):
        if not os.path.isfile(os.path.join(release_dir, name)):
            raise SystemExit(f"缺少发布产物：{os.path.join(release_dir, name)}（先运行 build_release.py）")
    installers = sorted(glob.glob(os.path.join(release_dir, "*-setup.exe")))
    if not installers:
        raise SystemExit(f"缺少安装包：{release_dir}/*-setup.exe")
    files = installers + [os.path.join(release_dir, "SHA256SUMS"),
                          os.path.join(release_dir, "latest.json")]
    tag = f"v{version}"
    title = args.title or tag
    notes = f"通用核对工具 v{version}"
    if args.notes_file and os.path.isfile(args.notes_file):
        notes = open(args.notes_file, encoding="utf-8").read().strip()
    else:
        try:
            feed = json.load(open(os.path.join(release_dir, "latest.json"), encoding="utf-8"))
            notes = feed.get("notes") or notes
        except Exception:
            pass

    gh = find_gh()
    env = dict(os.environ)

    def gh_run(argv: list[str], check: bool = True, capture: bool = False):
        log(">> gh " + " ".join(argv[:4]) + (" …" if len(argv) > 4 else ""))
        r = subprocess.run([gh] + argv, env=env, capture_output=capture, text=True, encoding="utf-8")
        if check and r.returncode != 0:
            err = (r.stderr or r.stdout or "").strip()[:400]
            raise SystemExit(f"gh 命令失败（exit {r.returncode}）：{err}")
        return r

    auth = subprocess.run([gh, "auth", "status"], env=env, capture_output=True, text=True)
    if auth.returncode != 0:
        raise SystemExit("gh 未登录：请先在终端执行 gh auth login")

    exists = subprocess.run([gh, "release", "view", tag, "--repo", repo],
                            env=env, capture_output=True, text=True).returncode == 0
    notes_fd, notes_path = tempfile.mkstemp(prefix="release_notes_", suffix=".md")
    os.close(notes_fd)
    with open(notes_path, "w", encoding="utf-8") as f:
        f.write(notes)
    try:
        if not exists:
            argv = ["release", "create", tag, "--repo", repo, "--title", title,
                    "--notes-file", notes_path, "--latest"]
            if args.draft:
                argv.append("--draft")
            if args.prerelease:
                argv.append("--prerelease")
            argv += files
            gh_run(argv)
        else:
            gh_run(["release", "upload", tag, "--repo", repo, "--clobber"] + files)
            argv = ["release", "edit", tag, "--repo", repo, "--title", title,
                    "--notes-file", notes_path, "--latest"]
            if not args.draft:
                argv.append("--draft=false")
            if not args.prerelease:
                argv.append("--prerelease=false")
            gh_run(argv)
    finally:
        try:
            os.remove(notes_path)
        except OSError:
            pass
    r = gh_run(["release", "view", tag, "--repo", repo, "--json", "url,isDraft,isPrerelease,publishedAt,tagName"],
               capture=True)
    log("发布完成：" + r.stdout.strip())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
