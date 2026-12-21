"""Qwen 视觉模型结构化抽取（OpenAI 兼容 /v1/chat/completions，经 ModelGateway target=agent）。

职责：
1. 表格图（已切段）→ 表头 + 数据行（JSON 数组格式，紧凑、省 token）；
2. 单字段裁图重读（低置信字段复核）；
3. 字段映射建议 / 差异解释由 ``extractors.model_extractor`` 复用本模块的 ``complete_json``。

硬约束：模型输出必须经过 ``validators`` 确定性校验；未通过校验的值标 valid=False、
confidence=0.40（拒收）。高置信字段后续还要由 MinerU 文本交叉校验（见 extract.py）。
"""
from __future__ import annotations

from ..config import load_config
from ..model.gateway import ModelError, parse_json_content
from ..models import Extraction, FieldValue, Record
from ..normalize.text import clean_ocr_text
from ..parsers.header_map import dedupe_headers, field_indices
from ..validators.fields import field_validation
from .source import guard_no_whole_long_image, to_data_url
from .table_parse import TableParseError, parse_table_payload

SYSTEM_PROMPT = (
    "你是严谨的表格结构抽取助手。只输出一个 JSON 对象，不要输出任何解释或 markdown 代码块。"
)
_FIELD_LABELS = {"name": "姓名/户名", "account": "银行账号", "amount": "金额"}

TABLE_PROMPT = (
    "从图片中的表格抽取所有数据行。只输出 JSON 对象："
    '{"headers": ["列名", ...], "rows": [["单元格1", "单元格2", ...], ...]}。'
    "要求：headers 用图片中的实际表头列名，按从左到右顺序；"
    "rows 每行一个字符串数组，列顺序与 headers 完全一致，空单元格用空字符串；"
    "金额、账号保留原样文本（不要改写、不要补零、不要合并相邻列）。"
)


def _confidence_levels(cfg: dict) -> tuple[float, float, float, float]:
    mcfg = cfg.get("model") or {}
    confirmed = float(mcfg.get("confidence_confirmed", 0.90))
    warn = float(mcfg.get("confidence_warn", 0.60))
    invalid = float(mcfg.get("confidence_invalid", 0.40))
    low = float((cfg.get("thresholds") or {}).get("confidence_low", 0.80))
    return confirmed, warn, invalid, low


def encode_image_data_url(img, max_side: int = 2400, max_bytes: int | None = None) -> str:
    data_url, _meta = to_data_url(img, max_side=max_side, max_bytes=max_bytes)
    return data_url


def image_message(data_url: str, text: str) -> dict:
    return {
        "role": "user",
        "content": [
            {"type": "text", "text": text},
            {"type": "image_url", "image_url": {"url": data_url}},
        ],
    }


def complete_json(gateway, messages, cfg: dict, max_tokens: int | None = None,
                  target: str = "agent"):
    """调用模型并解析 JSON。返回 (obj, resp)；失败抛 ModelError。"""
    mcfg = cfg.get("model") or {}
    tokens = int(max_tokens or mcfg.get("max_tokens", 4096))
    resp = gateway.complete(messages, target=target, max_tokens=tokens, temperature=0)
    if not isinstance(resp, dict):
        raise ModelError("模型网关返回格式异常")
    content = resp.get("content")
    if isinstance(content, list):
        content = "".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
    if resp.get("finish_reason") == "length" and not (content or "").strip():
        raise ModelError("模型输出被截断（finish_reason=length）")
    try:
        obj = parse_json_content(content or "")
    except ModelError as e:
        if resp.get("finish_reason") == "length":
            raise ModelError(f"模型输出被截断（finish_reason=length）：{e}") from e
        raise
    return obj, resp


def _resolve_headers(headers: list, rows: list, headers_hint) -> list[str]:
    """续页/续段没有表头行时，沿用已知表头（列数一致才沿用）。"""
    headers = ["" if h is None else str(h) for h in (headers or [])]
    hint = [str(h) for h in (headers_hint or [])]
    max_cols = max((len(r) for r in rows), default=0)
    if hint:
        if not headers or all(not h.strip() for h in headers):
            if max_cols == len(hint) or not rows:
                return list(hint)
        elif len(headers) != len(hint) and max_cols == len(hint):
            return list(hint)
    if not headers and rows and max_cols:
        headers = [f"第{i + 1}列" for i in range(max_cols)]
    return headers


