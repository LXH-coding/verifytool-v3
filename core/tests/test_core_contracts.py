"""v3 核心契约测试（秒级，不启动真实 OCR / 不调用真实模型）。

覆盖硬约束：
- 所有抽取结果带 source/confidence（rule/text/ocr/model）；遗留来源值在反序列化时映射为 ocr；
- 低置信字段不直接判「差异」→「待确认」；
- 模型输出必须过确定性校验，不通过即拒收（valid=False, confidence=0.40）；
- 长图必须切分后处理；本地 OCR 页编号统一（混合 PDF / 多段页 / 图片多段）；
- Qwen 复核触发（低置信/无表格线/无表头/列风险/失败段/always 安全模式）；
- 交叉校验字段语义（一致 0.90、冲突 0.60、本地空/非法补齐、Qwen-only 过滤与归一）；
- 单 Qwen HTTP 网关（agent_model + max_tokens、SSE）；
- 本地 OCR + Qwen 兜底流水线（假 OCR 抽取器 + 假网关）、缓存深拷贝与指纹；
- 表格解析（JSON / HTML colspan-rowspan / Markdown 管道表）；
- 对齐优先记录键，无键按行号并提示风险；parser/extractor 注册表可插拔；配置驱动；
- 原始值+归一化值双留档；任务可追溯（SQLite + 审计）。
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
CORE = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(CORE, "src"))
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# 先导入 verifytool（触发 Windows CRT 预载），再导入 numpy/cv2
from verifytool import service  # noqa: E402
from verifytool.config import load_config  # noqa: E402
from verifytool.matching.aligner import align_records  # noqa: E402
from verifytool.matching.matcher import apply_mapping, compare_extractions  # noqa: E402
from verifytool.models import (  # noqa: E402
    CompareResult, Extraction, FieldValue, Record, SOURCES,
)
from verifytool.validators.fields import validate_field, validate_id_card  # noqa: E402

import numpy as np  # noqa: E402
from PIL import Image, ImageDraw  # noqa: E402

from verifytool.ocr.long_image import (  # noqa: E402
    guard_no_whole_long_image, is_long_image, split_long_image,
)
from verifytool.document.source import (  # noqa: E402
    is_long_image as doc_is_long_image, split_page_segments,
)

OK = []
FAILED = []


def check(name, cond, detail=""):
    (OK if cond else FAILED).append(name)
    print(("  ✓ " if cond else "  ✘ ") + name + (f"  [{detail}]" if detail else ""))


def _rec(name="张三", account="6226090100262290", amount="100",
         conf=1.0, source="rule", valid_acc=True, valid_amt=True,
         page=None, row_no=1):
    return Record(row_no=row_no, page=page, source=source, confidence=conf, fields={
        "name": FieldValue(raw=name, normalized=name, source=source, confidence=conf),
        "account": FieldValue(raw=account, normalized=account, source=source,
                              confidence=conf, valid=valid_acc),
        "amount": FieldValue(raw=amount, normalized=amount, source=source,
                             confidence=conf, valid=valid_amt),
    })


def _qrec(name="张三", account="6226090100262290", amount="100", page=1,
          headers=("姓名", "账号", "金额"), conf=0.9):
    """模拟 agent.build_table_extraction 产出的一条 Qwen 记录。"""
    cfg = load_config()
    raw_vals = {"name": name, "account": account, "amount": amount}
    fields = {}
    for fld, raw in raw_vals.items():
        valid, norm, notes = validate_field(fld, raw, cfg)
        if valid is False:
            c = 0.40
        else:
            c = conf if (raw or "").strip() else 0.0
        fields[fld] = FieldValue(raw=raw, normalized=norm or "", source="model",
                                 confidence=c, valid=valid, notes=notes)
    raw_cols = {headers[0]: name, headers[1]: account, headers[2]: amount}
    return Record(row_no=1, page=page, fields=fields, source="model",
                  confidence=conf, raw_cols=raw_cols,
                  meta={"qwen_field_map": {"name": headers[0], "account": headers[1],
                                           "amount": headers[2]}})


def _ext(records, source="rule", field_map=None):
    return Extraction(path="x", kind="table", headers=["姓名", "账号", "金额"],
                      field_map=field_map or {"name": "姓名", "account": "账号",
                                              "amount": "金额"},
                      records=records, source=source)


def main():
    print("[1] 统一数据契约：SOURCES / 遗留来源映射 / ocr 默认配置")
    check("SOURCES = rule/text/ocr/model", SOURCES == ("rule", "text", "ocr", "model"),
          str(SOURCES))
    r = _rec(conf=0.9, source="ocr")
    d = r.to_dict()
    check("Record 序列化含 fields.source/confidence",
          d["fields"]["name"]["source"] == "ocr" and d["fields"]["name"]["confidence"] == 0.9)
    ext = _ext([r], source="ocr")
    ext2 = Extraction.from_dict(ext.to_dict())
    check("Extraction to_dict/from_dict 往返一致",
          ext2.records[0].fields["account"].raw == r.fields["account"].raw)
    check("raw 与 normalized 同时保留",
          "raw" in d["fields"]["name"] and "normalized" in d["fields"]["name"])
    fv_old = FieldValue.from_dict({"raw": "张三", "normalized": "张三",
                                   "source": "mineru", "confidence": 0.9})
    r_old = Record.from_dict({"source": "mineru", "fields": {
        "name": {"raw": "张三", "source": "mineru"}}})
    e_old = Extraction.from_dict({"source": "mineru", "records": [{
        "source": "mineru", "fields": {"name": {"raw": "张三", "source": "mineru"}}}]})
    check("遗留来源值在 from_dict 映射为 ocr（FieldValue/Record/Extraction）",
          fv_old.source == "ocr" and r_old.source == "ocr"
          and r_old.fields["name"].source == "ocr"
          and e_old.source == "ocr" and e_old.records[0].source == "ocr"
          and e_old.records[0].fields["name"].source == "ocr")
    cfg0 = load_config()
    ocfg0 = cfg0.get("ocr") or {}
    check("ocr 默认配置（always_crosscheck=false / review_low_ratio=0.25 等）",
          ocfg0.get("always_crosscheck") is False
          and ocfg0.get("review_low_ratio") == 0.25
          and ocfg0.get("review_on_no_grid") is True
          and ocfg0.get("review_on_no_header") is True
          and ocfg0.get("review_on_column_risk") is True
          and "ocr" in cfg0, str(ocfg0))

    print("[2] 确定性校验层")
    cfg = load_config()
    ok_amt, norm_amt, _ = validate_field("amount", "1,234.50元", cfg)
    check("金额解析（千分位/货币符）→ Decimal 字符串",
          ok_amt is True and norm_amt == "1234.50", f"{ok_amt} {norm_amt}")
    bad_amt, _, notes = validate_field("amount", "abc", cfg)
    check("非法金额 valid=False 带原因", bad_amt is False and bool(notes))
    ok_acc, norm_acc, _ = validate_field("account", "6226 0901 0026 2290", cfg)
    check("账号去空格归一化 + 位数校验",
          ok_acc is True and norm_acc == "6226090100262290")
    bad_acc, _, _ = validate_field("account", "1234", cfg)
    check("账号位数不足 valid=False", bad_acc is False)
    ok_id, _, _ = validate_id_card("11010519491231002X")
    check("身份证校验码正确通过", ok_id is True)
    bad_id, _, _ = validate_id_card("110105194912310021")
    check("身份证校验码错误被拒", bad_id is False)
    ok_date, norm_date, _ = validate_field("date", "2026年11月19日", cfg)
    check("日期多格式解析归一化", ok_date is True and norm_date == "2026-11-19",
          f"{ok_date} {norm_date}")

    print("[3] 低置信不直接判「差异」→「待确认」")
    r1 = _rec(amount="100", conf=0.6, source="ocr")
    r2 = _rec(amount="200", conf=0.6, source="ocr")
    res = compare_extractions(_ext([r1], "ocr"), _ext([r2], "ocr"), cfg=cfg,
                              record_key=["account"])
    check("低置信不一致 → status=pending", res.items[0].status == "pending",
          res.items[0].status)
    check("待确认原因含低置信说明", "低置信" in res.items[0].reason)
    check("summary.pending=1 且 diff=0",
          res.summary["pending"] == 1 and res.summary["diff"] == 0)
    r1h = _rec(amount="100", conf=1.0)
    r2h = _rec(amount="200", conf=1.0)
    res2 = compare_extractions(_ext([r1h]), _ext([r2h]), cfg=cfg, record_key=["account"])
    check("高置信不一致 → status=diff", res2.items[0].status == "diff",
          res2.items[0].status)
    check("diff_fields 记录双方 FieldValue + low_confidence",
          res2.items[0].diff_fields["amount"]["low_confidence"] is False)
    rec_ocr = Record(row_no=1, source="ocr", confidence=0.7, fields={
        "name": FieldValue(raw="张三", normalized="张三", source="ocr", confidence=0.7),
        "account": FieldValue(raw="6226090100262290", normalized="6226090100262290",
                              source="ocr", confidence=0.7, valid=True),
        "amount": FieldValue(raw="", normalized="", source="ocr", confidence=0.0),
    }, raw_cols={"姓名": "张三", "账号": "6226090100262290", "金额": "100"})
    e_ocr = Extraction(path="x", kind="image", headers=["姓名", "账号", "金额"],
                       field_map={"name": "姓名", "account": "账号", "amount": None},
                       records=[rec_ocr], source="ocr")
    e_map = apply_mapping(e_ocr, {"amount": "金额"}, cfg)
    check("matcher 手工改映射时 ocr 记录保留原置信度（不按 1.0）",
          e_map.records[0].fields["amount"].source == "ocr"
          and abs(e_map.records[0].fields["amount"].confidence - 0.7) < 1e-9
          and e_map.records[0].fields["amount"].raw == "100",
          f"{e_map.records[0].fields['amount'].confidence}")

    print("[4] 记录对齐：记录键优先；无主键行号对齐并提示风险")
    ra = _rec(account="A1", amount="1")
    rb = _rec(account="A2", amount="2")
    rc = _rec(account="A2", amount="2")
    rd = _rec(account="A1", amount="1")
    al = align_records([ra, rb], [rc, rd], key_fields=["account"])
    check("按键对齐（顺序打乱仍配对）", al["mode"] == "keyed" and
          (0, 1) in al["pairs"] and (1, 0) in al["pairs"], str(al["pairs"]))
    al2 = align_records([ra, rb], [rc, rd], key_fields=[])
    check("无键 → row_order", al2["mode"] == "row_order")
    check("无键风险提示存在", any("未配置记录键" in w for w in al2["warnings"]))
    res3 = compare_extractions(_ext([ra, rb]), _ext([rc, rd]), cfg=cfg, record_key=[])
    check("无键模式下的不一致 → suspect（不冒然判 diff）",
          any(i.status == "suspect" for i in res3.items),
          [i.status for i in res3.items])
    check("诊断里带对齐告警", bool(res3.diagnostics["alignment"]["warnings"]))

    print("[5] 长图必须先切分（禁止整图送 OCR/模型）")
    tall = np.full((5000, 600, 3), 255, dtype=np.uint8)
    tall[1000:1100, 50:550] = 0
    tall[3000:3100, 50:550] = 0
    check("5000x600 被识别为长图", is_long_image(tall, cfg) is True)
    segs = split_long_image(tall, cfg)
    check("长图切成多段", len(segs) >= 2, f"{len(segs)} 段")
    check("每段不再是长图（都 < 阈值且未被整图送入）",
          all(not is_long_image(s["img"], cfg) for s in segs))
    raised = False
    try:
        guard_no_whole_long_image(tall, cfg, what="RapidOCR")
    except ValueError:
        raised = True
    check("guard 对整张长图抛错", raised)
    normal = np.full((800, 600, 3), 255, dtype=np.uint8)
    check("普通图不切分", len(split_long_image(normal, cfg)) == 1)
    wide = Image.new("RGB", (3000, 2400), "white")
    d2 = ImageDraw.Draw(wide)
    for y in range(100, 2400, 80):
        d2.line((100, y, 2900, y), fill="black", width=2)
        d2.text((120, y + 20), "row text " * 10, fill="black")
    psegs = split_page_segments(wide, cfg)
    check("密集宽页按行切成多段且每段合规",
          len(psegs) >= 2 and all(not doc_is_long_image(s["img"], cfg) for s in psegs)
          and all("img" in s for s in psegs), f"{len(psegs)} 段")
    tall_img = Image.new("RGB", (600, 5000), "white")
    dr = ImageDraw.Draw(tall_img)
    dr.rectangle((50, 1000, 550, 1100), fill="black")
    dr.rectangle((50, 3000, 550, 3100), fill="black")
    shot_segs = split_page_segments(tall_img, cfg)
    check("长图 split_page_segments 同样切成多段且每段合规",
          len(shot_segs) >= 2 and all(not doc_is_long_image(s["img"], cfg) for s in shot_segs),
          f"{len(shot_segs)} 段")

    print("[6] 模型输出必须通过确定性校验（不能绕过）")
    from verifytool.extractors.model_extractor import reread_table_image
    from verifytool.model.gateway import parse_json_content

    class FakeGW:
        def __init__(self, content):
            self.content = content
            self.calls = []

        def complete(self, messages, **kw):
            self.calls.append((messages, kw))
            return {"content": self.content, "usage": {"total_tokens": 10},
                    "model": "fake", "elapsed": 0.01, "finish_reason": "stop"}

    fake_json = json.dumps({
        "headers": ["姓名", "账号", "金额"],
        "rows": [
            ["张三", "6226090100262290", "100"],
            ["李四", "6226090100262290", "abc"],
        ],
    }, ensure_ascii=False)
    img = Image.new("RGB", (800, 400), "white")
    fake_gw = FakeGW(fake_json)
    ext_m = reread_table_image(fake_gw, img,
                               headers_hint=["姓名", "账号", "金额"], cfg=cfg)
    check("模型结果 source=model 且带 confidence",
          all(v.source == "model" and 0 <= v.confidence <= 1
              for r in ext_m.records for v in r.fields.values()))
    check("合法行通过校验", ext_m.records[0].fields["amount"].valid is True)
    check("非法金额被拒收（valid=False, confidence=0.40）",
          ext_m.records[1].fields["amount"].valid is False and
          ext_m.records[1].fields["amount"].confidence == 0.40,
          str(ext_m.records[1].fields["amount"].confidence))
    check("拒收说明写入 notes", bool(ext_m.records[1].fields["amount"].notes))
    check("表格抽取调用 target=agent",
          bool(fake_gw.calls) and fake_gw.calls[0][1].get("target") == "agent",
          str([kw for _m, kw in fake_gw.calls]))
    check("parse_json_content 容忍 ```json 代码块",
          parse_json_content('```json\n{"a": 1}\n```') == {"a": 1})

    print("[7] 注册表可插拔 + 配置驱动")
    from verifytool.registry import EXTRACTORS, PARSERS
    check("PARSERS 已注册 xlsx/csv", ".xlsx" in PARSERS.keys() and ".csv" in PARSERS.keys())
    check("EXTRACTORS 已注册 rule/ocr/model",
          all(k in EXTRACTORS.keys() for k in ("rule", "ocr", "model"))
          and len(EXTRACTORS.keys()) == 3, str(EXTRACTORS.keys()))
    cfg2 = load_config({"thresholds": {"confidence_low": 0.5}})
    rl1 = _rec(amount="100", conf=0.6)
    rl2 = _rec(amount="200", conf=0.6)
    res_low = compare_extractions(_ext([rl1], "ocr"), _ext([rl2], "ocr"), cfg=cfg2,
                                  record_key=["account"])
    check("阈值可配置（0.5 时 0.6 置信可判 diff）", res_low.items[0].status == "diff",
          res_low.items[0].status)
    from verifytool.parsers.header_map import field_indices
    custom_cfg = load_config({"fields": {"amount": {"aliases": ["到账数"]}}})
    fi = field_indices(["到账数", "姓名"], custom_cfg)
    check("字段别名配置驱动（自定义列名可映射）", fi.get("amount") == 0, str(fi))
    src_dir = os.path.join(CORE, "src")
    code = ("import sys; sys.path.insert(0, %r); import verifytool.extractors; "
            "print(int('cv2' in sys.modules), int('numpy' in sys.modules))" % src_dir)
    proc = subprocess.run([sys.executable, "-X", "utf8", "-c", code],
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace")
    check("import verifytool.extractors 不加载 cv2/numpy（OCR 延迟导入）",
          (proc.stdout or "").strip().split() == ["0", "0"],
          f"{(proc.stdout or '').strip()} {(proc.stderr or '')[:80]}")
    import io
    from contextlib import redirect_stdout
    from verifytool import cli as _cli
    _cli_buf = io.StringIO()
    _cli_ok = False
    try:
        with redirect_stdout(_cli_buf):
            _cli.cmd_model_info(None)
        _mi_cli = json.loads(_cli_buf.getvalue())
        _cli_ok = ("api_key" not in _mi_cli and "api_key_masked" not in _mi_cli
                   and isinstance(_mi_cli.get("has_api_key"), bool))
    except Exception:
        _cli_ok = False
    check("CLI model-info 不输出密钥片段（仅 has_api_key 布尔）", _cli_ok)

    print("[8] 存储与审计：任务可追溯（文件哈希/映射版本/结果）")
    from verifytool.storage import TaskStore
    tmp = tempfile.mkdtemp(prefix="verifytool_test_")
    store = TaskStore(os.path.join(tmp, "tasks.db"))
    tid = store.create_task()
    sample = os.path.join(tmp, "a.txt")
    with open(sample, "w", encoding="utf-8") as f:
        f.write("hello")
    store.add_file(tid, "file1", sample, kind="txt")
    mv = store.add_mapping_version(tid, {"file1": {"amount": "金额"}}, ["account"])
    store.save_result(tid, res2)
    got = store.get_task(tid)
    check("任务含输入文件哈希",
          got["files"][0]["sha256"] and len(got["files"][0]["sha256"]) == 64)
    check("任务含映射版本", mv == 1 and got["mapping_versions"][0]["version"] == 1)
    check("任务含结果摘要", got["results"] and "summary_json" in got["results"][0])
    audit_file = os.path.join(tmp, "audit", f"{tid}.jsonl")
    check("JSONL 审计文件已生成", os.path.isfile(audit_file) and
          "task_created" in open(audit_file, encoding="utf-8").read())
    store.close()

    print("[9] 端到端（表格×表格，无模型）")
    v1 = os.path.join(os.path.dirname(os.path.dirname(CORE)), "课酬支付信息核对")
    xlsx = os.path.join(v1, "8067课酬支付-吴美贤36290.xlsx")
    if os.path.isfile(xlsx):
        res_xx = service.compare_files([xlsx], [xlsx], record_key=["account"])
        check("xlsx 自比对 32 条全一致", res_xx.summary["total"] == 32 and
              res_xx.summary["ok"] == 32 and res_xx.summary["diff"] == 0,
              str(res_xx.summary))
        check("金额合计 36290 双向对平",
              res_xx.summary["file1_amount_total"] == "36290" and
              res_xx.summary["file2_amount_total"] == "36290")
        ex = service.extract_file(xlsx)
        check("规则抽取 source=rule 且字段映射正确",
              ex.source == "rule" and ex.field_map.get("name") == "收款户名" and
              ex.field_map.get("account") == "收款账号" and
              ex.field_map.get("amount") == "付款金额", str(ex.field_map))
        check("每条记录字段都有 source/confidence",
              all(v.source == "rule" and v.confidence == 1.0
                  for r in ex.records for v in r.fields.values()))
    else:
        print(f"  - 跳过 xlsx 端到端夹具（不存在）：{xlsx}")

    print("[10] Qwen 交叉校验字段语义 + qwen_only 过滤归一 + 复核触发")
    from verifytool.document.review import (
        align_qwen_records, crosscheck_ocr_with_qwen, filter_qwen_records,
        qwen_review_reasons,
    )
    cfg = load_config()

    rec_a = Record(row_no=1, page=1, source="ocr", fields={
        "name": FieldValue(raw="张三", normalized="张三", source="ocr", confidence=0.85),
        "account": FieldValue(raw="6226090100262290", normalized="6226090100262290",
                              source="ocr", confidence=0.95, valid=True),
        "amount": FieldValue(raw="100.00", normalized="100.00", source="ocr",
                             confidence=0.82, valid=True),
    }, raw_cols={"姓名": "张三", "账号": "6226090100262290", "金额": "100.00"})
    st_a = crosscheck_ocr_with_qwen([rec_a], [_qrec("张三", "6226 0901 0026 2290", "100.0")], cfg)
    check("一致 → confidence=max(conf,0.90)、source 保持 ocr、note Qwen 复核一致",
          rec_a.fields["amount"].confidence == 0.90
          and rec_a.fields["account"].confidence == 0.95
          and rec_a.fields["name"].confidence == 0.90
          and rec_a.fields["amount"].source == "ocr"
          and any("Qwen 复核一致" in n for n in rec_a.fields["amount"].notes),
          str(st_a))
    rec_c = _rec("张三", "6226090100262290", "100.00", conf=0.9, source="ocr", page=1)
    rec_c.fields["account"].confidence = 0.95
    rec_c.fields["account"].valid = True
    rec_c.fields["amount"].confidence = 0.82
    rec_c.fields["amount"].valid = True
    st_c = crosscheck_ocr_with_qwen([rec_c], [_qrec("张三", "6226090100262290", "200.00")],
                                    cfg, always=False)
    check("冲突（任何模式）→ 保留本地值、confidence 降 0.60、note 不一致",
          rec_c.fields["amount"].raw == "100.00"
          and rec_c.fields["amount"].source == "ocr"
          and rec_c.fields["amount"].confidence == 0.60
          and any("不一致" in n and "待确认" in n for n in rec_c.fields["amount"].notes)
          and st_c["conflict"] == 1, str(st_c))

    # 冲突降级字段即使两文件值一致也不静默通过（进入待确认）
    rec_eq = _rec("张三", "6226090100262290", "100.00", conf=0.95, source="ocr", page=1)
    rec_eq.fields["account"].valid = True
    rec_eq.fields["amount"].valid = True
    st_eq = crosscheck_ocr_with_qwen([rec_eq], [_qrec("张三", "6226090100262290", "200.00")], cfg)
    res_eq = compare_extractions(
        _ext([rec_eq], "ocr"),
        _ext([_rec("张三", "6226090100262290", "100.00", conf=1.0, source="rule")], "rule"),
        cfg=cfg, record_key=["account"])
    it_eq = res_eq.items[0]
    check("Qwen 冲突降级字段即使两文件值一致也判 pending（不静默通过）",
          st_eq["conflict"] == 1 and it_eq.status == "pending"
          and res_eq.summary["pending"] == 1 and res_eq.summary["ok"] == 0
          and it_eq.diff_fields.get("amount", {}).get("low_confidence") is True
          and "冲突" in it_eq.reason, f"{it_eq.status} {it_eq.reason[:80]}")

    def _fill_case(always):
        rec = Record(row_no=1, page=1, source="ocr", fields={
            "name": FieldValue(raw="张三", normalized="张三", source="ocr", confidence=0.9),
            "account": FieldValue(raw="123", normalized="123", source="ocr",
                                  confidence=0.40, valid=False),
            "amount": FieldValue(raw="", normalized="", source="ocr", confidence=0.0),
        }, raw_cols={"姓名": "张三", "账号": "123", "金额": ""})
        st = crosscheck_ocr_with_qwen(
            [rec], [_qrec("张三", "6226090100262290", "100")], cfg, always=always,
            base_headers=["姓名", "账号", "金额"],
            base_field_map={"name": "姓名", "account": "账号", "amount": "金额"})
        return rec, st

    rec_f1, st_f1 = _fill_case(False)
    check("本地非法/空 + Qwen 合法（非 always）→ 补齐 source=model、0.90、note Qwen 复核补充",
          rec_f1.fields["account"].raw == "6226090100262290"
          and rec_f1.fields["account"].source == "model"
          and rec_f1.fields["account"].confidence == 0.90
          and rec_f1.fields["account"].valid is True
          and any("Qwen 复核补充" in n for n in rec_f1.fields["account"].notes)
          and rec_f1.fields["amount"].source == "model"
          and rec_f1.fields["amount"].confidence == 0.90
          and rec_f1.raw_cols.get("账号") == "6226090100262290", str(st_f1))
    rec_f2, st_f2 = _fill_case(True)
    check("本地非法/空 + Qwen 合法（always 安全模式）→ 补齐 0.60",
          rec_f2.fields["account"].confidence == 0.60
          and rec_f2.fields["amount"].confidence == 0.60
          and rec_f2.fields["account"].source == "model", str(st_f2))

    def _missing_case(always, risky_pages):
        rec = _rec("张三", "6226090100262290", "100", conf=0.95, source="ocr", page=1)
        rec.fields["account"].valid = True
        rec.fields["amount"].valid = True
        st = crosscheck_ocr_with_qwen([rec], [], cfg, always=always,
                                      risky_pages=risky_pages)
        return rec, st

    rec_m1, _ = _missing_case(True, [])
    check("always + Qwen 无对应行 → 全部 ocr 字段降 0.60 + note 无法交叉校验",
          all(rec_m1.fields[f].confidence == 0.60 for f in ("name", "account", "amount"))
          and any("无法交叉校验" in n for n in rec_m1.fields["name"].notes))
    rec_m2, _ = _missing_case(False, [1])
    check("非 always + 风险页无对应行 → 降 0.60",
          all(rec_m2.fields[f].confidence == 0.60 for f in ("name", "account", "amount")))
    rec_m3, _ = _missing_case(False, [2])
    check("非 always + 非风险页无对应行 → 保持原置信",
          all(rec_m3.fields[f].confidence == 0.95 for f in ("name", "account", "amount")))

    base_rows = [Record(row_no=1, page=1, source="ocr", confidence=0.95, fields={
        "name": FieldValue(raw="张三", normalized="张三", source="ocr", confidence=0.95),
        "account": FieldValue(raw="6226090100262290", normalized="6226090100262290",
                              source="ocr", confidence=0.95, valid=True),
        "amount": FieldValue(raw="100", normalized="100", source="ocr",
                             confidence=0.95, valid=True),
    }, raw_cols={"授课师资": "张三", "银行账号": "6226090100262290", "税后金额": "100"})]
    q_rows = [
        _qrec("姓名", "账号", "金额", page=1),
        _qrec("合计", "", "100", page=1),
        _qrec("张三", "6226090100262290", "100", page=1),
        _qrec("李四", "6217000010033455851", "200", page=1),
    ]
    st_q = crosscheck_ocr_with_qwen(
        base_rows, q_rows, cfg, always=True,
        base_headers=["授课师资", "银行账号", "税后金额"],
        base_field_map={"name": "授课师资", "account": "银行账号", "amount": "税后金额"})
    appended = base_rows[1] if len(base_rows) > 1 else None
    check("Qwen-only：表头行/合计行/已配对碰撞丢弃，仅真新增行追加为 0.60",
          len(base_rows) == 2 and st_q["qwen_only"] == 1 and st_q["qwen_only_dropped"] == 2
          and appended is not None and appended.source == "model"
          and appended.fields["name"].confidence == 0.60
          and appended.fields["amount"].confidence == 0.60
          and any("仅 Qwen 识别到（本地 OCR 未识别）" in n
                  for n in appended.fields["name"].notes)
          and appended.raw_cols.get("授课师资") == "李四"
          and appended.raw_cols.get("银行账号") == "6217000010033455851"
          and appended.raw_cols.get("税后金额") == "200", str(st_q))
    base_c = [_rec("张三", "6226090100262290", "100", conf=0.95, source="ocr", page=1)]
    st_dup = crosscheck_ocr_with_qwen(base_c, [
        _qrec("张三", "6226090100262290", "100", page=1),
        _qrec("张三", "6226090100262290", "100", page=1),
    ], cfg)
    check("Qwen 重复行与已配对 OCR 行碰撞 → 不追加",
          st_dup["qwen_only"] == 0 and st_dup["qwen_only_dropped"] >= 1
          and len(base_c) == 1, str(st_dup))
    q_seq = _qrec("赵六", "6217003320055528478", "900", page=1)
    q_seq.fields["seq"] = FieldValue(raw="1", normalized="1", source="model",
                                     confidence=0.90, valid=None)
    q_seq.raw_cols = {"序号": "1", "姓名": "赵六", "账号": "6217003320055528478",
                      "金额": "900"}
    q_seq.meta = {"qwen_field_map": {"seq": "序号", "name": "姓名", "account": "账号",
                                     "amount": "金额"}}
    base_seq = [_rec("张三", "6226090100262290", "100", conf=0.95, source="ocr", page=1)]
    st_seq = crosscheck_ocr_with_qwen(
        base_seq, [q_seq], cfg,
        base_headers=["序号", "姓名", "账号", "金额"],
        base_field_map={"seq": "序号", "name": "姓名", "account": "账号", "amount": "金额"})
    app_seq = base_seq[1] if len(base_seq) > 1 else None
    check("Qwen-only 行的 seq 字段同样降级 0.60 + note，raw_cols 序号归位",
          app_seq is not None and app_seq.fields["seq"].source == "model"
          and app_seq.fields["seq"].confidence == 0.60
          and app_seq.fields["seq"].raw == "1"
          and any("仅 Qwen 识别到" in n for n in app_seq.fields["seq"].notes)
          and app_seq.raw_cols.get("序号") == "1"
          and app_seq.raw_cols.get("姓名") == "赵六", str(st_seq))
    hdr_rows = filter_qwen_records([
        _qrec("小计", "6226090100262290", "100", page=1),
        _qrec("姓名", "账号", "金额", page=1),
        _qrec("张三", "6226090100262290", "100", page=1),
    ], ["姓名", "账号", "金额"], cfg)
    check("filter_qwen_records 丢弃合计行与表头行",
          len(hdr_rows) == 1 and hdr_rows[0].fields["name"].raw == "张三",
          str(len(hdr_rows)))

    # qwen_review_reasons 全分支
    def _ocr_base(records=None, diag=None, source="ocr"):
        return Extraction(path="x", kind="image", headers=["姓名", "账号", "金额"],
                          field_map={"name": "姓名", "account": "账号", "amount": "金额"},
                          records=records if records is not None else [],
                          source=source, diagnostics=diag or {})

    clean_rec = _rec("张三", "6226090100262290", "100", conf=0.95, source="ocr", page=1)
    clean_diag = {"pages": [{"page": 1, "source": "ocr", "rows": 1, "header_fields": 3}],
                  "no_grid_pages": [], "no_header_pages": [], "column_risk_pages": [],
                  "failed_pages": []}
    clean = _ocr_base([clean_rec], clean_diag)
    check("干净本地 OCR 结果默认不触发 Qwen 复核", qwen_review_reasons(clean, cfg) == [])
    text_ext = _ocr_base([_rec(source="text", conf=1.0)],
                         {"pages": [{"page": 1, "source": "text", "rows": 1}]},
                         source="text")
    cfg_always = load_config({"ocr": {"always_crosscheck": True}})
    check("纯文本层 extraction 即使 always 也返回 []",
          qwen_review_reasons(text_ext, cfg_always) == []
          and qwen_review_reasons(text_ext, cfg) == [])
    check("always 且 model.enabled=false 仍返回 always_crosscheck",
          qwen_review_reasons(clean, load_config({
              "model": {"enabled": False}, "ocr": {"always_crosscheck": True}}))
          == ["always_crosscheck"])
    check("非 always 且 model 禁用 → []",
          qwen_review_reasons(clean, load_config({"model": {"enabled": False}})) == [])
    check("非 always 且 auto_fallback=false → []",
          qwen_review_reasons(clean, load_config({"model": {"auto_fallback": False}})) == [])
    low_ext = _ocr_base([
        _rec("张三", "6226090100262290", "100", conf=0.70, source="ocr", page=1),
        _rec("李四", "6217000010033455851", "200", conf=0.95, source="ocr", page=1),
    ])
    check("low_confidence 触发（低置信记录占比 ≥ review_low_ratio）",
          "low_confidence" in qwen_review_reasons(low_ext, cfg))
    r_nr = qwen_review_reasons(_ocr_base([], {"no_grid_pages": [1]}), cfg)
    check("no_records / no_grid 触发", "no_records" in r_nr and "no_grid" in r_nr, str(r_nr))
    check("no_header 触发",
          "no_header" in qwen_review_reasons(_ocr_base([clean_rec], {"no_header_pages": [1]}), cfg))
    check("column_risk 触发",
          "column_risk" in qwen_review_reasons(
              _ocr_base([clean_rec], {"column_risk_pages": [1]}), cfg))
    check("failed_segment 触发",
          "failed_segment" in qwen_review_reasons(
              _ocr_base([clean_rec], {"failed_pages": [1]}), cfg))
    check("风险复核开关可配置（review_on_no_grid=false 不触发 no_grid）",
          "no_grid" not in qwen_review_reasons(
              _ocr_base([clean_rec], {"no_grid_pages": [1]}),
              load_config({"ocr": {"review_on_no_grid": False}})))

    print("[11] 文件1 主体口径：unmatched / 姓名兜底配对 / 文件2 多余行")
    def _rec_r(name, account, amount, row):
        r = _rec(name=name, account=account, amount=amount)
        r.row_no = row
        return r

    f1a = _rec_r("张三", "6226090100262290", "100", 1)
    f1b = _rec_r("李四", "6217000010033455851", "200", 2)
    f1c = _rec_r("王五", "6222020302030187587", "300", 3)
    f2a = _rec_r("张三", "6226090100262290", "100", 1)
    f2c = _rec_r("王五", "6222020302030187588", "300", 2)
    f2e = _rec_r("赵六", "6217003320055528478", "900", 3)
    res_f1 = compare_extractions(_ext([f1a, f1b, f1c]), _ext([f2a, f2c, f2e]),
                                 cfg=cfg, record_key=["account"])
    by_name = {it.file1.fields["name"].raw: it for it in res_f1.items}
    check("items 只对应文件1 记录（3 条，total=3）",
          len(res_f1.items) == 3 and res_f1.summary["total"] == 3, str(res_f1.summary))
    check("文件2 多余记录只计 file2_only=1，不进问题列表",
          res_f1.summary["file2_only"] == 1 and
          all(it.file2 is None or it.file2.fields["name"].raw != "赵六"
              for it in res_f1.items))
    check("记录键未匹配但姓名唯一 → 姓名兜底配对判差异",
          by_name["王五"].status == "diff" and by_name["王五"].pair_method == "name"
          and "按姓名兜底配对" in by_name["王五"].reason,
          f"{by_name['王五'].status} {by_name['王五'].reason}")
    check("姓名兜底也找不到 → unmatched（文件2中未找到）",
          by_name["李四"].status == "unmatched" and by_name["李四"].file2 is None,
          by_name["李四"].status)
    row1a = _rec_r("张三", "6226090100262290", "100", 1)
    row1b = _rec_r("李四", "6217000010033455851", "200", 2)
    row2a = _rec_r("张三", "6226090100262290", "100", 1)
    row2b = _rec_r("李四", "6217000010033455851", "250", 2)
    row2c = _rec_r("王五", "6222020302030187587", "300", 3)
    res_row = compare_extractions(_ext([row1a, row1b]), _ext([row2a, row2b, row2c]),
                                  cfg=cfg, record_key=[])
    check("行号对齐：total=2、file2_only=1、不一致仍为 suspect",
          res_row.summary["total"] == 2 and res_row.summary["file2_only"] == 1
          and any(i.status == "suspect" for i in res_row.items), str(res_row.summary))

    print("[12] 自动字段映射推断（内容 + 同值交集 + 表头回退 + AI 兜底）")
    from verifytool.matching.mapping_infer import infer_mapping
    names = ["张三", "李四", "王五", "赵六"]
    accounts = ["6226090100262290", "6217000010033455851",
                "6222020302030187587", "6217003320055528478"]
    amounts = ["100", "200", "300", "900"]
    _e1 = Extraction(headers=["列甲", "列乙", "列丙", "列丁"], records=[
        Record(row_no=i + 1, raw_cols={"列甲": names[i], "列乙": accounts[i],
                                       "列丙": amounts[i], "列丁": str(i + 1)})
        for i in range(4)])
    _e2 = Extraction(headers=["A", "B", "C"], records=[
        Record(row_no=i + 1, raw_cols={"A": amounts[i], "B": accounts[i], "C": names[i]})
        for i in range(4)])
    inf = infer_mapping(_e1, _e2, cfg=cfg)
    check("改名/换序表：靠内容+同值交集推出三字段",
          inf["file1"] == {"name": "列甲", "account": "列乙", "amount": "列丙"}
          and inf["file2"] == {"name": "C", "account": "B", "amount": "A"},
          f"{inf['file1']} / {inf['file2']}")
    check("自动推断 source=auto 且带证据",
          all(inf["sources"]["file1"][f] == "auto" for f in ("name", "account", "amount"))
          and "相同值" in inf["evidence"]["file1"]["name"],
          str(inf["sources"]["file1"]))
    inf_h = infer_mapping(
        Extraction(headers=["姓名", "账号", "金额"], records=[]),
        Extraction(headers=["收款户名", "收款账号", "付款金额"], records=[]), cfg=cfg)
    check("无数据时回退表头别名（source=header）",
          inf_h["file1"] == {"name": "姓名", "account": "账号", "amount": "金额"}
          and inf_h["file2"] == {"name": "收款户名", "account": "收款账号",
                                 "amount": "付款金额"}
          and inf_h["sources"]["file1"]["name"] == "header",
          f"{inf_h['file1']} / {inf_h['file2']}")

    class _MapGW:
        def complete(self, messages, **kw):
            return {"content": '{"name": "列1", "account": "列2", "amount": null}'}

    inf_ai = infer_mapping(
        Extraction(headers=["列1", "列2"], records=[]),
        Extraction(headers=["列1", "列2"], records=[]),
        cfg=cfg, gateway=_MapGW(), use_ai=True)
    check("歧义槽位 AI 兜底并校验列名",
          inf_ai["used_ai"] and inf_ai["file1"]["name"] == "列1"
          and inf_ai["sources"]["file1"]["name"] == "ai"
          and inf_ai["file1"]["amount"] is None, str(inf_ai["file1"]))

    print("[13] 预识别缓存与 inspect / headers 数据条数")
    tmp2 = tempfile.mkdtemp(prefix="verifytool_csv_")
    csv_path = os.path.join(tmp2, "sample.csv")
    with open(csv_path, "w", encoding="utf-8") as f:
        f.write("姓名,账号,金额\n张三,6226090100262290,100\n李四,6217000010033455851,200\n")
    service.clear_extract_cache()
    info = service.inspect_file(csv_path)
    check("inspect 返回列数与数据条数",
          info["row_count"] == 2 and len(info["columns"]) == 3,
          f"rows={info.get('row_count')} cols={info.get('columns')}")
    hdr = service.extract_headers(csv_path)
    check("headers 返回表格条数",
          hdr.get("row_count") == 2 and hdr["sheets"][0]["row_count"] == 2)
    ex_a = service.extract_file(csv_path)
    ex_a.records[0].fields["name"].raw = "被篡改"
    ex_b = service.extract_file(csv_path)
    check("提取缓存返回副本（外部修改不污染缓存）",
          ex_b.records[0].fields["name"].raw == "张三")
    from verifytool.registry import PARSERS as _PARSERS
    _orig = _PARSERS.get(".csv")
    _calls = {"n": 0}

    def _wrapped_csv(path, cfg=None):
        _calls["n"] += 1
        return _orig(path, cfg)

    _PARSERS.add(".csv", _wrapped_csv)
    try:
        service.clear_extract_cache()
        service.extract_file(csv_path)
        service.extract_file(csv_path)
    finally:
        _PARSERS.add(".csv", _orig)
    check("同文件第二次提取命中缓存不重复解析", _calls["n"] == 1, str(_calls))

    print("[14] 表格内容解析：JSON / HTML(colspan,rowspan) / Markdown")
    from verifytool.document.table_parse import parse_table_payload
    t_json = parse_table_payload(json.dumps({
        "headers": ["姓名", "账号", "金额"],
        "rows": [["张三", "6226", "100"]],
    }, ensure_ascii=False))
    check("JSON 数组行解析", t_json["format"] == "json" and
          t_json["headers"] == ["姓名", "账号", "金额"] and
          t_json["rows"] == [["张三", "6226", "100"]], str(t_json))
    html_src = (
        "<table><tr><th colspan='2'>户名</th><th>金额</th></tr>"
        "<tr><td rowspan='2'>张三</td><td>6226</td><td>100</td></tr>"
        "<tr><td>6227</td><td>200</td></tr></table>")
    t_html = parse_table_payload(html_src)
    check("HTML 表格 colspan/rowspan 展开",
          t_html["format"] == "html" and t_html["headers"] == ["户名", "", "金额"]
          and len(t_html["rows"]) == 2 and t_html["rows"][1] == ["", "6227", "200"],
          str(t_html))
    md_src = "| 姓名 | 账号 | 金额 |\n| --- | --- | --- |\n| 张三 | 6226 | 100 |\n| 李四 | 6227 | 200 |\n"
    t_md = parse_table_payload(md_src)
    check("Markdown 管道表解析",
          t_md["format"] == "markdown" and t_md["headers"] == ["姓名", "账号", "金额"]
          and len(t_md["rows"]) == 2 and t_md["rows"][1][0] == "李四", str(t_md))

    print("[15] 本地 OCR 页编号统一 / 独立诊断 / 风险标记 / 复核单元映射")
    from verifytool.ocr import extract as ox
    from verifytool.document.review import render_review_units
    orig_crop = ox.ocr_crop_scored
    orig_getcrop = ox.get_crop_engine
    try:
        crop_vals = {"v": [("张三", 0.92), ("张二", 0.81)]}

        def _fake_crop_seq(engine, img, x0, x1, y0, y1, scale=1):
            return crop_vals["v"][0 if scale == 2 else 1]

        ox.ocr_crop_scored = _fake_crop_seq
        t1, sc1, amb1 = ox._refine_cell_scored(
            None, None, 0, 100, (0, 40), "张三丰", 0.7, "name", cfg)
        crop_vals["v"] = [("张三", 0.92), ("张三", 0.88)]
        t2, sc2, amb2 = ox._refine_cell_scored(
            None, None, 0, 100, (0, 40), "张三", 0.7, "name", cfg)
        check("_refine_cell_scored 歧义标记（三候选互不相同=True / 一致=False）",
              amb1 is True and t1 == "张三" and sc1 == 0.92
              and amb2 is False and t2 == "张三" and sc2 == 0.92,
              f"{t1},{sc1},{amb1} / {t2},{sc2},{amb2}")
    finally:
        ox.ocr_crop_scored = orig_crop
        ox.get_crop_engine = orig_getcrop

    try:
        def _fake_crop_cols(engine, img, x0, x1, y0, y1, scale=1):
            cx = (x0 + x1) / 2
            if cx < 100:
                return ("张三", 0.92) if scale == 2 else ("张二", 0.80)
            if cx < 200:
                return ("6226090100262290", 0.95)
            return ("abc", 0.90)

        ox.get_crop_engine = lambda: None
        ox.ocr_crop_scored = _fake_crop_cols
        bands = [(0, 40), (40, 80)]
        intervals = [(0, 100), (100, 200), (200, 300)]
        columns = [{"idx": 0, "interval": (0, 100), "header": "姓名"},
                   {"idx": 1, "interval": (100, 200), "header": "账号"},
                   {"idx": 2, "interval": (200, 300), "header": "金额"}]
        field_col = {"name": 0, "account": 1, "amount": 2}
        items = [
            {"x0": 5, "x1": 60, "y0": 5, "y1": 30, "cx": 32, "cy": 18,
             "text": "张三丰", "score": 0.70},
            {"x0": 110, "x1": 190, "y0": 5, "y1": 30, "cx": 150, "cy": 18,
             "text": "6226090100262290", "score": 0.95},
            {"x0": 210, "x1": 260, "y0": 5, "y1": 30, "cx": 235, "cy": 18,
             "text": "abc", "score": 0.90},
            {"x0": 40, "x1": 260, "y0": 8, "y1": 28, "cx": 150, "cy": 22,
             "text": "", "score": 0.50},
        ]
        diag_sr = ox._new_scan_diag()
        rows_sr, _total_sr, _cols_sr, _fcol_sr = ox._scan_rows(
            1, 1, None, bands, intervals, columns, field_col, items, 0, cfg, diag_sr)
        check("_scan_rows 统计 rows/invalid_fields/ambiguous_cells/cross_column_items",
              diag_sr["rows"] == 1 and diag_sr["invalid_fields"] == 1
              and diag_sr["ambiguous_cells"] == 1 and diag_sr["cross_column_items"] == 1
              and rows_sr[0].fields["amount"].valid is False
              and rows_sr[0].meta.get("seg") == 1,
              str({k: diag_sr[k] for k in ("rows", "invalid_fields",
                                           "ambiguous_cells", "cross_column_items")}))
    finally:
        ox.get_crop_engine = orig_getcrop
        ox.ocr_crop_scored = orig_crop

    # 混合 PDF：文本页 page=1 + 扫描页 page=2（页内 2 段）→ 页编号统一、diag 不重复累计
    import pymupdf
    tmp_pdf = tempfile.mkdtemp(prefix="verifytool_pdf_")
    mixed_pdf = os.path.join(tmp_pdf, "mixed.pdf")
    d_pdf = pymupdf.open()
    p1 = d_pdf.new_page(width=300, height=400)
    p1.insert_text((20, 40), "Mixed PDF page one text layer content " * 3)
    d_pdf.new_page(width=300, height=400)
    d_pdf.save(mixed_pdf)
    d_pdf.close()
    text_pdf = os.path.join(tmp_pdf, "text_only.pdf")
    d_txt = pymupdf.open()
    pt = d_txt.new_page(width=300, height=400)
    pt.insert_text((20, 40), "Text only PDF page content " * 3)
    d_txt.save(text_pdf)
    d_txt.close()

    saved_ox = (ox.render_page, ox.split_long_image, ox._extract_text_page,
                ox._extract_scan_image, ox.imread_unicode)
    mode = {"image": False}

    def _fake_render(page, dpi=300):
        return np.zeros((80, 100, 3), dtype=np.uint8)

    def _fake_split(img, cfg=None):
        return [
            {"img": np.zeros((40, 100, 3), dtype=np.uint8), "y0": 0, "y1": 40,
             "blank_cut": True},
            {"img": np.zeros((40, 100, 3), dtype=np.uint8), "y0": 40, "y1": 80,
             "blank_cut": True},
        ]

    _cols3 = [{"idx": 0, "interval": (0, 100), "header": "姓名"},
              {"idx": 1, "interval": (100, 200), "header": "账号"},
              {"idx": 2, "interval": (200, 300), "header": "金额"}]
    _fcol3 = {"name": 0, "account": 1, "amount": 2}

    def _fake_text_page(pno, plumber_page, cfg, prior=None, diag=None):
        if diag is not None:
            diag["rows"] = 1
        rec = Record(row_no=0, page=pno + 1, source="text", confidence=1.0, fields={
            "name": FieldValue(raw="文本人", normalized="文本人", source="text",
                               confidence=1.0),
            "account": FieldValue(raw="6226090100262290", normalized="6226090100262290",
                                  source="text", confidence=1.0, valid=True),
            "amount": FieldValue(raw="100", normalized="100", source="text",
                                 confidence=1.0, valid=True),
        }, raw_cols={"姓名": "文本人", "账号": "6226090100262290", "金额": "100"},
            meta={"y": 0})
        return [rec], None, list(_cols3), dict(_fcol3)

    def _fake_scan(img, page, cfg, prior=None, diag=None, progress=None, seg=1):
        second = (seg >= 2) or (mode["image"] and page == 2)
        if diag is not None:
            diag["rows"] = diag.get("rows", 0) + 1
            if second:
                diag["used_prior_columns"] = True
                diag["dropped_rows"] = diag.get("dropped_rows", 0) + 1
            else:
                diag["header_fields"] = 3
        name = "扫描乙" if second else "扫描甲"
        amt = "102" if second else "101"
        rec = Record(row_no=0, page=page, source="ocr", confidence=0.96, fields={
            "name": FieldValue(raw=name, normalized=name, source="ocr", confidence=0.96),
            "account": FieldValue(raw="6226090100262290", normalized="6226090100262290",
                                  source="ocr", confidence=0.96, valid=True),
            "amount": FieldValue(raw=amt, normalized=amt, source="ocr",
                                 confidence=0.96, valid=True),
        }, raw_cols={"姓名": name, "账号": "6226090100262290", "金额": amt},
            meta={"y": 0, "seg": seg})
        return [rec], None, list(_cols3), dict(_fcol3)

    try:
        ox.render_page = _fake_render
        ox.split_long_image = _fake_split
        ox._extract_text_page = _fake_text_page
        ox._extract_scan_image = _fake_scan
        mode["image"] = False
        ext_mix = ox.extract_pdf(mixed_pdf, dpi=300, cfg=cfg)
        recs_mix = ext_mix.records
        pg = ext_mix.diagnostics["pages"]
        p2 = next((d for d in pg if d["page"] == 2), {})
        check("混合 PDF：文本页 page=1、扫描页 page=2（两段同页不冲突）",
              len(recs_mix) == 3
              and recs_mix[0].page == 1 and recs_mix[0].source == "text"
              and recs_mix[1].page == 2 and recs_mix[2].page == 2
              and recs_mix[1].meta.get("seg") == 1 and recs_mix[2].meta.get("seg") == 2
              and recs_mix[2].meta.get("y") == 40,
              str([(r.page, r.source, r.meta.get("seg"), r.meta.get("y")) for r in recs_mix]))
        check("多段页 diag 按页合并（rows=2 不重复累计、dropped 求和、segments 保留）",
              len(pg) == 2 and p2.get("source") == "ocr"
              and p2.get("rows") == 2 and p2.get("dropped_rows") == 1
              and len(p2.get("segments") or []) == 2
              and p2["segments"][1]["seg"] == 2
              and p2["segments"][0]["y0"] == 0 and p2["segments"][0]["y1"] == 40
              and ext_mix.diagnostics["no_header_pages"] == []
              and ext_mix.diagnostics["failed_pages"] == []
              and ext_mix.source == "ocr" and ext_mix.pages == 2,
              str({k: p2.get(k) for k in ("rows", "dropped_rows", "segments",
                                           "used_prior_columns", "header_fields")}))
        check("文本层页显式 source=text 且不计算风险键；units 含文本页与扫描段",
              pg[0].get("source") == "text"
              and "header_fields" not in pg[0] and "no_grid" not in pg[0]
              and ext_mix.diagnostics["units"] == [
                  {"page": 1, "seg": 1, "y0": None, "y1": None, "source": "text"},
                  {"page": 2, "seg": 1, "y0": 0, "y1": 40, "source": "ocr"},
                  {"page": 2, "seg": 2, "y0": 40, "y1": 80, "source": "ocr"}],
              str(ext_mix.diagnostics["units"]))

        # 纯文本层 PDF → source=text
        ext_txt = ox.extract_pdf(text_pdf, dpi=300, cfg=cfg)
        check("纯文本层 PDF → source=text 且无风险页",
              ext_txt.source == "text" and ext_txt.records[0].page == 1
              and ext_txt.diagnostics["no_grid_pages"] == []
              and ext_txt.diagnostics["no_header_pages"] == []
              and ext_txt.diagnostics["column_risk_pages"] == []
              and ext_txt.diagnostics.get("risk_flags") == {},
              str(ext_txt.diagnostics.get("risk_flags")))

        # 独立图片多段：page=段序号（1 起），每段一条 page diag / unit
        img_path = os.path.join(tmp_pdf, "tall.png")
        Image.new("RGB", (100, 80), "white").save(img_path)
        ox.imread_unicode = lambda p: np.zeros((80, 100, 3), dtype=np.uint8)
        ox.split_long_image = _fake_split
        mode["image"] = True
        ext_img = ox.extract_pdf(img_path, dpi=300, cfg=cfg)
        check("图片多段：page=段序号、meta.seg=1、每段一条 pages/units 记录",
              ext_img.pages == 2 and ext_img.source == "ocr"
              and [r.page for r in ext_img.records] == [1, 2]
              and all(r.meta.get("seg") == 1 for r in ext_img.records)
              and ext_img.records[1].meta.get("y") == 40
              and len(ext_img.diagnostics["pages"]) == 2
              and ext_img.diagnostics["units"] == [
                  {"page": 1, "seg": 1, "y0": 0, "y1": 40, "source": "ocr"},
                  {"page": 2, "seg": 1, "y0": 40, "y1": 80, "source": "ocr"}]
              and ext_img.diagnostics["no_header_pages"] == [],
              str([(r.page, r.meta) for r in ext_img.records]))

        # 扫描段失败：记录 errors + failed_pages，其余段继续
        def _fake_scan_fail(img, page, cfg, prior=None, diag=None, progress=None, seg=1):
            if page == 2:
                raise ValueError("模拟第2段识别失败")
            return _fake_scan(img, page, cfg, prior=prior, diag=diag,
                              progress=progress, seg=seg)

        ox._extract_scan_image = _fake_scan_fail
        ext_fail = ox.extract_pdf(img_path, dpi=300, cfg=cfg)
        check("扫描段失败：errors/failed_pages 记录且其余段继续",
              ext_fail.diagnostics["failed_pages"] == [2]
              and bool(ext_fail.diagnostics["errors"])
              and len(ext_fail.records) == 1 and ext_fail.records[0].page == 1
              and len(ext_fail.diagnostics["pages"]) == 2
              and ext_fail.diagnostics["pages"][1]["rows"] == 0,
              str(ext_fail.diagnostics.get("errors")))
        ox._extract_scan_image = _fake_scan

        # 零行扫描段（terminated）同样进入 failed_pages/errors 与风险标记（不再静默丢页）
        def _fake_scan_zero(img, page, cfg, prior=None, diag=None, progress=None, seg=1):
            if page == 2:
                if diag is not None:
                    diag["terminated"] = "本页未分出任何行（无表格线且行聚类失败）"
                return [], None, [], None
            return _fake_scan(img, page, cfg, prior=prior, diag=diag,
                              progress=progress, seg=seg)

        ox._extract_scan_image = _fake_scan_zero
        ext_zero = ox.extract_pdf(img_path, dpi=300, cfg=cfg)
        from verifytool.matching.sanity import check_all as _sanity_check_all
        sanity_zero = _sanity_check_all(extract_diags1=[ext_zero.diagnostics])
        check("零行扫描段记入 failed_pages/errors 并带 failed 风险标记与自检告警",
              ext_zero.diagnostics["failed_pages"] == [2]
              and any("未分出任何行" in e for e in ext_zero.diagnostics["errors"])
              and "failed" in (ext_zero.diagnostics.get("risk_flags") or {}).get(2, [])
              and ext_zero.diagnostics["pages"][1].get("terminated")
              and any(lv == "warn" and "识别失败" in tx for lv, tx in sanity_zero),
              str(ext_zero.diagnostics.get("risk_flags")))
        ox._extract_scan_image = _fake_scan

        # 混合 PDF：文本页存活 + 扫描页失败 → 仍触发 failed_segment 复核并可经 Qwen 补齐
        def _fake_scan_raise(img, page, cfg, prior=None, diag=None, progress=None, seg=1):
            raise ValueError("模拟扫描页解析失败")

        ox._extract_scan_image = _fake_scan_raise
        ext_mix_fail = ox.extract_pdf(mixed_pdf, dpi=300, cfg=cfg)
        reasons_mf = qwen_review_reasons(ext_mix_fail, cfg)
        check("混合 PDF 文本页存活+扫描页失败仍触发 failed_segment 复核",
              ext_mix_fail.source == "text"
              and ext_mix_fail.diagnostics["failed_pages"] == [2]
              and "failed_segment" in reasons_mf
              and any(u.get("source") == "ocr" and u.get("page") == 2
                      for u in ext_mix_fail.diagnostics["units"]),
              str(reasons_mf))
        import verifytool.document.review as rv_mod
        orig_render_ru = rv_mod.render_review_units

        class _GWRecover:
            def complete(self, messages, **kw):
                return {"content": json.dumps({
                    "headers": ["姓名", "账号", "金额"],
                    "rows": [["扫描人", "6217000010033455851", "300"]],
                }, ensure_ascii=False),
                    "finish_reason": "stop", "usage": {}, "model": "Qwen-Fake",
                    "elapsed": 0.01}

        rv_mod.render_review_units = lambda *a, **k: [
            {"img": Image.new("RGB", (200, 100), "white"), "page": 2, "seg": 1,
             "y0": 0, "y1": 100}]
        try:
            rev_mf = rv_mod.review_extraction(ext_mix_fail, mixed_pdf, cfg, _GWRecover(),
                                              reasons=reasons_mf)
        finally:
            rv_mod.render_review_units = orig_render_ru
        check("混合 PDF 扫描页失败经 Qwen 复核补齐为 Qwen-only 0.60 行并重排 row_no",
              len(rev_mf.records) == 2
              and rev_mf.records[0].row_no == 1 and rev_mf.records[0].source == "text"
              and rev_mf.records[1].fields["name"].raw == "扫描人"
              and rev_mf.records[1].source == "model"
              and rev_mf.records[1].fields["name"].confidence == 0.60
              and rev_mf.records[1].row_no == 2
              and any("仅 Qwen 识别到" in n for n in rev_mf.records[1].fields["name"].notes)
              and rev_mf.diagnostics.get("qwen_review", {}).get("available") is True,
              str([(r.row_no, r.fields["name"].raw, r.source) for r in rev_mf.records]))
        ox._extract_scan_image = _fake_scan

        from verifytool.document.review import _norm_y_overlap
        check("复核单元 y 映射两侧各自按自身高度归一（缩放尺寸不一致仍可对齐）",
              _norm_y_overlap(50, 100, 200, 400, 100, 400) == 0.5
              and _norm_y_overlap(0, 50, 0, 200, 100, 400) == 0.5
              and _norm_y_overlap(50, 100, 0, 200, 100, 400) == 0.0,
              str(_norm_y_overlap(50, 100, 200, 400, 100, 400)))

        # render_review_units：图片按 y 映射到 OCR page/seg；PDF 跳过文本页
        map_img = os.path.join(tmp_pdf, "map.png")
        Image.new("RGB", (400, 200), "white").save(map_img)
        ru_img = render_review_units(
            map_img, 300, cfg,
            ocr_units=[{"page": 5, "seg": 2, "y0": 0, "y1": 200, "source": "ocr"}])
        check("render_review_units 图片单元按 y 重叠映射到 OCR page/seg",
              len(ru_img) == 1 and ru_img[0]["page"] == 5 and ru_img[0]["seg"] == 2,
              str([(u["page"], u["seg"], u["y0"], u["y1"]) for u in ru_img]))
        ru_pdf = render_review_units(
            mixed_pdf, 72, cfg,
            ocr_units=[{"page": 2, "seg": 1, "y0": 0, "y1": 400, "source": "ocr"},
                       {"page": 1, "seg": 1, "y0": None, "y1": None, "source": "text"}])
        check("render_review_units PDF 跳过文本页并映射扫描页 OCR 单元",
              len(ru_pdf) >= 1 and all(u["page"] == 2 and u["seg"] == 1 for u in ru_pdf),
              str([(u["page"], u["seg"], u["y0"], u["y1"]) for u in ru_pdf]))
    finally:
        (ox.render_page, ox.split_long_image, ox._extract_text_page,
         ox._extract_scan_image, ox.imread_unicode) = saved_ox

    print("[16] 单 Qwen HTTP 网关（agent_model、max_tokens、SSE）")
    from verifytool.model.http_gateway import HttpGateway
    state = {"bodies": [], "sse": False}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n).decode("utf-8"))
            state["bodies"].append(body)
            if state["sse"]:
                chunks = [
                    {"model": body["model"], "choices": [{"delta": {"content": "你"}}]},
                    {"model": body["model"], "choices": [{"delta": {"content": "好"},
                                                          "finish_reason": "stop"}],
                     "usage": {"total_tokens": 7}},
                ]
                payload = "".join("data: " + json.dumps(c, ensure_ascii=False) + "\n\n"
                                  for c in chunks) + "data: [DONE]\n\n"
                data = payload.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            data = json.dumps({
                "model": body["model"],
                "choices": [{"message": {"content": "ok:" + body["model"]},
                             "finish_reason": "stop"}],
                "usage": {"total_tokens": 5},
            }, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        gw = HttpGateway(base_url=f"http://127.0.0.1:{port}/v1/chat/completions",
                         api_key="unit-test-key", agent_model="Qwen-Test",
                         timeout=10, max_retries=1, max_tokens=64)
        msgs = [{"role": "user", "content": "hi"}]
        r_ag = gw.complete(msgs, target="agent", max_tokens=128)
        check("target=agent 使用 agent_model 且 payload 只有 max_tokens",
              r_ag["content"] == "ok:Qwen-Test"
              and state["bodies"][-1].get("model") == "Qwen-Test"
              and state["bodies"][-1].get("max_tokens") == 128
              and "max_completion_tokens" not in state["bodies"][-1],
              str(list(state["bodies"][-1].keys())))
        r_old = gw.complete(msgs, target="legacy-target", max_tokens=99)
        check("任意 target 兼容 → 仍用 agent_model + max_tokens",
              r_old["content"] == "ok:Qwen-Test" and r_old.get("target") == "agent"
              and state["bodies"][-1].get("model") == "Qwen-Test"
              and state["bodies"][-1].get("max_tokens") == 99
              and "max_completion_tokens" not in state["bodies"][-1],
              str(state["bodies"][-1].get("model")))
        state["sse"] = True
        r_sse = gw.complete(msgs, target="agent", max_tokens=128)
        check("SSE 流式响应汇总 content/finish_reason/usage",
              r_sse["content"] == "你好" and r_sse["finish_reason"] == "stop"
              and r_sse["usage"].get("total_tokens") == 7
              and r_sse["model"] == "Qwen-Test", str(r_sse))
    finally:
        srv.shutdown()
        srv.server_close()

    print("[17] 本地 OCR + Qwen 复核/兜底流水线（假 OCR 抽取器 + 假 Qwen 网关）")
    from verifytool.extractors import model_extractor as me
    from verifytool.document.review import read_qwen_units

    class FakeQwenGW:
        def __init__(self, rows_json, fail=False):
            self.rows_json = rows_json
            self.fail = fail
            self.calls = []

        def complete(self, messages, **kw):
            self.calls.append((messages, kw))
            if self.fail:
                raise RuntimeError("connection refused")
            return {"content": self.rows_json, "finish_reason": "stop",
                    "usage": {"total_tokens": 30}, "model": "Qwen-Fake",
                    "elapsed": 0.01}

    class SeqGW:
        def __init__(self, outputs):
            self.outputs = list(outputs)
            self.calls = []

        def complete(self, messages, **kw):
            self.calls.append((messages, kw))
            out = self.outputs[min(len(self.calls) - 1, len(self.outputs) - 1)]
            if isinstance(out, Exception):
                raise out
            return {"content": out, "finish_reason": "stop",
                    "usage": {"total_tokens": 10}, "model": "Qwen-Seq",
                    "elapsed": 0.01}

    def _qjson(rows, headers=("姓名", "账号", "金额")):
        return json.dumps({"headers": list(headers), "rows": rows}, ensure_ascii=False)

    # read_qwen_units：split 重试 + 跨段重叠去重 + 首段不带表头提示
    img_big = Image.new("RGB", (400, 400), "white")
    gw_split = SeqGW([
        RuntimeError("first attempt failed"),
        _qjson([["张三", "6226090100262290", "100"]]),
        _qjson([["李四", "6217000010033455851", "200"]]),
    ])
    qres_split = read_qwen_units(
        gw_split, [{"img": img_big, "page": 1, "seg": 1, "y0": 0, "y1": 400}],
        None, cfg)
    check("read_qwen_units 失败对半重试并合并（首段 headers_hint=None）",
          len(qres_split["records"]) == 2 and qres_split["units_ok"] == 1
          and qres_split["units_error"] == 0 and len(gw_split.calls) == 3
          and all("本段可能没有表头行" not in json.dumps(m, ensure_ascii=False)
                  for m, _kw in [gw_split.calls[0]]),
          f"records={len(qres_split['records'])} calls={len(gw_split.calls)}")
    img_u = Image.new("RGB", (400, 200), "white")
    gw_dedup = SeqGW([
        _qjson([["张三", "6226090100262290", "100"],
                ["李四", "6217000010033455851", "200"]]),
        _qjson([["李四", "6217000010033455852", "200"],
                ["王五", "6222020302030187587", "300"]]),
    ])
    qres_dedup = read_qwen_units(
        gw_dedup,
        [{"img": img_u, "page": 1, "seg": 1, "y0": 0, "y1": 200},
         {"img": img_u, "page": 2, "seg": 1, "y0": 0, "y1": 200}],
        ["姓名", "账号", "金额"], cfg)
    names_dedup = [r.fields["name"].raw for r in qres_dedup["records"]]
    check("read_qwen_units 跨段重叠去重（姓名+金额一致丢弃重复行）",
          names_dedup == ["张三", "李四", "王五"]
          and qres_dedup["records"][2].meta.get("qwen_unit") == {"page": 2, "seg": 1}
          and "qwen_field_map" in (qres_dedup["records"][2].meta or {}),
          str(names_dedup))

    # 假 OCR 抽取器 + 假 Qwen 网关流水线
    tmp4 = tempfile.mkdtemp(prefix="verifytool_ocrpipe_")
    fake_img = os.path.join(tmp4, "scan.png")
    Image.new("RGB", (400, 200), "white").save(fake_img)
    bad_img = os.path.join(tmp4, "bad.png")
    Image.new("RGB", (400, 200), "white").save(bad_img)
    risky_img = os.path.join(tmp4, "risky.png")
    Image.new("RGB", (400, 200), "white").save(risky_img)
    calls = {"ocr": 0}

    def _base_extraction(path, recs, diag_extra, pages, units):
        return Extraction(
            path=str(path), kind="image", headers=["姓名", "账号", "金额"],
            field_map={"name": "姓名", "account": "账号", "amount": "金额"},
            records=recs, pages=len(units), source="ocr",
            confidence=sum(r.confidence for r in recs) / max(1, len(recs)),
            diagnostics={
                "pages": pages, "units": units, "empty_pages": [],
                "dropped_rows": 0, "non_person_rows": 0, "skipped_after_total": 0,
                "no_grid_pages": [], "no_header_pages": [], "column_risk_pages": [],
                "failed_pages": [], "errors": [], "risk_flags": {}, "skew_deg": {},
                **diag_extra,
            })

    def _fake_ocr_extract(path, cfg=None, dpi=300, progress=None):
        calls["ocr"] += 1
        rec = Record(row_no=1, page=1, source="ocr", confidence=0.86, fields={
            "name": FieldValue(raw="张三", normalized="张三", source="ocr", confidence=0.92),
            "account": FieldValue(raw="6226090100262290", normalized="6226090100262290",
                                  source="ocr", confidence=0.95, valid=True),
            "amount": FieldValue(raw="100.00", normalized="100.00", source="ocr",
                                 confidence=0.71, valid=True),
        }, raw_cols={"姓名": "张三", "账号": "6226090100262290", "金额": "100.00"},
            meta={"y": 0, "seg": 1})
        return _base_extraction(
            path, [rec], {},
            [{"page": 1, "source": "ocr", "rows": 1, "no_grid": False,
              "header_fields": 3}],
            [{"page": 1, "seg": 1, "y0": 0, "y1": 200, "source": "ocr"}])

    def _fake_ocr_risky(path, cfg=None, dpi=300, progress=None):
        recs = []
        for i, (nm, acc, amt) in enumerate([
                ("好页", "6217000010033455851", "200"),
                ("险页", "6222020302030187587", "300")], start=1):
            recs.append(Record(row_no=i, page=i, source="ocr", confidence=0.95, fields={
                "name": FieldValue(raw=nm, normalized=nm, source="ocr", confidence=0.95),
                "account": FieldValue(raw=acc, normalized=acc, source="ocr",
                                      confidence=0.95, valid=True),
                "amount": FieldValue(raw=amt, normalized=amt, source="ocr",
                                     confidence=0.95, valid=True),
            }, raw_cols={"姓名": nm, "账号": acc, "金额": amt}, meta={"y": 0}))
        return _base_extraction(
            path, recs, {"no_grid_pages": [2]},
            [{"page": 1, "source": "ocr", "rows": 1, "no_grid": False, "header_fields": 3},
             {"page": 2, "source": "ocr", "rows": 1, "no_grid": True, "header_fields": 3}],
            [{"page": 1, "seg": 1, "y0": 0, "y1": 200, "source": "ocr"},
             {"page": 2, "seg": 1, "y0": 0, "y1": 200, "source": "ocr"}])

    def _failing_ocr(path, cfg=None, dpi=300, progress=None):
        raise ValueError("第 1 页未识别到表头行（模拟本地 OCR 失败）")

    orig_ocr_ext = EXTRACTORS.get("ocr")
    EXTRACTORS.add("ocr", _fake_ocr_extract)
    try:
        service.clear_extract_cache()
        prog_msgs = []
        gw_ok = FakeQwenGW(_qjson([["张三", "6226090100262290", "100.00"]]))
        ext_rev = service.extract_file_with_ai(fake_img, cfg=cfg, gateway=gw_ok,
                                               progress=prog_msgs.append)
        check("低置信触发 Qwen 复核，交叉校验一致 → 0.90",
              ext_rev.records[0].fields["amount"].confidence == 0.90
              and ext_rev.records[0].fields["account"].source == "ocr"
              and ext_rev.diagnostics.get("qwen_review", {}).get("available") is True
              and ext_rev.diagnostics["qwen_review"]["reasons"] == ["low_confidence"]
              and len(gw_ok.calls) >= 1,
              str(ext_rev.diagnostics.get("qwen_review", {}).get("reasons")))
        check("Qwen 复核进度按段回报且调用 target=agent（首段无表头提示）",
              any("正在 Qwen 复核（按段结构化重读）" in m for m in prog_msgs)
              and all(kw.get("target") == "agent" for _m, kw in gw_ok.calls)
              and all("本段可能没有表头行" not in json.dumps(m, ensure_ascii=False)
                      for m, _kw in gw_ok.calls),
              str(prog_msgs[:3]))
        ext_cached = service.extract_file(fake_img, cfg=cfg)
        check("缓存只存本地 OCR 基础结果（复核不入缓存、不重复 OCR）",
              calls["ocr"] == 1 and ext_cached.records[0].fields["amount"].confidence == 0.71)
        ext_cached.records[0].fields["name"].raw = "被篡改"
        ext_again = service.extract_file(fake_img, cfg=cfg)
        check("流水线缓存返回深拷贝", ext_again.records[0].fields["name"].raw == "张三")
        ext_again.diagnostics["units"][0]["y0"] = 9999
        ext_again.records[0].raw_cols["姓名"] = "被篡改"
        ext_deep = service.extract_file(fake_img, cfg=cfg)
        check("缓存深拷贝覆盖 diagnostics/raw_cols 嵌套结构（不共享 nested 对象）",
              ext_deep.diagnostics["units"][0]["y0"] == 0
              and ext_deep.records[0].raw_cols["姓名"] == "张三")

        # 安全模式在所有入口生效：inspect / RPC extract / extract_headers
        gw_insp = FakeQwenGW(_qjson([["张三", "6226090100262290", "100.00"]]))
        insp_always = service.inspect_file(fake_img, cfg=cfg_always, gateway=gw_insp)
        check("inspect 在 always_crosscheck 下触发 Qwen 复核（不绕过安全模式）",
              insp_always.get("row_count") == 1 and len(gw_insp.calls) >= 1,
              f"row_count={insp_always.get('row_count')} calls={len(gw_insp.calls)}")
        from verifytool.rpc.server import RpcServer
        gw_rpc = FakeQwenGW(_qjson([["张三", "6226090100262290", "100.00"]]))
        rpc = RpcServer(cfg=cfg_always, gateway=gw_rpc)
        rpc_res = rpc.handle("extract", {"path": fake_img, "use_ai": False})
        check("RPC extract 在 always_crosscheck 下不绕过 Qwen 复核",
              (rpc_res.get("diagnostics") or {}).get("qwen_review", {}).get("available") is True
              and len(gw_rpc.calls) >= 1,
              str((rpc_res.get("diagnostics") or {}).get("qwen_review", {}).get("reasons")))
        orig_eph = ox.extract_pdf_headers
        ox.extract_pdf_headers = lambda path, dpi=300, cfg=None, progress=None: {
            "columns": ["列1", "列2", "列3"],
            "field_col": {"name": "列1", "account": "列2", "amount": "列3"}}
        gw_hdr = FakeQwenGW(_qjson([["张三", "6226090100262290", "100"]]))
        try:
            hdr_always = service.extract_headers(fake_img, cfg=cfg_always, gateway=gw_hdr)
        finally:
            ox.extract_pdf_headers = orig_eph
        check("extract_headers 在 always_crosscheck 下调用 Qwen 首段 headers",
              hdr_always.get("columns") == ["姓名", "账号", "金额"]
              and len(gw_hdr.calls) >= 1, str(hdr_always.get("columns")))

        gw_conflict = FakeQwenGW(_qjson([["张三", "6226090100262290", "200.00"]]))
        ext_conf = service.extract_file_with_ai(fake_img, cfg=cfg_always, gateway=gw_conflict)
        check("always 安全模式冲突 → 保留本地值、字段降 0.60 待确认",
              ext_conf.records[0].fields["amount"].raw == "100.00"
              and ext_conf.records[0].fields["amount"].confidence == 0.60
              and ext_conf.records[0].fields["name"].confidence == 0.92
              and any("不一致" in n for n in ext_conf.records[0].fields["amount"].notes),
              str(ext_conf.records[0].fields["amount"].confidence))
        check("缓存指纹不含 ocr 段（切换 always_crosscheck 仍命中同一基础 OCR 缓存）",
              calls["ocr"] == 1, str(calls))

        ext_nogw = service.extract_file_with_ai(fake_img, cfg=cfg_always, gateway=None)
        check("always 且 gateway=None → 不静默放行，全部 ocr 字段降 0.60 + diag error",
              all(ext_nogw.records[0].fields[f].confidence == 0.60
                  for f in ("name", "account", "amount"))
              and any("Qwen 交叉校验不可用" in n
                      for n in ext_nogw.records[0].fields["name"].notes)
              and "未配置模型网关" in (ext_nogw.diagnostics.get("qwen_review", {}).get("error") or "")
              and ext_nogw.diagnostics["qwen_review"]["reasons"] == ["always_crosscheck"],
              str(ext_nogw.diagnostics.get("qwen_review")))

        cfg_dis_always = load_config({"model": {"enabled": False},
                                      "ocr": {"always_crosscheck": True}})
        gw_unused = FakeQwenGW("{}")
        ext_dis = service.extract_file_with_ai(fake_img, cfg=cfg_dis_always,
                                               gateway=gw_unused)
        check("always 且 model 禁用 → 降 0.60 且不调用 Qwen",
              all(ext_dis.records[0].fields[f].confidence == 0.60
                  for f in ("name", "account", "amount"))
              and any("模型已禁用" in n for n in ext_dis.records[0].fields["name"].notes)
              and len(gw_unused.calls) == 0)

        gw_fail = FakeQwenGW("", fail=True)
        ext_fail_always = service.extract_file_with_ai(fake_img, cfg=cfg_always,
                                                       gateway=gw_fail)
        check("always 且 Qwen 全部失败 → 降 0.60 + error diag",
              all(ext_fail_always.records[0].fields[f].confidence == 0.60
                  for f in ("name", "account", "amount"))
              and any("Qwen 交叉校验不可用" in n
                      for n in ext_fail_always.records[0].fields["amount"].notes)
              and bool(ext_fail_always.diagnostics.get("qwen_review", {}).get("error")))

        EXTRACTORS.add("ocr", _fake_ocr_risky)
        gw_fail2 = FakeQwenGW("", fail=True)
        ext_risky = service.extract_file_with_ai(risky_img, cfg=cfg, gateway=gw_fail2)
        check("非 always 风险页 Qwen 失败 → 风险页降 0.60、其余页保持",
              ext_risky.diagnostics["qwen_review"]["reasons"] == ["no_grid"]
              and ext_risky.records[0].fields["name"].confidence == 0.95
              and ext_risky.records[1].fields["name"].confidence == 0.60
              and any("风险页未完成 Qwen 交叉校验" in n
                      for n in ext_risky.records[1].fields["name"].notes),
              str([r.fields["name"].confidence for r in ext_risky.records]))
        EXTRACTORS.add("ocr", _fake_ocr_extract)

        # 本地 OCR 失败 → 整文件 Qwen 兜底（0.60） / 双失败报错
        gw_bad = FakeQwenGW(_qjson([
            ["张三", "6226090100262290", "abc"],
            ["李四", "6217000010033455851", "200"],
        ]))
        ext_fb = me.extract_with_model(bad_img, cfg=cfg, gateway=gw_bad)
        check("extract_with_model 兜底：合法字段 0.60+note、非法字段 0.40 拒收",
              ext_fb.source == "model" and len(ext_fb.records) == 2
              and ext_fb.records[0].fields["amount"].valid is False
              and ext_fb.records[0].fields["amount"].confidence == 0.40
              and ext_fb.records[1].fields["amount"].confidence == 0.60
              and any("仅 Qwen 识别（本地 OCR 失败，未交叉校验）" in n
                      for n in ext_fb.records[1].fields["amount"].notes)
              and ext_fb.records[1].fields["account"].confidence == 0.60
              and ext_fb.diagnostics_extra.get("model_fallback") == {
                  "reason": "local_ocr_failed", "rows": 2,
                  "units_ok": 1, "units_error": 0},
              str(ext_fb.diagnostics_extra))
        gw_seq = FakeQwenGW(_qjson(
            [["1", "张三", "6226090100262290", "100"]],
            headers=("序号", "姓名", "账号", "金额")))
        ext_seq = me.extract_with_model(bad_img, cfg=cfg, gateway=gw_seq)
        check("extract_with_model 兜底对 seq 等非核心字段同样降级 0.60 + note",
              ext_seq.records[0].fields.get("seq") is not None
              and ext_seq.records[0].fields["seq"].raw == "1"
              and ext_seq.records[0].fields["seq"].source == "model"
              and ext_seq.records[0].fields["seq"].confidence == 0.60
              and any("仅 Qwen 识别" in n
                      for n in ext_seq.records[0].fields["seq"].notes),
              str({k: (v.raw, v.confidence)
                   for k, v in ext_seq.records[0].fields.items()}))
        pdf2 = os.path.join(tmp4, "two_pages.pdf")
        d2p = pymupdf.open()
        d2p.new_page(width=300, height=400)
        d2p.new_page(width=300, height=400)
        d2p.save(pdf2)
        d2p.close()
        gw_pdf = FakeQwenGW(_qjson([["张三", "6226090100262290", "100"]]))
        ext_pdf_fb = me.extract_with_model(pdf2, cfg=cfg, gateway=gw_pdf)
        check("extract_with_model 兜底返回 PDF 真实页数（非 Qwen 切段数）",
              ext_pdf_fb.pages == 2 and ext_pdf_fb.kind == "pdf"
              and len(ext_pdf_fb.records) >= 1,
              f"pages={ext_pdf_fb.pages} units_ok={ext_pdf_fb.diagnostics.get('units_ok')}")

        EXTRACTORS.add("ocr", _failing_ocr)
        service.clear_extract_cache()
        gw_ok2 = FakeQwenGW(_qjson([["张三", "6226090100262290", "100"]]))
        insp_q = service.inspect_file(bad_img, cfg=cfg, gateway=gw_ok2)
        check("inspect 本地 OCR 失败 → Qwen 兜底返回列/行数与 fallback 标记",
              insp_q.get("source") == "model" and insp_q.get("fallback") == "qwen"
              and insp_q.get("columns") == ["姓名", "账号", "金额"]
              and (insp_q.get("field_col") or {}).get("name") == "姓名"
              and (insp_q.get("field_col") or {}).get("account") == "账号"
              and insp_q.get("row_count") == 1
              and "模拟本地 OCR 失败" in (insp_q.get("ocr_error") or ""),
              str({k: insp_q.get(k) for k in ("source", "row_count", "fallback")}))

        err_none = ""
        try:
            service.inspect_file(bad_img, cfg=cfg)
        except ValueError as e:
            err_none = str(e)
        check("inspect 本地 OCR 失败且无 gateway → 抛本地 OCR 错误",
              "模拟本地 OCR 失败" in err_none, err_none[:80])

        gw_dead2 = FakeQwenGW("", fail=True)
        err_both = ""
        try:
            service.inspect_file(bad_img, cfg=cfg, gateway=gw_dead2)
        except ValueError as e:
            err_both = str(e)
        check("inspect 本地 OCR 失败且 Qwen 也失败 → 组合报错",
              "模拟本地 OCR 失败" in err_both and "Qwen 兜底也失败" in err_both,
              err_both[:120])

        ext_fb_svc = service.extract_file_with_ai(bad_img, cfg=cfg,
                                                  gateway=FakeQwenGW(
                                                      _qjson([["张三", "6226090100262290", "100"]])))
        check("extract_file_with_ai 本地 OCR 失败 → Qwen 兜底 0.60",
              ext_fb_svc.source == "model"
              and ext_fb_svc.records[0].fields["name"].confidence == 0.60
              and any("仅 Qwen 识别" in n for n in ext_fb_svc.records[0].fields["name"].notes))
        err_ai = ""
        try:
            service.extract_file_with_ai(bad_img, cfg=cfg,
                                         gateway=FakeQwenGW("", fail=True))
        except ValueError as e:
            err_ai = str(e)
        check("extract_file_with_ai 双失败 → 组合报错",
              "模拟本地 OCR 失败" in err_ai and "模型兜底也失败" in err_ai, err_ai[:120])
        err_ai_none = ""
        try:
            service.extract_file_with_ai(bad_img, cfg=cfg, gateway=None)
        except ValueError as e:
            err_ai_none = str(e)
        check("extract_file_with_ai 无 gateway 时抛出本地 OCR 错误",
              "模拟本地 OCR 失败" in err_ai_none, err_ai_none[:80])

        # 交叉校验过程抛意外异常：不向上打断，降级 0.60 + error diag
        import verifytool.document.review as rv_mod
        orig_cc = rv_mod.crosscheck_ocr_with_qwen
        orig_rr = rv_mod.render_review_units

        def _boom_cc(*_a, **_k):
            raise RuntimeError("boom-crosscheck")

        rv_mod.crosscheck_ocr_with_qwen = _boom_cc
        rv_mod.render_review_units = lambda *a, **k: [
            {"img": Image.new("RGB", (100, 50), "white"), "page": 1, "seg": 1,
             "y0": 0, "y1": 50}]
        base_boom = _fake_ocr_extract(fake_img, cfg=cfg)
        try:
            rv_mod.review_extraction(base_boom, fake_img, cfg_always,
                                     FakeQwenGW(_qjson([["张三", "6226090100262290", "100.00"]])),
                                     reasons=["always_crosscheck"])
        finally:
            rv_mod.crosscheck_ocr_with_qwen = orig_cc
            rv_mod.render_review_units = orig_rr
        check("review_extraction 交叉校验异常不抛出：降级 0.60 + error diag",
              all(base_boom.records[0].fields[f].confidence == 0.60
                  for f in ("name", "account", "amount"))
              and "Qwen 交叉校验异常" in (
                  base_boom.diagnostics.get("qwen_review", {}).get("error") or ""),
              str(base_boom.diagnostics.get("qwen_review", {}).get("error"))[:80])
    finally:
        EXTRACTORS.add("ocr", orig_ocr_ext)
        service.clear_extract_cache()

    print("[18] 无网格长截图 + 续段列复用（不触发 Qwen 复核）")
    from verifytool.ocr import extract as ox
    from verifytool.ocr.layout import reuse_prior_columns
    from verifytool.document.review import qwen_review_reasons
    from verifytool.models import Extraction as _Ext

    cols0 = [40, 140, 260, 390, 500, 600, 720, 830, 950, 1070]
    header_texts = ["序号", "预填单号", "收款方账号", "收款方户名", "交易笔数",
                    "交易金额", "提交时间", "交易类型", "单据来源", "操作"]
    row_texts = ["□1", "ZJZF2026121600186529", "6228480177102448475", "张宝",
                 "1", "2400.00", "2026-12-1711:45:44", "跨行转账", "企业财务管理系统", "制单删除"]

    def _mk_items(texts, cy, y0, y1, widths):
        out = []
        for cx, text, w in zip(cols0, texts, widths):
            out.append({"x0": cx - w / 2, "x1": cx + w / 2, "y0": y0, "y1": y1,
                        "cx": cx, "cy": cy, "text": text, "score": 0.95})
        return out

    hw = [30, 80, 80, 60, 50, 60, 70, 60, 70, 40]
    vw = [30, 100, 95, 40, 16, 50, 80, 55, 75, 40]
    segs_items = [
        _mk_items(header_texts, 20, 10, 30, hw) + _mk_items(row_texts, 70, 60, 80, vw),
        _mk_items(row_texts, 20, 10, 30, vw),
    ]
    holder = {"items": segs_items[0]}
    orig = {k: getattr(ox, k) for k in
            ("deskew", "detect_lines", "image_text_height", "ocr_items",
             "get_ocr_engine", "get_crop_engine", "_refine_cell_scored")}
    try:
        ox.deskew = lambda img: (img, 0.0)
        ox.detect_lines = lambda img: ([], [])
        ox.image_text_height = lambda img: 12.0
        ox.ocr_items = lambda eng, work, scale_back=1.0: list(holder["items"])
        ox.get_ocr_engine = lambda: None
        ox.get_crop_engine = lambda: None
        ox._refine_cell_scored = lambda eng, img, x0, x1, band, fallback, fb_score, field, cfg: (
            fallback, fb_score or 0.95, False)
        img_np = np.full((300, 1200, 3), 255, dtype=np.uint8)
        d1 = ox._new_scan_diag()
        r1, _t1, c1, fc1 = ox._extract_scan_image(img_np, 1, cfg, prior=None, diag=d1, seg=1)
        prior = {"columns": c1, "field_col": fc1, "img_w": d1.get("img_w")}
        holder["items"] = segs_items[1]
        d2 = ox._new_scan_diag()
        r2, _t2, c2, fc2 = ox._extract_scan_image(img_np, 2, cfg, prior=prior, diag=d2, seg=1)
        check("首段无网格（表头稳定推列）不标风险",
              d1.get("no_grid") is True and d1.get("cols_from_header") == 10
              and d1.get("header_fields") == 4 and ox._page_risk_flags(d1) == [],
              str(ox._page_risk_flags(d1)))
        check("续段无表头：复用上一段列定义（10 列、未丢列）",
              d2.get("used_prior_columns") is True and d2.get("remap_dropped") == 0
              and len(c2) == len(c1) == 10
              and [c["header"] for c in c2] == [c["header"] for c in c1],
              f"{len(c1)}/{len(c2)} dropped={d2.get('remap_dropped')}")
        rows2 = r2[0] if r2 else None
        check("续段金额不被交易笔数吞并（2400.00，而非 12400.00）",
              rows2 is not None and rows2.fields["amount"].raw == "2400.00"
              and rows2.raw_cols.get("交易笔数") == "1"
              and rows2.raw_cols.get("交易金额") == "2400.00",
              str(rows2.raw_cols if rows2 else None))
        check("续段风险标记为空（不触发 Qwen）", ox._page_risk_flags(d2) == [],
              str(ox._page_risk_flags(d2)))
        m1 = ox._merge_page_diag([d1], 1, [{"seg": 1, "y0": 0, "y1": 300}])
        m2 = ox._merge_page_diag([d2], 2, [{"seg": 1, "y0": 0, "y1": 300}])
        flags = {d["page"]: ox._page_risk_flags(d) for d in (m1, m2)}
        ext_reuse = _Ext(
            path="no_grid.png", kind="image", headers=[c["header"] for c in c2],
            field_map={f: (c2[i]["header"] if i is not None else None) for f, i in fc2.items()},
            records=r2, pages=2, source="ocr",
            diagnostics={"pages": [m1, m2],
                         "units": [{"page": 1, "seg": 1, "y0": 0, "y1": 300, "source": "ocr"},
                                   {"page": 2, "seg": 1, "y0": 0, "y1": 300, "source": "ocr"}],
                         "no_grid_pages": [p for p, fl in flags.items() if "no_grid" in fl],
                         "no_header_pages": [p for p, fl in flags.items() if "no_header" in fl],
                         "column_risk_pages": [p for p, fl in flags.items() if "column_risk" in fl],
                         "failed_pages": []})
        check("本场景 qwen_review_reasons 为空（不调用 Qwen）",
              qwen_review_reasons(ext_reuse, cfg) == [], str(qwen_review_reasons(ext_reuse, cfg)))
        d_bad = dict(d2)
        d_bad["remap_dropped"] = 1
        fl_bad = ox._page_risk_flags(d_bad)
        d_ng = {"source": "ocr", "no_grid": True, "header_fields": 1, "cols_from_header": 1,
                "rows": 5, "used_prior_columns": False, "remap_dropped": 0}
        fl_ng = ox._page_risk_flags(d_ng)
        check("真正丢列/不可靠无网格仍标风险（column_risk / no_grid / no_header）",
              "column_risk" in fl_bad and "no_grid" in fl_ng and "no_header" in fl_ng,
              f"{fl_bad} / {fl_ng}")
        pc = [{"idx": 0, "interval": (0, 100), "header": "姓名"},
              {"idx": 1, "interval": (100, 200), "header": "金额"}]
        rc, p2n, riv = reuse_prior_columns(pc, page_w=400, prior_w=200)
        check("reuse_prior_columns 按宽度比例缩放并保留列顺序",
              riv == [(0, 200), (200, 400)] and p2n == {0: 0, 1: 1}
              and [c["header"] for c in rc] == ["姓名", "金额"], f"{riv} {p2n}")
    finally:
        for k, v in orig.items():
            setattr(ox, k, v)

    print(f"\n共 {len(OK) + len(FAILED)} 项，通过 {len(OK)} 项")
    if FAILED:
        print("失败：", "；".join(FAILED))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
