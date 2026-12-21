import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { UnlistenFn } from "@tauri-apps/api/event";
import {
  appInfo, clipboardRead, extractHeaders, getModelConfig, getSettings, inferMapping,
  inspectFile, isTauri, onSidecarEvent, onUpdateEvent, onUpdateProgress, pickFiles,
  pickSavePath, rpc, savePastedImage, updateCheck, updateDownload, updateInstall,
  updateStatus,
} from "./api";
import type {
  AppSettings, CompareItem, CompareResult, FileItem, InferredMapping, MapSlotMeta,
  Mapping, ModelConfig, ModelConnection, ModelTarget, SheetInfo, UpdateSnapshot,
} from "./types";
import { FIELD_KEYS, FIELD_LABEL, MAP_SOURCE_LABEL, SOURCE_LABEL } from "./types";
import { baseName, emptyMapping, errText, fmtTime, isEmptyMapping, kindOf, pct } from "./lib";
import FileIntake from "./components/FileIntake";
import ResultView, { type ResultTab } from "./components/ResultView";
import DetailInspector from "./components/DetailInspector";
import SettingsSheet from "./components/SettingsSheet";
import UpdateBanner from "./components/UpdateBanner";
import { Button, Icon, Spinner } from "./components/ui";
import { useModelStatus } from "./hooks/useModelStatus";
import qwenIcon from "./assets/qwen-color.svg";

const emptyMeta = (): MapSlotMeta[][] =>
  FIELD_KEYS.map(() => [
    { source: "none", confidence: 0, evidence: "" },
    { source: "none", confidence: 0, evidence: "" },
  ]);

const emptyManual = (): boolean[][] => FIELD_KEYS.map(() => [false, false]);

function metaFromInference(inf: InferredMapping): MapSlotMeta[][] {
  return FIELD_KEYS.map((f) => (["file1", "file2"] as const).map((side) => ({
    source: inf.sources?.[side]?.[f] || (inf[side]?.[f] ? "auto" : "none"),
    confidence: inf.confidence?.[side]?.[f] ?? 0,
    evidence: inf.evidence?.[side]?.[f] || "",
  })));
}

