import React, { useEffect, useState } from "react";
import { saveModelConfig, saveSettings } from "../api";
import { errText, fmtBytes, fmtDateTime } from "../lib";
import type { AppSettings, ModelConfig, UpdateSnapshot } from "../types";
import { Button, Icon, Switch } from "./ui";

type Props = {
  settings: AppSettings;
  model: ModelConfig | null;
  appVersion: string;
  update: UpdateSnapshot | null;
  updateChecking: boolean;
  onClose: () => void;
  onSaved: (s: AppSettings, m: ModelConfig) => void;
  onCheckUpdate: () => Promise<void>;
  onDownloadUpdate: () => void;
  onInstallUpdate: (mode: "restart" | "on_exit" | "cancel") => void;
};

function updateStatusText(u: UpdateSnapshot | null, checking: boolean): string {
  if (checking) return "正在检查更新…";
  if (!u) return "尚未检查";
  switch (u.status) {
    case "checking": return "正在检查更新…";
    case "available": return `发现新版本 v${u.release?.version || ""}`;
    case "up_to_date": return `已是最新版本（v${u.current_version}）`;
    case "downloading": return `正在下载 v${u.release?.version || ""}… ${Math.round(u.progress?.percent || 0)}%`;
    case "downloaded": return `v${u.release?.version || ""} 已下载并通过校验，可安装`;
    case "ready_on_exit": return `v${u.release?.version || ""} 将在退出时安装`;
    case "installing": return "正在退出并安装更新…";
    case "error": return `检查/更新失败：${u.error || "未知错误"}`;
    default: return "尚未检查";
  }
}

