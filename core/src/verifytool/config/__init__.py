"""配置加载：defaults.yaml 为默认值，支持任务级/用户级覆盖（深合并）。"""
from __future__ import annotations

import copy
import os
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


def field_config(cfg: dict, field: str) -> dict:
    return ((cfg.get("fields") or {}).get(field) or {})
