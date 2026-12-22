import React, { useCallback, useEffect, useRef, useState } from "react";
import type { UnlistenFn } from "@tauri-apps/api/event";
import {
  appInfo, clipboardRead, extractHeaders, getSettings, inferMapping,
  inspectFile, isTauri, onSidecarEvent, onUpdateEvent, onUpdateProgress, pickFiles,
  pickSavePath, rpc, savePastedImage, updateCheck, updateDownload, updateInstall,
  updateStatus,
} from "./api";
import type {
  AppSettings, CompareItem, CompareResult, FileItem, InferredMapping, MapSlotMeta,
  Mapping, SheetInfo, UpdateSnapshot,
} from "./types";
import { FIELD_KEYS, FIELD_LABEL, MAP_SOURCE_LABEL, SOURCE_LABEL } from "./types";
import { baseName, emptyMapping, errText, fmtTime, kindOf, pct } from "./lib";
import FileIntake from "./components/FileIntake";
import ResultView, { type ResultTab } from "./components/ResultView";
import DetailInspector from "./components/DetailInspector";
import SettingsSheet from "./components/SettingsSheet";
import UpdateBanner from "./components/UpdateBanner";
import { Button, Icon, Spinner } from "./components/ui";

const emptyMeta = (): MapSlotMeta[][] =>
  FIELD_KEYS.map(() => [
    { source: "none", confidence: 0, evidence: "" },
    { source: "none", confidence: 0, evidence: "" },
  ]);

const emptyManual = (): boolean[][] => FIELD_KEYS.map(() => [false, false]);

