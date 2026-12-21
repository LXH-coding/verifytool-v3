"""v3 核心契约测试（秒级，不跑真实模型）。

覆盖硬约束：
- 所有抽取结果带 source/confidence（rule/text/mineru/model）；
- 低置信字段不直接判「差异」→「待确认」；
- 模型输出必须过确定性校验，不通过即拒收（valid=False, confidence=0.40）；
- 长图必须切分后处理；MinerU 纯文本交叉校验（含相邻列粘连消解）；
- 表格解析（JSON / HTML colspan-rowspan / Markdown 管道表）；
- 双模型 HTTP 网关（target=mineru/agent、max_completion_tokens 回退、SSE）；
- 对齐优先记录键，无键按行号并提示风险；
- parser/extractor 注册表可插拔；配置驱动；
- 原始值+归一化值双留档；任务可追溯（SQLite + 审计）。
"""
import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
CORE = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(CORE, "src"))

from PIL import Image, ImageDraw  # noqa: E402

from verifytool import service  # noqa: E402
from verifytool.config import load_config  # noqa: E402
from verifytool.matching.aligner import align_records  # noqa: E402
from verifytool.matching.matcher import compare_extractions  # noqa: E402
from verifytool.models import Extraction, FieldValue, Record  # noqa: E402
from verifytool.document.source import (  # noqa: E402
    guard_no_whole_long_image, is_long_image, split_long_image, split_page_segments,
)
from verifytool.validators.fields import validate_field, validate_id_card  # noqa: E402

OK = []
FAILED = []


def check(name, cond, detail=""):
    (OK if cond else FAILED).append(name)
    print(("  ✓ " if cond else "  ✘ ") + name + (f"  [{detail}]" if detail else ""))


def _rec(name="张三", account="6226090100262290", amount="100",
         conf=1.0, source="rule", valid_acc=True, valid_amt=True):
    return Record(row_no=1, fields={
        "name": FieldValue(raw=name, normalized=name, source=source, confidence=conf),
        "account": FieldValue(raw=account, normalized=account, source=source,
                              confidence=conf, valid=valid_acc),
        "amount": FieldValue(raw=amount, normalized=amount, source=source,
                             confidence=conf, valid=valid_amt),
    })


def _ext(records, source="rule", field_map=None):
    return Extraction(path="x", kind="table", headers=["姓名", "账号", "金额"],
                      field_map=field_map or {"name": "姓名", "account": "账号",
                                              "amount": "金额"},
                      records=records, source=source)


