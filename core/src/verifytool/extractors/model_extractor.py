"""Qwen 视觉模型复核/兜底（本地 OCR 为主解析路径，Qwen 负责复核、兜底与解释）。

职责：
1. 本地 OCR 低置信/风险页/安全模式时按段结构化重读并交叉校验（document.review）；
2. 本地 OCR 失败时整文件 Qwen 兜底（``extract_with_model``，所有合法字段降级 0.60）；
3. 低置信字段裁图重读（document.agent.reread_field）；
4. 字段映射建议 / 差异解释（只用建议，不改数据）。

硬约束：模型输出必须经过 ``validators`` 确定性校验；未通过校验的值拒收
（valid=False、confidence=0.40）；所有产出 source="model"，未交叉校验的合法字段
降级为 0.60 待确认。长图必须切分后才允许发送。
"""
from __future__ import annotations

from ..config import load_config
from ..document import agent
from ..document.agent import (  # noqa: F401  (对外兼容导出)
    SYSTEM_PROMPT, complete_json, encode_image_data_url, image_message, reread_field,
    reread_table_image,
)
from ..model.gateway import ModelError
from ..models import Extraction
from ..parsers import kinds
from ..parsers.header_map import dedupe_headers, field_indices
from ..registry import EXTRACTORS


def _complete_json(gateway, messages, cfg: dict):
    return complete_json(gateway, messages, cfg, target="agent")


def suggest_mapping(gateway, headers: list[str], cfg=None, samples: dict | None = None) -> dict:
    """让模型对表头做字段映射建议；结果只含 headers 中存在的列名。"""
    cfg = cfg or load_config()
    prompt = (
        "下面是表格的列名列表，请判断哪一列对应姓名/收款户名、账号/卡号、金额/付款金额。"
        '只输出 JSON：{"name": "列名或 null", "account": "列名或 null", "amount": "列名或 null"}。\n'
        f"列名列表：{headers}"
    )
    if samples:
        lines = []
        for h in headers:
            vals = samples.get(h) or []
            if vals:
                lines.append(f"- {h}: {list(vals)[:3]}")
        if lines:
            prompt += "\n各列示例值（仅供参考）：\n" + "\n".join(lines)
    messages = [{"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": prompt}]
    obj, _resp = _complete_json(gateway, messages, cfg)
    out = {}
    for f in ("name", "account", "amount"):
        v = obj.get(f) if isinstance(obj, dict) else None
        out[f] = v if v in headers else None
    return out


def explain_diff(gateway, item: dict, cfg=None) -> str:
    """差异解释（只输出建议文本，不修改数据）。item 为 CompareItem.to_dict()。"""
    cfg = cfg or load_config()
    prompt = (
        "以下是一条核对差异记录（文件1=明细表，文件2=基准侧）。请用一两句话说明可能原因，"
        "供人工判断，不要编造数据。只输出 JSON：{\"explanation\": \"...\"}\n"
        + str(item)
    )
    messages = [{"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": prompt}]
    obj, _resp = _complete_json(gateway, messages, cfg)
    return str(obj.get("explanation", "")) if isinstance(obj, dict) else str(obj)


def needs_model_fallback(extraction: Extraction, cfg: dict | None = None) -> bool:
    """是否需要 Qwen 复核/兜底（委托 document.review.qwen_review_reasons）。"""
    from ..document.review import qwen_review_reasons
    return bool(qwen_review_reasons(extraction, cfg))


def _image_units(path, dpi, cfg):
    """把图片/PDF 渲染成复核单元（含长图/密集页切段），返回 [(img, page)]。"""
    from ..document.review import render_review_units
    units = render_review_units(path, dpi, cfg, ocr_units=None)
    return [(u["img"], u["page"]) for u in units]


