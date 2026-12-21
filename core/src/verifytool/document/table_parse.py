"""表格内容解析：Qwen 返回的 JSON / HTML <table> / Markdown 管道表 → 统一表格结构。

MinerU 该内网部署只返回纯文本行（不返回表格标记）；Qwen 正常返回 JSON，但偶尔会
返回 Markdown/HTML 表格，这里统一兜底解析，保证任何一种格式都能进入确定性校验。
"""
from __future__ import annotations

import html as _html
import json
import re
from html.parser import HTMLParser


class TableParseError(ValueError):
    """表格内容无法解析。"""


def _cell_text(v) -> str:
    if v is None:
        return ""
    s = _html.unescape(str(v))
    s = s.replace("\u00a0", " ")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _normalize_rows(headers: list, rows: list) -> dict:
    headers = [_cell_text(h) for h in (headers or [])]
    if not headers and rows:
        ncol = max((len(r) for r in rows if isinstance(r, list)), default=0)
        headers = [""] * ncol
    n = len(headers)
    out = []
    for r in rows or []:
        if isinstance(r, dict):
            vals = [r.get(h, "") for h in headers]
        elif isinstance(r, (list, tuple)):
            vals = list(r)[:n] + [""] * max(0, n - len(r))
        else:
            continue
        out.append([_cell_text(v) for v in vals])
    return {"headers": headers, "rows": out}


def _from_json(obj) -> dict | None:
    if isinstance(obj, dict):
        if "headers" in obj and "rows" in obj and isinstance(obj["rows"], list):
            rows = obj["rows"]
            headers = obj.get("headers") or []
            if rows and isinstance(rows[0], dict):
                if not headers:
                    for r in rows:
                        for k in r:
                            if k not in headers:
                                headers.append(k)
                return _normalize_rows(headers, rows)
            if rows and isinstance(rows[0], (list, tuple)):
                # 行是数组：如果首行文本与 headers 不一致，视为表头缺失
                return _normalize_rows(headers, rows)
            return _normalize_rows(headers, [])
        if "rows" in obj and isinstance(obj["rows"], list):
            return _from_json({"headers": obj.get("headers") or [], "rows": obj["rows"]})
        # 直接是 "列名 → 值" 的单行对象？
        vals = list(obj.values())
        if vals and all(isinstance(v, (str, int, float, type(None))) for v in vals):
            return _normalize_rows(list(obj.keys()), [vals])
        return None
    if isinstance(obj, list) and obj:
        if all(isinstance(r, dict) for r in obj):
            headers = []
            for r in obj:
                for k in r:
                    if k not in headers:
                        headers.append(k)
            return _normalize_rows(headers, obj)
        if all(isinstance(r, (list, tuple)) for r in obj):
            rows = [[_cell_text(c) for c in r] for r in obj]
            # 首行像表头（含非数字文本且无纯数字）时拆为 headers
            first = rows[0]
            if first and any(re.search(r"[\u4e00-\u9fffA-Za-z]", c) for c in first):
                return _normalize_rows(first, rows[1:])
            ncol = max(len(r) for r in rows)
            return _normalize_rows([""] * ncol, rows)
    return None


class _HTMLTableParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[dict]]] = []
        self._stack: list[list[list[dict]]] = []
        self._row: list[dict] | None = None
        self._cell: dict | None = None

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag == "table":
            self._stack.append([])
        elif tag == "tr" and self._stack:
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            a = dict(attrs)

            def _span(name):
                try:
                    return max(1, min(50, int(str(a.get(name, 1)).strip() or 1)))
                except ValueError:
                    return 1

            self._cell = {"text": [], "colspan": _span("colspan"),
                          "rowspan": _span("rowspan"), "th": tag == "th"}
        elif tag == "br" and self._cell is not None:
            self._cell["text"].append(" ")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._cell["text"] = "".join(self._cell["text"])
            self._row.append(self._cell)
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if self._stack:
                self._stack[-1].append(self._row)
            self._row = None
        elif tag == "table" and self._stack:
            rows = self._stack.pop()
            if rows:
                self.tables.append(rows)

    def handle_data(self, data):
        if self._cell is not None:
            self._cell["text"].append(data)


