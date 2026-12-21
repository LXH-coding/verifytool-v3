"""核对报告导出（以文件1 为主体，适配 v2 CompareResult）。

带状态着色（ok/diff/pending/suspect/unmatched，兼容旧 missing/extra）、差异红字；
「待确认队列」sheet 展示低置信字段（raw + 置信度 + 来源）。
"""
from __future__ import annotations

import os
from datetime import datetime
from decimal import Decimal

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

FILL_HEX = {
    "ok": "E8F5E9",
    "diff": "FDEBEC",
    "pending": "EAF2FF",
    "suspect": "FFF6DD",
    "unmatched": "F0F0F0",
    "missing": "F0F0F0",
    "extra": "E3F0FB",
}
RED_COL_PAIRS = {
    "姓名不一致": (3, 4),
    "账号不一致": (5, 6),
    "金额不一致": (7, 8),
    "金额缺失": (7, 8),
}
WIDTHS = [12, 9, 14, 14, 24, 24, 12, 12, 46, 8]
UNMAPPED = "（未映射）"


def _fill(hex6):
    return PatternFill("solid", start_color=hex6, end_color=hex6)


def _status_text(status, l1, l2):
    return {
        "ok": "一致", "diff": "差异", "pending": "待确认",
        "suspect": "疑似", "unmatched": f"{l2}中未找到",
        "missing": f"{l2}有{l1}无", "extra": f"{l1}有{l2}无",
    }.get(status, status)


def _col_name(col_names, side, field):
    return ((col_names or {}).get(side) or {}).get(field) or UNMAPPED


def _headers(l1, l2, col_names):
    return ["状态", f"{l1}行号",
            f"{l1}·{_col_name(col_names, 'file1', 'name')}",
            f"{l2}·{_col_name(col_names, 'file2', 'name')}",
            f"{l1}·{_col_name(col_names, 'file1', 'account')}",
            f"{l2}·{_col_name(col_names, 'file2', 'account')}",
            f"{l1}·{_col_name(col_names, 'file1', 'amount')}",
            f"{l2}·{_col_name(col_names, 'file2', 'amount')}",
            "说明", "相似度"]


def _write_result_row(ws, r, status, cells, reason):
    fill = _fill(FILL_HEX.get(status, "FFFFFF"))
    for c, value in enumerate(cells, start=1):
        cell = ws.cell(row=r, column=c, value=value)
        cell.fill = fill
        cell.alignment = Alignment(vertical="center", wrap_text=(c == 9))
    for kw, (c1, c2) in RED_COL_PAIRS.items():
        if status in ("diff", "suspect", "pending") and kw in reason:
            for c in (c1, c2):
                cell = ws.cell(row=r, column=c)
                cell.font = Font(color="C62828", bold=True)


def _source_rows(label, sources, show_sheet):
    out = []
    if not sources or len(sources) <= 1:
        return out
    out.append((f"{label} 分册构成（{len(sources)} 份）", ""))
    for i, so in enumerate(sources, start=1):
        bits = [f"{so.get('rows', 0)} 行"]
        if so.get("pages"):
            bits.append(f"{so['pages']} 页")
        if show_sheet and so.get("sheet"):
            bits.append(f"工作表 {so['sheet']}")
        if so.get("declared_total"):
            bits.append(f"合计行 {so.get('declared_total')}")
        out.append((f"　第{i}份 {so.get('label', '')}", "，".join(bits)))
    return out


