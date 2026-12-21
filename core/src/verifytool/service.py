"""编排服务：文件 → Extraction → 对齐/比对 → 自检 → 导出。

- 解析器/抽取器均走注册表（新增格式/抽取方式不改本模块的比对逻辑）；
- 记录可追溯：任务存储见 storage/store.py（输入文件哈希、映射版本、模板版本、结果）；
- 模型兜底仅在 needs_model_fallback 时按需触发（gateway 由调用方注入）。
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
from collections import OrderedDict

from .config import load_config, load_model_defaults
from .extractors import model_extractor  # noqa: F401 (注册 model 入口 + 提供 fallback 函数)
from .extractors.model_extractor import apply_model_fallback, needs_model_fallback
from .matching import merge_extractions
from .matching.matcher import compare_extractions
from .matching.sanity import check_all
from .model.http_gateway import make_gateway
from .models import CompareResult, Extraction
from .parsers import kinds
from .registry import EXTRACTORS, PARSERS

# 进程内提取缓存：key = (abs path, mtime_ns, size, sheet, dpi, cfg 指纹, 模型指纹)
# 只缓存确定性/已解析结果（dict），读取时返回深拷贝，模型兜底/映射覆盖不会污染缓存。
_CACHE_MAX = 24
_CACHE: "OrderedDict[tuple, dict]" = OrderedDict()
_CACHE_LOCK = threading.Lock()


def _cfg_fingerprint(cfg: dict) -> str:
    try:
        raw = json.dumps(cfg or {}, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:
        raw = repr(cfg)
    return hashlib.sha1(raw.encode("utf-8", "ignore")).hexdigest()[:16]


def _model_fingerprint() -> str:
    """模型配置指纹（端点 + MinerU/Qwen 模型名；不含 API Key，避免密钥进入内存摘要）。"""
    try:
        d = load_model_defaults()
        raw = json.dumps({k: d.get(k) for k in
                          ("base_url", "mineru_model", "agent_model", "model")},
                         ensure_ascii=False, sort_keys=True)
    except Exception:
        raw = ""
    return hashlib.sha1(raw.encode("utf-8", "ignore")).hexdigest()[:12]


def _cache_key(path: str, sheet: str | None, dpi: int, cfg: dict) -> tuple:
    ap = os.path.abspath(str(path))
    try:
        st = os.stat(ap)
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        sig = (0, 0)
    return (ap, sig[0], sig[1], sheet or "", int(dpi), _cfg_fingerprint(cfg),
            _model_fingerprint())


def clear_extract_cache() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()


def _cache_get(key: tuple) -> Extraction | None:
    with _CACHE_LOCK:
        data = _CACHE.get(key)
        if data is None:
            return None
        _CACHE.move_to_end(key)
        return Extraction.from_dict(data)


def _cache_put(key: tuple, ext: Extraction) -> None:
    with _CACHE_LOCK:
        _CACHE[key] = ext.to_dict()
        _CACHE.move_to_end(key)
        while len(_CACHE) > _CACHE_MAX:
            _CACHE.popitem(last=False)


def _ensure_imports():
    """确保解析器/抽取器注册表已加载。"""
    import verifytool.parsers  # noqa: F401
    import verifytool.extractors  # noqa: F401


def extract_file(path: str, cfg: dict | None = None, sheet: str | None = None,
                 dpi: int = 300, progress=None, use_cache: bool = True,
                 gateway=None) -> Extraction:
    """单文件抽取：表格走规则抽取器，PDF/图片走文档抽取器（MinerU+Qwen，带进程内缓存）。"""
    cfg = cfg or load_config()
    _ensure_imports()
    key = _cache_key(path, sheet, dpi, cfg) if use_cache else None
    if key is not None:
        hit = _cache_get(key)
        if hit is not None:
            return hit
    if kinds.is_table(path):
        ext_name = os.path.splitext(path)[1].lower()
        parser = PARSERS.get(ext_name) or PARSERS.get("table")
        if parser is None:
            raise ValueError(f"没有注册 {ext_name} 的解析器")
        doc = parser(path, cfg)
        extractor = EXTRACTORS.get("rule")
        ext = extractor(doc, sheet_name=sheet, cfg=cfg)
    else:
        extractor = EXTRACTORS.get("mineru")
        if extractor is None:
            raise ValueError("未注册文档抽取器（mineru）")
        gw = gateway if gateway is not None else make_gateway(cfg)
        ext = extractor(path, cfg=cfg, dpi=dpi, progress=progress, gateway=gw)
    if key is not None:
        _cache_put(key, ext)
        return Extraction.from_dict(ext.to_dict())
    return ext


def extract_file_with_ai(path: str, cfg: dict | None = None, sheet: str | None = None,
                         dpi: int = 300, gateway=None, progress=None) -> Extraction:
    """抽取并在低置信/失败时用 Qwen 复核兜底（模型失败降级回原结果）。"""
    cfg = cfg or load_config()
    base = None
    err = None
    try:
        base = extract_file(path, cfg=cfg, sheet=sheet, dpi=dpi, progress=progress,
                            gateway=gateway)
    except Exception as e:
        err = e
    if base is not None and (gateway is None or not kinds.is_ocr(path)
                             or not needs_model_fallback(base, cfg)):
        return base
    if gateway is None or not kinds.is_ocr(path):
        if err is not None:
            raise err
        return base
    if base is None:
        # 文档解析失败：尝试 Qwen 单独兜底
        if not (cfg.get("model") or {}).get("enabled", True):
            raise err
        try:
            return model_extractor.extract_with_model(path, cfg=cfg, gateway=gateway, dpi=dpi)
        except Exception as me:
            if err is not None:
                raise ValueError(f"{err}；模型兜底也失败：{me}")
            raise
    return apply_model_fallback(base, path, cfg, gateway, dpi=dpi)


def _table_sheet_info(doc, cfg: dict) -> list[dict]:
    from .parsers.header_map import dedupe_headers, field_indices
    sheets = []
    for sh in doc.sheets:
        headers = dedupe_headers(list(sh.headers or []))
        fcol = field_indices(headers, cfg)
        fmap = {f: (headers[i] if i is not None and i < len(headers) else None)
                for f, i in fcol.items()}
        sheets.append({"name": sh.name, "headers": headers, "field_col": fmap,
                       "row_count": len(sh.rows or [])})
    return sheets


def extract_headers(path: str, cfg: dict | None = None, dpi: int = 300,
                    gateway=None) -> dict:
    """快速表头预识别（表格含各 sheet 条数；PDF/图片通过文档解析返回首表头）。"""
    cfg = cfg or load_config()
    _ensure_imports()
    if kinds.is_table(path):
        ext_name = os.path.splitext(path)[1].lower()
        parser = PARSERS.get(ext_name) or PARSERS.get("table")
        if parser is None:
            raise ValueError(f"没有注册 {ext_name} 的解析器")
        doc = parser(path, cfg)
        sheets = _table_sheet_info(doc, cfg)
        first = sheets[0] if sheets else {"name": "", "headers": [], "field_col": {}, "row_count": 0}
        return {"kind": "table", "columns": first["headers"],
                "field_col": first["field_col"], "row_count": first["row_count"],
                "sheets": sheets}
    from .document.extract import extract_document_headers
    gw = gateway if gateway is not None else make_gateway(cfg)
    info = extract_document_headers(path, dpi=dpi, cfg=cfg, gateway=gw)
    return {"kind": "image" if kinds.is_image(path) else "pdf",
            "columns": info.get("columns") or [],
            "field_col": info.get("field_col") or {},
            "row_count": None}


def inspect_file(path: str, sheet: str | None = None, cfg: dict | None = None,
                 dpi: int = 300, progress=None, gateway=None) -> dict:
    """文件预检：列定义 + 字段建议 + 数据条数（PDF/图片走缓存提取）。"""
    cfg = cfg or load_config()
    _ensure_imports()
    name = os.path.basename(str(path))
    if kinds.is_table(path):
        ext_name = os.path.splitext(path)[1].lower()
        parser = PARSERS.get(ext_name) or PARSERS.get("table")
        if parser is None:
            raise ValueError(f"没有注册 {ext_name} 的解析器")
        doc = parser(path, cfg)
        sheets = _table_sheet_info(doc, cfg)
        chosen = None
        if sheet:
            chosen = next((s for s in sheets if s["name"] == sheet), None)
        chosen = chosen or (sheets[0] if sheets else
                            {"name": "", "headers": [], "field_col": {}, "row_count": 0})
        return {"path": str(path), "name": name, "kind": "table", "source": "rule",
                "sheet": chosen["name"], "sheet_name": chosen["name"],
                "columns": chosen["headers"], "field_col": chosen["field_col"],
                "sheets": sheets, "row_count": chosen["row_count"], "pages": 1}

    ext = extract_file(path, cfg=cfg, sheet=sheet, dpi=dpi, progress=progress,
                       gateway=gateway)
    return {"path": str(path), "name": name, "kind": ext.kind, "source": ext.source,
            "sheet": ext.sheet_name or "", "sheet_name": ext.sheet_name or "",
            "columns": list(ext.headers or []), "field_col": dict(ext.field_map or {}),
            "sheets": [], "row_count": len(ext.records), "pages": ext.pages}


def infer_mapping_files(file1_paths: list[str], file2_paths: list[str],
                        file1_sheets: dict | None = None,
                        file2_sheets: dict | None = None,
                        cfg: dict | None = None, dpi: int = 300,
                        gateway=None, use_ai: bool = False, progress=None) -> dict:
    """自动推断字段映射：两侧文件（多份合并）→ 内容/表头/同值交集 → 字段映射建议。"""
    from .matching.mapping_infer import infer_mapping
    cfg = cfg or load_config()
    file1_sheets = file1_sheets or {}
    file2_sheets = file2_sheets or {}

    def _extract_side(paths, sheets):
        exts = []
        for p in paths:
            if progress:
                progress(f"正在分析 {os.path.basename(p)}…")
            exts.append(extract_file(p, cfg=cfg, sheet=sheets.get(p), dpi=dpi,
                                     progress=progress, gateway=gateway))
        return exts

    if not file1_paths or not file2_paths:
        raise ValueError("缺少文件：自动识别字段映射需要文件1 与文件2")
    e1 = compare_side(_extract_side(list(file1_paths), file1_sheets), cfg)
    e2 = compare_side(_extract_side(list(file2_paths), file2_sheets), cfg)
    return infer_mapping(e1, e2, cfg=cfg, gateway=gateway, use_ai=use_ai)


def compare_side(extractions: list[Extraction], cfg: dict | None = None) -> Extraction:
    """同侧多份 Extraction 合并（单份直接返回）。"""
    if len(extractions) == 1:
        return extractions[0]
    return merge_extractions(extractions, cfg=cfg)


def compare_files(file1_paths: list[str], file2_paths: list[str],
                  file1_sheets: dict | None = None, file2_sheets: dict | None = None,
                  mapping: dict | None = None, record_key: list[str] | None = None,
                  cfg: dict | None = None, dpi: int = 300, gateway=None,
                  use_ai: bool = True, progress=None) -> CompareResult:
    """端到端比对：多文件(每侧) → 抽取 → 合并 → 对齐/比对 → 自检。

    file1_sheets / file2_sheets: {path: sheet_name}（表格多 sheet 选择）。
    use_ai=True 且 gateway 提供时，对低置信/失败的 OCR 文件尝试模型兜底。
    """
    cfg = cfg or load_config()
    file1_sheets = file1_sheets or {}
    file2_sheets = file2_sheets or {}

    def _extract_side(paths, sheets):
        exts = []
        for p in paths:
            sheet = sheets.get(p)
            if progress:
                progress(f"正在解析 {os.path.basename(p)}…")
            if use_ai and gateway is not None and kinds.is_ocr(p):
                ext = extract_file_with_ai(p, cfg=cfg, sheet=sheet, dpi=dpi,
                                           gateway=gateway, progress=progress)
            else:
                ext = extract_file(p, cfg=cfg, sheet=sheet, dpi=dpi, progress=progress,
                                   gateway=gateway)
            exts.append(ext)
        return exts

    e1 = compare_side(_extract_side(list(file1_paths), file1_sheets), cfg)
    e2 = compare_side(_extract_side(list(file2_paths), file2_sheets), cfg)
    result = compare_extractions(e1, e2, mapping=mapping, cfg=cfg, record_key=record_key)

    # 健康自检（提取/表格/配对/对齐风险）
    def _extract_diags(e: Extraction):
        d = e.diagnostics or {}
        comps = d.get("components")
        return comps if comps else [d]

    def _table_diags(e: Extraction):
        d = e.diagnostics or {}
        comps = d.get("components") or []
        if comps:
            return [c.get("suspicious_columns") and c for c in comps]
        return [d] if d.get("suspicious_columns") else []

    notes = check_all(
        extract_diags1=_extract_diags(e1), extract_diags2=_extract_diags(e2),
        table_diags1=_table_diags(e1), table_diags2=_table_diags(e2),
        summary=result.summary,
        n1=len(e1.records), n2=len(e2.records),
        l1="文件1", l2="文件2", diagnostics=result.diagnostics,
    )
    result.diagnostics["sanity_notes"] = [{"level": lv, "text": tx} for lv, tx in notes]
    result.meta["file1"] = {
        "path": e1.path, "files": list(file1_paths),
        "declared_total": (e1.declared_total.raw if e1.declared_total else None),
        "sources": (e1.diagnostics_extra or {}).get("sources") or [],
        "field_map": e1.field_map,
    }
    result.meta["file2"] = {
        "path": e2.path, "files": list(file2_paths),
        "declared_total": (e2.declared_total.raw if e2.declared_total else None),
        "sources": (e2.diagnostics_extra or {}).get("sources") or [],
        "field_map": e2.field_map,
    }
    return result
