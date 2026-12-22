import React, { useEffect, useMemo, useRef, useState } from "react";
import { FIELD_LABEL, FIELD_KEYS, PROBLEM_STATUSES, SOURCE_LABEL, STATUS_LABEL } from "../types";
import type { CompareItem, CompareResult, FieldValue, Mapping } from "../types";
import { pct } from "../lib";
import { Icon, Segmented, StatusBadge } from "./ui";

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

  const pendingItems = useMemo(
    () => items.filter((i) => i.status === "pending"),
    [items],
  );
  const [queueOpen, setQueueOpen] = useState(true);
  useEffect(() => { setQueueOpen(true); }, [result]);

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

  const tabOptions: { value: ResultTab; label: string; count: number }[] = [
    { value: "problems", label: "对不上", count: problemCount },
    { value: "ok", label: "一致", count: ok },
    { value: "all", label: "全部（文件1）", count: total },
  ];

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

      <div className="summary-grid">
        <div className="sum-block">
          <div className="sum-label">文件1 记录</div>
          <div className="sum-value">{total}<span className="sum-unit">条</span></div>
        </div>
        <div className={`sum-block ${problemCount > 0 ? "sum-problem" : ""}`}>
          <div className="sum-label">对不上</div>
          <div className="sum-value">{problemCount}<span className="sum-unit">条</span></div>
          <div className="sum-note">
            {problemCount > 0
              ? `差异 ${diff} · 待确认 ${pending} · 疑似 ${suspect} · 未找到 ${unmatched}`
              : "全部对上"}
          </div>
        </div>
        <div className={`sum-block ${ok > 0 ? "sum-ok" : ""}`}>
          <div className="sum-label">一致</div>
          <div className="sum-value">{ok}<span className="sum-unit">条</span></div>
        </div>
        <div className="sum-block sum-neutral">
          <div className="sum-label">文件2 另有</div>
          <div className="sum-value">{file2Only}<span className="sum-unit">条</span></div>
          <div className="sum-note">未参与核对，不计入问题</div>
        </div>
      </div>

      <div className="sum-foot">
        <span>以文件2 为基准核对文件1，只列出文件1 记录的对上情况。</span>
        <span className="sum-money">
          文件1 合计 <b>{s.file1_amount_total ?? "—"}</b>
          <span className="dot-sep" aria-hidden="true">·</span>
          文件2 合计 <b>{s.file2_amount_total ?? "—"}</b>
        </span>
      </div>

      {pendingItems.length > 0 && (
        <div className={`pending-queue ${queueOpen ? "is-open" : ""}`}>
          <button
            type="button"
            className="pending-queue-toggle"
            aria-expanded={queueOpen}
            onClick={() => setQueueOpen((v) => !v)}
          >
            <span className="rail-title">
              确认队列
              <span className="queue-count">{pendingItems.length}</span>
            </span>
            <Icon name="chevron-down" size={14} className="chev" />
          </button>
          {queueOpen && (
            <div className="pending-queue-list">
              {pendingItems.map((it, idx) => (
                <button
                  type="button"
                  key={idx}
                  className="queue-item"
                  onClick={() => onPick(it)}
                >
                  <span className="q-name">
                    {it.file1?.fields?.name?.raw || it.file1?.fields?.account?.raw || "（无名）"}
                    {it.file1?.row_no != null && <span className="q-row">第 {it.file1.row_no} 行</span>}
                  </span>
                  <span className="q-meta">
                    低置信字段：{Object.keys(it.diff_fields || {})
                      .filter((f) => it.diff_fields[f]?.low_confidence)
                      .map((f) => FIELD_LABEL[f] || f).join("、") || "—"}
                  </span>
                </button>
              ))}
            </div>
          )}
        </div>
      )}

      <div className="result-toolbar">
        <Segmented
          ariaLabel="核对结果分类"
          options={tabOptions}
          value={tab}
          onChange={onTab}
        />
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
            <caption className="sr-only">核对结果明细表（文件1 共 {total} 条）</caption>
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
                        fv={r1?.fields?.name} diff={!!it.diff_fields?.name}
                        low={!!it.diff_fields?.name?.low_confidence}
                      />
                    </td>
                    <td>
                      <FieldCell
                        fv={r2?.fields?.name} diff={!!it.diff_fields?.name}
                        low={!!it.diff_fields?.name?.low_confidence} missing={noFile2}
                      />
                    </td>
                    <td className="mono">
                      <FieldCell
                        fv={r1?.fields?.account} diff={!!it.diff_fields?.account}
                        low={!!it.diff_fields?.account?.low_confidence}
                      />
                    </td>
                    <td className="mono">
                      <FieldCell
                        fv={r2?.fields?.account} diff={!!it.diff_fields?.account}
                        low={!!it.diff_fields?.account?.low_confidence} missing={noFile2}
                      />
                    </td>
                    <td className="num">
                      <FieldCell
                        fv={r1?.fields?.amount} diff={!!it.diff_fields?.amount}
                        low={!!it.diff_fields?.amount?.low_confidence}
                      />
                    </td>
                    <td className="num">
                      <FieldCell
                        fv={r2?.fields?.amount} diff={!!it.diff_fields?.amount}
                        low={!!it.diff_fields?.amount?.low_confidence} missing={noFile2}
                      />
                    </td>
                    <td className="reason" title={it.reason || ""}>
                      {it.reason || <span className="muted">—</span>}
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
