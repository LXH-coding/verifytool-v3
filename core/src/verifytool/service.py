"""编排服务：文件 → Extraction → 对齐/比对 → 自检 → 导出。

- 解析器/抽取器均走注册表（新增格式/抽取方式不改本模块的比对逻辑）；
- 图片/扫描件 PDF 走本地 OCR 抽取器（注册名 ocr），Qwen 负责复核/兜底；
- 记录可追溯：任务存储见 storage/store.py（输入文件哈希、映射版本、模板版本、结果）；
- Qwen 复核仅在 qwen_review_reasons 触发或 always_crosscheck 安全模式时按需调用
  （gateway 由调用方注入）。
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import threading
from collections import OrderedDict

from .config import load_config, load_model_defaults
from .document.review import qwen_review_reasons, review_extraction
from .extractors import model_extractor  # noqa: F401 (注册 model 入口)
from .matching import merge_extractions
from .matching.matcher import compare_extractions
from .matching.sanity import check_all
from .models import CompareResult, Extraction
from .parsers import kinds
from .registry import EXTRACTORS, PARSERS

# 进程内提取缓存：key = (abs path, mtime_ns, size, sheet, dpi, cfg 指纹, 模型指纹)
# 只缓存确定性的本地 OCR 基础 Extraction（dict），读取时返回深拷贝；
# Qwen 复核结果与映射覆盖不会污染缓存。
_CACHE_MAX = 24
_CACHE: "OrderedDict[tuple, dict]" = OrderedDict()
_CACHE_LOCK = threading.Lock()


def _cfg_fingerprint(cfg: dict) -> str:
    """配置指纹：剔除 ocr 段（当前仅复核开关，不影响本地 OCR 结果），
    使 inspect 与 compare（含 always_crosscheck 覆盖）共享同一份基础 OCR 缓存。"""
    try:
        raw_cfg = {k: v for k, v in (cfg or {}).items() if k != "ocr"}
        raw = json.dumps(raw_cfg, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:
        raw = repr(cfg)
    return hashlib.sha1(raw.encode("utf-8", "ignore")).hexdigest()[:16]


def _model_fingerprint() -> str:
    """模型配置指纹（端点 + Qwen 模型名；不含 API Key，避免密钥进入内存摘要）。"""
    try:
        d = load_model_defaults()
        raw = json.dumps({k: d.get(k) for k in
                          ("base_url", "agent_model", "model")},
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
        return Extraction.from_dict(copy.deepcopy(data))


def _cache_put(key: tuple, ext: Extraction) -> None:
    with _CACHE_LOCK:
        _CACHE[key] = copy.deepcopy(ext.to_dict())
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
    """单文件抽取：表格走规则抽取器，PDF/图片走本地 OCR 抽取器（带进程内缓存）。

    gateway 形参仅为兼容保留，本地 OCR 不依赖模型网关。
    """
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
        extractor = EXTRACTORS.get("ocr")
        if extractor is None:
            raise ValueError("未注册文档抽取器（ocr）")
        ext = extractor(path, cfg=cfg, dpi=dpi, progress=progress)
    if key is not None:
        _cache_put(key, ext)
        hit = _cache_get(key)
        return hit if hit is not None else Extraction.from_dict(copy.deepcopy(ext.to_dict()))
    return ext


def extract_file_with_ai(path: str, cfg: dict | None = None, sheet: str | None = None,
                         dpi: int = 300, gateway=None, progress=None) -> Extraction:
    """抽取并按需用 Qwen 复核/兜底（本地 OCR 为主解析路径）。

    - 本地 OCR 失败（异常/无记录）：model 启用且 gateway 可用时整文件 Qwen 兜底（0.60 降级），
      否则抛出本地 OCR 错误；
    - always_crosscheck 安全模式：始终调用 review_extraction（Qwen 不可用时降级 0.60）；
    - 非 always：仅 qwen_review_reasons 触发时调用 review_extraction（风险页降级 0.60）。
    """
    cfg = cfg or load_config()
    always = bool((cfg.get("ocr") or {}).get("always_crosscheck", False))
    base = None
    err = None
    try:
        base = extract_file(path, cfg=cfg, sheet=sheet, dpi=dpi, progress=progress,
                            gateway=gateway)
    except Exception as e:
        err = e
    if not kinds.is_ocr(path):
        if err is not None:
            raise err
        return base
    if base is None:
        if err is None:
            err = ValueError("本地 OCR 未能提取到结果")
        if gateway is None or not (cfg.get("model") or {}).get("enabled", True):
            raise err
        try:
            return model_extractor.extract_with_model(path, cfg=cfg, gateway=gateway,
                                                      dpi=dpi)
        except Exception as me:
            raise ValueError(f"{err}；模型兜底也失败：{me}")
    if always:
        return review_extraction(base, path, cfg, gateway, dpi=dpi, progress=progress,
                                 reasons=["always_crosscheck"])
    reasons = qwen_review_reasons(base, cfg)
    if not reasons:
        return base
    return review_extraction(base, path, cfg, gateway, dpi=dpi, progress=progress,
                             reasons=reasons)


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
    """快速表头预识别（表格含各 sheet 条数；PDF/图片走本地 OCR 首表头）。

    本地 OCR 字段映射不足 2 个且提供了 gateway / model 启用时，可选 Qwen 首段 headers 兜底。
    """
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
    from .ocr.extract import extract_pdf_headers
    info = extract_pdf_headers(path, dpi=dpi, cfg=cfg)
    columns = [str(c) for c in (info.get("columns") or [])]
    field_col = dict(info.get("field_col") or {})
    n_fields = sum(1 for v in field_col.values() if v)
    always = bool((cfg.get("ocr") or {}).get("always_crosscheck", False))
    if ((n_fields < 2 or always) and gateway is not None
            and (cfg.get("model") or {}).get("enabled", True)):
        try:
            from .document.review import read_qwen_units, render_review_units
            from .parsers.header_map import dedupe_headers, field_indices
            units = render_review_units(path, dpi, cfg)
            if units:
                qres = read_qwen_units(gateway, units[:1], headers_hint=None, cfg=cfg)
                q_headers = dedupe_headers(
                    [str(h) for h in (qres.get("headers") or []) if str(h).strip()])
                if q_headers:
                    columns = q_headers
                    field_col = {f: (columns[i] if i is not None and i < len(columns) else None)
                                 for f, i in field_indices(columns, cfg).items()}
        except Exception:
            pass
    return {"kind": "image" if kinds.is_image(path) else "pdf",
            "columns": columns, "field_col": field_col, "row_count": None}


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

    always = bool((cfg.get("ocr") or {}).get("always_crosscheck", False))
    ext = None
    ocr_err = None
    try:
        ext = extract_file(path, cfg=cfg, sheet=sheet, dpi=dpi, progress=progress,
                           gateway=gateway)
        if always and ext is not None:
            ext = review_extraction(ext, path, cfg, gateway, dpi=dpi,
                                    progress=progress, reasons=["always_crosscheck"])
    except Exception as e:
        ocr_err = e
    if ext is not None:
        return {"path": str(path), "name": name, "kind": ext.kind, "source": ext.source,
                "sheet": ext.sheet_name or "", "sheet_name": ext.sheet_name or "",
                "columns": list(ext.headers or []), "field_col": dict(ext.field_map or {}),
                "sheets": [], "row_count": len(ext.records), "pages": ext.pages}
    # 本地 OCR 失败（未识别表头/无行/列数差异等）：Qwen 整文件兜底（0.60 降级）
    if gateway is not None and (cfg.get("model") or {}).get("enabled", True):
        try:
            qext = model_extractor.extract_with_model(path, cfg=cfg, gateway=gateway,
                                                      dpi=dpi)
        except Exception as qwen_err:
            raise ValueError(f"{ocr_err}；Qwen 兜底也失败：{qwen_err}")
        return {"path": str(path), "name": name,
                "kind": qext.kind or ("image" if kinds.is_image(path) else "pdf"),
                "source": "model", "sheet": "", "sheet_name": "",
                "columns": list(qext.headers or []), "field_col": dict(qext.field_map or {}),
                "sheets": [], "row_count": len(qext.records), "pages": qext.pages,
                "fallback": "qwen", "ocr_error": str(ocr_err)}
    raise ocr_err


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
    always = bool((cfg.get("ocr") or {}).get("always_crosscheck", False))

    def _extract_side(paths, sheets):
        exts = []
        for p in paths:
            sheet = sheets.get(p)
            if progress:
                progress(f"正在解析 {os.path.basename(p)}…")
            if kinds.is_ocr(p) and (use_ai or always):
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