export default function App() {
  const [files1, setFiles1] = useState<FileItem[]>([]);
  const [files2, setFiles2] = useState<FileItem[]>([]);
  const [mapping, setMapping] = useState<Mapping>(emptyMapping());
  const [mapMeta, setMapMeta] = useState<MapSlotMeta[][]>(emptyMeta);
  const [manual, setManual] = useState<boolean[][]>(emptyManual);
  const manualRef = useRef(manual);
  const mappingRef = useRef(mapping);
  useEffect(() => { manualRef.current = manual; }, [manual]);
  useEffect(() => { mappingRef.current = mapping; }, [mapping]);
  const [inferring, setInferring] = useState(false);
  const [inferNonce, setInferNonce] = useState(0);
  const inferToken = useRef(0);

  const [result, setResult] = useState<CompareResult | null>(null);
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState("请选择文件1（明细表）与文件2（基准侧）");
  const [progress, setProgress] = useState("");
  const [logs, setLogs] = useState<string[]>([]);
  const [tab, setTab] = useState<ResultTab>("problems");
  const [statusFilter, setStatusFilter] = useState("all");
  const [detail, setDetail] = useState<CompareItem | null>(null);
  const [showSettings, setShowSettings] = useState(false);
  const [settings, setSettings] = useState<AppSettings>({
    minimize_to_tray: true, close_to_tray: true, autostart: false,
    hotkey_enabled: true, hotkey: "Alt+Space", confidence_low: 0.8, record_key: "account",
    ocr_always_crosscheck: false,
    update: { auto_check: true, mode: "confirm" }, last_update_check: 0,
  });
  const [model, setModel] = useState<ModelConfig | null>(null);
  const [info, setInfo] = useState({ name: "通用核对工具", version: "3.0.2" });
  const [update, setUpdate] = useState<UpdateSnapshot | null>(null);
  const [updateChecking, setUpdateChecking] = useState(false);
  const [toast, setToast] = useState<string | null>(null);
  const toastTimer = useRef<number | null>(null);
  const {
    agent: agentStatus, checking: modelChecking,
    checkingTarget: modelCheckingTarget, refresh: refreshModel, refreshTarget: refreshModelTarget,
  } = useModelStatus();
  const modelStateRef = useRef<string | undefined>(undefined);
  useEffect(() => { modelStateRef.current = agentStatus?.state; }, [agentStatus?.state]);

  const pushLog = useCallback((msg: string) => {
    setLogs((prev) => [...prev.slice(-80), `${new Date().toLocaleTimeString()}  ${msg}`]);
  }, []);
  const showToast = useCallback((msg: string) => {
    setToast(msg);
    if (toastTimer.current) window.clearTimeout(toastTimer.current);
    toastTimer.current = window.setTimeout(() => setToast(null), 4200);
  }, []);

  // 初始化：版本、设置、模型配置、sidecar 事件、更新事件
  useEffect(() => {
    appInfo().then(setInfo).catch(() => {});
    getSettings().then(setSettings).catch(() => {});
    getModelConfig().then(setModel).catch(() => {});
    updateStatus().then(setUpdate).catch(() => {});
    let unlisten: UnlistenFn | null = null;
    let unlistenProgress: UnlistenFn | null = null;
    let unlistenUpdate: UnlistenFn | null = null;
    let cancelled = false;
    onSidecarEvent((payload) => {
      if (payload?.event === "open-settings") {
        setShowSettings(true);
        return;
      }
      const msg = payload?.message ?? (payload ? JSON.stringify(payload) : "");
      if (!msg) return;
      setProgress(msg);
      pushLog(msg);
    }).then((u) => { if (cancelled) u?.(); else unlisten = u; });
    onUpdateProgress((p) => {
      setUpdate((prev) => {
        if (!prev) return prev;
        const nextStatus = p?.status === "downloaded" ? "downloaded"
          : (prev.status === "available" || prev.status === "downloading") ? "downloading"
          : prev.status;
        return {
          ...prev,
          status: nextStatus,
          progress: {
            status: p?.status, downloaded: Number(p?.downloaded || 0),
            total: Number(p?.total || 0), percent: Number(p?.percent || 0),
          },
        };
      });
    }).then((u) => { if (cancelled) u?.(); else unlistenProgress = u; });
    onUpdateEvent((p) => {
      if (p?.status) setUpdate(p.status as UpdateSnapshot);
      else if (p?.event === "error") {
        setUpdate((prev) => prev ? { ...prev, status: "error", error: p.message || prev.error } : prev);
      }
    }).then((u) => { if (cancelled) u?.(); else unlistenUpdate = u; });
    return () => {
      cancelled = true;
      unlisten?.(); unlistenProgress?.(); unlistenUpdate?.();
    };
  }, [pushLog]);

  const handleCheckUpdate = useCallback(async () => {
    setUpdateChecking(true);
    try {
      const snap = await updateCheck(true);
      setUpdate(snap);
      if (snap.status === "up_to_date") {
        showToast(`已是最新版本 v${snap.current_version}`);
        pushLog(`检查更新：已是最新版本 v${snap.current_version}`);
      } else if (snap.status === "available" && snap.release) {
        showToast(`发现新版本 v${snap.release.version}`);
        pushLog(`检查更新：发现新版本 v${snap.release.version}`);
      } else if (snap.status === "error") {
        showToast(`检查更新失败：${snap.error || "未知错误"}`);
        pushLog(`检查更新失败：${snap.error || "未知错误"}`);
      }
    } catch (e) {
      showToast(`检查更新失败：${errText(e)}`);
      pushLog(`检查更新失败：${errText(e)}`);
    } finally {
      setUpdateChecking(false);
    }
  }, [pushLog, showToast]);

  const handleDownloadUpdate = useCallback(async () => {
    try {
      setUpdate((prev) => prev ? { ...prev, status: "downloading", error: null } : prev);
      const snap = await updateDownload();
      setUpdate(snap);
      if (snap.status === "downloaded") {
        showToast("更新已下载并通过签名与 SHA-256 校验");
        pushLog("更新已下载并通过签名与 SHA-256 校验");
      }
    } catch (e) {
      setUpdate(await updateStatus().catch(() => null));
      showToast(`下载更新失败：${errText(e)}`);
      pushLog(`下载更新失败：${errText(e)}`);
    }
  }, [pushLog, showToast]);

  const handleInstallUpdate = useCallback(async (mode: "restart" | "on_exit" | "cancel") => {
    try {
      const snap = await updateInstall(mode);
      setUpdate(snap);
      if (mode === "on_exit") {
        showToast("已设置：退出程序时安装更新");
        pushLog("已设置：退出程序时安装更新");
      } else if (mode === "cancel") {
        showToast("已取消退出时安装");
      } else if (mode === "restart") {
        showToast("正在退出并安装更新…");
        pushLog("正在退出并安装更新…");
      }
    } catch (e) {
      showToast(`安装更新失败：${errText(e)}`);
      pushLog(`安装更新失败：${errText(e)}`);
    }
  }, [pushLog, showToast]);

  const resetResult = useCallback(() => {
    setResult(null);
    setDetail(null);
    setTab("problems");
    setStatusFilter("all");
    setProgress("");
    setLogs([]);
  }, []);

  const firstHeaders = (items: FileItem[]): string[] => {
    const first = items[0];
    if (!first) return [];
    if (first.sheet && first.sheets) {
      const sh = first.sheets.find((s) => s.name === first.sheet);
      if (sh) return sh.headers || [];
    }
    return first.columns || [];
  };

  // 以表头字段映射为起点（自动推断结果会随后覆盖）；文件/工作表变化时重置手动标记
  const applyAutoBaseMapping = useCallback((f1: FileItem[], f2: FileItem[]) => {
    const m: Mapping = emptyMapping();
    const pick = (items: FileItem[], idx: 0 | 1) => {
      const first = items[0];
      if (!first) return;
      const fc = first.sheet && first.sheets
        ? (first.sheets.find((s) => s.name === first.sheet)?.field_col ?? first.field_col)
        : first.field_col;
      for (const k of FIELD_KEYS) m[k][idx] = (fc?.[k] ?? null) as any;
    };
    pick(f1, 0);
    pick(f2, 1);
    mappingRef.current = m;
    setMapping(m);
    setMapMeta(emptyMeta());
    const cleared = emptyManual();
    manualRef.current = cleared;
    setManual(cleared);
  }, []);

  const addFiles = useCallback(async (side: "file1" | "file2", paths: string[], append: boolean) => {
    if (!paths.length) return;
    const cur = side === "file1" ? files1 : files2;
    const other = side === "file1" ? files2 : files1;
    const base = append ? cur : [];
    const seen = new Set(base.map((f) => f.path));
    const fresh: FileItem[] = [];
    for (const p of paths) {
      if (seen.has(p)) continue;
      seen.add(p);
      const existing = cur.find((f) => f.path === p);
      fresh.push(existing || { path: p, name: baseName(p), kind: kindOf(p), loading: true });
    }
    let items = [...base, ...fresh];
    const setSide = (arr: FileItem[]) => (side === "file1" ? setFiles1(arr) : setFiles2(arr));
    setSide(items);
    resetResult();
    applyAutoBaseMapping(side === "file1" ? items : other, side === "file2" ? items : other);
    setStatus(`${side === "file1" ? "文件1" : "文件2"} 已选择 ${items.length} 个文件，可继续粘贴或调整映射后点「开始核对」`);

    setProgress("");
    for (const it of fresh) {
      let loaded: FileItem;
      try {
        if (it.kind !== "table") {
          // PDF/图片：直接进入本地 OCR 主解析（低置信/风险/失败时 Qwen 复核兜底），由 inspect 返回列定义与条数
          items = items.map((x) => (x.path === it.path ? { ...x, loading: false, counting: true } : x));
          setSide(items);
          const insp = await inspectFile(it.path);
          loaded = {
            ...it,
            kind: insp.kind || it.kind,
            columns: insp.columns || [],
            field_col: insp.field_col || {},
            row_count: insp.row_count,
            pages: insp.pages,
            source: insp.source,
            loading: false,
            counting: false,
          };
          items = items.map((x) => (x.path === loaded.path ? loaded : x));
          setSide(items);
          {
            const srcLabel = SOURCE_LABEL[insp.source] || insp.source;
            const fallbackNote = insp.fallback === "qwen" ? "，本地 OCR 失败，已用 Qwen 重读" : "";
            pushLog(`已识别：${loaded.name}（${insp.row_count} 条记录，${insp.pages || 1} 页，来源 ${srcLabel}${fallbackNote}）`);
          }
          continue;
        }
        const h = await extractHeaders(it.path);
        const sheets: SheetInfo[] | undefined = h.sheets && h.sheets.length ? h.sheets : undefined;
        const first = sheets?.[0];
        loaded = {
          ...it,
          kind: h.kind || it.kind,
          sheets,
          columns: first ? first.headers : h.columns,
          field_col: first ? first.field_col : h.field_col,
          sheet: sheets ? sheets[0]?.name : undefined,
          row_count: h.row_count ?? first?.row_count ?? null,
          loading: false,
          counting: h.kind !== "table" && h.row_count == null,
        };
      } catch (e) {
        loaded = { ...it, loading: false, counting: false, error: errText(e) };
      }
      items = items.map((x) => (x.path === loaded.path ? loaded : x));
      setSide(items);
      if (loaded.error) {
        pushLog(`读取文件失败：${loaded.name}（${loaded.error}）`);
        showToast(`读取文件失败：${loaded.name}：${loaded.error}`);
        continue;
      }
      pushLog(`已读取：${loaded.name}（${(loaded.columns || []).length} 列${typeof loaded.row_count === "number" ? `，${loaded.row_count} 条` : ""}）`);

      if (loaded.counting) {
        try {
          const insp = await inspectFile(loaded.path, loaded.sheet);
          items = items.map((x) => (x.path === loaded.path ? {
            ...x,
            row_count: insp.row_count,
            counting: false,
            columns: (x.columns && x.columns.length) ? x.columns : insp.columns,
            field_col: x.field_col ?? insp.field_col,
            pages: insp.pages,
            source: insp.source,
          } : x));
          setSide(items);
          {
            const srcLabel = SOURCE_LABEL[insp.source] || insp.source;
            const fallbackNote = insp.fallback === "qwen" ? "，本地 OCR 失败，已用 Qwen 重读" : "";
            pushLog(`已识别：${loaded.name}（${insp.row_count} 条记录，${insp.pages || 1} 页，来源 ${srcLabel}${fallbackNote}）`);
          }
        } catch (e) {
          const msg = errText(e);
          items = items.map((x) => (x.path === loaded.path ? { ...x, counting: false, error: msg } : x));
          setSide(items);
          pushLog(`识别失败：${loaded.name}（${msg}）`);
          showToast(`识别失败：${loaded.name}：${msg}`);
        }
      }
    }
    setProgress("");
    applyAutoBaseMapping(side === "file1" ? items : other, side === "file2" ? items : other);
  }, [files1, files2, applyAutoBaseMapping, pushLog, resetResult, showToast]);

  const browse = async (side: "file1" | "file2") => {
    try {
      const paths = await pickFiles(side);
      if (paths && paths.length) await addFiles(side, paths, false);
    } catch (e) {
      showToast(`打开文件对话框失败：${errText(e)}`);
    }
  };

  const handlePaste = async (side: "file1" | "file2", e: React.ClipboardEvent) => {
    e.preventDefault();
    try {
      const cb = await clipboardRead();
      if (cb?.files && cb.files.length) {
        await addFiles(side, cb.files, true);
        return;
      }
      const items = Array.from(e.clipboardData?.items || []);
      const imgItem = items.find((it) => it.type.startsWith("image/"));
      if (imgItem) {
        const f = imgItem.getAsFile();
        if (f) {
          const buf = await f.arrayBuffer();
          const path = await savePastedImage(Array.from(new Uint8Array(buf)));
          await addFiles(side, [path], true);
          return;
        }
      }
      showToast("剪贴板里没有图片或文件（先截图或复制文件，再在文件框内 Ctrl+V）");
    } catch (err) {
      showToast(`粘贴失败：${errText(err)}`);
    }
  };

  const removeFile = (side: "file1" | "file2", path: string) => {
    const cur = side === "file1" ? files1 : files2;
    const other = side === "file1" ? files2 : files1;
    const next = cur.filter((f) => f.path !== path);
    if (side === "file1") setFiles1(next); else setFiles2(next);
    resetResult();
    applyAutoBaseMapping(side === "file1" ? next : other, side === "file2" ? next : other);
    setStatus(next.length
      ? `${side === "file1" ? "文件1" : "文件2"} 剩余 ${next.length} 个文件`
      : "请选择文件1（明细表）与文件2（基准侧）");
  };

  const changeSheet = (side: "file1" | "file2", path: string, sheetName: string) => {
    const cur = side === "file1" ? files1 : files2;
    const other = side === "file1" ? files2 : files1;
    const next = cur.map((f) => {
      if (f.path !== path) return f;
      const sh = f.sheets?.find((s) => s.name === sheetName);
      return {
        ...f, sheet: sheetName,
        columns: sh?.headers ?? f.columns,
        field_col: sh?.field_col ?? f.field_col,
        row_count: sh?.row_count ?? f.row_count,
      };
    });
    if (side === "file1") setFiles1(next); else setFiles2(next);
    resetResult();
    applyAutoBaseMapping(side === "file1" ? next : other, side === "file2" ? next : other);
    setStatus(`已切换工作表：${sheetName}`);
  };

  // 自动推断字段映射：两侧文件就绪后触发（文件/工作表变化或点「重新自动识别」）
  useEffect(() => {
    const ready1 = files1.length > 0 && files1.every((f) => !f.loading && !f.counting && !f.error);
    const ready2 = files2.length > 0 && files2.every((f) => !f.loading && !f.counting && !f.error);
    if (!ready1 || !ready2) {
      if (!files1.length || !files2.length) setInferring(false);
      return;
    }
    const token = ++inferToken.current;
    const timer = window.setTimeout(async () => {
      setInferring(true);
      try {
        const file1_sheets: Record<string, string> = {};
        const file2_sheets: Record<string, string> = {};
        files1.forEach((f) => { if (f.sheet) file1_sheets[f.path] = f.sheet; });
        files2.forEach((f) => { if (f.sheet) file2_sheets[f.path] = f.sheet; });
        const inf = await inferMapping({
          file1: files1.map((f) => f.path),
          file2: files2.map((f) => f.path),
          file1_sheets, file2_sheets,
          use_ai: modelStateRef.current === "connected",
        });
        if (token !== inferToken.current) return;
        const meta = metaFromInference(inf);
        setMapMeta(meta);
        const man = manualRef.current;
        const prev = mappingRef.current;
        const next: Mapping = { ...prev };
        let changed = false;
        FIELD_KEYS.forEach((f, fi) => {
          const vals: [string | null, string | null] = [inf.file1?.[f] ?? null, inf.file2?.[f] ?? null];
          if (!man[fi]?.[0] && prev[f][0] !== vals[0]) { next[f] = [vals[0], next[f][1]]; changed = true; }
          if (!man[fi]?.[1] && prev[f][1] !== vals[1]) { next[f] = [next[f][0], vals[1]]; changed = true; }
        });
        if (changed) {
          mappingRef.current = next;
          setMapping(next);
          setResult(null);
          setDetail(null);
        }
        const desc = (side: "file1" | "file2") =>
          FIELD_KEYS.map((f) => `${FIELD_LABEL[f]}=${inf[side]?.[f] ?? "未匹配"}`).join("，");
        pushLog(`自动识别字段映射完成：文件1（${desc("file1")}）/ 文件2（${desc("file2")}）${inf.used_ai ? "（含模型兜底）" : ""}`);
      } catch (e) {
        if (token === inferToken.current) pushLog(`自动识别字段映射失败：${errText(e)}`);
      } finally {
        if (token === inferToken.current) setInferring(false);
      }
    }, 260);
    return () => window.clearTimeout(timer);
  }, [files1, files2, inferNonce, pushLog]);

  const setMapCol = (field: keyof Mapping, sideIdx: 0 | 1, val: string) => {
    const col = val || null;
    const prev = mappingRef.current;
    const next: Mapping = {
      ...prev,
      [field]: sideIdx === 0 ? [col, prev[field][1]] : [prev[field][0], col],
    } as Mapping;
    mappingRef.current = next;
    setMapping(next);
    const fi = FIELD_KEYS.indexOf(field);
    const man = manualRef.current.map((r) => [...r]);
    man[fi][sideIdx] = true;
    manualRef.current = man;
    setManual(man);
    setMapMeta((m) => m.map((row, i) => row.map((cell, j) => (
      i === fi && j === sideIdx
        ? { source: "manual", confidence: 1, evidence: col ? `手动选择「${col}」` : "未映射" }
        : cell
    ))));
    setResult(null);
    setDetail(null);
  };

  const reInfer = () => {
    const cleared = emptyManual();
    manualRef.current = cleared;
    setManual(cleared);
    setMapMeta(emptyMeta());
    setInferNonce((n) => n + 1);
  };

  const startCheck = async () => {
    if (!files1.length || !files2.length) {
      showToast("请先选择文件1 与文件2");
      return;
    }
    if (files1.some((f) => f.loading || f.counting) || files2.some((f) => f.loading || f.counting)) {
      showToast("文件还在读取或识别中，请稍候");
      return;
    }
    if (files1.some((f) => f.error) || files2.some((f) => f.error)) {
      showToast("有文件读取失败，请先移除失败的文件再核对");
      return;
    }
    if (isEmptyMapping(mapping)) {
      showToast("文件1 的三个字段都未映射——请先在「字段映射」里选择列，没有比对依据的结果不可信");
      return;
    }
    setBusy(true);
    setResult(null);
    setDetail(null);
    setTab("problems");
    setStatusFilter("all");
    setProgress("");
    setLogs([]);
    setStatus("正在核对…");
    try {
      const file1_sheets: Record<string, string> = {};
      const file2_sheets: Record<string, string> = {};
      files1.forEach((f) => { if (f.sheet) file1_sheets[f.path] = f.sheet; });
      files2.forEach((f) => { if (f.sheet) file2_sheets[f.path] = f.sheet; });
      const m = {
        file1: { name: mapping.name[0], account: mapping.account[0], amount: mapping.amount[0] },
        file2: { name: mapping.name[1], account: mapping.account[1], amount: mapping.amount[1] },
      };
      const rk = (settings.record_key || "").split(",").map((s) => s.trim()).filter(Boolean);
      const res = await rpc<CompareResult>("compare", {
        file1: files1.map((f) => f.path),
        file2: files2.map((f) => f.path),
        file1_sheets, file2_sheets, mapping: m, record_key: rk,
        cfg_overrides: {
          thresholds: { confidence_low: Number(settings.confidence_low) },
          ocr: { always_crosscheck: settings.ocr_always_crosscheck === true },
        },
        use_ai: true,
      }, 1800000);
      setResult(res);
      const s = res.summary || {};
      const problems = (s.diff ?? 0) + (s.pending ?? 0) + (s.suspect ?? 0) + (s.unmatched ?? 0);
      setTab(problems > 0 ? "problems" : "ok");
      setStatus(`核对完成：文件1 共 ${s.total ?? 0} 条，对不上 ${problems} 条（一致 ${s.ok ?? 0} 条）`);
      pushLog(`核对完成：文件1 ${s.total ?? 0} 条，一致 ${s.ok ?? 0}，差异 ${s.diff ?? 0}，待确认 ${s.pending ?? 0}，未找到 ${s.unmatched ?? 0}，文件2 另有 ${s.file2_only ?? 0}`);
    } catch (e) {
      const msg = errText(e);
      setStatus("核对失败");
      showToast(`核对失败：${msg}`);
      pushLog(`核对失败：${msg}`);
    } finally {
      setBusy(false);
      setProgress("");
    }
  };

  const exportReport = async () => {
    if (!result) return;
    try {
      const path = await pickSavePath(`核对报告_${fmtTime()}.xlsx`);
      if (!path) return;
      const ctx = {
        file1_files: files1.map((f) => f.name).join("、"),
        file2_files: files2.map((f) => f.name).join("、"),
        file2_sheet: files2[0]?.sheet || "",
        col_names: {
          file1: result.meta?.file1?.field_map || {},
          file2: result.meta?.file2?.field_map || {},
        },
        file1_declared_total: result.meta?.file1?.declared_total,
        file2_declared_total: result.meta?.file2?.declared_total,
        file1_sources: result.meta?.file1?.sources || [],
        file2_sources: result.meta?.file2?.sources || [],
      };
      const r = await rpc<{ path: string }>("export", { result, out_path: path, ctx });
      showToast(`报告已导出：${r?.path || path}`);
      pushLog(`报告已导出：${r?.path || path}`);
    } catch (e) {
      showToast(`导出失败：${errText(e)}`);
    }
  };

  const pendingItems = useMemo(
    () => (result?.items || []).filter((i) => i.status === "pending"),
    [result],
  );

  const onSavedSettings = (s: AppSettings, m: ModelConfig) => {
    setSettings(s);
    setModel(m);
    refreshModel();
  };

  return (
    <div className="app-shell">
      <header className="toolbar">
        <div className="brand">
          <span className="brand-mark" aria-hidden="true">核</span>
          <div>
            <div className="brand-title">{info.name}</div>
            <div className="brand-sub">v{info.version} · 本地 OCR + Qwen 复核 · 自动更新</div>
          </div>
        </div>
        <div className="toolbar-right">
          {!isTauri && <span className="preview-flag">浏览器预览（Mock）</span>}
          <Button variant="tinted" icon="sliders" onClick={() => setShowSettings(true)}>设置</Button>
        </div>
      </header>

      <UpdateBanner
        update={update}
        checking={updateChecking}
        onCheck={handleCheckUpdate}
        onDownload={handleDownloadUpdate}
        onInstall={handleInstallUpdate}
        onOpenSettings={() => setShowSettings(true)}
      />

      <div className="layout">
        <main className="main-col">
          <section className="section">
            <div className="section-head">
              <div className="section-head-text">
                <span className="section-step">步骤 1</span>
                <h2 className="section-title">选择文件</h2>
                <p className="section-note">文件1 是待核对明细，文件2 是基准侧；支持表格 / PDF / 图片，可多份，聚焦后 Ctrl+V 粘贴截图。</p>
              </div>
            </div>
            <div className="intake-grid">
              <FileIntake
                side="file1"
                files={files1}
                progress={progress}
                onBrowse={() => browse("file1")}
                onPaste={(e) => handlePaste("file1", e)}
                onRemove={(p) => removeFile("file1", p)}
                onChangeSheet={(p, s) => changeSheet("file1", p, s)}
              />
              <FileIntake
                side="file2"
                files={files2}
                progress={progress}
                onBrowse={() => browse("file2")}
                onPaste={(e) => handlePaste("file2", e)}
                onRemove={(p) => removeFile("file2", p)}
                onChangeSheet={(p, s) => changeSheet("file2", p, s)}
              />
            </div>
          </section>

          <section className="section">
            <div className="section-head">
              <div className="section-head-text">
                <span className="section-step">步骤 2</span>
                <h2 className="section-title">字段映射</h2>
                <p className="section-note">
                  已根据表头、列内容和两侧相同值自动推断（本地计算，毫秒级）；可手动调整，改完点「开始核对」生效。
                </p>
              </div>
              <Button
                size="sm" variant="tinted" icon="refresh"
                disabled={inferring || !files1.length || !files2.length}
                onClick={reInfer}
              >
                {inferring ? "识别中…" : "重新自动识别"}
              </Button>
            </div>
            <div className="mapping-card">
              <div className="mapping-head">
                <span>字段</span>
                <span>文件1 · 列</span>
                <span>文件2 · 列</span>
              </div>
              {FIELD_KEYS.map((k, fi) => (
                <div className="mapping-row" key={k}>
                  <span className="map-label">{FIELD_LABEL[k]}</span>
                  {([0, 1] as const).map((si) => {
                    const cols = si === 0 ? firstHeaders(files1) : firstHeaders(files2);
                    const val = mapping[k][si] ?? "";
                    const meta = mapMeta[fi]?.[si] || { source: "none", confidence: 0, evidence: "" };
                    const isManual = manual[fi]?.[si];
                    const source = isManual ? "manual" : meta.source;
                    const srcLabel = MAP_SOURCE_LABEL[source] || source;
                    const showPct = !isManual && (source === "auto" || source === "ai") && meta.confidence > 0;
                    return (
                      <div className="map-cell" key={si}>
                        <select
                          className="select"
                          aria-label={`${FIELD_LABEL[k]} 在文件${si + 1} 的列`}
                          value={val}
                          onChange={(e) => setMapCol(k, si, e.target.value)}
                        >
                          <option value="">（未映射）</option>
                          {cols.map((c) => <option key={c} value={c}>{c}</option>)}
                          {val && !cols.includes(val) && <option value={val}>{val}</option>}
                        </select>
                        <div
                          className={`map-meta src-${source}`}
                          title={isManual ? "手动选择" : (meta.evidence || "未自动识别")}
                        >
                          <span className="map-src">{srcLabel}</span>
                          {showPct && <span className="map-pct">{pct(meta.confidence)}</span>}
                          {!isManual && meta.evidence && <span className="map-evidence">{meta.evidence}</span>}
                        </div>
                      </div>
                    );
                  })}
                </div>
              ))}
              <div className="actions-row">
                <Button variant="primary" icon="play" disabled={busy} onClick={startCheck}>
                  {busy ? "核对中…" : "开始核对"}
                </Button>
                <Button variant="tinted" disabled={!result || busy} onClick={startCheck}>重新核对</Button>
                <Button variant="tinted" icon="download" disabled={!result || busy} onClick={exportReport}>
                  导出核对报告
                </Button>
                <span className="status-text" role="status" aria-live="polite">
                  {busy && progress ? progress : status}
                </span>
              </div>
            </div>
          </section>

          <section className="section">
            <div className="section-head">
              <div className="section-head-text">
                <span className="section-step">步骤 3</span>
                <h2 className="section-title">核对结果</h2>
                <p className="section-note">以文件1 为主体：只关注文件1 哪些记录对不上；文件2 多余记录不列为问题。</p>
              </div>
            </div>
            {result ? (
              <ResultView
                result={result}
                tab={tab}
                onTab={(t) => { setTab(t); setStatusFilter("all"); }}
                statusFilter={statusFilter}
                onStatusFilter={setStatusFilter}
                onPick={setDetail}
              />
            ) : (
              <div className="empty-card">
                <div className="empty-glyph"><Icon name="swap" size={24} /></div>
                <div className="empty-title">等待开始核对</div>
                <div className="empty-desc">
                  选择或粘贴两侧文件 → 确认字段映射 → 点击「开始核对」。结果只围绕文件1 展开：一致 / 差异 / 待确认 / 疑似 / 文件2中未找到。
                </div>
              </div>
            )}
          </section>
        </main>

        <aside className="rail">
          <div className="rail-card">
            <div className="rail-title-row">
              <div className="rail-title">确认队列</div>
              <span className="rail-count">{pendingItems.length}</span>
            </div>
            {pendingItems.length === 0 ? (
              <div className="muted footnote">暂无低置信待确认项</div>
            ) : (
              pendingItems.map((it, idx) => (
                <button type="button" key={idx} className="queue-item" onClick={() => setDetail(it)}>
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
              ))
            )}
          </div>

          <ModelCard
            agent={agentStatus}
            checking={modelChecking}
            checkingTarget={modelCheckingTarget}
            model={model}
            onRefresh={refreshModel}
            onRefreshTarget={refreshModelTarget}
          />

          <div className="rail-card">
            <div className="rail-title-row">
              <div className="rail-title">运行日志</div>
            </div>
            <div className="logbox">
              {logs.length === 0
                ? <span className="muted footnote">暂无日志</span>
                : logs.slice(-12).map((l, i) => <div key={i}>{l}</div>)}
            </div>
          </div>
        </aside>
      </div>

      {detail && <DetailInspector item={detail} onClose={() => setDetail(null)} />}
      {showSettings && (
        <SettingsSheet
          settings={settings}
          model={model}
          appVersion={info.version}
          update={update}
          updateChecking={updateChecking}
          onClose={() => setShowSettings(false)}
          onSaved={onSavedSettings}
          onCheckUpdate={handleCheckUpdate}
          onDownloadUpdate={handleDownloadUpdate}
          onInstallUpdate={handleInstallUpdate}
        />
      )}
      {toast && <div className="toast" role="status" aria-live="polite">{toast}</div>}
    </div>
  );
}

