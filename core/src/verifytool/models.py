"""统一数据契约（v3）。

规则（rule）、文本层（text）、本地 OCR（ocr）三种来源全部输出同一套
Extraction / Record / FieldValue 结构：

- 每个字段都带 ``source`` 与 ``confidence``（0~1）；
- 原始值 ``raw`` 与归一化值 ``normalized`` 同时保留，供审计；
- ``valid`` / ``notes`` 记录确定性校验结果；
- 低置信字段由 matching 层降级为「待确认」，不直接判「差异」。
"""
from __future__ import annotations

import time
import uuid
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from typing import Any, Optional

SOURCES = ("rule", "text", "ocr")
# 比对状态（以文件1 为主体）：unmatched = 文件2 中未找到；missing/extra 为旧版本兼容保留
STATUSES = ("ok", "diff", "pending", "suspect", "unmatched", "missing", "extra")


def _migrate_source(v: Any) -> Any:
    """旧数据兼容：历史结果中的 ``mineru`` / ``model`` 来源统一映射为本地 ``ocr``。"""
    if v == "mineru" or v == "model":
        return "ocr"
    return v


def _as_float(v: Any, default: float = 0.0) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    if f != f:  # NaN
        return default
    return max(0.0, min(1.0, f))


@dataclass
class FieldValue:
    """单个字段的抽取结果（带来源、置信度、校验信息）。"""

    raw: str = ""
    normalized: str = ""
    source: str = "rule"
    confidence: float = 1.0
    valid: Optional[bool] = None
    notes: list[str] = field(default_factory=list)

    def __post_init__(self):
        self.raw = "" if self.raw is None else str(self.raw)
        self.normalized = (self.raw if self.normalized is None
                           else ("" if self.normalized is None else str(self.normalized)))
        if self.source not in SOURCES:
            self.source = "rule"
        self.confidence = _as_float(self.confidence, 1.0)
        if self.notes is None:
            self.notes = []

    def to_dict(self) -> dict:
        return asdict(self)

    @staticmethod
    def from_dict(d: Any) -> "FieldValue":
        if isinstance(d, FieldValue):
            return d
        if not isinstance(d, dict):
            return FieldValue(raw="" if d is None else str(d), normalized="",
                              source="rule", confidence=1.0)
        return FieldValue(
            raw=d.get("raw", ""),
            normalized=d.get("normalized"),
            source=_migrate_source(d.get("source", "rule")),
            confidence=d.get("confidence", 1.0),
            valid=d.get("valid"),
            notes=list(d.get("notes") or []),
        )


def field_value(raw: Any = "", normalized: Any = None, source: str = "rule",
                confidence: float = 1.0, valid: Optional[bool] = None,
                notes: Optional[list[str]] = None) -> FieldValue:
    """便捷构造器。"""
    return FieldValue(raw="" if raw is None else str(raw),
                      normalized=normalized, source=source,
                      confidence=confidence, valid=valid,
                      notes=list(notes or []))


@dataclass
class Record:
    """一条人员/付款记录。``fields`` 至少含 name/account/amount（可为空）。"""

    row_no: int = 0
    page: Optional[int] = None
    src_file: str = ""
    fields: dict[str, FieldValue] = field(default_factory=dict)
    source: str = "rule"
    confidence: float = 1.0
    raw_cols: dict[str, str] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        self.fields = {k: FieldValue.from_dict(v) for k, v in (self.fields or {}).items()}
        if self.source not in SOURCES:
            self.source = "rule"
        self.confidence = _as_float(self.confidence, 1.0)
        if self.raw_cols is None:
            self.raw_cols = {}
        if self.meta is None:
            self.meta = {}

    def get(self, field_name: str) -> FieldValue:
        fv = self.fields.get(field_name)
        return fv if fv is not None else FieldValue(raw="", normalized="", source=self.source)

    def to_dict(self) -> dict:
        return {
            "row_no": self.row_no, "page": self.page, "src_file": self.src_file,
            "fields": {k: v.to_dict() for k, v in self.fields.items()},
            "source": self.source, "confidence": self.confidence,
            "raw_cols": self.raw_cols, "meta": self.meta,
        }

    @staticmethod
    def from_dict(d: Any) -> "Record":
        if isinstance(d, Record):
            return d
        d = d or {}
        return Record(
            row_no=int(d.get("row_no") or 0),
            page=d.get("page"),
            src_file=d.get("src_file", ""),
            fields={k: FieldValue.from_dict(v) for k, v in (d.get("fields") or {}).items()},
            source=_migrate_source(d.get("source", "rule")),
            confidence=d.get("confidence", 1.0),
            raw_cols=dict(d.get("raw_cols") or {}),
            meta=dict(d.get("meta") or {}),
        )


