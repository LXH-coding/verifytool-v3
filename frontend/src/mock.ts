import type { CompareResult, FieldValue, HeadersInfo, InspectInfo, InferredMapping, RowRecord } from "./types";

const fv = (raw: string, source = "rule", confidence = 1.0, valid: boolean | null = true): FieldValue => ({
  raw,
  normalized: raw,
  source,
  confidence,
  valid,
  notes: [],
});

const rec = (row_no: number, name: string, account: string, amount: string, source = "rule", conf = 1.0): RowRecord => ({
  row_no,
  page: source === "mineru" ? Math.ceil(row_no / 18) : null,
  src_file: "",
  fields: {
    name: fv(name, source, conf, null),
    account: fv(account, source, conf, true),
    amount: fv(amount, source, conf, true),
  },
  source,
  confidence: conf,
  raw_cols: {},
  meta: {},
});

const XLSX_COLS = ["付款金额", "收款账号", "收款户名", "收款行联行号", "用途"];
const PDF_COLS = ["序号", "培训班名称", "时间", "授课师资", "银行名称", "银行账号", "税后金额"];

export async function mockPickFiles(kind: "file1" | "file2"): Promise<string[]> {
  return kind === "file1"
    ? ["C:\\示例\\9月外聘教师酬金明细表1-36290.pdf"]
    : ["C:\\示例\\8067课酬支付-吴美贤36290.xlsx"];
}

export async function mockRpc<T = any>(method: string, params: Record<string, any> = {}): Promise<T> {
  if (method === "headers") {
    const isTable = String(params.path || "").toLowerCase().endsWith(".xlsx");
    const info: HeadersInfo = isTable
      ? {
          kind: "table", columns: XLSX_COLS,
          field_col: { name: "收款户名", account: "收款账号", amount: "付款金额" },
          row_count: 32,
          sheets: [{ name: "Sheet1", headers: XLSX_COLS, field_col: { name: "收款户名", account: "收款账号", amount: "付款金额" }, row_count: 32 }],
        }
      : {
          kind: "pdf", columns: PDF_COLS,
          field_col: { name: "授课师资", account: "银行账号", amount: "税后金额" },
          row_count: null,
        };
    return info as unknown as T;
  }
  if (method === "inspect") {
    const isTable = String(params.path || "").toLowerCase().endsWith(".xlsx");
    const info: InspectInfo = isTable
      ? {
          path: params.path, name: "示例.xlsx", kind: "table", source: "rule", sheet: "Sheet1",
          sheet_name: "Sheet1", columns: XLSX_COLS,
          field_col: { name: "收款户名", account: "收款账号", amount: "付款金额" },
          sheets: [{ name: "Sheet1", headers: XLSX_COLS, field_col: { name: "收款户名", account: "收款账号", amount: "付款金额" }, row_count: 32 }],
          row_count: 32, pages: 1,
        }
      : {
          path: params.path, name: "示例.pdf", kind: "pdf", source: "mineru", sheet: "", sheet_name: "",
          columns: PDF_COLS, field_col: { name: "授课师资", account: "银行账号", amount: "税后金额" },
          sheets: [], row_count: 32, pages: 2,
        };
    return info as unknown as T;
  }
  if (method === "infer_mapping") {
    const inf: InferredMapping = {
      file1: { name: "授课师资", account: "银行账号", amount: "税后金额" },
      file2: { name: "收款户名", account: "收款账号", amount: "付款金额" },
      confidence: {
        file1: { name: 1, account: 1, amount: 0.88 },
        file2: { name: 1, account: 1, amount: 0.88 },
      },
      sources: {
        file1: { name: "auto", account: "auto", amount: "auto" },
        file2: { name: "auto", account: "auto", amount: "auto" },
      },
      evidence: {
        file1: {
          name: "表头线索：「授课师资」≈授课师资 / 「收款户名」≈收款户名；两侧有 32 个相同值（重合 100%）",
          account: "内容格式：账号特征 文件1 100% / 文件2 100%；两侧有 32 个相同值（重合 100%）",
          amount: "表头线索：「税后金额」≈税后金额 / 「付款金额」≈付款金额；内容格式：金额特征 100%",
        },
        file2: {
          name: "表头线索：「授课师资」≈授课师资 / 「收款户名」≈收款户名；两侧有 32 个相同值（重合 100%）",
          account: "内容格式：账号特征 文件1 100% / 文件2 100%；两侧有 32 个相同值（重合 100%）",
          amount: "表头线索：「税后金额」≈税后金额 / 「付款金额」≈付款金额；内容格式：金额特征 100%",
        },
      },
      used_ai: false,
      ai_error: null,
    };
    return inf as unknown as T;
  }
  if (method === "compare") {
    const r1 = rec(1, "白真智", "6226090100262290", "5900", "mineru", 0.99);
    const r2 = rec(1, "白真智", "6226090100262290", "5900", "rule", 1.0);
    const r3a = rec(2, "于延俊", "6217000010033455851", "5900", "mineru", 0.99);
    const r3b = rec(2, "于延俊", "6217000010033455851", "5900", "rule", 1.0);
    const r4a = rec(3, "雷汉文", "6214850202907611", "8000", "mineru", 0.62);
    const r4b = rec(3, "雷汉文", "6214850202907611", "8100", "rule", 1.0);
    const r5a = rec(4, "田野", "6222020302030187587", "400", "mineru", 0.99);
    const r5b = rec(4, "田野", "6222020302030187587", "400", "rule", 1.0);
    const r6a = rec(5, "王征", "6217003320055528478", "1200", "mineru", 0.99);
    const res: CompareResult = {
      items: [
        { status: "ok", reason: "", score: 1, row_file2: 1, file1: r1, file2: r2, diff_fields: {}, pair_method: "key" },
        { status: "ok", reason: "", score: 1, row_file2: 2, file1: r3a, file2: r3b, diff_fields: {}, pair_method: "key" },
        { status: "pending", reason: "低置信字段（阈值 0.80），不直接判差异，进入确认队列：金额不一致：文件1「8000」 / 文件2「8100」", score: 0.85, row_file2: 3, file1: r4a, file2: r4b, diff_fields: { amount: { file1: r4a.fields.amount, file2: r4b.fields.amount, low_confidence: true, reason: "金额不一致" } }, pair_method: "key" },
        { status: "ok", reason: "", score: 1, row_file2: 4, file1: r5a, file2: r5b, diff_fields: {}, pair_method: "key" },
        { status: "unmatched", reason: "文件2 中未找到匹配记录（记录键（'6217003320055528478',）），姓名兜底也未找到唯一对应记录", score: 0, row_file2: null, file1: r6a, file2: null, diff_fields: {}, pair_method: "key" },
      ],
      summary: { total: 5, ok: 3, diff: 0, pending: 1, suspect: 0, unmatched: 1, file2_only: 1, file1_amount_total: "21400", file2_amount_total: "29900" },
      diagnostics: {
        alignment: { mode: "keyed", key_fields: ["account"], warnings: [], secondary_pairs: 0, file2_only: 1 },
        sanity_notes: [{ level: "info", text: "文件2 另有 1 条记录未在文件1 中出现，已按基准侧多余记录处理，不计入问题。" }],
      },
      meta: {},
    };
    return res as unknown as T;
  }
  if (method === "export") {
    return { path: params.out_path || "核对报告.xlsx" } as unknown as T;
  }
  throw new Error(`mock 未实现：${method}`);
}
