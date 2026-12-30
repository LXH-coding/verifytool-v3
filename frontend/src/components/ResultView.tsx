import React, { useEffect, useMemo, useRef, useState } from "react";
import { FIELD_LABEL, FIELD_KEYS, PROBLEM_STATUSES, SOURCE_LABEL, STATUS_LABEL } from "../types";
import type { CompareItem, CompareResult, FieldValue, Mapping } from "../types";
import { pct } from "../lib";
import { Icon, StatusBadge } from "./ui";

export type ResultTab = "problems" | "ok" | "all";

type Props = {
  result: CompareResult;
  mapping?: Mapping;
  tab: ResultTab;
  onTab: (t: ResultTab) => void;
  statusFilter: string;
  onStatusFilter: (s: string) => void;
  onPick: (item: CompareItem) => void;
};

function FieldCell({
  fv, diff, low, missing,
}: { fv?: FieldValue | null; diff?: boolean; low?: boolean; missing?: boolean }) {
  if (missing) return <span className="cell-missing">未找到</span>;
  if (!fv) return <span className="muted">—</span>;
  const empty = !fv.raw;
  const tip = `来源 ${SOURCE_LABEL[fv.source] || fv.source} · 置信度 ${pct(fv.confidence)}${fv.notes?.length ? " · " + fv.notes.join("；") : ""}`;
  return (
    <span
      className={`cell-val ${diff ? "is-diff" : ""}`}
      title={`${fv.raw || "（空）"} · ${tip}`}
    >
      {empty ? <span className="muted">（空）</span> : fv.raw}
      {diff && <span className="diff-flag" aria-label="不一致">≠</span>}
      {low && <span className="low-flag">低置信</span>}
    </span>
  );
}