def _expand_html_table(rows: list[list[dict]]) -> list[list[str]]:
    grid: dict[tuple[int, int], str] = {}
    width = 0
    for r, row in enumerate(rows):
        c = 0
        for cell in row:
            while (r, c) in grid:
                c += 1
            text = _cell_text(cell.get("text"))
            cs = int(cell.get("colspan") or 1)
            rs = int(cell.get("rowspan") or 1)
            for dr in range(rs):
                for dc in range(cs):
                    grid[(r + dr, c + dc)] = text if (dr == 0 and dc == 0) else ""
            width = max(width, c + cs)
            c += cs
    if not grid:
        return []
    height = max(r for r, _ in grid) + 1
    return [[grid.get((r, c), "") for c in range(width)] for r in range(height)]


def _from_html(content: str) -> dict | None:
    if "<table" not in content.lower():
        return None
    p = _HTMLTableParser()
    try:
        p.feed(content)
        p.close()
    except Exception:
        return None
    grids = []
    for rows in p.tables:
        g = _expand_html_table(rows)
        if len(g) >= 2 and max((len(r) for r in g), default=0) >= 2:
            grids.append(g)
    if not grids:
        return None
    g = max(grids, key=lambda t: (len(t) - 1) * max(len(r) for r in t))
    headers = g[0]
    # 多行表头：如果第二行大部分为空/短且第一行有 colspan 痕迹，不特殊处理（保持第一行）
    return _normalize_rows(headers, g[1:])


_MD_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$")


def _split_md_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    # 支持 \| 转义
    parts = re.split(r"(?<!\\)\|", s)
    return [_cell_text(p.replace("\\|", "|")) for p in parts]


def _from_markdown(content: str) -> dict | None:
    lines = content.splitlines()
    tables = []
    i = 0
    while i < len(lines) - 1:
        if "|" in lines[i] and _MD_SEP_RE.match(lines[i + 1]):
            header = _split_md_row(lines[i])
            body = []
            j = i + 2
            while j < len(lines) and lines[j].strip() and "|" in lines[j]:
                body.append(_split_md_row(lines[j]))
                j += 1
            if body or header:
                tables.append((header, body))
            i = j
        else:
            i += 1
    if not tables:
        return None
    header, body = max(tables, key=lambda t: (len(t[1]), len(t[0])))
    return _normalize_rows(header, body)


def parse_table_payload(content: str) -> dict:
    """解析模型返回文本 → ``{"headers": [...], "rows": [[...], ...], "format": str}``。

    支持 JSON 对象/数组（优先）、HTML <table>、Markdown 管道表。
    """
    text = (content or "").strip()
    if not text:
        raise TableParseError("模型返回为空")
    # 1) JSON（容忍 ```json 围栏与前后说明文字）
    candidates = []
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S | re.I)
    if m:
        candidates.append(m.group(1).strip())
    candidates.append(text)
    for open_ch, close_ch in (("{", "}"), ("[", "]")):
        a, b = text.find(open_ch), text.rfind(close_ch)
        if a != -1 and b > a:
            candidates.append(text[a:b + 1])
    for cand in candidates:
        try:
            obj = json.loads(cand)
        except Exception:
            continue
        got = _from_json(obj)
        if got is not None and (got["headers"] or got["rows"]):
            got["format"] = "json"
            return got
    # 2) HTML
    got = _from_html(text)
    if got is not None:
        got["format"] = "html"
        return got
    # 3) Markdown
    got = _from_markdown(text)
    if got is not None:
        got["format"] = "markdown"
        return got
    raise TableParseError(f"模型返回不是有效表格内容：{text[:200]!r}")
