import { invoke } from "@tauri-apps/api/core";
import { listen, type UnlistenFn } from "@tauri-apps/api/event";
import type {
  AppSettings, HeadersInfo, InferredMapping, InspectInfo, ModelConfig, ModelConnection,
  ModelTarget, UpdateSnapshot,
} from "./types";

export const isTauri =
  typeof window !== "undefined" && "__TAURI_INTERNALS__" in (window as any);

export async function rpc<T = any>(
  method: string,
  params: Record<string, any> = {},
  timeoutMs = 600000,
): Promise<T> {
  if (!isTauri) {
    const m = await import("./mock");
    return m.mockRpc<T>(method, params);
  }
  return invoke<T>("rpc", { method, params, timeoutMs });
}

export async function pickFiles(side: "file1" | "file2"): Promise<string[]> {
  if (!isTauri) {
    const m = await import("./mock");
    return m.mockPickFiles(side);
  }
  return invoke<string[]>("pick_files", { kind: side });
}

export async function pickSavePath(defaultName: string): Promise<string | null> {
  if (!isTauri) return `C:\\示例\\${defaultName}`;
  return invoke<string | null>("pick_save_path", { defaultName });
}

export async function savePastedImage(bytes: number[]): Promise<string> {
  if (!isTauri) return `C:\\示例\\粘贴截图_${Date.now()}.png`;
  return invoke<string>("save_pasted_image", { bytes });
}

export async function clipboardRead(): Promise<{ files: string[] }> {
  if (!isTauri) return { files: [] };
  return invoke<{ files: string[] }>("clipboard_read");
}

export async function getSettings(): Promise<AppSettings> {
  if (!isTauri) {
    return {
      minimize_to_tray: true, close_to_tray: true, autostart: false,
      hotkey_enabled: true, hotkey: "Alt+Space", confidence_low: 0.8,
      record_key: "account",
      update: { auto_check: true, mode: "confirm" },
      last_update_check: 0,
    };
  }
  return invoke<AppSettings>("get_settings");
}

export async function saveSettings(settings: AppSettings): Promise<AppSettings> {
  if (!isTauri) return settings;
  return invoke<AppSettings>("save_settings", { settings });
}

export async function getModelConfig(): Promise<ModelConfig> {
  if (!isTauri) {
    return {
      base_url: "http://10.123.3.10:30552/v1/chat/completions",
      model: "Qwen3.8-27B",
      agent_model: "Qwen3.8-27B",
      mineru_model: "MinerU2.5-Pro-1.2B",
      has_api_key: true,
      api_key_masked: "apikey…5701",
    };
  }
  return invoke<ModelConfig>("get_model_config");
}

export async function saveModelConfig(cfg: {
  base_url?: string;
  model?: string;
  agent_model?: string;
  mineru_model?: string;
  api_key?: string;
}): Promise<ModelConfig> {
  if (!isTauri) return getModelConfig();
  return invoke<ModelConfig>("save_model_config", { cfg });
}

export async function checkModelConnection(target: ModelTarget = "agent"): Promise<ModelConnection> {
  if (!isTauri) {
    return {
      target,
      state: "connected",
      latency_ms: target === "mineru" ? 86 : 18,
      error: null,
      endpoint: "http://10.123.3.10:30552/v1/chat/completions",
      model: target === "mineru" ? "MinerU2.5-Pro-1.2B" : "Qwen3.8-27B",
      checked_at: Math.floor(Date.now() / 1000),
    };
  }
  return invoke<ModelConnection>("check_model_connection", { target });
}

export async function appInfo(): Promise<{ name: string; version: string }> {
  if (!isTauri) return { name: "通用核对工具", version: "3.0.0" };
  return invoke<{ name: string; version: string }>("app_info");
}

export async function onSidecarEvent(cb: (payload: any) => void): Promise<UnlistenFn | null> {
  if (!isTauri) return null;
  return listen("sidecar-event", (e) => cb(e.payload));
}

export async function inspectFile(path: string, sheet?: string): Promise<InspectInfo> {
  return rpc<InspectInfo>("inspect", { path, sheet: sheet || null }, 1800000);
}

export async function inferMapping(params: {
  file1: string[];
  file2: string[];
  file1_sheets: Record<string, string>;
  file2_sheets: Record<string, string>;
  use_ai?: boolean;
}): Promise<InferredMapping> {
  return rpc<InferredMapping>("infer_mapping", params, 1800000);
}

export async function extractHeaders(path: string): Promise<HeadersInfo> {
  return rpc<HeadersInfo>("headers", { path }, 1800000);
}

// ---------------------------------------------------------------- 自动更新

function mockUpdateSnapshot(): UpdateSnapshot {
  return {
    status: "idle",
    error: null,
    release: null,
    download_path: null,
    progress: null,
    last_checked: 0,
    current_version: "3.0.0",
    pending_on_exit: false,
    can_install: false,
  };
}

export async function updateStatus(): Promise<UpdateSnapshot> {
  if (!isTauri) return mockUpdateSnapshot();
  return invoke<UpdateSnapshot>("update_status");
}

export async function updateCheck(force = true): Promise<UpdateSnapshot> {
  if (!isTauri) return { ...mockUpdateSnapshot(), status: "up_to_date", last_checked: Math.floor(Date.now() / 1000) };
  return invoke<UpdateSnapshot>("update_check", { force });
}

export async function updateDownload(): Promise<UpdateSnapshot> {
  if (!isTauri) return mockUpdateSnapshot();
  return invoke<UpdateSnapshot>("update_download");
}

export async function updateInstall(mode: "restart" | "on_exit" | "cancel"): Promise<UpdateSnapshot> {
  if (!isTauri) return mockUpdateSnapshot();
  return invoke<UpdateSnapshot>("update_install", { mode });
}

export async function onUpdateProgress(cb: (payload: any) => void): Promise<UnlistenFn | null> {
  if (!isTauri) return null;
  return listen("update-progress", (e) => cb(e.payload));
}

export async function onUpdateEvent(cb: (payload: any) => void): Promise<UnlistenFn | null> {
  if (!isTauri) return null;
  return listen("update-event", (e) => cb(e.payload));
}