def export_report(path, result, ctx=None):
    """导出报告到 path（xlsx）。result 为 CompareResult 或 dict。"""
    ctx = ctx or {}
    if hasattr(result, "to_dict"):
        result = result.to_dict()
    l1 = ctx.get("file1_label") or "文件1"
    l2 = ctx.get("file2_label") or "文件2"
    col_names = ctx.get("col_names")
    wb = Workbook()

    ws = wb.active
    ws.title = "核对结果"
    headers = _headers(l1, l2, col_names)
    ws.append(headers)
    for c, w in enumerate(WIDTHS, start=1):
        ws.column_dimensions[ws.cell(row=1, column=c).column_letter].width = w
    for c in range(1, len(headers) + 1):
        ws.cell(row=1, column=c).font = Font(bold=True)

    r = 2
    for it in result.get("items") or []:
        f1 = it.get("file1") or {}
        f2 = it.get("file2") or {}

        def _fr(rec, field):
            fv = (rec.get("fields") or {}).get(field) or {}
            return fv.get("raw", "")

        row1 = f1.get("row_no") or it.get("row_file2") or ""
        cells = [_status_text(it.get("status", "ok"), l1, l2), row1,
                 _fr(f1, "name"), _fr(f2, "name"),
                 _fr(f1, "account"), _fr(f2, "account"),
                 _fr(f1, "amount"), _fr(f2, "amount"),
                 it.get("reason", ""), it.get("score", "")]
        _write_result_row(ws, r, it.get("status", "ok"), cells, it.get("reason", ""))
        r += 1
    ws.freeze_panes = "A2"

    ws3 = wb.create_sheet("核对汇总")
    ws3.column_dimensions["A"].width = 30
    ws3.column_dimensions["B"].width = 52
    s = result.get("summary") or {}

    def _dec(key):
        v = ctx.get(key)
        return v if v not in (None, "") else "未识别"

    rows3 = [
        ("核对时间", datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
        (f"{l1} 文件", ctx.get("file1_files", "")),
        (f"{l2} 文件", ctx.get("file2_files", "")),
        (f"{l2} 工作表", ctx.get("file2_sheet") or "—"),
        (f"{l1} 记录数（被核对）", s.get("total", 0)),
        ("一致", s.get("ok", 0)),
        ("差异", s.get("diff", 0)),
        ("待确认（低置信）", s.get("pending", 0)),
        ("疑似（需人工复核）", s.get("suspect", 0)),
        (f"{l2}中未找到", s.get("unmatched", 0)),
        (f"{l2} 另有（未参与核对）", s.get("file2_only", 0)),
        (f"{l2} 金额合计", _to_float(s.get("file2_amount_total"))),
        (f"{l1} 金额合计(逐行求和)", _to_float(s.get("file1_amount_total"))),
        (f"{l1} 表内合计行", _dec("file1_declared_total")),
    ]
    if ctx.get("file2_declared_total") is not None:
        rows3.append((f"{l2} 表内合计行", _dec("file2_declared_total")))
    rows3.append(("差额（文件2-文件1）",
                  _to_float(_dec_float(s.get("file2_amount_total"))
                            - _dec_float(s.get("file1_amount_total")))))
    rows3.extend(_source_rows(l1, ctx.get("file1_sources"), show_sheet=False))
    rows3.extend(_source_rows(l2, ctx.get("file2_sources"), show_sheet=True))
    align = (result.get("diagnostics") or {}).get("alignment") or {}
    if align:
        rows3.append(("对齐方式", align.get("mode", "")))
        for w in align.get("warnings") or []:
            rows3.append(("对齐风险提示", w))
    for k, v in rows3:
        ws3.append([k, v])

    # 待确认队列 sheet
    pending_items = [it for it in (result.get("items") or [])
                     if it.get("status") == "pending"]
    if pending_items:
        ws4 = wb.create_sheet("待确认队列")
        ws4.append([f"{l1}行号", f"{l2}行号", "字段", f"{l1}原值", f"{l1}置信度", f"{l1}来源",
                    f"{l2}原值", f"{l2}置信度", f"{l2}来源"])
        for c, w in enumerate([10, 10, 10, 26, 12, 10, 26, 12, 10], start=1):
            ws4.column_dimensions[ws4.cell(row=1, column=c).column_letter].width = w
        for it in pending_items:
            row1 = (it.get("file1") or {}).get("row_no") or ""
            for field, df in (it.get("diff_fields") or {}).items():
                if not df.get("low_confidence"):
                    continue
                a = df.get("file1") or {}
                b = df.get("file2") or {}
                ws4.append([row1, it.get("row_file2") or "", field,
                            a.get("raw", ""), a.get("confidence", ""), a.get("source", ""),
                            b.get("raw", ""), b.get("confidence", ""), b.get("source", "")])

    wb.save(path)
    return os.path.abspath(path)


def _to_float(v):
    try:
        return float(Decimal(str(v)))
    except Exception:
        return v


def _dec_float(v):
    try:
        return Decimal(str(v)) if v not in (None, "") else Decimal("0")
    except Exception:
        return Decimal("0")
