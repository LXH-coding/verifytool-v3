"""OCR 评测脚本（开发评测用，不参与打包）。

对比不同裁剪/全页引擎配置在同一真实样本上的准确率与耗时。

用法：
  python scripts/eval_ocr.py --image <png> --gt <xls> --variant baseline --runs 2 --out <dir>

真值来源：xls 首个 sheet，自动识别表头中的 收款方账号 / 收款方名称 / 金额 列
（也支持 --gt-cols 显式指定列名，如 account=收款方银行账号,name=收款方账户名称,amount=支付金额）。

指标：字段完全匹配率、字符错误率 CER、低置信字段数、缺失行数；全页 OCR 耗时/次数、
裁剪请求数（2x/3x 分项）/批次数/耗时；以及进程峰值内存。
"""
from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import json
import os
import statistics
import sys
import time
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "core" / "src"))

import verifytool  # noqa: E402,F401  (crt_fix preload 必须先于 onnxruntime)


def _peak_mem_mb() -> float:
    class PMC(ctypes.Structure):
        _fields_ = [("cb", wt.DWORD), ("PageFaultCount", wt.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t)]

    psapi = ctypes.WinDLL("psapi")
    k32 = ctypes.WinDLL("kernel32")
    k32.GetCurrentProcess.restype = wt.HANDLE
    psapi.GetProcessMemoryInfo.argtypes = [wt.HANDLE, ctypes.POINTER(PMC), wt.DWORD]
    psapi.GetProcessMemoryInfo.restype = wt.BOOL
    pmc = PMC()
    pmc.cb = ctypes.sizeof(PMC)
    psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb)
    return round(pmc.PeakWorkingSetSize / 1048576, 1)


def _lev(a: str, b: str) -> int:
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def load_gt(path: str, cols: dict | None = None) -> list[dict]:
    import xlrd

    wb = xlrd.open_workbook(path)
    sh = wb.sheet_by_index(0)
    cols = cols or {}
    name_key = cols.get("name")
    acct_key = cols.get("account")
    amt_key = cols.get("amount")

    def header_texts(row):
        return [str(sh.cell_value(row, c)).strip() for c in range(sh.ncols)]

    hdr_row = None
    for r in range(min(5, sh.nrows)):
        ht = header_texts(r)
        if sum(1 for h in ht if ("账号" in h or "户名" in h or "金额" in h)) >= 2:
            hdr_row = r
            break
    if hdr_row is None:
        raise ValueError("xls 中未找到表头行")

    ht = header_texts(hdr_row)
    if not name_key:
        name_key = next((h for h in ht if "收款方" in h and ("户名" in h or "名称" in h)), None)
    if not acct_key:
        acct_key = next((h for h in ht if "收款方" in h and "账号" in h), None)
    if not amt_key:
        amt_key = next((h for h in ht if "金额" in h), None)
    if not (name_key and acct_key and amt_key):
        raise ValueError(f"无法识别列名，表头={ht}")
    i_name, i_acct, i_amt = ht.index(name_key), ht.index(acct_key), ht.index(amt_key)

    rows = []
    for r in range(hdr_row + 1, sh.nrows):
        name = str(sh.cell_value(r, i_name)).strip()
        acct = str(sh.cell_value(r, i_acct)).strip()
        amt = str(sh.cell_value(r, i_amt)).strip()
        if not name or name in ("小计", "合计", "总计") or not acct:
            continue
        rows.append({"name": name, "account": acct, "amount": amt})
    return rows


