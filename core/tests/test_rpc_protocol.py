"""stdio JSON-lines RPC 协议测试（真实子进程 sidecar，不启动本地 OCR / 不调用真实模型）。"""
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CORE = os.path.dirname(HERE)
V2 = os.path.dirname(CORE)
V1 = os.path.join(os.path.dirname(V2), "课酬支付信息核对")

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ok = []


def check(name, cond, detail=""):
    ok.append((name, cond))
    print(("  ✓ " if cond else "  ✘ ") + name + (f"  [{detail}]" if detail else ""))


def main():
    env = dict(os.environ)
    env["PYTHONPATH"] = os.path.join(CORE, "src")
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.Popen(
        [sys.executable, "-X", "utf8", "-m", "verifytool", "serve"],
        cwd=CORE, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, encoding="utf-8", bufsize=1)

    def call(req_id, method, params=None):
        proc.stdin.write(json.dumps({"id": req_id, "method": method,
                                     "params": params or {}}, ensure_ascii=False) + "\n")
        proc.stdin.flush()
        while True:
            line = proc.stdout.readline()
            msg = json.loads(line)
            # 事件行（progress 等，无 id）是穿插在响应之间的，跳过
            if "event" in msg and "id" not in msg:
                continue
            return msg

    try:
        r = call("1", "ping")
        check("ping 返回 pong 且版本 3.0.2",
              r.get("ok") and r["result"].get("pong") is True
              and r["result"].get("version") == "3.0.2", str(r.get("result")))

        r = call("2", "model_info")
        mi = r.get("result") or {}
        mi_text = json.dumps(mi, ensure_ascii=False)
        check("model_info 仅返回 Qwen 字段（agent_model/model/base_url/has_api_key）",
              r.get("ok") and set(mi.keys()) == {"configured", "base_url", "model",
                                                 "agent_model", "has_api_key"}
              and "mineru_model" not in mi_text.lower()
              and bool(mi.get("agent_model")) and mi.get("model") == mi.get("agent_model"),
              str(sorted(mi.keys())))
        check("model_info 不含明文 api_key（仅 has_api_key 布尔标记）",
              "api_key" not in mi and isinstance(mi.get("has_api_key"), bool)
              and "unit-test" not in mi_text,
              str(sorted(mi.keys())))

        xlsx = os.path.join(V1, "8067课酬支付-吴美贤36290.xlsx")
        if os.path.isfile(xlsx):
            r = call("3", "headers", {"path": xlsx})
            fc = (r.get("result") or {}).get("field_col") or {}
            check("headers 返回表格字段映射",
                  r.get("ok") and fc.get("name") == "收款户名" and fc.get("amount") == "付款金额",
                  str(fc))
            check("headers 返回表格数据条数",
                  (r.get("result") or {}).get("row_count") == 32,
                  str((r.get("result") or {}).get("row_count")))
            r = call("3a", "inspect", {"path": xlsx})
            insp = r.get("result") or {}
            check("inspect 返回列数与数据条数",
                  r.get("ok") and insp.get("row_count") == 32
                  and len(insp.get("columns") or []) >= 3,
                  f"rows={insp.get('row_count')} cols={len(insp.get('columns') or [])}")
            r = call("3b", "infer_mapping", {"file1": [xlsx], "file2": [xlsx], "use_ai": False})
            inf = r.get("result") or {}
            check("infer_mapping 返回两侧字段映射",
                  r.get("ok") and inf.get("file1", {}).get("name") == "收款户名"
                  and inf.get("file2", {}).get("amount") == "付款金额"
                  and inf.get("sources", {}).get("file1", {}).get("name") == "auto",
                  str(inf.get("file1")))
            r = call("4", "extract", {"path": xlsx})
            res = r.get("result") or {}
            check("extract 返回 32 条记录且每条带 source/confidence",
                  r.get("ok") and len(res.get("records") or []) == 32 and
                  all("source" in fv and "confidence" in fv
                      for rec in res["records"] for fv in rec["fields"].values()),
                  f"rows={len(res.get('records') or [])}")
            r = call("5", "compare", {
                "file1": [xlsx], "file2": [xlsx],
                "record_key": ["account"], "use_ai": False,
                "cfg_overrides": {"thresholds": {"confidence_low": 0.8},
                                  "ocr": {"always_crosscheck": True}},
            })
            s = (r.get("result") or {}).get("summary") or {}
            check("compare xlsx×xlsx 32/32 一致且合计对平（cfg_overrides 含 ocr 段可合并）",
                  r.get("ok") and s.get("total") == 32 and s.get("ok") == 32 and
                  s.get("file1_amount_total") == "36290" and s.get("file2_amount_total") == "36290",
                  str(s))
            check("compare 以文件1 为主体（unmatched=0，file2_only=0）",
                  s.get("unmatched") == 0 and s.get("file2_only") == 0, str(s))
        else:
            print(f"  - 跳过 RPC 夹具测试（找不到 xlsx）：{xlsx}")

        r = call("6", "no_such_method")
        check("未知方法返回 ok=false + 结构化错误",
              r.get("ok") is False and "message" in (r.get("error") or {}),
              str(r.get("error"))[:100])

        r = call("7", "shutdown")
        check("shutdown 正常返回", r.get("ok") is True)
        proc.wait(timeout=10)
        check("进程退出码 0", proc.returncode == 0, str(proc.returncode))
    finally:
        if proc.poll() is None:
            proc.kill()

    failed = [n for n, c in ok if not c]
    print(f"\n共 {len(ok)} 项，通过 {len(ok) - len(failed)} 项")
    if failed:
        print("失败：", "；".join(failed))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
