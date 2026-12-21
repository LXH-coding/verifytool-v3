"""表格文件读取：xlsx / xlsm / xls / csv（自 v1 excel_reader.py 迁移）。

输出 `Document`（`models.py`），sheet 行保留原始二维文本矩阵；
字段映射与校验由上层 extractor 负责。
"""
from __future__ import annotations

import csv
import io
import os

from ..config import load_config
from ..models import Document, Sheet
from ..normalize.text import clean_ocr_text
from ..registry import PARSERS
from .header_map import header_score

_CSV_ENCODINGS = ("utf-8-sig", "gbk", "utf-8")
_ACCOUNT_KWS = ("账号", "帐号", "卡号")


def _cell_to_text(value):
    if value is None:
        return ""
    if isinstance(value, float) and value == int(value):
        return str(int(value))
    return str(value).strip()


def _is_numeric_cell(cell, xls=False):
    if xls:
        return cell.ctype == 2 and cell.value != ""
    v = cell.value
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _scan_numeric_accounts(sheet_name, rows, cfg, xls=False):
    """找「账号列被当成数字存」的列（Excel 数值只能精确保留 15 位有效数字）。"""
    out = []
    header_idx, header = None, []
    for i, row in enumerate(rows[:20]):
        texts = [_cell_to_text(c.value) for c in row]
        if header_score(texts, cfg) >= 2:
            header_idx, header = i, texts
            break
    if header_idx is None:
        return out
    for j, h in enumerate(header):
        if not h or not any(k in h for k in _ACCOUNT_KWS):
            continue
        numeric_lens = []
        for row in rows[header_idx + 1:]:
            if j >= len(row):
                continue
            cell = row[j]
            if _is_numeric_cell(cell, xls) and float(cell.value) == int(cell.value):
                numeric_lens.append(len(str(int(cell.value))))
        if numeric_lens and max(numeric_lens) >= 16:
            out.append({"sheet": sheet_name, "header": h,
                        "reason": (f"里的号码是以「数字」保存的（最长 {max(numeric_lens)} 位）。"
                                   f"表格只能精确到 15 位有效数字，末位可能已被改写；"
                                   f"建议把该列设为「文本」再重新粘贴原始号码后核对")})
    return out


def _numeric_account_hits(path, ext, cfg):
    hits = []
    try:
        if ext in (".xlsx", ".xlsm"):
            import openpyxl
            wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
            try:
                for ws in wb.worksheets:
                    rows = [[c for c in row] for row in ws.iter_rows()]
                    hits.extend(_scan_numeric_accounts(ws.title, rows, cfg))
            finally:
                wb.close()
        elif ext == ".xls":
            import xlrd
            book = xlrd.open_workbook(path)
            for sh in book.sheets():
                rows = [[sh.cell(r, c) for c in range(sh.ncols)]
                        for r in range(min(sh.nrows, 5000))]
                hits.extend(_scan_numeric_accounts(sh.name, rows, cfg, xls=True))
    except Exception:
        return []
    return hits


def _matrix_to_sheets(named_matrices, path, cfg):
    sheets = []
    for title, matrix in named_matrices:
        if not matrix:
            continue
        header_idx = None
        for i, cells in enumerate(matrix[:20]):
            if header_score(cells, cfg) >= 2:
                header_idx = i
                break
        if header_idx is None:
            continue
        headers = matrix[header_idx]
        last = max((j for j, h in enumerate(headers) if h), default=-1)
        if last < 0:
            continue
        headers = headers[: last + 1]
        rows = []
        for i in range(header_idx + 1, len(matrix)):
            values = list(matrix[i][: len(headers)])
            while len(values) < len(headers):
                values.append("")
            if not any(values):
                continue
            rows.append({"row": i + 1, "values": values})
        sheets.append(Sheet(name=title, headers=headers, rows=rows))
    if not sheets:
        raise ValueError(
            f"{os.path.basename(path)} 中未找到有效表头"
            "（需包含 姓名/账号/金额 等列）")
    return sheets


def _read_xlsx(path):
    import openpyxl
    wb = openpyxl.load_workbook(path, data_only=True)
    out = []
    for ws in wb.worksheets:
        matrix = [[_cell_to_text(c.value) for c in row] for row in ws.iter_rows()]
        out.append((ws.title, matrix))
    return out


def _read_xls(path):
    import xlrd
    book = xlrd.open_workbook(path)
    out = []
    for ws in book.sheets():
        matrix = [[_cell_to_text(ws.cell_value(r, c)) for c in range(ws.ncols)]
                  for r in range(ws.nrows)]
        out.append((ws.name, matrix))
    return out


def _read_csv(path):
    text = None
    for enc in _CSV_ENCODINGS:
        try:
            with open(path, encoding=enc) as f:
                text = f.read()
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise ValueError("CSV 文件编码无法识别（已尝试 " + " / ".join(_CSV_ENCODINGS) + "）")
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",\t;")
    except csv.Error:
        dialect = csv.excel
    matrix = [[_cell_to_text(c) for c in r] for r in csv.reader(io.StringIO(text), dialect)]
    return [(os.path.splitext(os.path.basename(path))[0], matrix)]


def parse_table(path, cfg: dict | None = None) -> Document:
    """读取表格文件 → Document（各 sheet 的表头与原始行）。"""
    cfg = cfg or load_config()
    ext = os.path.splitext(str(path))[1].lower()
    if ext in (".xlsx", ".xlsm"):
        named = _read_xlsx(path)
    elif ext == ".xls":
        named = _read_xls(path)
    elif ext == ".csv":
        named = _read_csv(path)
    else:
        raise ValueError(f"不支持的表格格式：{ext or path}（仅支持 .xlsx / .xlsm / .xls / .csv）")
    sheets = _matrix_to_sheets(named, path, cfg)
    hints = _numeric_account_hits(path, ext, cfg)
    for sh in sheets:
        hit = [h for h in hints if h["sheet"] == sh.name]
        sh.diagnostics = {"suspicious_columns": [
            {"header": h["header"], "reason": h["reason"]} for h in hit]}
    return Document(path=str(path), kind="table", sheets=sheets, pages=1)


# 注册：按扩展名解析
for _ext in (".xlsx", ".xlsm", ".xls", ".csv"):
    PARSERS.add(_ext, parse_table)
PARSERS.add("table", parse_table)