def build_table_extraction(gateway, resp: dict, table: dict, headers_hint, cfg: dict,
                           page: int = 1) -> Extraction:
    """把解析后的表格内容转成 Extraction（字段走确定性校验，未通过拒收）。"""
    confirmed, _warn, invalid_conf, _low = _confidence_levels(cfg)
    rows = table.get("rows") or []
    headers = _resolve_headers(table.get("headers") or [], rows, headers_hint)
    headers = dedupe_headers(headers)
    ncol = len(headers)
    field_col = field_indices(headers, cfg)
    field_names = {f: (headers[i] if i is not None and i < len(headers) else None)
                   for f, i in field_col.items()}
    records: list[Record] = []
    for row in rows:
        vals = list(row or [])[:ncol] + [""] * max(0, ncol - len(row or []))
        vals = ["" if v is None else str(v).strip() for v in vals]
        if not any(v.strip() for v in vals):
            continue
        raw_cols = {headers[i]: vals[i] for i in range(ncol)}
        fields: dict[str, FieldValue] = {}
        for field, hdr in field_names.items():
            raw = raw_cols.get(hdr, "") if hdr else ""
            v = field_validation(field, raw, cfg)
            if v["valid"] is False:
                fields[field] = FieldValue(
                    raw=raw, normalized=v["normalized"], source="model",
                    confidence=invalid_conf, valid=False,
                    notes=["模型输出未通过确定性校验，已拒收"] + list(v["notes"]))
            else:
                fields[field] = FieldValue(
                    raw=raw, normalized=v["normalized"], source="model",
                    confidence=confirmed if raw.strip() else 0.0,
                    valid=v["valid"], notes=list(v["notes"]))
        confs = [fields[f].confidence for f in ("name", "account", "amount")
                 if fields.get(f) and fields[f].raw.strip()]
        records.append(Record(
            row_no=len(records) + 1, page=page, fields=fields, source="model",
            confidence=(sum(confs) / len(confs) if confs else 0.0),
            raw_cols=raw_cols,
            meta={"usage": resp.get("usage") or {}, "finish_reason": resp.get("finish_reason"),
                  "model": resp.get("model")},
        ))
    confs = [r.confidence for r in records if r.confidence > 0]
    return Extraction(
        path="", kind="image", headers=headers, field_map=field_names,
        records=records, pages=1, source="model",
        confidence=(sum(confs) / len(confs) if confs else 0.0),
        diagnostics={"model": resp.get("model"), "usage": resp.get("usage") or {},
                     "elapsed": resp.get("elapsed"), "finish_reason": resp.get("finish_reason"),
                     "format": table.get("format"), "headers_hint": bool(headers_hint)},
    )


def reread_table_image(gateway, img, headers_hint=None, cfg: dict | None = None,
                       page: int = 1) -> Extraction:
    """整段表格图 → Extraction（Qwen 结构化；字段值待 MinerU 文本交叉校验）。"""
    cfg = cfg or load_config()
    if gateway is None:
        raise ModelError("未提供模型网关（ModelGateway）")
    guard_no_whole_long_image(img, cfg, what="模型 API")
    dcfg = cfg.get("document") or {}
    mcfg = cfg.get("model") or {}
    max_side = int(dcfg.get("segment_max_side", 2400))
    max_bytes = int((cfg.get("limits") or {}).get("model_segment_max_bytes", 9 * 1024 * 1024))
    data_url = encode_image_data_url(img, max_side=max_side, max_bytes=max_bytes)
    prompt = TABLE_PROMPT
    if headers_hint:
        prompt += (f"\n本段可能没有表头行；已知列名与顺序为：{list(headers_hint)}。"
                   "请直接按该列顺序输出 rows（不要重复输出表头行）。")
    messages = [{"role": "system", "content": SYSTEM_PROMPT},
                image_message(data_url, prompt)]
    tokens = int(dcfg.get("agent_max_tokens") or mcfg.get("max_tokens", 4096))
    resp = gateway.complete(messages, target="agent", max_tokens=tokens, temperature=0)
    if not isinstance(resp, dict):
        raise ModelError("模型网关返回格式异常")
    content = resp.get("content")
    if isinstance(content, list):
        content = "".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
    try:
        table = parse_table_payload(content or "")
    except TableParseError as e:
        if resp.get("finish_reason") == "length":
            raise ModelError(f"模型输出被截断（finish_reason=length）：{e}") from e
        raise ModelError(str(e)) from e
    return build_table_extraction(gateway, resp, table, headers_hint, cfg, page=page)


def reread_field(gateway, crop_img, field: str, cfg: dict | None = None) -> dict:
    """单个单元格/小区域裁图 → 字段重读（PIL 版本）。"""
    cfg = cfg or load_config()
    guard_no_whole_long_image(crop_img, cfg, what="模型 API")
    dcfg = cfg.get("document") or {}
    max_side = int(dcfg.get("segment_max_side", 2400))
    data_url = encode_image_data_url(crop_img, max_side=max_side)
    label = _FIELD_LABELS.get(field, field)
    prompt = (f'读取图片中单元格的{label}（字段 {field}）。'
              '只输出 JSON：{"value": "单元格原文"}，不要解释、不要改写数字。')
    messages = [{"role": "system", "content": SYSTEM_PROMPT},
                image_message(data_url, prompt)]
    obj, _resp = complete_json(gateway, messages, cfg)
    value = obj.get("value") if isinstance(obj, dict) else None
    value = "" if value is None else clean_ocr_text(str(value))
    v = field_validation(field, value, cfg)
    _confirmed, _warn, invalid_conf, _low = _confidence_levels(cfg)
    if v["valid"] is False:
        return {"value": value, "valid": False, "normalized": v["normalized"],
                "confidence": invalid_conf,
                "notes": ["模型输出未通过确定性校验，已拒收"] + list(v["notes"])}
    return {"value": value, "valid": v["valid"], "normalized": v["normalized"],
            "confidence": 0.90, "notes": list(v["notes"])}