export default function ResultView({
  result, mapping, tab, onTab, statusFilter, onStatusFilter, onPick,
}: Props) {
  const items = result.items || [];
  const s = result.summary || {};
  const count = (st: string) => items.filter((i) => i.status === st).length;
  const ok = s.ok ?? count("ok");
  const diff = s.diff ?? count("diff");
  const pending = s.pending ?? count("pending");
  const suspect = s.suspect ?? count("suspect");
  const unmatched = s.unmatched ?? count("unmatched");
  const problemCount = diff + pending + suspect + unmatched;
  const total = s.total ?? items.length;
  const file2Only = s.file2_only ?? 0;
  const notes: { level: string; text: string }[] = result.diagnostics?.sanity_notes || [];

  const statusCounts: Record<string, number> = { diff, pending, suspect, unmatched };

  const filtered = useMemo(() => {
    let list = items;
    if (tab === "problems") {
      list = list.filter((i) => PROBLEM_STATUSES.includes(i.status));
      if (statusFilter !== "all") list = list.filter((i) => i.status === statusFilter);
    } else if (tab === "ok") {
      list = list.filter((i) => i.status === "ok");
    }
    return list;
  }, [items, tab, statusFilter]);

  const [activeRow, setActiveRow] = useState(0);
  const tbodyRef = useRef<HTMLTableSectionElement>(null);
  useEffect(() => {
    if (activeRow >= filtered.length) {
      setActiveRow(Math.max(0, filtered.length - 1));
    }
  }, [filtered.length, activeRow]);
  const focusRow = (idx: number) => {
    if (!filtered.length) return;
    const next = Math.max(0, Math.min(filtered.length - 1, idx));
    setActiveRow(next);
    const rows = tbodyRef.current?.querySelectorAll<HTMLTableRowElement>("tr");
    rows?.[next]?.focus();
  };

  const file1FieldMap = (result.meta?.file1?.field_map || {}) as Record<string, string | null | undefined>;
  const file2FieldMap = (result.meta?.file2?.field_map || {}) as Record<string, string | null | undefined>;
  const colLabel = (side: 1 | 2, field: "name" | "account" | "amount") => {
    const idx = side === 1 ? 0 : 1;
    const map = side === 1 ? file1FieldMap : file2FieldMap;
    return mapping?.[field]?.[idx] || map[field] || FIELD_LABEL[field];
  };

  const filterOptions = [
    { key: "all", label: "全部问题", count: problemCount },
    ...PROBLEM_STATUSES.map((st) => ({ key: st, label: STATUS_LABEL[st], count: statusCounts[st] || 0 })),
  ].filter((o) => o.key === "all" || o.count > 0);

  return (
    <div className="result-card">
      {notes.length > 0 && (
        <div className="notes" role="status">
          {notes.map((n, i) => (
            <div key={i} className={`note ${n.level === "warn" ? "note-warn" : "note-info"}`}>
              <Icon name={n.level === "warn" ? "alert" : "info"} size={15} />
              <span>{n.text}</span>
            </div>
          ))}
        </div>
      )}

      <div className="summary-bar">
        <div className="summary-metrics" role="group" aria-label="核对结果分类">
          <button
            type="button"
            className={`sum-metric ${tab === "all" ? "is-on" : ""}`}
            aria-pressed={tab === "all"}
            onClick={() => onTab("all")}
          >
            <span className="sum-metric-label">文件1 记录</span>
            <span className="sum-metric-value">{total}</span>
            <span className="sum-metric-unit">条</span>
          </button>
          <button
            type="button"
            className={`sum-metric sum-problem ${problemCount > 0 ? "has-problem" : ""} ${tab === "problems" ? "is-on" : ""}`}
            aria-pressed={tab === "problems"}
            onClick={() => onTab("problems")}
          >
            <span className="sum-metric-label">对不上</span>
            <span className="sum-metric-value">{problemCount}</span>
            <span className="sum-metric-unit">条</span>
            <span className="sum-metric-note">
              {problemCount > 0
                ? `差异 ${diff} · 待确认 ${pending} · 疑似 ${suspect} · 未找到 ${unmatched}`
                : "全部对上"}
            </span>
          </button>
          <button
            type="button"
            className={`sum-metric sum-ok ${ok > 0 ? "has-ok" : ""} ${tab === "ok" ? "is-on" : ""}`}
            aria-pressed={tab === "ok"}
            onClick={() => onTab("ok")}
          >
            <span className="sum-metric-label">一致</span>
            <span className="sum-metric-value">{ok}</span>
            <span className="sum-metric-unit">条</span>
          </button>
          <div className="sum-metric sum-neutral">
            <span className="sum-metric-label">文件2 另有</span>
            <span className="sum-metric-value">{file2Only}</span>
            <span className="sum-metric-unit">条</span>
            <span className="sum-metric-note">不计入问题</span>
          </div>
        </div>
        {tab === "problems" && problemCount > 0 && (
          <div className="filter-chips" role="group" aria-label="按问题类型筛选">
            {filterOptions.map((o) => (
              <button
                key={o.key}
                type="button"
                className="filter-chip"
                aria-pressed={statusFilter === o.key}
                onClick={() => onStatusFilter(o.key)}
              >
                {o.label} <span className="fc-count">{o.count}</span>
              </button>
            ))}
          </div>
        )}
        <span className="sum-money">
          文件1 合计 <b>{s.file1_amount_total ?? "—"}</b>
          <span className="dot-sep" aria-hidden="true">·</span>
          文件2 合计 <b>{s.file2_amount_total ?? "—"}</b>
        </span>
      </div>

      {filtered.length === 0 ? (
        <div className="empty-inline">
          {tab === "problems" && problemCount === 0 ? (
            <>
              <Icon name="check" size={18} />
              <span>文件1 的记录全部对上，没有发现对不上的地方。</span>
            </>
          ) : tab === "ok" && ok === 0 ? (
            <span>还没有一致的记录，切到「对不上」查看需要处理的行。</span>
          ) : (
            <span>该分类下没有记录。</span>
          )}
        </div>
      ) : (
        <div className="table-wrap">
          <table className="result-table">
            <caption className="sr-only">核对结果明细表（文件1 共 {total} 条；点击行或按 Enter 查看字段明细）</caption>
            <thead>
              <tr>
                <th scope="col">状态</th>
                <th scope="col" className="num">文件1 行</th>
                <th scope="col">文件1 · {colLabel(1, "name")}</th>
                <th scope="col">文件2 · {colLabel(2, "name")}</th>
                <th scope="col">文件1 · {colLabel(1, "account")}</th>
                <th scope="col">文件2 · {colLabel(2, "account")}</th>
                <th scope="col" className="num">文件1 · {colLabel(1, "amount")}</th>
                <th scope="col" className="num">文件2 · {colLabel(2, "amount")}</th>
                <th scope="col">原因</th>
              </tr>
            </thead>
            <tbody
              ref={tbodyRef}
              onKeyDown={(e) => {
                if (e.key === "ArrowDown") { e.preventDefault(); focusRow(activeRow + 1); }
                else if (e.key === "ArrowUp") { e.preventDefault(); focusRow(activeRow - 1); }
                else if (e.key === "Home") { e.preventDefault(); focusRow(0); }
                else if (e.key === "End") { e.preventDefault(); focusRow(filtered.length - 1); }
              }}
            >
              {filtered.map((it, i) => {
                const r1 = it.file1;
                const r2 = it.file2;
                const rowNo = r1?.row_no ?? it.row_file2 ?? "—";
                const noFile2 = !r2;
                return (
                  <tr
                    key={i}
                    className={`row-${it.status}`}
                    tabIndex={i === activeRow ? 0 : -1}
                    title="点击查看详情"
                    onClick={() => onPick(it)}
                    onFocus={() => setActiveRow(i)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" || e.key === " ") {
                        e.preventDefault();
                        onPick(it);
                      }
                    }}
                  >
                    <td><StatusBadge status={it.status} /></td>
                    <td className="num">{rowNo}</td>
                    <td>
                      <FieldCell
                        fv={r1?.fields?.name} diff={it.diff_fields?.name?.mismatch !== false && !!it.diff_fields?.name}
                        low={!!it.diff_fields?.name?.low_confidence}
                      />
                    </td>
                    <td>
                      <FieldCell
                        fv={r2?.fields?.name} diff={it.diff_fields?.name?.mismatch !== false && !!it.diff_fields?.name}
                        low={!!it.diff_fields?.name?.low_confidence} missing={noFile2}
                      />
                    </td>
                    <td className="mono">
                      <FieldCell
                        fv={r1?.fields?.account} diff={it.diff_fields?.account?.mismatch !== false && !!it.diff_fields?.account}
                        low={!!it.diff_fields?.account?.low_confidence}
                      />
                    </td>
                    <td className="mono">
                      <FieldCell
                        fv={r2?.fields?.account} diff={it.diff_fields?.account?.mismatch !== false && !!it.diff_fields?.account}
                        low={!!it.diff_fields?.account?.low_confidence} missing={noFile2}
                      />
                    </td>
                    <td className="num">
                      <FieldCell
                        fv={r1?.fields?.amount} diff={it.diff_fields?.amount?.mismatch !== false && !!it.diff_fields?.amount}
                        low={!!it.diff_fields?.amount?.low_confidence}
                      />
                    </td>
                    <td className="num">
                      <FieldCell
                        fv={r2?.fields?.amount} diff={it.diff_fields?.amount?.mismatch !== false && !!it.diff_fields?.amount}
                        low={!!it.diff_fields?.amount?.low_confidence} missing={noFile2}
                      />
                    </td>
                    <td>
                      <div className="reason-cell">
                        <span className="reason" title={it.reason || ""}>
                          {it.reason || <span className="muted">—</span>}
                        </span>
                        <Icon name="chevron-down" size={14} className="row-detail-chev" />
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
