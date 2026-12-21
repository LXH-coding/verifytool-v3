"""配置加载：defaults.yaml 为默认值，支持任务级/用户级覆盖（深合并）。"""
from __future__ import annotations

import copy
import json
import os
import sys
from typing import Any

_CONFIG_CACHE = None


def _load_yaml(path: str) -> dict:
    import yaml
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def load_config(overrides: dict | None = None) -> dict:
    """加载默认配置（带缓存），并叠加 overrides。"""
    global _CONFIG_CACHE
    if _CONFIG_CACHE is None:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "defaults.yaml")
        _CONFIG_CACHE = _load_yaml(path)
    cfg = copy.deepcopy(_CONFIG_CACHE)
    if overrides:
        cfg = _deep_merge(cfg, overrides)
    return cfg


def load_model_defaults() -> dict:
    """读取内置模型连接配置（base_url / model / mineru_model / agent_model / api_key）。

    优先级（高→低）：
    1. 环境变量 VERIFYTOOL_MODEL_DEFAULTS 指向的 json
    2. 打包资源路径（Tauri: resources/model_defaults.json）
    3. 仓库内 src-tauri/resources/model_defaults.json
    4. core 包同目录 model_defaults.json
    该文件含密钥，已被 .gitignore 排除，不随源码入库。
    """
    candidates = []
    env_path = os.environ.get("VERIFYTOOL_MODEL_DEFAULTS")
    if env_path:
        candidates.append(env_path)
    here = os.path.dirname(os.path.abspath(__file__))
    pkg_root = os.path.dirname(os.path.dirname(os.path.dirname(here)))  # core/
    repo_root = os.path.dirname(pkg_root)
    candidates += [
        os.path.join(repo_root, "src-tauri", "resources", "model_defaults.json"),
        os.path.join(os.path.dirname(here), "model_defaults.json"),
    ]
    # 打包态：sidecar exe 位于 <安装目录>/sidecar/，资源在 <安装目录>/resources/
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    candidates += [
        os.path.normpath(os.path.join(exe_dir, "..", "resources", "model_defaults.json")),
        os.path.join(exe_dir, "resources", "model_defaults.json"),
        os.path.join(exe_dir, "model_defaults.json"),
        os.path.join(os.getcwd(), "resources", "model_defaults.json"),
    ]
    for p in candidates:
        if p and os.path.isfile(p):
            try:
                with open(p, encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                continue
    return {}


def field_config(cfg: dict, field: str) -> dict:
    return ((cfg.get("fields") or {}).get(field) or {})
