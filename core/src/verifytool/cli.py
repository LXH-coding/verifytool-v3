"""verifytool 内部调试/回归 CLI（真正交付形态是 Tauri 桌面程序；本 CLI 仅作开发验证）。"""
from __future__ import annotations

import argparse
import json
import os
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass


def _dump_json(obj, path):
    if not path:
        return
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2, default=str)
    print(f"JSON 已写入：{path}")


def cmd_extract(args):
    from . import service
    from .config import load_config
    cfg = load_config()
    always = bool((cfg.get("ocr") or {}).get("always_crosscheck", False))
    gateway = None
    if args.ai or always:
        from .model.http_gateway import make_gateway
        gateway = make_gateway()
    if gateway is not None:
        ext = service.extract_file_with_ai(args.path, cfg=cfg, sheet=args.sheet,
                                           dpi=args.dpi, gateway=gateway)
    else:
        ext = service.extract_file(args.path, cfg=cfg, sheet=args.sheet, dpi=args.dpi)
    print(f"路径: {ext.path}  类型: {ext.kind}  sheet: {ext.sheet_name}")
    print(f"列: {ext.headers}")
    print(f"字段映射: {ext.field_map}")
    print(f"记录: {len(ext.records)} 行  页/段: {ext.pages}  置信度: {ext.confidence:.3f}")
    for r in ext.records[:5]:
        print("  ", {k: (v.raw, round(v.confidence, 2), v.valid)
                     for k, v in r.fields.items()})
    _dump_json(ext.to_dict(), args.json_out)
    return 0


def cmd_headers(args):
    from . import service
    info = service.extract_headers(args.path, dpi=args.dpi)
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


def cmd_compare(args):
    from . import service
    from .config import load_config
    from .model.http_gateway import make_gateway
    from .export import export_report
    mapping = None
    if args.mapping:
        try:
            mapping = json.loads(args.mapping)
        except Exception as e:
            print(f"--mapping 不是合法 JSON：{e}", file=sys.stderr)
            return 2
    record_key = None
    if args.record_key is not None:
        record_key = [k.strip() for k in args.record_key.split(",") if k.strip()]
    cfg = load_config()
    always = bool((cfg.get("ocr") or {}).get("always_crosscheck", False))
    use_ai = bool(args.ai) and not args.no_ai
    gateway = make_gateway() if ((use_ai or always) and not args.no_ai) else None
    f1_sheets = {args.file1: args.file1_sheet} if args.file1_sheet else {}
    f2_sheets = {args.file2: args.file2_sheet} if args.file2_sheet else {}
    result = service.compare_files(
        [args.file1], [args.file2], file1_sheets=f1_sheets, file2_sheets=f2_sheets,
        mapping=mapping, record_key=record_key, cfg=cfg, dpi=args.dpi,
        gateway=gateway, use_ai=use_ai,
    )
    for it in result.items:
        if it.status != "ok":
            names = []
            if it.file1:
                names.append("文件1:" + str(it.file1.fields.get("name").raw if it.file1.fields.get("name") else ""))
            if it.file2:
                names.append("文件2:" + str(it.file2.fields.get("name").raw if it.file2.fields.get("name") else ""))
            print(f"[{it.status}] {' '.join(names)}  {it.reason}")
    print("统计:", json.dumps(result.summary, ensure_ascii=False, default=str))
    for n in result.diagnostics.get("sanity_notes") or []:
        print(f"[{n['level']}] {n['text']}")
    if args.out:
        ctx = {
            "file1_files": os.path.basename(args.file1),
            "file2_files": os.path.basename(args.file2),
            "file2_sheet": args.file2_sheet or "",
            "col_names": {
                "file1": (result.meta.get("file1") or {}).get("field_map"),
                "file2": (result.meta.get("file2") or {}).get("field_map"),
            },
            "file1_declared_total": (result.meta.get("file1") or {}).get("declared_total"),
            "file2_declared_total": (result.meta.get("file2") or {}).get("declared_total"),
            "file1_sources": (result.meta.get("file1") or {}).get("sources"),
            "file2_sources": (result.meta.get("file2") or {}).get("sources"),
        }
        export_report(args.out, result, ctx)
        print(f"报告已写入：{args.out}")
    _dump_json(result.to_dict(), args.json_out)
    return 0


def cmd_model_info(_args):
    from .config import load_model_defaults
    d = load_model_defaults()
    agent_model = d.get("agent_model") or d.get("model") or ""
    # 不输出密钥内容（哪怕掩码片段）；只返回是否已配置
    print(json.dumps({
        "configured": bool(d.get("base_url") and agent_model),
        "base_url": d.get("base_url", ""),
        "model": agent_model,
        "agent_model": agent_model,
        "has_api_key": bool(d.get("api_key")),
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_serve(_args):
    from .config import load_config
    from .rpc.server import RpcServer
    from .storage import TaskStore
    store = None
    db_path = os.environ.get("VERIFYTOOL_DB")
    if db_path:
        store = TaskStore(db_path)
    return RpcServer(cfg=load_config(), store=store).serve()


def build_parser():
    p = argparse.ArgumentParser(prog="verifytool", description="通用核对工具 v2 核心（调试 CLI）")
    sub = p.add_subparsers(dest="cmd", required=True)

    pe = sub.add_parser("extract", help="抽取单个文件为 Extraction")
    pe.add_argument("path")
    pe.add_argument("--sheet")
    pe.add_argument("--dpi", type=int, default=300)
    pe.add_argument("--ai", action="store_true")
    pe.add_argument("--json", dest="json_out")
    pe.set_defaults(func=cmd_extract)

    ph = sub.add_parser("headers", help="快速表头预识别")
    ph.add_argument("path")
    ph.add_argument("--dpi", type=int, default=300)
    ph.set_defaults(func=cmd_headers)

    pc = sub.add_parser("compare", help="端到端比对两个文件")
    pc.add_argument("file1", help="文件1（明细表/被查找侧）")
    pc.add_argument("file2", help="文件2（基准侧）")
    pc.add_argument("--file1-sheet")
    pc.add_argument("--file2-sheet")
    pc.add_argument("--dpi", type=int, default=300)
    pc.add_argument("--mapping", help="JSON：{field: column} 或 {file1: {...}, file2: {...}}")
    pc.add_argument("--record-key", help="记录键字段列表，逗号分隔（如 account 或 account,name）")
    pc.add_argument("--out", help="导出 xlsx 报告路径")
    pc.add_argument("--json", dest="json_out")
    pc.add_argument("--ai", action="store_true", help="启用模型兜底（低置信/失败时）")
    pc.add_argument("--no-ai", action="store_true")
    pc.set_defaults(func=cmd_compare)

    pi = sub.add_parser("model-info", help="显示内置模型配置（不显示 key）")
    pi.set_defaults(func=cmd_model_info)

    ps = sub.add_parser("serve", help="stdio JSON-lines RPC（Tauri sidecar）")
    ps.set_defaults(func=cmd_serve)
    return p


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
