"""Qwen 视觉模型兜底/复核（v3，去除 OpenCV/numpy 与本地 OCR 依赖）。

职责：
1. 低置信/失败时整块重读（Pillow 切图，Qwen JSON 输出 → 确定性校验）；
2. 低置信字段裁图重读（document.agent.reread_field）；
3. 字段映射建议 / 差异解释（只用建议，不改数据）。

硬约束：模型输出必须经过 ``validators`` 确定性校验；未通过校验的值拒收
（valid=False、confidence=0.40）；所有产出 source="model"。
长图必须切分后才允许发送（``guard_no_whole_long_image`` 硬校验）。
"""
from __future__ import annotations

from ..config import load_config
from ..document import agent
from ..document.agent import (  # noqa: F401  (对外兼容导出)
    SYSTEM_PROMPT, complete_json, encode_image_data_url, image_message, reread_field,
    reread_table_image,
)
from ..document.source import (
    cap_image_size, guard_no_whole_long_image, open_image, render_page, split_long_image,
)
from ..model.gateway import ModelError
from ..models import Extraction
from ..parsers import kinds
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
    """判断是否触发模型兜底：无记录，或低置信记录占比达阈值。"""
    cfg = cfg or load_config()
    mcfg = cfg.get("model") or {}
    if not mcfg.get("enabled", True) or not mcfg.get("auto_fallback", True):
        return False
    if not extraction.records:
        return True
    low_thr = float(mcfg.get("fallback_confidence", 0.80))
    low = 0
    for r in extraction.records:
        fvs = [r.fields.get(f) for f in ("name", "account", "amount")]
        if any(fv is not None and fv.raw.strip() and fv.confidence < low_thr for fv in fvs):
            low += 1
    return low / max(1, len(extraction.records)) >= 0.25


def _image_units(path, dpi, cfg):
    """把图片/PDF 渲染成若干图片块（含长图/密集页切段），返回 [(img, page_no)]。"""
    from ..document.source import split_page_segments
    units = []
    if kinds.is_image(path):
        img = open_image(path)
        max_side = int((cfg.get("document") or {}).get("image_max_side", 6000))
        img = cap_image_size(img, max_side)
        for i, seg in enumerate(split_page_segments(img, cfg), start=1):
            units.append((seg["img"], i))
        return units
    import pymupdf
    doc = pymupdf.open(path)
    try:
        for pno, page in enumerate(doc, start=1):
            img = render_page(page, dpi)
            max_side = int((cfg.get("document") or {}).get("image_max_side", 6000))
            img = cap_image_size(img, max_side)
            for seg in split_page_segments(img, cfg):
                units.append((seg["img"], pno))
    finally:
        try:
            doc.close()
        except Exception:
            pass
    return units


@EXTRACTORS.register("model")
def extract_with_model(path, cfg=None, gateway=None, dpi=300, headers_hint=None) -> Extraction:
    """对图片/PDF 的每个切分段调用 Qwen 重读表格，聚合为一个 Extraction（仅模型，source=model）。"""
    cfg = cfg or load_config()
    if gateway is None:
        raise ModelError("未提供模型网关（ModelGateway）")
    units = _image_units(path, dpi, cfg)
    all_records, headers, field_map, diags = [], [], {}, []
    for img, page in units:
        ext = reread_table_image(gateway, img, headers_hint=headers_hint, cfg=cfg, page=page)
        if ext.headers and not headers:
            headers = ext.headers
            field_map = ext.field_map
        all_records.extend(ext.records)
        diags.append(ext.diagnostics)
    for i, r in enumerate(all_records, start=1):
        r.row_no = i
        r.src_file = str(path)
    if not all_records:
        raise ModelError("模型未能从图片中抽取到任何数据行")
    confs = [r.confidence for r in all_records if r.confidence > 0]
    return Extraction(
        path=str(path), kind="image", headers=headers, field_map=field_map,
        records=all_records, pages=len(units), source="model",
        confidence=(sum(confs) / len(confs) if confs else 0.0),
        diagnostics={"model_units": diags},
    )


def apply_model_fallback(base: Extraction, path, cfg, gateway, dpi=300) -> Extraction:
    """低置信/失败时用 Qwen 复核：只填补低置信字段，不覆盖确定性高置信结果。"""
    cfg = cfg or load_config()
    try:
        model_ext = extract_with_model(path, cfg=cfg, gateway=gateway, dpi=dpi,
                                       headers_hint=base.headers)
    except Exception as e:
        base.diagnostics_extra = dict(base.diagnostics_extra or {})
        base.diagnostics_extra["model_fallback_error"] = f"{type(e).__name__}: {e}"
        return base
    low_thr = float((cfg.get("thresholds") or {}).get("confidence_low", 0.80))
    if not base.records:
        model_ext.diagnostics_extra = dict(model_ext.diagnostics_extra or {})
        model_ext.diagnostics_extra["model_fallback"] = "document_no_rows"
        return model_ext
    n = min(len(base.records), len(model_ext.records))
    patched = 0
    for i in range(n):
        b, m = base.records[i], model_ext.records[i]
        for field in ("name", "account", "amount"):
            bf = b.fields.get(field)
            mf = m.fields.get(field)
            if not mf or not mf.raw.strip():
                continue
            if mf.valid is False or mf.confidence <= 0:
                continue
            if bf is None or not bf.raw.strip() or bf.confidence < low_thr:
                mf.notes = list(mf.notes or []) + ["Qwen 复核补充"]
                b.fields[field] = mf
                patched += 1
        vals = [b.fields[f].confidence for f in ("name", "account", "amount")
                if b.fields.get(f) and b.fields[f].raw.strip()]
        b.confidence = sum(vals) / len(vals) if vals else b.confidence
    base.diagnostics_extra = dict(base.diagnostics_extra or {})
    base.diagnostics_extra["model_fallback"] = {"patched_fields": patched}
    return base