export default function SettingsSheet({
  settings, model, appVersion, update, updateChecking,
  onClose, onSaved, onCheckUpdate, onDownloadUpdate, onInstallUpdate,
}: Props) {
  const [draft, setDraft] = useState<AppSettings>({
    ...settings,
    update: { auto_check: true, mode: "confirm", ...(settings.update || {}) },
  });
  const [baseUrl, setBaseUrl] = useState(model?.base_url || "");
  const [agentModel, setAgentModel] = useState(model?.agent_model || model?.model || "");
  const [apiKey, setApiKey] = useState("");
  const [saving, setSaving] = useState(false);
  const [msg, setMsg] = useState("");

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const save = async () => {
    setSaving(true);
    setMsg("");
    try {
      const s = await saveSettings({
        ...draft,
        confidence_low: Number(draft.confidence_low),
        record_key: draft.record_key.trim(),
        ocr_always_crosscheck: draft.ocr_always_crosscheck === true,
        update: {
          auto_check: draft.update?.auto_check ?? true,
          mode: draft.update?.mode ?? "confirm",
        },
      });
      const m = await saveModelConfig({
        base_url: baseUrl,
        agent_model: agentModel,
        api_key: apiKey || undefined,
      });
      onSaved(s, m);
      onClose();
    } catch (e) {
      setMsg(`保存失败：${errText(e)}`);
    } finally {
      setSaving(false);
    }
  };

  const u = update;
  const st = updateStatusText(u, updateChecking);
  const rel = u?.release;
  const progressPct = Math.max(0, Math.min(100, Math.round(u?.progress?.percent || 0)));

  return (
    <div className="sheet-backdrop" onClick={onClose}>
      <div
        className="sheet-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="settings-title"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="sheet-head">
          <h2 id="settings-title">设置</h2>
          <button type="button" className="icon-btn" aria-label="关闭设置" onClick={onClose}>
            <Icon name="x" size={16} />
          </button>
        </div>

        <div className="sheet-body">
          <section className="set-section">
            <div className="set-section-title">内网模型（内置配置，安装即可用）</div>
            <div className="set-group">
              <div className="set-row">
                <span className="set-label">当前密钥</span>
                <span className="mono muted">{model?.api_key_masked || "（未配置）"}</span>
              </div>
              <label className="set-row col">
                <span className="set-label">Base URL</span>
                <input
                  className="input"
                  value={baseUrl}
                  onChange={(e) => setBaseUrl(e.target.value)}
                  placeholder="http://10.123.3.10:30552/v1/chat/completions"
                />
              </label>
              <label className="set-row col">
                <span className="set-label">Qwen 模型名（复核 / 兜底）</span>
                <input
                  className="input"
                  value={agentModel}
                  onChange={(e) => setAgentModel(e.target.value)}
                  placeholder="Qwen3.8-27B"
                />
              </label>
              <label className="set-row col">
                <span className="set-label">API Key（留空则保持不变）</span>
                <input
                  className="input"
                  type="password"
                  value={apiKey}
                  onChange={(e) => setApiKey(e.target.value)}
                  placeholder="••••••••"
                  autoComplete="off"
                />
              </label>
            </div>
          </section>

          <section className="set-section">
            <div className="set-section-title">比对与对齐</div>
            <div className="set-group">
              <label className="set-row col">
                <span className="set-label">低置信阈值</span>
                <input
                  className="input narrow"
                  type="number" min={0} max={1} step={0.01}
                  value={draft.confidence_low}
                  onChange={(e) => setDraft({ ...draft, confidence_low: Number(e.target.value) })}
                />
                <span className="set-help">低于阈值的字段进入「待确认」，不直接判为差异。</span>
              </label>
              <label className="set-row col">
                <span className="set-label">记录键</span>
                <input
                  className="input"
                  value={draft.record_key}
                  onChange={(e) => setDraft({ ...draft, record_key: e.target.value })}
                  placeholder="account"
                />
                <span className="set-help">逗号分隔，如 account 或 account,name；留空按行号对齐并提示风险。</span>
              </label>
              <div className="set-row col">
                <span className="set-label">始终用 Qwen 交叉校验（安全模式）</span>
                <Switch
                  label="始终用 Qwen 交叉校验（安全模式）"
                  checked={draft.ocr_always_crosscheck === true}
                  onChange={(v) => setDraft({ ...draft, ocr_always_crosscheck: v })}
                />
                <span className="set-help">开启后所有本地 OCR 结果都会与 Qwen 按段结构化结果交叉校验；冲突或 Qwen 不可用时字段降为 60% 置信，进入待确认队列。</span>
              </div>
            </div>
          </section>

          <section className="set-section" id="update-section">
            <div className="set-section-title">软件更新</div>
            <div className="set-group">
              <div className="set-row">
                <span className="set-label">当前版本</span>
                <span className="mono">v{appVersion}</span>
              </div>
              <div className="set-row">
                <span className="set-label">上次检查</span>
                <span className="muted">{fmtDateTime(u?.last_checked)}</span>
              </div>
              <div className="set-row">
                <span className="set-label">启动时自动检查（每 6 小时最多一次）</span>
                <Switch
                  label="启动时自动检查更新"
                  checked={draft.update?.auto_check ?? true}
                  onChange={(v) => setDraft({
                    ...draft,
                    update: { ...(draft.update || {}), auto_check: v },
                  })}
                />
              </div>
              <label className="set-row col">
                <span className="set-label">更新方式</span>
                <select
                  className="select"
                  aria-label="更新方式"
                  value={draft.update?.mode || "confirm"}
                  onChange={(e) => setDraft({
                    ...draft,
                    update: { ...(draft.update || {}), mode: e.target.value },
                  })}
                >
                  <option value="confirm">提示确认后再下载（默认）</option>
                  <option value="auto">自动下载，仅提示安装</option>
                </select>
                <span className="set-help">下载后校验 ed25519 签名清单与 SHA-256；安装时退出程序并由更新助手静默覆盖，失败自动回滚。</span>
              </label>
              <div className="set-row col">
                <div className="update-row-actions">
                  <Button
                    size="sm" variant="tinted" icon="refresh"
                    disabled={updateChecking || u?.status === "downloading" || u?.status === "installing"}
                    onClick={() => { onCheckUpdate(); }}
                  >
                    {updateChecking ? "检查中…" : "检查更新"}
                  </Button>
                  {(u?.status === "available" || u?.status === "error") && (
                    <Button
                      size="sm" variant="primary" icon="download"
                      disabled={u?.status === "error" && !u?.release}
                      onClick={onDownloadUpdate}
                    >
                      下载并安装
                    </Button>
                  )}
                  {u?.status === "downloaded" && (
                    <>
                      <Button size="sm" variant="primary" onClick={() => onInstallUpdate("restart")}>立即重启安装</Button>
                      <Button size="sm" variant="tinted" onClick={() => onInstallUpdate("on_exit")}>退出时安装</Button>
                    </>
                  )}
                  {u?.status === "ready_on_exit" && (
                    <Button size="sm" variant="tinted" onClick={() => onInstallUpdate("cancel")}>取消退出安装</Button>
                  )}
                </div>
                <div className={`update-state ${u?.status === "error" ? "is-bad" : ""}`} role="status" aria-live="polite">
                  {st}
                </div>
                {u?.status === "downloading" && (
                  <div className="update-progress" aria-label={`下载进度 ${progressPct}%`}>
                    <span style={{ width: `${progressPct}%` }} />
                  </div>
                )}
                {rel && (u?.status === "available" || u?.status === "downloaded" || u?.status === "ready_on_exit") && (
                  <div className="update-release">
                    <div className="update-release-meta">
                      v{rel.version} · {fmtBytes(rel.size)}
                      {rel.published_at ? ` · ${rel.published_at.slice(0, 10)}` : ""}
                    </div>
                    {rel.notes && <pre className="update-notes">{rel.notes}</pre>}
                  </div>
                )}
              </div>
            </div>
          </section>

          <section className="set-section">
            <div className="set-section-title">桌面集成</div>
            <div className="set-group">
              <div className="set-row">
                <span className="set-label">关闭窗口时收进托盘</span>
                <Switch
                  label="关闭窗口时收进托盘"
                  checked={draft.close_to_tray}
                  onChange={(v) => setDraft({ ...draft, close_to_tray: v })}
                />
              </div>
              <div className="set-row">
                <span className="set-label">最小化时收进托盘</span>
                <Switch
                  label="最小化时收进托盘"
                  checked={draft.minimize_to_tray}
                  onChange={(v) => setDraft({ ...draft, minimize_to_tray: v })}
                />
              </div>
              <div className="set-row">
                <span className="set-label">启用全局快捷键</span>
                <Switch
                  label="启用全局快捷键"
                  checked={draft.hotkey_enabled}
                  onChange={(v) => setDraft({ ...draft, hotkey_enabled: v })}
                />
              </div>
              <label className="set-row">
                <span className="set-label">快捷键</span>
                <input
                  className="input narrow"
                  value={draft.hotkey}
                  onChange={(e) => setDraft({ ...draft, hotkey: e.target.value })}
                  placeholder="Alt+Space"
                />
              </label>
              <div className="set-row">
                <span className="set-label">开机自启动</span>
                <Switch
                  label="开机自启动"
                  checked={draft.autostart}
                  onChange={(v) => setDraft({ ...draft, autostart: v })}
                />
              </div>
            </div>
          </section>
          {msg && (
            <div className="note note-warn" role="alert">
              <Icon name="alert" size={15} /><span>{msg}</span>
            </div>
          )}
        </div>

        <div className="sheet-foot">
          <Button variant="tinted" onClick={onClose}>取消</Button>
          <Button variant="primary" disabled={saving} onClick={save}>
            {saving ? "保存中…" : "保存"}
          </Button>
        </div>
      </div>
    </div>
  );
}
