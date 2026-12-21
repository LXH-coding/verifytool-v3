"""匹配/对齐/合并/自检模块包。"""
from .aligner import align_records  # noqa: F401
from .matcher import apply_mapping, compare_extractions  # noqa: F401
from .merge import merge_extractions, resolve_col, format_declared_total  # noqa: F401
from .sanity import check_all  # noqa: F401

__all__ = [
    "align_records", "apply_mapping", "compare_extractions",
    "merge_extractions", "resolve_col", "format_declared_total", "check_all",
]
