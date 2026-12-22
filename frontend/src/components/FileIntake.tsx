import React from "react";
import { KIND_LABEL } from "../lib";
import type { FileItem } from "../types";
import { Button, Icon, Spinner } from "./ui";

type Props = {
  side: "file1" | "file2";
  files: FileItem[];
  progress?: string;
  dragging?: boolean;
  onBrowse: () => void;
  onPaste: (e: React.ClipboardEvent) => void;
  onDropFiles: (files: FileList) => void;
  onRemove: (path: string) => void;
  onRetry: (path: string) => void;
  onChangeSheet: (path: string, sheet: string) => void;
};

export default function FileIntake({
  side, files, progress, dragging, onBrowse, onPaste, onDropFiles, onRemove, onRetry, onChangeSheet,
}: Props) {
  const isFile1 = side === "file1";
  const title = isFile1 ? "文件1" : "文件2";
  const role = isFile1 ? "被核对 · 明细表" : "基准侧 · 参照";
  const loading = files.some((f) => f.loading);
  const counting = files.some((f) => f.counting);
  const errors = files.filter((f) => f.error);
  const known = files.filter((f) => typeof f.row_count === "number");
  const totalRows = known.reduce((s, f) => s + (f.row_count || 0), 0);
  const cols = (files[0]?.columns || []).length;

  let stateText = "尚未选择文件";
  if (loading) stateText = "读取表头…";
  else if (counting) stateText = progress || "正在本地 OCR 识别…";
  else if (errors.length) stateText = `${errors.length} 个文件读取失败`;
  else if (files.length) stateText = "已就绪";
  const pendingCount = files.length - known.length;

  return (
    <section
      className={`intake-card side-${side} ${dragging ? "is-dragover" : ""}`}
      data-drop-side={side}
      tabIndex={0}
      onPaste={onPaste}
      aria-label={`${title} 文件区（可拖拽文件、点击选择，或聚焦后 Ctrl+V 粘贴截图或文件）`}
    >
      <div className="intake-head">
        <span className="side-tag">{title}</span>
        <span className="intake-role">{role}</span>
        <Button size="sm" variant="tinted" icon="folder" onClick={onBrowse} className="intake-browse">
          浏览…
        </Button>
      </div>

      <button
        type="button"
        className="intake-drop"
        onClick={onBrowse}
        onDragOver={(e) => { e.preventDefault(); }}
        onDrop={(e) => {
          e.preventDefault();
          if (e.dataTransfer?.files?.length) onDropFiles(e.dataTransfer.files);
        }}
        aria-label={`选择${title}文件`}
      >
        <span className="drop-plus"><Icon name="plus" size={16} /></span>
        <span className="drop-text">
          <b>{dragging ? "松开以添加文件" : "点击选择文件，或拖拽到此处"}</b>，也可在卡片内按 <kbd>Ctrl</kbd>+<kbd>V</kbd> 粘贴截图 / 已复制文件
        </span>
      </button>

      <div className="chips" aria-live="polite">
        {files.length === 0 && <span className="muted footnote">尚未选择文件</span>}
        {files.map((f) => (
          <div className={`chip ${f.error ? "chip-bad" : ""}`} key={f.path} title={f.path}>
            <span className="chip-kind">{KIND_LABEL[f.kind] || f.kind.toUpperCase()}</span>
            <span className="chip-name">{f.name}</span>
            {(f.loading || f.counting) && <Spinner size={11} />}
            {typeof f.row_count === "number" && (
              <span className="chip-count">{f.row_count} 条</span>
            )}
            {f.error && (
              <>
                <span className="chip-error" title={f.error}>读取失败</span>
                <button
                  type="button"
                  className="chip-retry"
                  aria-label={`重试读取 ${f.name}`}
                  onClick={(e) => { e.stopPropagation(); onRetry(f.path); }}
                >
                  重试
                </button>
              </>
            )}
            {f.sheets && f.sheets.length > 1 && (
              <select
                className="chip-sheet"
                aria-label={`${f.name} 工作表`}
                value={f.sheet || f.sheets[0]?.name}
                onChange={(e) => onChangeSheet(f.path, e.target.value)}
                onClick={(e) => e.stopPropagation()}
              >
                {f.sheets.map((s) => (
                  <option key={s.name} value={s.name}>
                    {s.name}{typeof s.row_count === "number" ? `（${s.row_count} 条）` : ""}
                  </option>
                ))}
              </select>
            )}
            <button
              type="button"
              className="chip-x"
              title="移除此文件"
              aria-label={`移除 ${f.name}`}
              onClick={(e) => { e.stopPropagation(); onRemove(f.path); }}
            >
              <Icon name="x" size={13} />
            </button>
          </div>
        ))}
      </div>

      <div className="intake-stats">
        {files.length === 0 ? (
          <span className="stat-empty">支持表格 / PDF / 图片，可多份；数据条数会在这里显示</span>
        ) : (
          <>
            <span className="stat-num">
              {known.length ? totalRows : (loading || counting ? "…" : "—")}
            </span>
            <span className="stat-unit">条记录</span>
            <span className="stat-sep" aria-hidden="true">·</span>
            <span className="stat-sub">{cols} 列{files.length > 1 ? "（首份）" : ""}</span>
            {files.length > 1 && <span className="stat-sub">· {files.length} 份</span>}
            {pendingCount > 0 && !loading && (
              <span className="stat-pending">{pendingCount} 个识别中</span>
            )}
          </>
        )}
        <span className={`stat-state ${errors.length ? "is-bad" : ""}`}>
          {files.length > 0 ? stateText : ""}
        </span>
      </div>
      {errors.map((f) => (
        <div className="intake-error" key={f.path}>
          <Icon name="alert" size={13} /> {f.name}：{f.error}
        </div>
      ))}
    </section>
  );
}
