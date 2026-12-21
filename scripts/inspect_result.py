"""查看 compare 结果 JSON 中的缺失/多出/差异行。"""
import json
import sys

path = sys.argv[1] if len(sys.argv) > 1 else "results/smoke_compare.json"
d = json.load(open(path, encoding="utf-8"))


def x(rec, field):
    return ((rec.get("fields") or {}).get(field) or {}).get("raw", "") if rec else ""


for it in d["items"]:
    if it["status"] == "ok":
        continue
    f1 = it.get("file1") or {}
    f2 = it.get("file2") or {}
    print(it["status"], "|", x(f1, "name"), "/", x(f2, "name"),
          "| f1acc=", x(f1, "account"), "| f2acc=", x(f2, "account"),
          "| f1amt=", x(f1, "amount"), "| f2amt=", x(f2, "amount"))
