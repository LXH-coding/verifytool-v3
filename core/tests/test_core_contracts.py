"""v3 核心契约测试（秒级，不启动真实 OCR / 不调用真实模型）。

覆盖硬约束：
- 所有抽取结果带 source/confidence（rule/text/ocr）；遗留来源值在反序列化时映射为 ocr；
- 低置信字段不直接判「差异」→「待确认」；
- 本地质量守卫：风险页与歧义字段降级待确认（不静默放行）；
- 长图必须切分后处理；本地 OCR 页编号统一（混合 PDF / 多段页 / 图片多段）；
- 本地 OCR 双引擎参数（全页 small / 裁剪 rec medium）；
- 本地字段映射推断（内容特征 + 同值交集 + 表头回退 + 手动映射）；
- 对齐优先记录键，无键按行号并提示风险；parser/extractor 注册表可插拔；配置驱动；
- 原始值+归一化值双留档；任务可追溯（SQLite + 审计）。
"""
import json
import os
import subprocess
import sys
import tempfile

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
from PIL import Image  # noqa: E402

from verifytool.ocr.long_image import (  # noqa: E402
    guard_no_whole_long_image, is_long_image, split_long_image,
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


def _ext(records, source="rule", field_map=None):
    return Extraction(path="x", kind="table", headers=["姓名", "账号", "金额"],
                      field_map=field_map or {"name": "姓名", "account": "账号",
                                              "amount": "金额"},
                      records=records, source=source)


def main():
    print("[1] 统一数据契约：SOURCES / 遗留来源映射 / 阈值默认配置")
    check("SOURCES = rule/text/ocr", SOURCES == ("rule", "text", "ocr"),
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
    fv_model = FieldValue.from_dict({"raw": "张三", "source": "model",
                                     "confidence": 0.6})
    r_model = Record.from_dict({"source": "model", "fields": {
        "name": {"raw": "张三", "source": "model", "confidence": 0.6}}})
    e_model = Extraction.from_dict({"source": "model", "records": [{
        "source": "model", "fields": {"name": {"raw": "张三", "source": "model"}}}]})
    check("遗留来源值在 from_dict 映射为 ocr（mineru/model 兼容 FieldValue/Record/Extraction）",
          fv_old.source == "ocr" and r_old.source == "ocr"
          and r_old.fields["name"].source == "ocr"
          and e_old.source == "ocr" and e_old.records[0].source == "ocr"
          and e_old.records[0].fields["name"].source == "ocr"
          and fv_model.source == "ocr" and r_model.source == "ocr"
          and r_model.fields["name"].source == "ocr"
          and e_model.source == "ocr" and e_model.records[0].source == "ocr"
          and e_model.records[0].fields["name"].source == "ocr")
    cfg0 = load_config()
    thr0 = cfg0.get("thresholds") or {}
    check("阈值默认配置（confidence_low=0.80 / confidence_warn=0.60）",
          thr0.get("confidence_low") == 0.8 and thr0.get("confidence_warn") == 0.6
          and "model" not in cfg0 and "ocr" not in cfg0, str(thr0))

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

    print("[7] 注册表可插拔 + 配置驱动")
    import verifytool.extractors  # noqa: F401  (触发抽取器注册)
    from verifytool.registry import EXTRACTORS, PARSERS
    check("PARSERS 已注册 xlsx/csv", ".xlsx" in PARSERS.keys() and ".csv" in PARSERS.keys())
    check("EXTRACTORS 已注册 rule/ocr（2 项）",
          all(k in EXTRACTORS.keys() for k in ("rule", "ocr"))
          and len(EXTRACTORS.keys()) == 2, str(EXTRACTORS.keys()))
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

    print("[10] 本地质量守卫：风险页 / 歧义字段降级 + 引擎参数（裁剪 rec medium）")
    from verifytool.ocr.quality import apply_local_quality_guard, downgrade_field, AMBIGUOUS_NOTE
    from verifytool.ocr import engine as oeng
    from rapidocr.utils.typings import ModelType
    p_full = oeng._engine_params(False)
    p_crop = oeng._engine_params(True)
    check("全页引擎保持 small（无 Rec.model_type 覆盖）",
          "Rec.model_type" not in p_full, str(p_full))
    check("裁剪引擎 rec=PP-OCRv6 medium、cls/det 关闭",
          p_crop.get("Rec.model_type") is ModelType.MEDIUM
          and p_crop.get("Global.use_cls") is False
          and p_crop.get("Global.use_det") is False, str(p_crop))
    r_risk = _rec(conf=0.95, source="ocr", page=1)
    r_risk2 = _rec(conf=0.95, source="ocr", page=2)
    ext_q = Extraction(path="x.png", kind="image", headers=["姓名", "账号", "金额"],
                       field_map={"name": "姓名", "account": "账号", "amount": "金额"},
                       records=[r_risk, r_risk2], pages=2, source="ocr",
                       diagnostics={"no_grid_pages": [1], "no_header_pages": [],
                                    "column_risk_pages": [], "failed_pages": [],
                                    "risk_flags": {1: ["no_grid"]}})
    apply_local_quality_guard(ext_q, cfg)
    fv_risk = r_risk.fields["name"]
    fv_safe = r_risk2.fields["name"]
    check("风险页 OCR 字段降级 0.60 + 已降级待确认 note + quality_guard 诊断",
          fv_risk.confidence == 0.6
          and any("已降级待确认" in n for n in fv_risk.notes)
          and r_risk.fields["amount"].confidence == 0.6
          and fv_safe.confidence == 0.95 and not fv_safe.notes
          and ext_q.diagnostics["quality_guard"]["triggered"] is True
          and ext_q.diagnostics["quality_guard"]["risky_pages"] == [1],
          str(ext_q.diagnostics.get("quality_guard")))
    r_amb = _rec(conf=0.95, source="ocr", page=1)
    fx = r_amb.fields["name"]
    downgrade_field(fx, cfg, AMBIGUOUS_NOTE)
    check("歧义字段降级 0.60 + note",
          fx.confidence == 0.6 and any("已降级待确认" in n for n in fx.notes),
          f"{fx.confidence} {fx.notes}")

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

    print("[12] 自动字段映射推断（纯本地：内容 + 同值交集 + 表头回退）")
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
    check("本地推断结果不含 used_ai/ai_error，来源仅 auto/header/none",
          "used_ai" not in inf and "ai_error" not in inf
          and all(v in ("auto", "header", "none")
                  for side in ("file1", "file2")
                  for v in inf["sources"][side].values()),
          str(inf["sources"]))
    inf_none = infer_mapping(
        Extraction(headers=["列1", "列2"], records=[]),
        Extraction(headers=["列1", "列2"], records=[]), cfg=cfg)
    check("无可推断线索时保持未匹配（source=none，留给人工映射）",
          inf_none["file1"] == {"name": None, "account": None, "amount": None}
          and inf_none["sources"]["file1"]["name"] == "none",
          str(inf_none["file1"]))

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

    cfg_base = load_config()
    cfg_low = load_config({"thresholds": {"confidence_low": 0.6}})
    cfg_warn = load_config({"thresholds": {"confidence_warn": 0.55}})
    check("抽取缓存指纹忽略仅匹配用的 confidence_low/alignment/inference",
          service._cfg_fingerprint(cfg_base) == service._cfg_fingerprint(cfg_low)
          and service._cfg_fingerprint(cfg_base) == service._cfg_fingerprint(
              load_config({"alignment": {"record_key": ["account"]},
                           "inference": {"sample_rows": 99}}))
          and service._cfg_fingerprint(cfg_base) != service._cfg_fingerprint(cfg_warn),
          f"{service._cfg_fingerprint(cfg_base)} {service._cfg_fingerprint(cfg_warn)}")
    from verifytool.errors import CancelledError
    cancelled = False
    try:
        service.extract_file(csv_path, use_cache=False, should_cancel=lambda: True)
    except CancelledError:
        cancelled = True
    check("should_cancel 取消任务抛出 CancelledError", cancelled)

    print("[15] 本地 OCR 页编号统一 / 独立诊断 / 风险标记")
    from verifytool.ocr import extract as ox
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
        def _fake_batch_cols(engine, img, specs, batch_size=None):
            out = []
            for x0, x1, y0, y1, scale in specs:
                cx = (x0 + x1) / 2
                if cx < 100:
                    out.append(("张三", 0.92) if scale == 2 else ("张二", 0.80))
                elif cx < 200:
                    out.append(("6226090100262290", 0.95))
                else:
                    out.append(("abc", 0.90))
            return out

        orig_batch = ox.ocr_crop_scored_batch
        ox.get_crop_engine = lambda: None
        ox.ocr_crop_scored_batch = _fake_batch_cols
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
        ox.ocr_crop_scored_batch = orig_batch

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

    def _fake_scan(img, page, cfg, prior=None, diag=None, progress=None, seg=1, should_cancel=None):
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
        def _fake_scan_fail(img, page, cfg, prior=None, diag=None, progress=None, seg=1, should_cancel=None):
            if page == 2:
                raise ValueError("模拟第2段识别失败")
            return _fake_scan(img, page, cfg, prior=prior, diag=diag,
                              progress=progress, seg=seg, should_cancel=should_cancel)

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
        def _fake_scan_zero(img, page, cfg, prior=None, diag=None, progress=None, seg=1, should_cancel=None):
            if page == 2:
                if diag is not None:
                    diag["terminated"] = "本页未分出任何行（无表格线且行聚类失败）"
                return [], None, [], None
            return _fake_scan(img, page, cfg, prior=prior, diag=diag,
                              progress=progress, seg=seg, should_cancel=should_cancel)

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

    finally:
        (ox.render_page, ox.split_long_image, ox._extract_text_page,
         ox._extract_scan_image, ox.imread_unicode) = saved_ox

    print("[18] 无网格长截图 + 续段列复用（不触发质量守卫降级）")
    from verifytool.ocr import extract as ox
    from verifytool.ocr.layout import reuse_prior_columns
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
             "get_ocr_engine", "get_crop_engine", "ocr_crop_scored_batch")}
    try:
        ox.deskew = lambda img: (img, 0.0)
        ox.detect_lines = lambda img: ([], [])
        ox.image_text_height = lambda img: 12.0
        ox.ocr_items = lambda eng, work, scale_back=1.0: list(holder["items"])
        ox.get_ocr_engine = lambda: None
        ox.get_crop_engine = lambda: None
        ox.ocr_crop_scored_batch = lambda eng, img, specs, batch_size=None: [
            ("", 0.0) for _ in specs]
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
        check("续段风险标记为空（不触发质量守卫）", ox._page_risk_flags(d2) == [],
              str(ox._page_risk_flags(d2)))
        from verifytool.ocr.quality import apply_local_quality_guard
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
        apply_local_quality_guard(ext_reuse, cfg)
        check("布局可靠的无网格长图不触发质量守卫降级",
              "quality_guard" not in ext_reuse.diagnostics
              and all(not any("已降级待确认" in (n or "") for n in (v.notes or []))
                      for r in ext_reuse.records for v in r.fields.values()),
              str(ext_reuse.diagnostics.get("quality_guard")))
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

    print("[19] 批量裁剪：2x 一致不跑 3x / 空白格短路 / 批量顺序与结果")
    from verifytool.ocr import engine as oxe
    orig_batch = ox.ocr_crop_scored_batch
    orig_getcrop = ox.get_crop_engine
    orig_ink = ox.crop_has_ink
    orig_fuzzy = ox.fuzzy_match
    try:
        ox.get_crop_engine = lambda: None
        bands = [(0, 40)]
        intervals = [(0, 100), (100, 200), (200, 300)]
        columns = [{"idx": 0, "interval": (0, 100), "header": "姓名"},
                   {"idx": 1, "interval": (100, 200), "header": "账号"},
                   {"idx": 2, "interval": (200, 300), "header": "金额"}]
        field_col = {"name": 0, "account": 1, "amount": 2}
        items = [
            {"x0": 5, "x1": 60, "y0": 5, "y1": 30, "cx": 32, "cy": 18,
             "text": "张三", "score": 0.90},
            {"x0": 110, "x1": 190, "y0": 5, "y1": 30, "cx": 150, "cy": 18,
             "text": "6226090100262290", "score": 0.95},
            {"x0": 210, "x1": 260, "y0": 5, "y1": 30, "cx": 235, "cy": 18,
             "text": "100.00", "score": 0.90},
        ]
        calls = []

        def _same_batch(engine, img, specs, batch_size=None):
            calls.append([s[4] for s in specs])
            out = []
            for x0, x1, y0, y1, scale in specs:
                cx = (x0 + x1) / 2
                if cx < 100:
                    out.append(("张三", 0.90))
                elif cx < 200:
                    out.append(("6226090100262290", 0.95))
                else:
                    out.append(("100.00", 0.90))
            return out

        ox.ocr_crop_scored_batch = _same_batch
        diag_o = ox._new_scan_diag()
        rows_o, _t, _c, _f = ox._scan_rows(
            1, 1, None, bands, intervals, columns, field_col, items, 0, cfg, diag_o)
        check("可信 fallback（高置信+校验通过+单文本框）直接采信，不调用裁剪",
              calls == [] and rows_o[0].fields["name"].raw == "张三"
              and rows_o[0].fields["account"].raw == "6226090100262290"
              and rows_o[0].fields["amount"].raw == "100.00",
              f"{calls} {diag_o}")

        low_items = [dict(it, score=0.70) for it in items]
        ox.ocr_crop_scored_batch = _same_batch
        diag_l = ox._new_scan_diag()
        rows_l, _t, _c, _f = ox._scan_rows(
            1, 1, None, bands, intervals, columns, field_col, low_items, 0, cfg, diag_l)
        check("2x 与低置信 fallback 一致时不触发 3x（仅一次 2x 批量）",
              calls == [[2, 2, 2]] and diag_l["ambiguous_cells"] == 0
              and rows_l[0].fields["name"].raw == "张三"
              and rows_l[0].fields["account"].raw == "6226090100262290"
              and rows_l[0].fields["amount"].raw == "100.00",
              f"{calls} {diag_l}")

        # 批量返回顺序与输入 specs 一一对应（按字段位置返回不同值）
        calls.clear()

        def _ordered_batch(engine, img, specs, batch_size=None):
            calls.append([s[4] for s in specs])
            vals = [("李四", 0.91), ("6226090100262291", 0.92), ("200.00", 0.93)]
            return vals[:len(specs)]

        ox.ocr_crop_scored_batch = _ordered_batch
        diag_p = ox._new_scan_diag()
        rows_p, _t, _c, _f = ox._scan_rows(
            1, 1, None, bands, intervals, columns, field_col, low_items, 0, cfg, diag_p)
        check("批量识别结果按 specs 顺序回填到对应字段",
              calls == [[2, 2, 2], [3, 3, 3]]
              and rows_p[0].fields["name"].raw == "李四"
              and rows_p[0].fields["account"].raw == "6226090100262291"
              and rows_p[0].fields["amount"].raw == "200.00",
              f"{calls} {[rows_p[0].fields[f].raw for f in ('name', 'account', 'amount')]}")

        # 校验失败的高置信 fallback 仍需裁剪精识（仅对失败字段发批量）
        bad_items = [
            {"x0": 5, "x1": 60, "y0": 5, "y1": 30, "cx": 32, "cy": 18,
             "text": "张三", "score": 0.95},
            {"x0": 110, "x1": 150, "y0": 5, "y1": 30, "cx": 130, "cy": 18,
             "text": "123", "score": 0.95},
            {"x0": 210, "x1": 260, "y0": 5, "y1": 30, "cx": 235, "cy": 18,
             "text": "100.00", "score": 0.95},
        ]
        calls.clear()

        def _fix_account_batch(engine, img, specs, batch_size=None):
            calls.append([s[4] for s in specs])
            return [("6226090100262290", 0.95) for _ in specs]

        ox.ocr_crop_scored_batch = _fix_account_batch
        diag_f = ox._new_scan_diag()
        rows_f, _t, _c, _f = ox._scan_rows(
            1, 1, None, bands, intervals, columns, field_col, bad_items, 0, cfg, diag_f)
        check("高置信但校验失败的 fallback 触发裁剪精识",
              calls == [[2], [3]] and rows_f[0].fields["account"].raw == "6226090100262290",
              f"{calls} {rows_f[0].fields['account'].raw}")

        # 空白单元格：fallback 为空且裁剪区无前景 → 不发起任何批量裁剪
        blank_calls = []
        ox.crop_has_ink = lambda img, x0, x1, y0, y1: False
        ox.fuzzy_match = lambda *a, **kw: False

        def _blank_batch(engine, img, specs, batch_size=None):
            blank_calls.append([s[4] for s in specs])
            return [("", 0.0) for _ in specs]

        ox.ocr_crop_scored_batch = _blank_batch
        empty_items = [
            {"x0": 5, "x1": 40, "y0": 5, "y1": 30, "cx": 20, "cy": 18,
             "text": "", "score": 0.0},
            {"x0": 110, "x1": 150, "y0": 5, "y1": 30, "cx": 130, "cy": 18,
             "text": "", "score": 0.0},
            {"x0": 210, "x1": 250, "y0": 5, "y1": 30, "cx": 230, "cy": 18,
             "text": "", "score": 0.0},
        ]
        diag_b = ox._new_scan_diag()
        rows_b, _t, _c, _f = ox._scan_rows(
            1, 1, None, bands, intervals, columns, field_col, empty_items, 0, cfg, diag_b)
        check("空白格短路：不发起批量裁剪（0 次）且不产生记录",
              blank_calls == [] and not rows_b
              and diag_b["ambiguous_cells"] == 0, f"{blank_calls} {diag_b}")

        # 有表格线页面（扫描件）账号强制裁剪，姓名/金额高置信 fallback 仍可直接采信
        calls.clear()
        ox.ocr_crop_scored_batch = _same_batch
        diag_g = ox._new_scan_diag()
        rows_g, _t, _c, _f = ox._scan_rows(
            1, 1, None, bands, intervals, columns, field_col, items, 0, cfg,
            diag_g, has_grid=True)
        check("有表格线页面账号强制裁剪、姓名/金额仍采信 fallback",
              calls == [[2]] and rows_g[0].fields["account"].raw == "6226090100262290",
              f"{calls} {rows_g[0].fields['account'].raw}")

        # 裁剪收紧：去边线/噪点，只保留文字主体；空白图返回 None
        arr = np.full((80, 200, 3), 255, dtype=np.uint8)
        arr[0:2, :, :] = 0
        arr[:, 0:2, :] = 0
        for bx in range(40, 160, 12):
            arr[30:50, bx:bx + 6, :] = 40
        t_tight = oxe._tighten_crop(arr)
        check("_tighten_crop 去除边线/噪点并保留文字主体",
              t_tight is not None and t_tight.shape[0] <= 32
              and 110 <= t_tight.shape[1] <= 140,
              str(None if t_tight is None else t_tight.shape))
        check("_tighten_crop 空白裁剪返回 None",
              oxe._tighten_crop(np.full((40, 100, 3), 255, dtype=np.uint8)) is None)

        # 单引擎参数：裁剪 det 关闭 + rec_batch_num
        p = oxe._engine_params(True, cfg)
        check("裁剪引擎 use_det=False 且配置 rec_batch_num",
              p.get("Global.use_det") is False and p.get("Rec.rec_batch_num") == 8)
    finally:
        ox.ocr_crop_scored_batch = orig_batch
        ox.get_crop_engine = orig_getcrop
        ox.crop_has_ink = orig_ink
        ox.fuzzy_match = orig_fuzzy

    print("[20] 表头单元格精识归位 + 串列风险边界")
    orig_hdr = ox.ocr_header_cell_scored
    orig_getcrop = ox.get_crop_engine
    try:
        ox.get_crop_engine = lambda: None
        ox.ocr_header_cell_scored = lambda engine, img, x0, x1, y0, y1, scale=2: (
            "员工姓名" if x0 == 100 else ("金额" if x0 == 200 else "姓名"), 0.99)
        band = (0, 40)
        intervals = [(0, 100), (100, 200), (200, 300)]
        items = [
            {"x0": 5, "x1": 90, "y0": 5, "y1": 30, "cx": 45, "cy": 18,
             "text": "姓名", "score": 0.9},
            {"x0": 150, "x1": 180, "y0": 5, "y1": 20, "cx": 165, "cy": 12,
             "text": "员", "score": 0.8},
            {"x0": 150, "x1": 180, "y0": 20, "y1": 35, "cx": 165, "cy": 28,
             "text": "工姓", "score": 0.8},
            {"x0": 210, "x1": 260, "y0": 5, "y1": 30, "cx": 235, "cy": 18,
             "text": "金额", "score": 0.9},
        ]
        refined = ox._refine_header_cells(items, None, band, intervals, cfg)
        cols, fc = ox.map_columns(refined, band, intervals, cfg)
        check("断行表头精识合成单框并归位到正确列",
              [c["header"] for c in cols] == ["姓名", "员工姓名", "金额"]
              and fc["name"] == 1 and fc["amount"] == 2,
              f"{[c['header'] for c in cols]} {fc}")

        ox.get_crop_engine = lambda: None

        def _same_cols(engine, img, specs, batch_size=None):
            out = []
            for x0, x1, y0, y1, scale in specs:
                cx = (x0 + x1) / 2
                out.append(("张三", 0.95) if cx < 100 else
                           (("6226090100262290", 0.95) if cx < 200 else ("100.00", 0.95)))
            return out

        ox.ocr_crop_scored_batch = _same_cols
        columns = [{"idx": 0, "interval": (0, 100), "header": "姓名"},
                   {"idx": 1, "interval": (100, 200), "header": "账号"},
                   {"idx": 2, "interval": (200, 300), "header": "金额"}]
        field_col = {"name": 0, "account": 1, "amount": 2}
        slight = [
            {"x0": 5, "x1": 115, "y0": 5, "y1": 30, "cx": 60, "cy": 18,
             "text": "张三", "score": 0.95},
            {"x0": 110, "x1": 190, "y0": 5, "y1": 30, "cx": 150, "cy": 18,
             "text": "6226090100262290", "score": 0.95},
            {"x0": 210, "x1": 260, "y0": 5, "y1": 30, "cx": 235, "cy": 18,
             "text": "100.00", "score": 0.95},
        ]
        diag_a = ox._new_scan_diag()
        ox._scan_rows(1, 1, None, [(0, 40)], intervals, columns, field_col,
                      slight, 0, cfg, diag_a)
        strong = [dict(it) for it in slight]
        strong[0].update({"x0": 5, "x1": 140, "cx": 72})
        diag_b = ox._new_scan_diag()
        ox._scan_rows(1, 1, None, [(0, 40)], intervals, columns, field_col,
                      strong, 0, cfg, diag_b)
        check("轻微越线的单元格不误判串列；跨两列显著重叠才计入串列风险",
              diag_a["cross_column_items"] == 0 and diag_b["cross_column_items"] == 1,
              f"{diag_a['cross_column_items']} / {diag_b['cross_column_items']}")
    finally:
        ox.ocr_header_cell_scored = orig_hdr
        ox.get_crop_engine = orig_getcrop

    print("[21] 截图行锚点切行带 / 多行表头合并 / 模板说明行过滤 / 一致不误标 ≠")
    from verifytool.ocr.layout import anchor_bands_from_column, intervals_from_header, fallback_grid
    from verifytool.extractors.rule_extractor import _is_template_meta_row
    hdr_split = [
        {"x0": 100, "x1": 150, "y0": 10, "y1": 22, "cx": 125, "cy": 16, "text": "员工姓"},
        {"x0": 112, "x1": 138, "y0": 24, "y1": 36, "cx": 125, "cy": 30, "text": "名"},
        {"x0": 200, "x1": 240, "y0": 12, "y1": 34, "cx": 220, "cy": 23, "text": "账号"},
        {"x0": 300, "x1": 340, "y0": 12, "y1": 34, "cx": 320, "cy": 23, "text": "金额"},
    ]
    iv_h = intervals_from_header(hdr_split, 400)
    check("多行折行表头合并为一个列区间（不被拆成两列）",
          len(iv_h) == 3 and iv_h[0][0] <= 125 <= iv_h[0][1] and iv_h[1][0] <= 220 <= iv_h[1][1],
          str(iv_h))

    # 多行字段（提交时间上下两行）场景：链式聚类会串行，账号锚点应切出完整 8 行互不重叠
    syn_items = []
    for r in range(8):
        yc = 60 + r * 34
        syn_items.append({"x0": 10, "x1": 30, "y0": yc - 8, "y1": yc + 8, "cx": 20, "cy": yc, "text": str(r + 1)})
        syn_items.append({"x0": 110, "x1": 210, "y0": yc - 8, "y1": yc + 8, "cx": 160, "cy": yc, "text": f"62284806266957{r:05d}"[:19]})
        syn_items.append({"x0": 200, "x1": 230, "y0": yc - 8, "y1": yc + 8, "cx": 215, "cy": yc, "text": "张三"})
        syn_items.append({"x0": 220, "x1": 290, "y0": yc - 10, "y1": yc, "cx": 255, "cy": yc - 5, "text": "2026-12-30"})
        syn_items.append({"x0": 220, "x1": 290, "y0": yc, "y1": yc + 10, "cx": 255, "cy": yc + 5, "text": "09:26:00"})
        syn_items.append({"x0": 300, "x1": 340, "y0": yc - 8, "y1": yc + 8, "cx": 320, "cy": yc, "text": "100.00"})
    ab = anchor_bands_from_column(syn_items, (0, 40), (110, 210), 400)
    overlap = any(ab[i][1] > ab[i + 1][0] for i in range(len(ab) - 1))
    fb_bands, _, _ = fallback_grid(syn_items)
    fb_overlap = any(fb_bands[i][1] > fb_bands[i + 1][0] for i in range(len(fb_bands) - 1))
    check("账号行锚点切出 8 个互不重叠行带，fallback_grid 也不重叠",
          len(ab) == 8 and not overlap and not fb_overlap,
          f"anchor={len(ab)} fb={len(fb_bands)}")

    # 模板说明行 / 示例行过滤
    fcol = {"name": 4, "account": 3, "amount": 8, "seq": 0}
    hdrs_t = ["序号", "* 资金预算编号", "* 付款方银行账号", "* 收款方银行账号",
              "* 收款方账户名称", "* 收款方开户行名称", "行别", "支付类型", "* 支付金额"]
    meta_vals = ["", "", "", "必填项：\n填写收款方账号", "必填项：\n填写账户名称",
                 "必填项：", "必填项：", "必填项：", "必填项：\n填写支付金额"]
    check("模板说明行与示例行不计入数据行，真实数据行保留",
          _is_template_meta_row(meta_vals, hdrs_t, fcol, cfg)
          and _is_template_meta_row(["说明"] + meta_vals[1:], hdrs_t, fcol, cfg)
          and _is_template_meta_row(["示例（示例数据勿删）", "ZJYS", "1111", "22222222", "第一建设公司", "x", "y", "z", "50,000"][:9], hdrs_t, fcol, cfg)
          and not _is_template_meta_row(["1", "YS", "1305", "6214833416345448", "王冠", "银行", "他行", "对外", "13770"], hdrs_t, fcol, cfg),
          "meta filter")

    # 低置信但值一致：mismatch=False（前端不画红 ≠）
    from verifytool.matching.matcher import compare_extractions as _cmp_ext
    r_eq1 = _rec("张三", "6226090100262290", "100.00", 0.6, source="ocr")
    for fv in r_eq1.fields.values():
        fv.notes = ["本地 OCR 风险页（column_risk）未经复核，已降级待确认"]
    r_eq2 = _rec("张三", "6226090100262290", "100.00", 1.0)
    res_eq = _cmp_ext(_ext([r_eq1], source="ocr"), _ext([r_eq2]), record_key=["account"])
    check("值一致但因风险页降级待确认时 diff_fields.mismatch=False",
          res_eq.items[0].status == "pending"
          and res_eq.items[0].diff_fields
          and all(d.get("mismatch") is False for d in res_eq.items[0].diff_fields.values()),
          str(res_eq.items[0].diff_fields))

    # 粘连框经裁剪拆解后不触发整页跨列风险连坐
    orig_crop_f = ox.ocr_crop_scored
    orig_ink_f = ox.crop_has_ink
    try:
        ox.crop_has_ink = lambda *a, **k: True
        ox.ocr_crop_scored = lambda eng, im, x0, x1, y0, y1, scale=2: (
            ("6226090100262290", 0.99) if x1 - x0 < 180 else ("开户行名", 0.99))
        b_rows = [(0, 40), (40, 80)]
        iv3 = [(0, 100), (100, 250), (250, 500), (500, 650)]
        cols4 = [{"idx": i, "interval": iv3[i], "header": h} for i, h in enumerate(["序号", "账号", "开户行", "金额"])]
        items_c = [
            {"x0": 10, "x1": 40, "y0": 45, "y1": 70, "cx": 25, "cy": 58, "text": "1", "score": 0.95},
            {"x0": 110, "x1": 260, "y0": 45, "y1": 70, "cx": 185, "cy": 58,
             "text": "6226090100262290开户行名", "score": 0.95},
            {"x0": 515, "x1": 600, "y0": 45, "y1": 70, "cx": 558, "cy": 58, "text": "100.00", "score": 0.95},
        ]
        d_c = ox._new_scan_diag()
        rows_c, _t, _c, _f = ox._scan_rows(
            1, 1, np.full((100, 700, 3), 255, dtype=np.uint8), b_rows, iv3,
            cols4, {"seq": 0, "account": 1, "amount": 3}, items_c, 1, cfg, d_c)
        check("跨列粘连框按列裁剪拆解后不计入 cross_column_items（不连坐整页降级）",
              d_c["cross_column_items"] == 0 and len(rows_c) == 1
              and rows_c[0].fields["account"].raw == "6226090100262290",
              f"{d_c['cross_column_items']} {d_c}")
    finally:
        ox.ocr_crop_scored = orig_crop_f
        ox.crop_has_ink = orig_ink_f

    print(f"\n共 {len(OK) + len(FAILED)} 项，通过 {len(OK)} 项")
    if FAILED:
        print("失败：", "；".join(FAILED))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
