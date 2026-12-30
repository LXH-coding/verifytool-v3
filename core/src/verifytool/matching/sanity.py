"""核对结果的健康自检（自 v1 sanity.py 迁移）。

级别：warn = 结果很可能不可信；info = 值得留意。阈值保守，宁可静默也不制造噪音。
"""
WARN = "warn"
INFO = "info"


def check_extraction(diags, label="文件1"):
    out = []
    for d in diags or []:
        if not d:
            continue
        pages = d.get("pages") or []
        total_pages = len(pages) or d.get("page_count") or 0
        empty = list(d.get("empty_pages") or [])
        if empty and total_pages:
            explained = {d.get("page") for d in pages if d.get("non_person_rows")}
            middle = [p for p in empty if p != total_pages and p not in explained]
            if middle:
                out.append((WARN, f"{label} 第 {'、'.join(str(p) for p in middle)} 页"
                                  f"没有提取到任何数据行（共 {total_pages} 页）。"
                                  f"如果这些页原本有数据，结果就会缺行，请翻看原文件确认。"))
            elif len(empty) == total_pages:
                out.append((WARN, f"{label} 没有任何一页提取到数据行。"))
        skipped = d.get("skipped_after_total") or 0
        if skipped:
            out.append((WARN, f"{label} 在「合计」行之后跳过了 {skipped} 行未提取。"
                              f"按版式约定合计行之后是签字/审核区；若那里其实是数据行，"
                              f"请把这部分单独核对。"))
        non_person = d.get("non_person_rows") or 0
        if non_person:
            out.append((INFO, f"{label} 有 {non_person} 行只有金额、没有姓名和账号，"
                              f"已按「不是人员记录」跳过。" ))
        dropped = d.get("dropped_rows") or 0
        if dropped:
            out.append((INFO, f"{label} 有 {dropped} 行因为姓名/账号/金额都没能识别出来"
                              f"而跳过，可在原文件里核对这几行。"))
        failed = list(d.get("failed_pages") or [])
        if failed:
            out.append((WARN, f"{label} 第 {'、'.join(str(p) for p in failed)} 页本地 OCR "
                              f"识别失败（无有效数据行），该页记录可能缺失或已由模型降级补齐，"
                              f"请翻看原文件确认。"))
    return out


def check_table(diags, label="文件1"):
    out = []
    seen = set()
    for d in diags or []:
        if not d:
            continue
        for c in d.get("suspicious_columns") or []:
            key = (c.get("header"), c.get("reason"))
            if key in seen:
                continue
            seen.add(key)
            out.append((WARN, f"{label}「{c.get('header')}」列{c.get('reason')}"))
    return out


def check_pairing(summary, n1=None, n2=None, l1="文件1", l2="文件2"):
    out = []
    summary = summary or {}
    total = summary.get("total") or 0
    unmatched = summary.get("unmatched") or 0
    file2_only = summary.get("file2_only") or 0
    suspect = summary.get("suspect") or 0
    pending = summary.get("pending") or 0

    if total >= 2 and unmatched == total:
        out.append((WARN, f"{l1} 的 {total} 条记录在 {l2} 中一条都没对上。"
                          f"这通常说明字段映射选错、工作表选错（两侧都可能有多张表）、"
                          f"记录键配置不合适，或 {l1} 的识别结果有问题——"
                          f"请先检查「字段映射」再下结论。"))
    elif total >= 4 and unmatched / total > 0.5:
        out.append((WARN, f"{l1} 有 {unmatched}/{total} 条在 {l2} 中找不到，占比偏高。"
                          f"建议先确认字段映射、记录键与两份文件是否同一批数据。"))
    if file2_only:
        out.append((INFO, f"{l2} 另有 {file2_only} 条记录未在 {l1} 中出现，"
                          f"已按基准侧多余记录处理，不计入问题。"))
    if total >= 4 and suspect / total > 0.5:
        out.append((INFO, f"有 {suspect}/{total} 条只能算「疑似」配对（把握不足），"
                          f"建议逐条人工确认后再使用结果。"))
    if total >= 4 and pending / total > 0.5:
        out.append((INFO, f"有 {pending}/{total} 条含低置信字段进入「待确认」，"
                          f"请点击「待确认」筛选逐条核对后再使用结果。"))
    return out


def check_allignment_warnings(diagnostics):
    out = []
    align = (diagnostics or {}).get("alignment") or {}
    for w in align.get("warnings") or []:
        out.append((WARN, w))
    return out


def check_all(extract_diags1=None, extract_diags2=None, table_diags1=None,
              table_diags2=None, summary=None, n1=None, n2=None,
              l1="文件1", l2="文件2", diagnostics=None):
    """汇总全部自检项 → [(level, text)]（warn 在前）。"""
    notes = []
    notes += check_extraction(extract_diags1, l1)
    notes += check_extraction(extract_diags2, l2)
    notes += check_table(table_diags1, l1)
    notes += check_table(table_diags2, l2)
    notes += check_pairing(summary, n1, n2, l1, l2)
    notes += check_allignment_warnings(diagnostics)
    return [n for n in notes if n[0] == WARN] + [n for n in notes if n[0] != WARN]
