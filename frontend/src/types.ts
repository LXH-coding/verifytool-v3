export type FieldKey = "name" | "account" | "amount";

export type FieldValue = {
  raw: string;
  normalized: string;
  source: string;
  confidence: number;
  valid: boolean | null;
  notes: string[];
};

export type RowRecord = {
  row_no: number;
  page: number | null;
  src_file: string;
  fields: Record<string, FieldValue>;
  source: string;
  confidence: number;
  raw_cols: Record<string, string>;
  meta: Record<string, any>;
};

export type Extraction = {
  path: string;
  kind: string;
  sheet_name: string;
  headers: string[];
  field_map: Record<string, string | null>;
  records: RowRecord[];
  declared_total: FieldValue | null;
  pages: number;
  source: string;
  confidence: number;
  diagnostics: Record<string, any>;
  diagnostics_extra?: Record<string, any>;
};

export type CompareItem = {
  status: string;
  reason: string;
  score: number;
  row_file2: number | null;
  file1: RowRecord | null;
  file2: RowRecord | null;
  diff_fields: Record<string, FieldDiff>;
  pair_method?: string;
};

export type FieldDiff = {
  file1: FieldValue;
  file2: FieldValue;
  low_confidence: boolean;
  reason: string;
};

export type CompareResult = {
  items: CompareItem[];
  summary: Record<string, any>;
  diagnostics: Record<string, any>;
  meta: Record<string, any>;
};

export type SheetInfo = {
  name: string;
  headers: string[];
  field_col: Record<string, string | null>;
  row_count?: number;
};

export type HeadersInfo = {
  kind: string;
  columns: string[];
  field_col: Record<string, string | null>;
  sheets?: SheetInfo[];
  row_count?: number | null;
};

export type InspectInfo = {
  path: string;
  name: string;
  kind: string;
  source: string;
  sheet: string;
  sheet_name: string;
  columns: string[];
  field_col: Record<string, string | null>;
  sheets: SheetInfo[];
  row_count: number;
  pages: number;
  fallback?: string;
  ocr_error?: string;
};

export type FileItem = {
  path: string;
  name: string;
  kind: string;
  sheets?: SheetInfo[];
  columns?: string[];
  field_col?: Record<string, string | null>;
  sheet?: string;
  loading?: boolean;
  counting?: boolean;
  error?: string;
  row_count?: number | null;
  pages?: number;
  source?: string;
};

export type Mapping = {
  name: [string | null, string | null];
  account: [string | null, string | null];
  amount: [string | null, string | null];
};

export type MapSlotMeta = {
  source: string; // auto | header | ai | manual | none
  confidence: number;
  evidence: string;
};

export type InferredMapping = {
  file1: Record<FieldKey, string | null>;
  file2: Record<FieldKey, string | null>;
  confidence: { file1: Record<FieldKey, number>; file2: Record<FieldKey, number> };
  sources: { file1: Record<FieldKey, string>; file2: Record<FieldKey, string> };
  evidence: { file1: Record<FieldKey, string>; file2: Record<FieldKey, string> };
  used_ai: boolean;
  ai_error?: string | null;
};

export type ModelConfig = {
  base_url: string;
  model: string;
  agent_model?: string;
  has_api_key: boolean;
  api_key_masked: string;
};

export type ModelTarget = "agent";

export type ModelConnection = {
  target?: ModelTarget | string;
  state: "connected" | "unreachable" | "error" | "unconfigured";
  latency_ms: number | null;
  error: string | null;
  endpoint: string;
  model: string;
  checked_at: number;
};

export type UpdateRelease = {
  version: string;
  notes: string;
  published_at: string;
  filename: string;
  size: number;
  sha256: string;
  html_url: string;
  source: string;
};

export type UpdateProgress = {
  status?: string;
  downloaded: number;
  total: number;
  percent: number;
};

export type UpdateSnapshot = {
  status: string;
  error: string | null;
  release: UpdateRelease | null;
  download_path: string | null;
  progress: UpdateProgress | null;
  last_checked: number;
  current_version: string;
  pending_on_exit: boolean;
  can_install: boolean;
};

export type UpdateSettings = {
  auto_check?: boolean;
  mode?: "confirm" | "auto" | string;
};

export type AppSettings = {
  minimize_to_tray: boolean;
  close_to_tray: boolean;
  autostart: boolean;
  hotkey_enabled: boolean;
  hotkey: string;
  confidence_low: number;
  record_key: string;
  ocr_always_crosscheck: boolean;
  model?: {
    base_url?: string;
    model?: string;
    agent_model?: string;
    api_key?: string;
  };
  update?: UpdateSettings;
  last_update_check?: number;
};

export const FIELD_KEYS: FieldKey[] = ["name", "account", "amount"];

export const STATUS_LABEL: Record<string, string> = {
  ok: "一致",
  diff: "差异",
  pending: "待确认",
  suspect: "疑似",
  unmatched: "文件2中未找到",
  missing: "文件2有文件1无",
  extra: "文件1有文件2无",
};

export const PROBLEM_STATUSES = ["diff", "pending", "suspect", "unmatched"];

export const FIELD_LABEL: Record<string, string> = {
  name: "姓名",
  account: "账号",
  amount: "金额",
  seq: "序号",
};

export const SOURCE_LABEL: Record<string, string> = {
  rule: "规则",
  text: "文本层",
  ocr: "本地 OCR",
  model: "Qwen",
};

export const MAP_SOURCE_LABEL: Record<string, string> = {
  auto: "自动",
  header: "表头",
  ai: "模型",
  manual: "手动",
  none: "未匹配",
};
