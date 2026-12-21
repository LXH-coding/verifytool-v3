import React, { useEffect, useRef } from "react";
import { FIELD_KEYS, FIELD_LABEL } from "../types";
import type { CompareItem } from "../types";
import { pct } from "../lib";
import { Icon, MiniBar, SourceTag, StatusBadge } from "./ui";

function PairNote({ method }: { method?: string }) {
  if (!method) return null;
  const text = method === "name" ? "按姓名兜底配对（记录键不一致）"
    : method === "row_order" ? "按行号对齐"
    : method === "key" ? "按记录键配对" : method;
  return <span className="pair-pill">{text}</span>;
}

export default function DetailInspector({
  item, onClose,
}: { item: CompareItem; onClose: () => void }) {
  const closeRef = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const r1 = item.file1;
  const r2 = item.file2;
  const row1 = r1?.row_no ?? "—";
  const row2 = r2?.row_no ?? item.row_file2;
  const cols1 = Object.keys(r1?.raw_cols || {});
  const cols2 = Object.keys(r2?.raw_cols || {});
  const allCols = Array.from(new Set([...cols1, ...cols2]));

  return (
    <div className="inspector-backdrop" onClick={onClose}>
      <aside
        className="inspector"
        role="dialog"
        aria-modal="true"
        aria-label="核对明细"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="inspector-head">
          <div className="inspector-title">
            <StatusBadge status={item.status} />
            <span>文件1 第 {row1} 行{r1?.page ? `（第 ${r1.page} 页）` : ""}</span>
          </div>
          <button ref={closeRef} type="button" className="btn plain sm" onClick={onClose} autoFocus>
            完成
          </button>
        </div>

        <div className="inspector-sub">
          {r2 ? `对应文件2 第 ${row2 ?? "—"} 行` : "文件2 中未找到对应记录"}
          <PairNote method={item.pair_method} />
        </div>
        {item.reason && (
          <div className={`inspector-reason ${item.diff_fields && Object.keys(item.diff_fields).length ? "is-diff" : ""}`}>
            <Icon name={item.status === "ok" ? "check" : "info"} size={15} />
            <span>{item.reason}</span>
          </div>
        )}

        <div className="field-compare">
          {FIELD_KEYS.map((k) => {
            const f1 = r1?.fields?.[k];
            const f2 = r2?.fields?.[k];
            const df = item.diff_fields?.[k];
            return (
              <div className={`fc-row ${df ? "fc-diff" : ""}`} key={k}>
                <div className="fc-head">
                  <span className="fc-name">{FIELD_LABEL[k]}</span>
                  {df && <span className="diff-tag">不一致</span>}
                  {df?.low_confidence && <span className="low-tag">低置信</span>}
                </div>
                <div className="fc-sides">
                  {([["文件1", f1], ["文件2", f2]] as const).map(([side, fv], idx) => (
                    <div className="fc-side" key={side}>
                      <div className="fc-side-head">
                        <span className="fc-side-label">{side}</span>
                        {fv && <SourceTag source={fv.source} />}
                        {fv && <MiniBar value={fv.confidence} warn={fv.confidence < 0.8} />}
                        {fv && <span className="conf-num">{pct(fv.confidence)}</span>}
                        {fv && fv.valid === false && <span className="invalid-tag">校验未过</span>}
                      </div>
                      {idx === 1 && !r2 ? (
                        <div className="fc-missing">文件2 中未找到对应记录</div>
                      ) : (
                        <>
                          <div className="fc-raw">{fv?.raw || <span className="muted">（空）</span>}</div>
                          {fv?.normalized && fv.normalized !== fv.raw && (
                            <div className="fc-norm">归一化：{fv.normalized}</div>
                          )}
                          {fv?.notes && fv.notes.length > 0 && (
                            <div className="fc-note">{fv.notes.join("；")}</div>
                          )}
                        </>
                      )}
                    </div>
                  ))}
                </div>
              </div>
            );
          })}
        </div>

        {allCols.length > 0 && (
          <div className="raw-section">
            <div className="rail-title">原始整行对照</div>
            <table className="raw-table">
              <thead>
                <tr><th>列名</th><th>文件1</th><th>文件2</th></tr>
              </thead>
              <tbody>
                {allCols.map((c) => (
                  <tr key={c}>
                    <td>{c}</td>
                    <td>{r1?.raw_cols?.[c] || "—"}</td>
                    <td>{r2?.raw_cols?.[c] || (r2 ? "—" : "未找到")}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </aside>
    </div>
  );
}