@EXTRACTORS.register("model")
def extract_with_model(path, cfg=None, gateway=None, dpi=300, headers_hint=None) -> Extraction:
    """本地 OCR 失败时整文件 Qwen 兜底：按段结构化重读并统一降级为待确认（source=model）。"""
    from ..document.review import read_qwen_units, render_review_units
    cfg = cfg or load_config()
    if gateway is None:
        raise ModelError("未提供模型网关（ModelGateway）")
    units = render_review_units(path, dpi, cfg, ocr_units=None)
    if not units:
        raise ModelError("模型未能从图片中抽取到任何数据行")
    qres = read_qwen_units(gateway, units, headers_hint=headers_hint, cfg=cfg)
    all_records = list(qres.get("records") or [])
    if not all_records:
        detail = "；".join((qres.get("errors") or [])[:2])
        raise ModelError("模型未能从图片中抽取到任何数据行"
                         + (f"（{detail}）" if detail else ""))
    headers = dedupe_headers([str(h) for h in (qres.get("headers") or []) if str(h).strip()])
    field_map: dict = {}
    for fm in qres.get("field_map_by_unit") or []:
        if isinstance(fm, dict) and any(v is not None for v in fm.values()):
            field_map = {f: (v if v in headers else None) for f, v in fm.items()}
            break
    if not any(v is not None for v in field_map.values()):
        idxs = field_indices(headers, cfg)
        field_map = {f: (headers[i] if i is not None and i < len(headers) else None)
                     for f, i in idxs.items()}

    _confirmed, warn, invalid_conf = _conf(cfg)
    note = "仅 Qwen 识别（本地 OCR 失败，未交叉校验），已降级待确认"
    for r in all_records:
        for _f, fv in (r.fields or {}).items():
            if fv is None:
                continue
            fv.source = "model"
            if (fv.raw or "").strip():
                if fv.valid is False:
                    fv.confidence = min(fv.confidence, invalid_conf)
                else:
                    fv.confidence = min(fv.confidence, warn)
                    if note not in (fv.notes or []):
                        fv.notes = list(fv.notes or []) + [note]
        r.source = "model"
        vals = [r.fields[f].confidence for f in ("name", "account", "amount")
                if r.fields.get(f) is not None and (r.fields[f].raw or "").strip()]
        r.confidence = sum(vals) / len(vals) if vals else 0.0
    for i, r in enumerate(all_records, start=1):
        r.row_no = i
        r.src_file = str(path)
    # 页数口径与本地 OCR 一致：图片=长图段数；PDF=PDF 总页数（不是 Qwen 切段数）
    if kinds.is_image(path):
        from ..document.source import cap_image_size, open_image, split_long_image
        max_side = int((cfg.get("document") or {}).get("image_max_side", 6000))
        try:
            pages = max(1, len(split_long_image(cap_image_size(open_image(path), max_side),
                                                cfg)))
        except Exception:
            pages = max(1, len(units))
    else:
        try:
            import pymupdf
            doc = pymupdf.open(path)
            try:
                pages = max(1, len(doc))
            finally:
                doc.close()
        except Exception:
            pages = max(1, len({int(u.get("page") or 1) for u in units}))
    confs = [r.confidence for r in all_records if r.confidence > 0]
    return Extraction(
        path=str(path), kind=("image" if kinds.is_image(path) else "pdf"),
        headers=headers, field_map=field_map, records=all_records,
        pages=pages, source="model",
        confidence=(sum(confs) / len(confs) if confs else 0.0),
        diagnostics={
            "units": len(units), "units_ok": qres.get("units_ok", 0),
            "units_error": qres.get("units_error", 0),
            "errors": qres.get("errors") or [],
            "headers_by_unit": qres.get("headers_by_unit") or [],
        },
        diagnostics_extra={
            "model_fallback": {
                "reason": "local_ocr_failed", "rows": len(all_records),
                "units_ok": qres.get("units_ok", 0),
                "units_error": qres.get("units_error", 0),
            },
        },
    )


def _conf(cfg: dict) -> tuple[float, float, float]:
    mcfg = cfg.get("model") or {}
    return (float(mcfg.get("confidence_confirmed", 0.90)),
            float(mcfg.get("confidence_warn", 0.60)),
            float(mcfg.get("confidence_invalid", 0.40)))


def apply_model_fallback(base: Extraction, path, cfg, gateway, dpi=300, progress=None) -> Extraction:
    """低置信/风险页/安全模式时用 Qwen 复核（委托 document.review.review_extraction）。"""
    from ..document.review import review_extraction
    return review_extraction(base, path, cfg, gateway, dpi=dpi, progress=progress)