function connLabel(state: string | undefined, checking: boolean, has: boolean): string {
  if (checking && !has) return "检测中…";
  if (state === "connected") return "已连接";
  if (state === "unreachable") return "未连接";
  if (state === "error") return "服务异常";
  if (state === "unconfigured") return "未配置";
  return "检测中…";
}

function ModelRow({
  role, hint, iconSrc, conn, checking, modelName, onRefresh, disabled,
}: {
  role: string;
  hint: string;
  iconSrc?: string;
  conn: ModelConnection | null;
  checking: boolean;
  modelName?: string;
  onRefresh: () => void;
  disabled?: boolean;
}) {
  const state = conn?.state;
  const label = connLabel(state, checking, !!conn);
  const tone = state === "connected" ? "is-ok"
    : (state === "unreachable" || state === "error") ? "is-bad"
    : "is-idle";
  return (
    <div className="model-row">
      <div className="model-row-head">
        <div className="model-role">
          <span className="model-role-title">
            {iconSrc
              ? <img className="model-icon" src={iconSrc} alt="" aria-hidden="true" />
              : <span className="model-icon model-icon-glyph" aria-hidden="true">{role.slice(0, 1)}</span>}
            <b>{role}</b>
          </span>
          <span>{hint}</span>
        </div>
        <button
          type="button"
          className="link-btn"
          onClick={onRefresh}
          disabled={checking || disabled}
        >
          {checking ? "检测中…" : "检测"}
        </button>
      </div>
      <div className={`model-status ${tone}`} role="status" aria-live="polite">
        {checking && !conn ? <Spinner size={12} /> : <span className="status-dot" aria-hidden="true" />}
        <span className="model-state-label">{label}</span>
        {state === "connected" && conn?.latency_ms != null && (
          <span className="model-latency">{conn.latency_ms} ms</span>
        )}
      </div>
      <div className="model-name mono small" title={conn?.model || modelName || ""}>
        {conn?.model || modelName || "—"}
      </div>
      {(state === "unreachable" || state === "error") && conn?.error && (
        <div className="model-error" title={conn.error}>{conn.error}</div>
      )}
    </div>
  );
}