function headersOf(items: FileItem[]): string[] {
  const first = items[0];
  if (!first) return [];
  if (first.sheet && first.sheets) {
    const sh = first.sheets.find((s) => s.name === first.sheet);
    if (sh) return sh.headers || [];
  }
  return first.columns || [];
}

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
  const [cancelling, setCancelling] = useState(false);
  const cancelledRef = useRef(false);
  const runIdRef = useRef(0);
  const [status, setStatus] = useState("请选择文件1 与文件2");
  const [fileProgress, setFileProgress] = useState("");
  const [runProgress, setRunProgress] = useState("");
  const [draggingSide, setDraggingSide] = useState<"file1" | "file2" | null>(null);
  const [logs, setLogs] = useState<string[]>([]);
  const [logOpen, setLogOpen] = useState(false);
  const logBoxRef = useRef<HTMLDivElement>(null);
  const resultsRef = useRef<HTMLElement>(null);
  const [tab, setTab] = useState<ResultTab>("problems");
  const [statusFilter, setStatusFilter] = useState("all");
  const [detail, setDetail] = useState<CompareItem | null>(null);
  const [showSettings, setShowSettings] = useState(false);
  const [settings, setSettings] = useState<AppSettings>({
    minimize_to_tray: true, close_to_tray: true, autostart: false,
    hotkey_enabled: true, hotkey: "Alt+Space", confidence_low: 0.8, record_key: "account",
    update: { auto_check: true, mode: "confirm" }, last_update_check: 0,
  });
  const [info, setInfo] = useState({ name: "通用核对工具", version: "3.0.2" });
  const [update, setUpdate] = useState<UpdateSnapshot | null>(null);
  const [updateChecking, setUpdateChecking] = useState(false);
  const [toast, setToast] = useState<string | null>(null);
  const [toastError, setToastError] = useState(false);
  const toastTimer = useRef<number | null>(null);

  const pushLog = useCallback((msg: string) => {
    setLogs((prev) => [...prev.slice(-80), `${new Date().toLocaleTimeString()}  ${msg}`]);
  }, []);
  const showToast = useCallback((msg: string, isError = false) => {
    setToast(msg);
    setToastError(isError);
    if (toastTimer.current) window.clearTimeout(toastTimer.current);
    toastTimer.current = window.setTimeout(() => setToast(null), 4200);
  }, []);

  useEffect(() => {
    if (!logOpen || !logBoxRef.current) return;
    logBoxRef.current.scrollTop = logBoxRef.current.scrollHeight;
  }, [logs, logOpen]);

  useEffect(() => {
    if (!result) return;
    const reduce = typeof window !== "undefined"
      && window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
    const timer = window.setTimeout(() => {
      resultsRef.current?.scrollIntoView({ behavior: reduce ? "auto" : "smooth", block: "start" });
    }, 60);
    return () => window.clearTimeout(timer);
  }, [result]);

  // 初始化：版本、设置、sidecar 事件、更新事件
  useEffect(() => {
    appInfo().then(setInfo).catch(() => {});
    getSettings().then(setSettings).catch(() => {});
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
      if (payload?.scope === "compare") setRunProgress(msg);
      else if (payload?.scope === "inspect") setFileProgress(msg);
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
        showToast(`检查更新失败：${snap.error || "未知错误"}`, true);
        pushLog(`检查更新失败：${snap.error || "未知错误"}`);
      }
    } catch (e) {
      showToast(`检查更新失败：${errText(e)}`, true);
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
      showToast(`下载更新失败：${errText(e)}`, true);
      pushLog(`下载更新失败：${errText(e)}`);
    }
  }, [pushLog, showToast]);

  const handleInstallUpdate = useCallback(async (mode: "restart" | "on_exit" | "cancel") => {
    if (mode === "restart" && !window.confirm(
      "立即重启安装将退出程序；进行中的核对或未保存的修改会丢失。确认继续？",
    )) return;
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
      showToast(`安装更新失败：${errText(e)}`, true);
      pushLog(`安装更新失败：${errText(e)}`);
    }
  }, [pushLog, showToast]);

  const resetResult = useCallback(() => {
    setResult(null);
    setDetail(null);
    setTab("problems");
    setStatusFilter("all");
    setRunProgress("");
  }, []);

  const firstHeaders = headersOf;

  // 以表头字段映射为起点；文件/工作表变化时仅保留仍有效的手工映射
  const applyAutoBaseMapping = useCallback((f1: FileItem[], f2: FileItem[]) => {
    const prevM = mappingRef.current;
    const prevMan = manualRef.current;
    const nextM: Mapping = emptyMapping();
    const nextMan = emptyManual();
    const nextMeta = emptyMeta();
    const sides: [FileItem[], 0 | 1][] = [[f1, 0], [f2, 1]];
    for (const [items, si] of sides) {
      const first = items[0];
      const cols = headersOf(items);
      const fc = first
        ? (first.sheet && first.sheets
          ? (first.sheets.find((s) => s.name === first.sheet)?.field_col ?? first.field_col)
          : first.field_col)
        : {};
      FIELD_KEYS.forEach((k, fi) => {
        const manualVal = prevM[k][si];
        const keepManual = !!first && !!prevMan[fi]?.[si]
          && (manualVal === null || cols.includes(manualVal || ""));
        if (keepManual) {
          nextM[k][si] = manualVal as any;
          nextMan[fi][si] = true;
          nextMeta[fi][si] = {
            source: "manual", confidence: 1,
            evidence: manualVal ? `手动选择「${manualVal}」` : "未映射",
          };
        } else {
          nextM[k][si] = (fc?.[k] ?? null) as any;
        }
      });
    }
    mappingRef.current = nextM;
    setMapping(nextM);
    setMapMeta(nextMeta);
    manualRef.current = nextMan;
    setManual(nextMan);
  }, []);

  const loadOneFile = useCallback(async (
    it: FileItem,
    onPatch: (patch: Partial<FileItem>) => void,
  ): Promise<FileItem> => {
    if (it.kind !== "table") {
      onPatch({ loading: false, counting: true, error: undefined });
      const insp = await inspectFile(it.path);
      const loaded: FileItem = {
        ...it,
        kind: insp.kind || it.kind,
        columns: insp.columns || [],
        field_col: insp.field_col || {},
        row_count: insp.row_count,
        pages: insp.pages,
        source: insp.source,
        loading: false,
        counting: false,
        error: undefined,
      };
      const srcLabel = SOURCE_LABEL[insp.source] || insp.source;
      pushLog(`已识别：${loaded.name}（${insp.row_count} 条记录，${insp.pages || 1} 页，来源 ${srcLabel}）`);
      return loaded;
    }
    const h = await extractHeaders(it.path);
    const sheets: SheetInfo[] | undefined = h.sheets && h.sheets.length ? h.sheets : undefined;
    const first = sheets?.[0];
    let loaded: FileItem = {
      ...it,
      kind: h.kind || it.kind,
      sheets,
      columns: first ? first.headers : h.columns,
      field_col: first ? first.field_col : h.field_col,
      sheet: sheets ? sheets[0]?.name : undefined,
      row_count: h.row_count ?? first?.row_count ?? null,
      loading: false,
      counting: h.kind !== "table" && h.row_count == null,
      error: undefined,
    };
    if (loaded.counting) {
      try {
        const insp = await inspectFile(loaded.path, loaded.sheet);
        loaded = {
          ...loaded,
          row_count: insp.row_count,
          counting: false,
          columns: (loaded.columns && loaded.columns.length) ? loaded.columns : insp.columns,
          field_col: loaded.field_col ?? insp.field_col,
          pages: insp.pages,
          source: insp.source,
        };
        const srcLabel = SOURCE_LABEL[insp.source] || insp.source;
        pushLog(`已识别：${loaded.name}（${insp.row_count} 条记录，${insp.pages || 1} 页，来源 ${srcLabel}）`);
      } catch (e) {
        const msg = errText(e);
        loaded = { ...loaded, counting: false, error: msg };
        pushLog(`识别失败：${loaded.name}（${msg}）`);
        showToast(`识别失败：${loaded.name}：${msg}`, true);
      }
    } else {
      pushLog(`已读取：${loaded.name}（${(loaded.columns || []).length} 列${typeof loaded.row_count === "number" ? `，${loaded.row_count} 条` : ""}）`);
    }
    return loaded;
  }, [pushLog, showToast]);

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
    setStatus(`${side === "file1" ? "文件1" : "文件2"} 已选择 ${items.length} 个文件`);

    setFileProgress("");
    for (const it of fresh) {
      const patch = (p: Partial<FileItem>) => {
        items = items.map((x) => (x.path === it.path ? { ...x, ...p } : x));
        setSide(items);
      };
      try {
        const loaded = await loadOneFile(it, patch);
        items = items.map((x) => (x.path === loaded.path ? loaded : x));
        setSide(items);
      } catch (e) {
        const msg = errText(e);
        patch({ loading: false, counting: false, error: msg });
        pushLog(`读取文件失败：${it.name}（${msg}）`);
        showToast(`读取文件失败：${it.name}：${msg}`, true);
      }
    }
    setFileProgress("");
    applyAutoBaseMapping(side === "file1" ? items : other, side === "file2" ? items : other);
  }, [files1, files2, applyAutoBaseMapping, pushLog, resetResult, showToast, loadOneFile]);

  const retryFile = useCallback(async (side: "file1" | "file2", path: string) => {
    const cur = side === "file1" ? files1 : files2;
    const item = cur.find((f) => f.path === path);
    if (!item) return;
    const update = (patch: Partial<FileItem>) => {
      const setter = side === "file1" ? setFiles1 : setFiles2;
      setter((arr) => arr.map((x) => (x.path === path ? { ...x, ...patch } : x)));
    };
    update({ loading: true, counting: false, error: undefined });
    try {
      const loaded = await loadOneFile({ ...item, loading: true, counting: false, error: undefined }, update);
      update(loaded);
      resetResult();
    } catch (e) {
      const msg = errText(e);
      update({ loading: false, counting: false, error: msg });
      pushLog(`读取文件失败：${item.name}（${msg}）`);
      showToast(`读取文件失败：${item.name}：${msg}`, true);
    }
  }, [files1, files2, loadOneFile, pushLog, resetResult, showToast]);

  const handleDropFiles = (side: "file1" | "file2") => (files: FileList) => {
    const paths = Array.from(files).map((f) => {
      const p = (f as File & { path?: string }).path;
      return p || f.name;
    }).filter(Boolean);
    if (paths.length) void addFiles(side, paths, true);
  };

  // Tauri 原生文件拖拽：按落点定位文件1/文件2卡片
  useEffect(() => {
    if (!isTauri) return;
    let unlisten: UnlistenFn | null = null;
    let dead = false;
    (async () => {
      try {
        const { getCurrentWebview } = await import("@tauri-apps/api/webview");
        const un = await getCurrentWebview().onDragDropEvent((event) => {
          const p = event.payload;
          if (p.type === "leave") {
            setDraggingSide(null);
            return;
          }
          const dpr = window.devicePixelRatio || 1;
          const el = document.elementFromPoint(p.position.x / dpr, p.position.y / dpr) as HTMLElement | null;
          const sideEl = el?.closest<HTMLElement>("[data-drop-side]");
          const side = sideEl?.dataset.dropSide as "file1" | "file2" | undefined;
          if (p.type === "enter" || p.type === "over") {
            setDraggingSide(side ?? null);
            return;
          }
          if (p.type === "drop") {
            setDraggingSide(null);
            if (side) {
              void addFiles(side, p.paths || [], true);
            } else if ((p.paths || []).length) {
              showToast("请将文件拖到文件1或文件2卡片内", true);
            }
          }
        });
        if (dead) un();
        else unlisten = un;
      } catch {
        /* 非 Tauri 环境或权限不可用：保留点击/粘贴路径 */
      }
    })();
    return () => { dead = true; unlisten?.(); };
  }, [addFiles, showToast]);

  const browse = async (side: "file1" | "file2") => {
    try {
      const paths = await pickFiles(side);
      if (paths && paths.length) await addFiles(side, paths, false);
    } catch (e) {
      const msg = errText(e);
      pushLog(`打开文件对话框失败：${msg}`);
      showToast(`打开文件对话框失败：${msg}`, true);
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
      showToast("剪贴板里没有图片或文件（先截图或复制文件，再在文件框内 Ctrl+V）", true);
    } catch (err) {
      showToast(`粘贴失败：${errText(err)}`, true);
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
      : "请选择文件1 与文件2");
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
        pushLog(`自动识别字段映射完成：文件1（${desc("file1")}）/ 文件2（${desc("file2")}）`);
        setStatus("字段映射已自动识别，可开始核对");
      } catch (e) {
        if (token === inferToken.current) {
          pushLog(`自动识别字段映射失败：${errText(e)}`);
          setStatus("自动识别字段映射失败，请手动选择列");
        }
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
    if (manualRef.current.some((row) => row.some(Boolean))
        && !window.confirm("重新自动识别将覆盖手工选择的字段映射，确认继续？")) {
      return;
    }
    const cleared = emptyManual();
    manualRef.current = cleared;
    setManual(cleared);
    setMapMeta(emptyMeta());
    setInferNonce((n) => n + 1);
  };

  const handleCancelCheck = async () => {
    if (!busy || cancelling) return;
    setCancelling(true);
    cancelledRef.current = true;
    try {
      await rpc("cancel", {}, 5000);
    } catch (e) {
      const msg = errText(e);
      pushLog(`取消请求失败：${msg}`);
      showToast(`取消请求失败：${msg}`, true);
    }
  };

  const startCheck = async () => {
    if (!files1.length || !files2.length) {
      showToast("请先选择文件1 与文件2", true);
      return;
    }
    if (files1.some((f) => f.loading || f.counting) || files2.some((f) => f.loading || f.counting)) {
      showToast("文件还在读取或识别中，请稍候", true);
      return;
    }
    if (files1.some((f) => f.error) || files2.some((f) => f.error)) {
      showToast("有文件读取失败，请先移除失败的文件再核对", true);
      return;
    }
    const missingSide = (si: 0 | 1) => FIELD_KEYS
      .filter((k) => !mapping[k][si])
      .map((k) => FIELD_LABEL[k]);
    const miss1 = missingSide(0);
    const miss2 = missingSide(1);
    if (miss1.length || miss2.length) {
      const parts: string[] = [];
      if (miss1.length) parts.push(`文件1 缺少字段映射：${miss1.join("、")}`);
      if (miss2.length) parts.push(`文件2 缺少字段映射：${miss2.join("、")}`);
      showToast(`${parts.join("；")}——请先在「字段映射」里选择列`, true);
      return;
    }
    const runId = ++runIdRef.current;
    cancelledRef.current = false;
    setBusy(true);
    setCancelling(false);
    setLogOpen(true);
    setRunProgress("");
    setStatus("正在核对…");
    try {
      const file1_sheets: Record<string, string> = {};
      const file2_sheets: Record<string, string> = {};
      files1.forEach((f) => { if (f.sheet) file1_sheets[f.path] = f.sheet; });
      files2.forEach((f) => { if (f.sheet) file2_sheets[f.path] = f.sheet; });
      const buildSideMap = (si: 0 | 1) => {
        const out: Record<string, string | null> = {};
        FIELD_KEYS.forEach((k, fi) => {
          const val = mapping[k][si];
          if (val) out[k] = val;
          else if (manual[fi]?.[si]) out[k] = null;
        });
        return out;
      };
      const m = { file1: buildSideMap(0), file2: buildSideMap(1) };
      const rk = (settings.record_key || "").split(",").map((s) => s.trim()).filter(Boolean);
      const res = await rpc<CompareResult>("compare", {
        file1: files1.map((f) => f.path),
        file2: files2.map((f) => f.path),
        file1_sheets, file2_sheets, mapping: m, record_key: rk,
        cfg_overrides: {
          thresholds: { confidence_low: Number(settings.confidence_low) },
        },
      }, 1800000);
      if (runId !== runIdRef.current) return;
      setResult(res);
      setDetail(null);
      const s = res.summary || {};
      const problems = (s.diff ?? 0) + (s.pending ?? 0) + (s.suspect ?? 0) + (s.unmatched ?? 0);
      setTab(problems > 0 ? "problems" : "ok");
      setStatusFilter("all");
      setStatus(`核对完成：文件1 共 ${s.total ?? 0} 条，对不上 ${problems} 条（一致 ${s.ok ?? 0} 条）`);
      pushLog(`核对完成：文件1 ${s.total ?? 0} 条，一致 ${s.ok ?? 0}，差异 ${s.diff ?? 0}，待确认 ${s.pending ?? 0}，未找到 ${s.unmatched ?? 0}，文件2 另有 ${s.file2_only ?? 0}`);
    } catch (e) {
      if (runId !== runIdRef.current) return;
      const msg = errText(e);
      if (cancelledRef.current || msg.includes("已取消")) {
        setStatus("已取消核对");
        pushLog("已取消核对");
        showToast("已取消核对");
      } else {
        setStatus("核对失败");
        showToast(`核对失败：${msg}`, true);
        pushLog(`核对失败：${msg}`);
      }
    } finally {
      if (runId === runIdRef.current) {
        setBusy(false);
        setCancelling(false);
        setRunProgress("");
      }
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
      const msg = errText(e);
      pushLog(`导出失败：${msg}`);
      showToast(`导出失败：${msg}`, true);
    }
  };

  const onSavedSettings = (s: AppSettings) => {
    setSettings(s);
  };

  const missingMapping = (si: 0 | 1) => FIELD_KEYS
    .filter((k) => !mapping[k][si])
    .map((k) => FIELD_LABEL[k]);
  const startBlockReason = (() => {
    if (!files1.length || !files2.length) return "请选择文件1 与文件2";
    if (files1.some((f) => f.loading || f.counting) || files2.some((f) => f.loading || f.counting)) {
      return "文件读取或识别中…";
    }
    if (files1.some((f) => f.error) || files2.some((f) => f.error)) {
      return "有文件读取失败，请移除或重试";
    }
    if (inferring) return "正在自动识别字段映射…";
    const miss1 = missingMapping(0);
    const miss2 = missingMapping(1);
    if (miss1.length || miss2.length) {
      const parts: string[] = [];
      if (miss1.length) parts.push(`文件1 ${miss1.join("、")}`);
      if (miss2.length) parts.push(`文件2 ${miss2.join("、")}`);
      return `请完成字段映射：${parts.join("；")}`;
    }
    return "";
  })();
  const hasAnyFile = files1.length > 0 || files2.length > 0;

  return (
    <div className="app-shell">
      <header className="toolbar">
        <div className="brand">
          <span className="brand-mark" aria-hidden="true">核</span>
          <span className="brand-title">{info.name}</span>
          <span className="brand-meta">v{info.version}</span>
          <span className="brand-chip">本地 OCR</span>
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
                <p className="section-note">文件1 待核对明细，文件2 基准侧；支持拖拽、点击或 Ctrl+V 粘贴。</p>
              </div>
            </div>
            <div className="intake-grid">
              <FileIntake
                side="file1"
                files={files1}
                progress={fileProgress}
                dragging={draggingSide === "file1"}
                onBrowse={() => browse("file1")}
                onPaste={(e) => handlePaste("file1", e)}
                onDropFiles={handleDropFiles("file1")}
                onRemove={(p) => removeFile("file1", p)}
                onRetry={(p) => { void retryFile("file1", p); }}
                onChangeSheet={(p, s) => changeSheet("file1", p, s)}
              />
              <FileIntake
                side="file2"
                files={files2}
                progress={fileProgress}
                dragging={draggingSide === "file2"}
                onBrowse={() => browse("file2")}
                onPaste={(e) => handlePaste("file2", e)}
                onDropFiles={handleDropFiles("file2")}
                onRemove={(p) => removeFile("file2", p)}
                onRetry={(p) => { void retryFile("file2", p); }}
                onChangeSheet={(p, s) => changeSheet("file2", p, s)}
              />
            </div>
          </section>

          <section className="section">
            <div className="section-head">
              <div className="section-head-text">
                <span className="section-step">步骤 2</span>
                <h2 className="section-title">字段映射</h2>
                <p className="section-note">根据表头与列内容自动推断，可手动调整后开始核对。</p>
              </div>
              <Button
                size="sm" variant="tinted" icon="refresh"
                disabled={inferring || !files1.length || !files2.length}
                onClick={reInfer}
              >
                {inferring ? "识别中…" : "重新自动识别"}
              </Button>
            </div>
            <div className={`mapping-card ${hasAnyFile ? "" : "is-empty"}`}>
              {!hasAnyFile ? (
                <div className="mapping-empty">选择两侧文件后自动识别字段映射</div>
              ) : (
                <>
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
                        const showPct = !isManual && source === "auto" && meta.confidence > 0;
                        const showMeta = isManual || source !== "none" || !!meta.evidence;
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
                            {showMeta && (
                              <div
                                className={`map-meta src-${source}`}
                                title={isManual ? "手动选择" : (meta.evidence || "未自动识别")}
                              >
                                <span className="map-src">{srcLabel}</span>
                                {showPct && <span className="map-pct">{pct(meta.confidence)}</span>}
                                {!isManual && meta.evidence && <span className="map-evidence">{meta.evidence}</span>}
                              </div>
                            )}
                          </div>
                        );
                      })}
                    </div>
                  ))}
                </>
              )}
              <div className="actions-row">
                <Button variant="primary" icon={busy ? undefined : "play"} disabled={busy || !!startBlockReason} onClick={startCheck}>
                  {busy ? <><Spinner size={14} /> {cancelling ? "正在取消…" : "核对中…"}</> : result ? "重新核对" : "开始核对"}
                </Button>
                {busy && (
                  <Button variant="tinted" disabled={cancelling} onClick={() => { void handleCancelCheck(); }}>
                    {cancelling ? "正在取消…" : "取消核对"}
                  </Button>
                )}
                <Button variant="tinted" icon="download" disabled={!result || busy} onClick={exportReport}>
                  导出核对报告
                </Button>
                <span className="status-text" role="status" aria-live="polite">
                  {busy ? status : (startBlockReason || status)}
                </span>
              </div>
              {busy && (
                <div className="run-status" role="status" aria-live="polite">
                  <Spinner size={14} />
                  <span className="run-status-text">{runProgress || "正在核对…"}</span>
                  <div className="run-progress" aria-hidden="true"><span /></div>
                </div>
              )}
            </div>
            <div className={`run-log-panel ${logOpen ? "is-open" : ""}`}>
              <button
                type="button"
                className="run-log-toggle"
                aria-expanded={logOpen}
                onClick={() => setLogOpen((v) => !v)}
              >
                <span>运行日志 <span className="run-log-count">{logs.length}</span></span>
                <Icon name="chevron-down" size={14} className="chev" />
              </button>
              {logOpen && (
                <div className="run-log-body">
                  <div className="logbox" ref={logBoxRef} role="log" aria-live="polite">
                    {logs.length === 0
                      ? <span className="muted footnote">暂无日志</span>
                      : logs.slice(-40).map((l, i) => <div key={i}>{l}</div>)}
                  </div>
                </div>
              )}
            </div>
          </section>

          <section className="section" ref={resultsRef}>
            <div className="section-head">
              <div className="section-head-text">
                <span className="section-step">步骤 3</span>
                <h2 className="section-title">核对结果</h2>
                <p className="section-note">以文件1 为主体，文件2 多余记录不列为问题。</p>
              </div>
            </div>
            {result ? (
              <ResultView
                result={result}
                mapping={mapping}
                tab={tab}
                onTab={(t) => { setTab(t); setStatusFilter("all"); }}
                statusFilter={statusFilter}
                onStatusFilter={setStatusFilter}
                onPick={setDetail}
              />
            ) : (
              <div className="empty-card">
                <div className="empty-glyph"><Icon name="swap" size={18} /></div>
                <div>
                  <div className="empty-title">等待开始核对</div>
                  <div className="empty-desc">选择两侧文件并确认字段映射后，点击「开始核对」查看逐条结果。</div>
                </div>
              </div>
            )}
          </section>
        </main>
      </div>

      {detail && <DetailInspector item={detail} onClose={() => setDetail(null)} />}
      {showSettings && (
        <SettingsSheet
          settings={settings}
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
      {toast && (
        <div
          className={`toast ${toastError ? "toast-error" : ""}`}
          role={toastError ? "alert" : "status"}
          aria-live={toastError ? "assertive" : "polite"}
        >
          {toast}
        </div>
      )}
    </div>
  );
}
