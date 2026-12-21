"""通用核对工具 v3 — 精简 Python 核心（无 UI 依赖）。

能力：解析（表格/PDF/图片）→ 抽取（规则/文本层/MinerU 文档解析/Qwen 兜底，统一 Extraction/Record）
→ 确定性校验 → 归一化 → 对齐/比对 → 自检 → 导出；模型网关、RPC、存储。
"""
__version__ = "3.0.0"

# 开发态：必须先于 PyMuPDF 导入预载 System32 新版 CRT（避免 python.exe 同目录旧版 DLL 抢占）
import sys as _sys

if _sys.platform == "win32" and not getattr(_sys, "frozen", False):
    try:
        from .crt_fix import preload as _preload_crt
        _preload_crt()
    except Exception:
        pass

from .config import load_config  # noqa: F401
from .models import (  # noqa: F401
    CompareItem, CompareResult, Extraction, FieldValue, Record, Sheet, Document,
)
