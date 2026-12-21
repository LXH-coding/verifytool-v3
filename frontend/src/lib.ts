import type { Mapping } from "./types";

export const KIND_LABEL: Record<string, string> = { table: "表格", pdf: "PDF", image: "图片" };

export const baseName = (p: string) => (p.split(/[\\/]/).pop() || p);

export const kindOf = (p: string): string => {
  const e = (p.split(".").pop() || "").toLowerCase();
  if (["xlsx", "xlsm", "xls", "csv"].includes(e)) return "table";
  if (e === "pdf") return "pdf";
  if (["png", "jpg", "jpeg", "bmp", "tif", "tiff"].includes(e)) return "image";
  return e || "file";
};

export const errText = (e: any): string => {
  if (typeof e === "string") return e;
  if (e && typeof e === "object") return e.message || e.error || JSON.stringify(e);
  return String(e);
};

export const fmtTime = () => {
  const d = new Date();
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}${p(d.getMonth() + 1)}${p(d.getDate())}_${p(d.getHours())}${p(d.getMinutes())}${p(d.getSeconds())}`;
};

export const pct = (v: number | null | undefined): string => `${Math.round((v ?? 0) * 100)}%`;

export const fmtBytes = (n: number | null | undefined): string => {
  const v = Number(n || 0);
  if (!v) return "—";
  if (v < 1024) return `${v} B`;
  if (v < 1024 * 1024) return `${(v / 1024).toFixed(1)} KB`;
  return `${(v / 1024 / 1024).toFixed(1)} MB`;
};

export const fmtDateTime = (ts: number | null | undefined): string => {
  if (!ts) return "尚未检查";
  const d = new Date(ts * 1000);
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
};

export const emptyMapping = (): Mapping => ({
  name: [null, null], account: [null, null], amount: [null, null],
});

export const isEmptyMapping = (m: Mapping): boolean =>
  !m.name[0] && !m.account[0] && !m.amount[0];