def build_engine(crop_mode: bool, overrides: dict, model_root: str):
    import verifytool.ocr.engine as E
    from rapidocr import RapidOCR

    # 以生产默认引擎参数为起点，再叠加评测覆盖项
    params = E._engine_params(crop_mode)
    params["Global.model_root_dir"] = model_root
    params.update(overrides or {})
    return RapidOCR(params=params)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--image", required=True)
    ap.add_argument("--gt", required=True)
    ap.add_argument("--variant", default="baseline")
    ap.add_argument("--runs", type=int, default=2)
    ap.add_argument("--out", default="")
    ap.add_argument("--models", default=os.path.join(str(Path.home()), "Desktop",
                                                     "verifytool-eval", "models"))
    args = ap.parse_args()

    from rapidocr.utils.typings import LangRec, ModelType, OCRVersion

    variants = {
        # baseline 对照：显式还原旧裁剪引擎（det 开启 + rec small）
        "baseline": {"crop": {"Rec.model_type": ModelType.SMALL, "Global.use_det": True}},
        # 生产默认：裁剪 det 关闭 + rec medium + 批处理
        "crop_rec_medium": {"crop": {"Rec.model_type": ModelType.MEDIUM}},
        "crop_rec_medium_det_on": {"crop": {"Rec.model_type": ModelType.MEDIUM,
                                            "Global.use_det": True}},
        "crop_rec_small": {"crop": {"Rec.model_type": ModelType.SMALL}},
        "crop_det_rec_medium": {"crop": {"Det.model_type": ModelType.MEDIUM,
                                         "Rec.model_type": ModelType.MEDIUM}},
        "crop_rec_v5_server": {"crop": {"Rec.ocr_version": OCRVersion.PPOCRV5,
                                        "Rec.lang_type": LangRec.CH,
                                        "Rec.model_type": ModelType.SERVER}},
    }
    if args.variant not in variants:
        raise SystemExit(f"未知变体：{args.variant}（可选：{', '.join(variants)}）")
    vcfg = variants[args.variant]

    import verifytool.ocr.extract as X
    from verifytool import service
    from verifytool.normalize.text import clean_ocr_text, normalize_digits, parse_amount

    gt = load_gt(args.gt)
    gt_by_acct = {normalize_digits(g["account"]): g for g in gt}

    # ---- 引擎替换（仅评测进程内） ----
    if vcfg.get("crop"):
        crop_eng = build_engine(True, vcfg["crop"], args.models)
        original_crop_getter = X.get_crop_engine
        X.get_crop_engine = lambda: crop_eng
    if vcfg.get("full"):
        full_eng = build_engine(False, vcfg["full"], args.models)
        oracle_full_getter = X.get_ocr_engine
        X.get_ocr_engine = lambda: full_eng

    # ---- 计时打桩 ----
    timers = {
        "crop": [], "crop_batch": [], "seg": [], "fullpage": [],
        "crop_requests": 0, "crop_2x": 0, "crop_3x": 0,
        "crop_2x_s": 0.0, "crop_3x_s": 0.0,
    }
    orig_batch = X.ocr_crop_scored_batch
    orig_seg = X._extract_scan_image
    orig_items = X.ocr_items

    def batch_proxy(engine, img, specs, batch_size=None):
        t0 = time.perf_counter()
        try:
            return orig_batch(engine, img, specs, batch_size=batch_size)
        finally:
            dt = time.perf_counter() - t0
            timers["crop_batch"].append(dt)
            timers["crop_requests"] += len(specs)
            scales = {s[4] if len(s) > 4 else 1 for s in specs}
            if scales == {2}:
                timers["crop_2x"] += len(specs)
                timers["crop_2x_s"] += dt
            elif scales == {3}:
                timers["crop_3x"] += len(specs)
                timers["crop_3x_s"] += dt
            timers["crop"].append(dt)

    def seg_proxy(*a, **kw):
        t0 = time.perf_counter()
        try:
            return orig_seg(*a, **kw)
        finally:
            timers["seg"].append(time.perf_counter() - t0)

    def items_proxy(engine, img, scale_back=1.0):
        t0 = time.perf_counter()
        try:
            return orig_items(engine, img, scale_back=scale_back)
        finally:
            timers["fullpage"].append(time.perf_counter() - t0)

    X.ocr_crop_scored_batch = batch_proxy
    X._extract_scan_image = seg_proxy
    X.ocr_items = items_proxy

    runs = []
    for i in range(args.runs):
        for k in ("crop", "crop_batch", "seg", "fullpage"):
            timers[k].clear()
        timers.update({"crop_requests": 0, "crop_2x": 0, "crop_3x": 0,
                       "crop_2x_s": 0.0, "crop_3x_s": 0.0})
        service.clear_extract_cache()
        t0 = time.perf_counter()
        ext = service.extract_file(args.image, use_cache=False)
        total = time.perf_counter() - t0
        batches = timers["crop_batch"]
        runs.append({
            "run": i + 1,
            "total_s": round(total, 2),
            "segments_s": [round(x, 2) for x in timers["seg"]],
            "fullpage_calls": len(timers["fullpage"]),
            "fullpage_s": round(sum(timers["fullpage"]), 2),
            "crop_batch_calls": len(batches),
            "crop_requests": timers["crop_requests"],
            "crop_2x_requests": timers["crop_2x"],
            "crop_3x_requests": timers["crop_3x"],
            "crop_total_s": round(sum(timers["crop"]), 2),
            "crop_2x_s": round(timers["crop_2x_s"], 2),
            "crop_3x_s": round(timers["crop_3x_s"], 2),
            "crop_batch_median_ms": round(statistics.median(batches) * 1000, 1) if batches else 0,
            "crop_batch_p95_ms": round(sorted(batches)[int(len(batches) * 0.95)] * 1000, 1) if batches else 0,
        })

    # ---- 准确率 ----
    recs = ext.records or []
    matched = 0
    by_field = {f: {"correct": 0, "cer_edits": 0, "cer_chars": 0, "low_conf": 0,
                    "invalid": 0, "wrong": 0} for f in ("name", "account", "amount")}
    unmatched = []
    all3_ok = 0

    def gval(f, rec):
        fv = (rec.fields or {}).get(f)
        return fv

    for rec in recs:
        acc_fv = gval("account", rec)
        key = normalize_digits(acc_fv.raw if acc_fv else "")
        g = gt_by_acct.get(key)
        if g is None:
            name_fv = gval("name", rec)
            nm = clean_ocr_text(name_fv.raw if name_fv else "")
            cand = [v for v in gt if clean_ocr_text(v["name"]) == nm]
            g = cand[0] if len(cand) == 1 else None
        if g is None:
            unmatched.append(rec.row_no)
            continue
        matched += 1
        oks = []
        for f in ("name", "account", "amount"):
            fv = gval(f, rec)
            pred = fv.raw if fv else ""
            if f == "name":
                p, q = clean_ocr_text(pred), clean_ocr_text(g[f])
                ok = p == q
            elif f == "account":
                p, q = normalize_digits(pred), normalize_digits(g[f])
                ok = p == q and bool(p)
            else:
                pv, qv = parse_amount(pred), parse_amount(g[f])
                ok = pv is not None and qv is not None and pv == qv
                p = format(pv, ".2f") if pv is not None else clean_ocr_text(pred)
                q = format(qv, ".2f") if qv is not None else clean_ocr_text(g[f])
            b = by_field[f]
            b["cer_edits"] += _lev(p, q)
            b["cer_chars"] += len(q)
            if fv is not None:
                if fv.confidence is not None and float(fv.confidence) < 0.80:
                    b["low_conf"] += 1
                if fv.valid is False:
                    b["invalid"] += 1
            if ok:
                b["correct"] += 1
                oks.append(True)
            else:
                b["wrong"] += 1
                oks.append(False)
        if len(oks) == 3 and all(oks):
            all3_ok += 1

    pages = (ext.diagnostics or {}).get("pages") or []
    diag_sum = {
        "ambiguous_cells": sum(int(p.get("ambiguous_cells", 0) or 0) for p in pages),
        "invalid_fields": sum(int(p.get("invalid_fields", 0) or 0) for p in pages),
        "dropped_rows": sum(int(p.get("dropped_rows", 0) or 0) for p in pages),
        "non_person_rows": sum(int(p.get("non_person_rows", 0) or 0) for p in pages),
        "risk_pages": sum(1 for p in pages if X._page_risk_flags(p)),
    }

    def acc_of(b):
        return round(b["correct"] / max(1, matched), 4)

    res = {
        "variant": args.variant,
        "image": args.image,
        "gt": len(gt),
        "records": len(recs),
        "matched": matched,
        "unmatched_rows": unmatched,
        "all3_ok": all3_ok,
        "fields": {f: {"accuracy": acc_of(b), "correct": b["correct"],
                       "cer": round(b["cer_edits"] / max(1, b["cer_chars"]), 4),
                       "low_conf": b["low_conf"], "invalid": b["invalid"],
                       "wrong": b["wrong"]} for f, b in by_field.items()},
        "diag": diag_sum,
        "runs": runs,
        "peak_rss_mb": _peak_mem_mb(),
    }
    print(json.dumps(res, ensure_ascii=False, indent=2))
    if args.out:
        os.makedirs(args.out, exist_ok=True)
        with open(os.path.join(args.out, f"eval_{args.variant}.json"), "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