function ModelCard({
  agent, checking, checkingTarget, model, onRefresh, onRefreshTarget,
}: {
  agent: ModelConnection | null;
  checking: boolean;
  checkingTarget: ModelTarget | "all" | null;
  model: ModelConfig | null;
  onRefresh: () => void;
  onRefreshTarget: (target: ModelTarget) => void;
}) {
  const badStates = ["unreachable", "error"];
  const anyBad = !!agent && badStates.includes(agent.state);
  const anyUnconfigured = agent?.state === "unconfigured";
  const endpoint = agent?.endpoint || model?.base_url || "—";
  return (
    <div className="rail-card model-card">
      <div className="rail-title-row">
        <div className="rail-title">内网模型</div>
        <Button size="sm" variant="tinted" icon="refresh" onClick={onRefresh} disabled={checking}>
          {checking ? "检测中…" : "重新检测"}
        </Button>
      </div>
      {anyBad && (
        <div className="aone-hint" role="alert">
          <Icon name="alert" size={15} />
          <span>请登录 Aone 连接内网，然后点击「重新检测」。</span>
        </div>
      )}
      <ModelRow
        role="Qwen"
        hint="表格结构化 · 复核/兜底"
        iconSrc={qwenIcon}
        conn={agent}
        checking={checkingTarget === "agent" || (checking && checkingTarget === "all")}
        modelName={model?.agent_model || model?.model}
        onRefresh={() => onRefreshTarget("agent")}
        disabled={checking}
      />
      {anyUnconfigured && (
        <div className="aone-hint">
          <Icon name="info" size={15} />
          <span>内置模型配置缺失，请到「设置」填写端点与模型名。</span>
        </div>
      )}
      <div className="model-meta">
        <div className="kv">
          <span>端点</span>
          <span className="mono small" title={endpoint}>{endpoint}</span>
        </div>
      </div>
      <div className="rail-help">
        图片/扫描件默认由本地 OCR 主解析（离线、逐格置信度）；低置信字段、无表格线/无表头/串列风险或本地 OCR 失败时，调用 Qwen 按段结构化重读并交叉校验。开启「始终用 Qwen 交叉校验」安全模式后，所有本地 OCR 结果都会与 Qwen 核对；冲突字段或 Qwen 不可用时降级为 60% 置信并进入待确认，模型输出仍须通过确定性校验。
      </div>
    </div>
  );
}