@dataclass
class Extraction:
    """一次提取（一个文件或一个 sheet）的完整结果。"""

    path: str = ""
    kind: str = ""                     # table / pdf / image
    sheet_name: str = ""
    headers: list[str] = field(default_factory=list)
    field_map: dict[str, Optional[str]] = field(default_factory=dict)
    records: list[Record] = field(default_factory=list)
    declared_total: Optional[FieldValue] = None
    pages: int = 1
    source: str = "rule"
    confidence: float = 1.0
    diagnostics: dict[str, Any] = field(default_factory=dict)
    diagnostics_extra: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        self.headers = list(self.headers or [])
        self.records = [Record.from_dict(r) for r in (self.records or [])]
        if self.declared_total is not None and not isinstance(self.declared_total, FieldValue):
            self.declared_total = FieldValue.from_dict(self.declared_total)
        if self.source not in SOURCES:
            self.source = "rule"
        self.confidence = _as_float(self.confidence, 1.0)
        if self.diagnostics is None:
            self.diagnostics = {}
        if self.diagnostics_extra is None:
            self.diagnostics_extra = {}

    def to_dict(self) -> dict:
        return {
            "path": self.path, "kind": self.kind, "sheet_name": self.sheet_name,
            "headers": self.headers, "field_map": self.field_map,
            "records": [r.to_dict() for r in self.records],
            "declared_total": (self.declared_total.to_dict()
                               if self.declared_total else None),
            "pages": self.pages, "source": self.source,
            "confidence": self.confidence, "diagnostics": self.diagnostics,
            "diagnostics_extra": self.diagnostics_extra,
        }

    @staticmethod
    def from_dict(d: Any) -> "Extraction":
        if isinstance(d, Extraction):
            return d
        d = d or {}
        return Extraction(
            path=d.get("path", ""), kind=d.get("kind", ""),
            sheet_name=d.get("sheet_name", ""),
            headers=list(d.get("headers") or []),
            field_map=dict(d.get("field_map") or {}),
            records=[Record.from_dict(r) for r in (d.get("records") or [])],
            declared_total=(FieldValue.from_dict(d["declared_total"])
                            if d.get("declared_total") else None),
            pages=int(d.get("pages") or 1),
            source=_migrate_source(d.get("source", "rule")),
            confidence=d.get("confidence", 1.0),
            diagnostics=dict(d.get("diagnostics") or {}),
            diagnostics_extra=dict(d.get("diagnostics_extra") or {}),
        )


@dataclass
class CompareItem:
    """一条比对结果。file1 = 明细表（被查找侧），file2 = 基准侧。"""

    status: str = "ok"
    reason: str = ""
    score: float = 0.0
    row_file2: Optional[int] = None
    file1: Optional[Record] = None
    file2: Optional[Record] = None
    diff_fields: dict[str, dict[str, Any]] = field(default_factory=dict)
    pair_method: str = ""   # key | name | row_order（配对方式）
    # diff_fields: {field: {"file1": FieldValue dict, "file2": FieldValue dict,
    #                        "low_confidence": bool}}

    def __post_init__(self):
        if self.file1 is not None and not isinstance(self.file1, Record):
            self.file1 = Record.from_dict(self.file1)
        if self.file2 is not None and not isinstance(self.file2, Record):
            self.file2 = Record.from_dict(self.file2)
        if self.diff_fields is None:
            self.diff_fields = {}
        if self.status not in STATUSES:
            self.status = "ok"

    def to_dict(self) -> dict:
        return {
            "status": self.status, "reason": self.reason, "score": self.score,
            "row_file2": self.row_file2,
            "file1": self.file1.to_dict() if self.file1 else None,
            "file2": self.file2.to_dict() if self.file2 else None,
            "diff_fields": self.diff_fields, "pair_method": self.pair_method,
        }

    @staticmethod
    def from_dict(d: Any) -> "CompareItem":
        if isinstance(d, CompareItem):
            return d
        d = d or {}
        return CompareItem(
            status=d.get("status", "ok"), reason=d.get("reason", ""),
            score=float(d.get("score") or 0), row_file2=d.get("row_file2"),
            file1=(Record.from_dict(d["file1"]) if d.get("file1") else None),
            file2=(Record.from_dict(d["file2"]) if d.get("file2") else None),
            diff_fields=dict(d.get("diff_fields") or {}),
            pair_method=d.get("pair_method", ""),
        )


@dataclass
class CompareResult:
    items: list[CompareItem] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)
    diagnostics: dict[str, Any] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        self.items = [CompareItem.from_dict(i) for i in (self.items or [])]
        if self.summary is None:
            self.summary = {}
        if self.diagnostics is None:
            self.diagnostics = {}
        if self.meta is None:
            self.meta = {}

    def to_dict(self) -> dict:
        return {
            "items": [i.to_dict() for i in self.items],
            "summary": self.summary,
            "diagnostics": self.diagnostics,
            "meta": self.meta,
        }

    @staticmethod
    def from_dict(d: Any) -> "CompareResult":
        if isinstance(d, CompareResult):
            return d
        d = d or {}
        return CompareResult(
            items=[CompareItem.from_dict(i) for i in (d.get("items") or [])],
            summary=dict(d.get("summary") or {}),
            diagnostics=dict(d.get("diagnostics") or {}),
            meta=dict(d.get("meta") or {}),
        )


def new_task_id() -> str:
    """短任务 ID（时间序 + 随机位），用于存储与审计关联。"""
    return time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]


def dec_str(v: Any) -> Optional[str]:
    """Decimal → 字符串（JSON 安全）。"""
    if v is None:
        return None
    if isinstance(v, Decimal):
        return str(v)
    return str(v)


@dataclass
class Sheet:
    """解析器输出的原始 sheet（表头 + 二维行值），供规则抽取器消费。"""

    name: str = ""
    headers: list[str] = field(default_factory=list)
    rows: list[dict[str, Any]] = field(default_factory=list)   # {"row": int, "values": [...]}
    diagnostics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Document:
    """解析器输出（未抽取）：文件路径、类型、sheets、页数、诊断。"""

    path: str = ""
    kind: str = ""          # table / pdf / image
    sheets: list[Sheet] = field(default_factory=list)
    pages: int = 1
    diagnostics: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        self.sheets = [s if isinstance(s, Sheet) else Sheet(**s) for s in (self.sheets or [])]
        if self.diagnostics is None:
            self.diagnostics = {}

    def to_dict(self) -> dict:
        return {
            "path": self.path, "kind": self.kind,
            "sheets": [s.to_dict() for s in self.sheets],
            "pages": self.pages, "diagnostics": self.diagnostics,
        }

