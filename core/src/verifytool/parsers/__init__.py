"""解析器包：按文件类型注册（`registry.PARSERS`）。"""
from . import kinds  # noqa: F401
from . import excel_parser  # noqa: F401  (导入即注册 .xlsx/.xlsm/.xls/.csv)
from .header_map import dedupe_headers, field_indices, field_names_from_indices  # noqa: F401

__all__ = ["kinds", "dedupe_headers", "field_indices", "field_names_from_indices"]