def main():
    print("[1] 统一数据契约：FieldValue/Record/Extraction 带 source/confidence")
    r = _rec(conf=0.9, source="mineru")
    d = r.to_dict()
    check("Record 序列化含 fields.source/confidence",
          d["fields"]["name"]["source"] == "mineru" and d["fields"]["name"]["confidence"] == 0.9)
    ext = _ext([r], source="mineru")
    ext2 = Extraction.from_dict(ext.to_dict())
    check("Extraction to_dict/from_dict 往返一致",
          ext2.records[0].fields["account"].raw == r.fields["account"].raw)
    check("raw 与 normalized 同时保留",
          "raw" in d["fields"]["name"] and "normalized" in d["fields"]["name"])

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
    r1 = _rec(amount="100", conf=0.6, source="mineru")
    r2 = _rec(amount="200", conf=0.6, source="mineru")
    res = compare_extractions(_ext([r1], "mineru"), _ext([r2], "mineru"), cfg=cfg,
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

    print("[5] 长图必须先切分（禁止整图送模型）")
    tall = Image.new("RGB", (600, 5000), "white")
    dr = ImageDraw.Draw(tall)
    dr.rectangle((50, 1000, 550, 1100), fill="black")
    dr.rectangle((50, 3000, 550, 3100), fill="black")
    check("5000x600 被识别为长图", is_long_image(tall, cfg) is True)
    segs = split_long_image(tall, cfg)
    check("长图切成多段", len(segs) >= 2, f"{len(segs)} 段")
    check("每段不再是长图（都 < 阈值且未被整图送入）",
          all(not is_long_image(s["img"], cfg) for s in segs))
    raised = False
    try:
        guard_no_whole_long_image(tall, cfg, what="MinerU")
    except ValueError:
        raised = True
    check("guard 对整张长图抛错", raised)
    normal = Image.new("RGB", (800, 600), "white")
    check("普通图不切分", len(split_long_image(normal, cfg)) == 1)
    # 密集宽页：缩放后超过 segment_max_height → 按行切段，每段不再是长图
    wide = Image.new("RGB", (3000, 2400), "white")
    d2 = ImageDraw.Draw(wide)
    for y in range(100, 2400, 80):
        d2.line((100, y, 2900, y), fill="black", width=2)
        d2.text((120, y + 20), "row text " * 10, fill="black")
    psegs = split_page_segments(wide, cfg)
    check("密集宽页按行切成多段且每段可通过 guard",
          len(psegs) >= 2 and all(not is_long_image(s["img"], cfg) for s in psegs)
          and all("img" in s for s in psegs), f"{len(psegs)} 段")
    shot_segs = split_page_segments(tall, cfg)
    check("长图 split_page_segments 同样切成多段且每段合规",
          len(shot_segs) >= 2 and all(not is_long_image(s["img"], cfg) for s in shot_segs),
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
    check("EXTRACTORS 已注册 rule/mineru/model",
          all(k in EXTRACTORS.keys() for k in ("rule", "mineru", "model")))
    cfg2 = load_config({"thresholds": {"confidence_low": 0.5}})
    rl1 = _rec(amount="100", conf=0.6)
    rl2 = _rec(amount="200", conf=0.6)
    res_low = compare_extractions(_ext([rl1], "mineru"), _ext([rl2], "mineru"), cfg=cfg2,
                                  record_key=["account"])
    check("阈值可配置（0.5 时 0.6 置信可判 diff）", res_low.items[0].status == "diff",
          res_low.items[0].status)
    from verifytool.parsers.header_map import field_indices
    custom_cfg = load_config({"fields": {"amount": {"aliases": ["到账数"]}}})
    fi = field_indices(["到账数", "姓名"], custom_cfg)
    check("字段别名配置驱动（自定义列名可映射）", fi.get("amount") == 0, str(fi))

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
        check("invalid 值有 valid=False 标记（若有）",
              all(v.valid in (True, False, None) for r in ex.records
                  for v in r.fields.values()))
    else:
        print(f"  - 跳过 xlsx 端到端夹具（不存在）：{xlsx}")

    print("[10] 模型兜底：只填补低置信字段，不覆盖确定性高置信结果")
    from verifytool.extractors import model_extractor as me
    base = Extraction(
        path="x", kind="image", headers=["姓名", "账号", "金额"],
        field_map={"name": "姓名", "account": "账号", "amount": "金额"},
        records=[Record(row_no=1, fields={
            "name": FieldValue(raw="张三", normalized="张三", source="mineru", confidence=1.0),
            "account": FieldValue(raw="123", normalized="123", source="mineru",
                                  confidence=0.4, valid=False),
            "amount": FieldValue(raw="100", normalized="100", source="mineru",
                                 confidence=1.0, valid=True),
        }, source="mineru", confidence=0.8)], source="mineru")
    model_ext = Extraction(
        path="x", kind="model", headers=["姓名", "账号", "金额"],
        field_map={"name": "姓名", "account": "账号", "amount": "金额"},
        records=[Record(row_no=1, fields={
            "name": FieldValue(raw="李四", normalized="李四", source="model", confidence=0.9),
            "account": FieldValue(raw="6226090100262290", normalized="6226090100262290",
                                  source="model", confidence=0.9, valid=True),
            "amount": FieldValue(raw="999", normalized="999", source="model",
                                 confidence=0.9, valid=True),
        }, source="model", confidence=0.9)], source="model")
    orig_extract = me.extract_with_model
    me.extract_with_model = lambda *a, **k: model_ext
    try:
        patched = me.apply_model_fallback(base, "dummy.png", cfg, gateway=None)
    finally:
        me.extract_with_model = orig_extract
    r0 = patched.records[0]
    check("低置信字段被模型值填补（source=model）",
          r0.fields["account"].raw == "6226090100262290" and
          r0.fields["account"].source == "model")
    check("高置信 name 不被模型覆盖", r0.fields["name"].raw == "张三")
    check("高置信 amount 不被模型覆盖", r0.fields["amount"].raw == "100")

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

    print("[15] MinerU 纯文本交叉校验（含相邻列粘连消解 / 冲突降级）")
    from verifytool.document.extract import _crosscheck_records
    cfg = load_config()
    rec = Record(row_no=1, fields={
        "name": FieldValue(raw="霍召军", normalized="霍召军", source="model",
                           confidence=0.9, valid=None),
        "account": FieldValue(raw="6222030406000669793", normalized="6222030406000669793",
                              source="model", confidence=0.9, valid=True),
        "amount": FieldValue(raw="8300.00", normalized="8300.00", source="model",
                             confidence=0.9, valid=True),
    }, source="model", raw_cols={"序号": "1", "交易笔数": "1", "收款方户名": "霍召军",
                                 "收款方账号": "6222030406000669793", "交易金额": "8300.00"})
    lines = ["序号预填单号收款方账号收款方户名交易笔数交易金额",
             "□1ZJZF2026121600186500622203040600669793霍召军18300.002026-12-1711:46:09"]
    st = _crosscheck_records([rec], lines, cfg)
    check("粘连金额 1+8300.00 被识别为 merged 并确认",
          st["merged"] == 1 and rec.fields["amount"].source == "mineru"
          and rec.fields["amount"].confidence == 0.90
          and any("粘连" in n for n in rec.fields["amount"].notes), str(st))
    rec2 = Record(row_no=1, fields={
        "name": FieldValue(raw="张瑞新", normalized="张瑞新", source="model",
                           confidence=0.9, valid=None),
        "account": FieldValue(raw="6217000120020814541", normalized="6217000120020814541",
                              source="model", confidence=0.9, valid=True),
        "amount": FieldValue(raw="7700.00", normalized="7700.00", source="model",
                             confidence=0.9, valid=True),
    }, source="model", raw_cols={"序号": "14", "交易笔数": "1", "收款方户名": "张瑞新",
                                 "收款方账号": "6217000120020814541", "交易金额": "7700.00"})
    lines2 = ["□14ZJZF20261216001864876217000120020814541张建新17700.002026-12-1711:46:02"]
    st2 = _crosscheck_records([rec2], lines2, cfg)
    check("姓名冲突 → 降级 0.60（待确认），不直接判差异",
          st2["downgraded"] >= 1 and rec2.fields["name"].confidence == 0.60
          and rec2.fields["name"].source == "model"
          and rec2.fields["amount"].confidence == 0.90, str(st2))
    st3 = _crosscheck_records([rec], [], cfg)
    check("MinerU 无文本时不改动 Qwen 结果", st3["checked"] == 0
          and rec.fields["name"].confidence == 0.90)

    print("[16] 双模型 HTTP 网关（mineru/agent、max_completion_tokens 回退、SSE）")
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
            if "max_completion_tokens" in body:
                data = json.dumps({"error": {
                    "message": "unsupported parameter: max_completion_tokens",
                    "code": "unsupported_parameter"}}).encode("utf-8")
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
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
                         api_key="unit-test-key", mineru_model="MinerU-Test",
                         agent_model="Qwen-Test", timeout=10, max_retries=1, max_tokens=64)
        msgs = [{"role": "user", "content": "hi"}]
        r_min = gw.complete(msgs, target="mineru", max_tokens=128)
        check("target=mineru 使用 mineru_model 且 max_completion_tokens 400 后回退 max_tokens",
              r_min["content"] == "ok:MinerU-Test" and
              state["bodies"][0].get("model") == "MinerU-Test" and
              "max_completion_tokens" in state["bodies"][0] and
              state["bodies"][1].get("model") == "MinerU-Test" and
              "max_tokens" in state["bodies"][1] and
              "max_completion_tokens" not in state["bodies"][1],
              str([b.get("model") for b in state["bodies"]]))
        r_ag = gw.complete(msgs, target="agent", max_tokens=128)
        check("target=agent 使用 agent_model 且带 max_tokens",
              r_ag["content"] == "ok:Qwen-Test" and
              state["bodies"][-1].get("model") == "Qwen-Test" and
              "max_tokens" in state["bodies"][-1], str(state["bodies"][-1]))
        state["sse"] = True
        r_sse = gw.complete(msgs, target="agent", max_tokens=128)
        check("SSE 流式响应汇总 content/finish_reason/usage",
              r_sse["content"] == "你好" and r_sse["finish_reason"] == "stop"
              and r_sse["usage"].get("total_tokens") == 7
              and r_sse["model"] == "Qwen-Test", str(r_sse))
    finally:
        srv.shutdown()
        srv.server_close()

    print("[17] 文档解析流水线（假网关：MinerU 文本 + Qwen 结构化 → 交叉校验）")
    class FakeDualGW:
        def __init__(self, agent_content, mineru_content, mineru_finish="stop"):
            self.agent_content = agent_content
            self.mineru_content = mineru_content
            self.mineru_finish = mineru_finish
            self.targets = []

        def complete(self, messages, **kw):
            target = kw.get("target") or "agent"
            self.targets.append(target)
            if target == "mineru":
                return {"content": self.mineru_content, "finish_reason": self.mineru_finish,
                        "usage": {"total_tokens": 20}, "model": "MinerU-Fake",
                        "elapsed": 0.01}
            return {"content": self.agent_content, "finish_reason": "stop",
                    "usage": {"total_tokens": 30}, "model": "Qwen-Fake", "elapsed": 0.01}

    agent_json = json.dumps({
        "headers": ["序号", "收款方户名", "收款方账号", "交易笔数", "交易金额"],
        "rows": [
            ["1", "霍召军", "6222030406000669793", "1", "8300.00"],
            ["2", "张宝", "6217000120021944541", "1", "2400.00"],
        ],
    }, ensure_ascii=False)
    mineru_text = (
        "序号收款方账号收款方户名交易笔数交易金额\n"
        "□1ZJZF2026121600186500622203040600669793霍召军18300.002026-12-1711:46:09\n"
        "□2ZJZF20261216001864896217000120021944541张宝12400.002026-12-1711:46:08\n")
    tmp3 = tempfile.mkdtemp(prefix="verifytool_img_")
    img_path = os.path.join(tmp3, "table.png")
    Image.new("RGB", (900, 500), "white").save(img_path)
    service.clear_extract_cache()
    gw = FakeDualGW(agent_json, mineru_text)
    ext_p = service.extract_file(img_path, gateway=gw)
    check("流水线调用 mineru 与 agent 两个 target",
          "mineru" in gw.targets and "agent" in gw.targets, str(gw.targets))
    check("流水线输出 source=mineru、2 条记录、字段映射正确",
          ext_p.source == "mineru" and len(ext_p.records) == 2 and
          ext_p.field_map.get("name") == "收款方户名" and
          ext_p.field_map.get("account") == "收款方账号" and
          ext_p.field_map.get("amount") == "交易金额", str(ext_p.field_map))
    r_h, r_z = ext_p.records[0], ext_p.records[1]
    check("粘连金额被拆分消解（霍召军 8300.00 / 张宝 2400.00 而非 12400.00）",
          r_h.fields["amount"].raw == "8300.00" and
          r_z.fields["amount"].raw == "2400.00" and
          r_h.fields["amount"].source == "mineru" and
          r_h.fields["amount"].confidence == 0.90,
          f"{r_h.fields['amount'].raw} / {r_z.fields['amount'].raw}")
    check("字段值通过确定性校验", r_z.fields["account"].valid is True and
          r_z.fields["amount"].valid is True and r_z.fields["name"].valid is None)

    # 缓存命中：第二次不再调用模型；篡改副本不污染缓存
    n_before = len(gw.targets)
    ext_p2 = service.extract_file(img_path, gateway=gw)
    check("同图第二次提取命中缓存（不再调模型）",
          len(gw.targets) == n_before and ext_p2.records[1].fields["amount"].raw == "2400.00")
    ext_p2.records[0].fields["name"].raw = "被篡改"
    ext_p3 = service.extract_file(img_path, gateway=gw)
    check("流水线缓存返回深拷贝", ext_p3.records[0].fields["name"].raw == "霍召军")

    # Qwen 失败 + MinerU 失败 → 具体可操作报错
    class DeadGW:
        def complete(self, messages, **kw):
            raise RuntimeError("connection refused")

    service.clear_extract_cache()
    err_msg = ""
    try:
        service.extract_file(img_path, gateway=DeadGW())
    except Exception as e:
        err_msg = str(e)
    check("两个模型都失败时给出具体错误", bool(err_msg) and
          ("connection refused" in err_msg or "解析失败" in err_msg or "未识别到表头" in err_msg),
          err_msg[:120])

    print(f"\n共 {len(OK) + len(FAILED)} 项，通过 {len(OK)} 项")
    if FAILED:
        print("失败：", "；".join(FAILED))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
