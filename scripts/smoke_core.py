"""核心冒烟：xlsx 抽取 + 表头识别（PDF 表头走本地 OCR，离线可跑；xlsx 秒级）。"""
import os
import sys

V2 = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(V2, "core", "src"))

from verifytool import service  # noqa: E402

V1 = os.path.join(os.path.dirname(V2), "课酬支付信息核对")
XLSX = os.path.join(V1, "8067课酬支付-吴美贤36290.xlsx")
PDF = os.path.join(V1, "9月外聘教师酬金明细表1-36290.pdf")


def main():
    ext = service.extract_file(XLSX)
    print("xlsx:", ext.path)
    print("  headers:", ext.headers)
    print("  field_map:", ext.field_map)
    print("  records:", len(ext.records), "confidence:", ext.confidence)
    for r in ext.records[:2]:
        print("  row", r.row_no, {k: (v.raw, v.confidence, v.valid)
                                 for k, v in r.fields.items()})
    hdr = service.extract_headers(XLSX)
    print("xlsx headers:", hdr["field_col"])
    hdr2 = service.extract_headers(PDF)
    print("pdf headers:", hdr2["columns"][:10], "... total", len(hdr2["columns"]))
    print("pdf field_col:", hdr2["field_col"])


if __name__ == "__main__":
    main()
