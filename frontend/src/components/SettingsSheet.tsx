import React, { useRef, useState } from "react";
import { saveSettings } from "../api";
import { errText, fmtBytes, fmtDateTime } from "../lib";
import { FIELD_KEYS } from "../types";
import type { AppSettings, UpdateSnapshot } from "../types";
import { useFocusTrap } from "../hooks/useFocusTrap";
import { Button, Icon, Switch } from "./ui";

type Props = {
  settings: AppSettings;
  appVersion: string;
  update: UpdateSnapshot | null;
  updateChecking: boolean;
  onClose: () => void;
  onSaved: (s: AppSettings) => void;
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

const snapshotOf = (s: AppSettings, lowText: string): string => JSON.stringify({
  ...s,
  confidence_low: lowText.trim(),
  record_key: (s.record_key || "").trim(),
  hotkey: (s.hotkey || "").trim(),
});

const ALLOWED_RECORD_KEYS = new Set<string>(FIELD_KEYS as readonly string[]);
const MODIFIER_KEYS = new Set([
  "ctrl", "control", "alt", "shift", "super", "command", "cmd", "commandorcontrol",
]);

export default function SettingsSheet({
  settings, appVersion, update, updateChecking,
  onClose, onSaved, onCheckUpdate, onDownloadUpdate, onInstallUpdate,
}: Props) {
  const initialDraft = (): AppSettings => ({
    ...settings,
    update: { auto_check: true, mode: "confirm", ...(settings.update || {}) },
  });
  const [draft, setDraft] = useState<AppSettings>(initialDraft);
  const [lowText, setLowText] = useState(String(settings.confidence_low));
  const [initialSnap] = useState(() => snapshotOf(initialDraft(), String(settings.confidence_low)));
  const [saving, setSaving] = useState(false);
  const [msg, setMsg] = useState("");
  const modalRef = useRef<HTMLDivElement>(null);

  const errors: { low?: string; recordKey?: string; hotkey?: string } = {};
  const lowNum = Number(lowText);
  if (!lowText.trim() || !Number.isFinite(lowNum) || lowNum <= 0 || lowNum > 1) {
    errors.low = "低置信阈值需为大于 0 且不超过 1 的数值（例如 0.8）";
  }
  const rkParts = (draft.record_key || "").split(",").map((s) => s.trim()).filter(Boolean);
  if (rkParts.some((k) => !ALLOWED_RECORD_KEYS.has(k))) {
    errors.recordKey = `记录键只能使用 ${FIELD_KEYS.join(" / ")}，多个用逗号分隔`;
  }
  if (draft.hotkey_enabled) {
    const hk = (draft.hotkey || "").trim();
    const parts = hk.split("+").map((s) => s.trim()).filter(Boolean);
    if (!hk || parts.length < 2 || MODIFIER_KEYS.has(parts[parts.length - 1].toLowerCase())) {
      errors.hotkey = "快捷键格式如 Alt+Space（需要修饰键 + 按键）";
    }
  }
  const valid = Object.keys(errors).length === 0;
  const dirty = snapshotOf(draft, lowText) !== initialSnap;

  const requestClose = () => {
    if (dirty && !window.confirm("设置有未保存的修改，确定放弃并关闭？")) return;
    onClose();
  };
  useFocusTrap(modalRef, requestClose);

  const save = async () => {
    if (!valid) {
      setMsg("请先修正表单中的错误");
      return;
    }
    setSaving(true);
    setMsg("");
    try {
      const s = await saveSettings({
        ...draft,
        confidence_low: Number(lowText),
        record_key: (draft.record_key || "").trim(),
        hotkey: (draft.hotkey || "").trim(),
        update: {
          auto_check: draft.update?.auto_check ?? true,
          mode: draft.update?.mode ?? "confirm",
          use_system_proxy: draft.update?.use_system_proxy ?? true,
          enable_mirror: draft.update?.enable_mirror ?? true,
        },
      });
      onSaved(s);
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
    <div className="sheet-backdrop" onClick={(e) => { if (e.target === e.currentTarget) requestClose(); }}>
      <div
        ref={modalRef}
        className="sheet-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="settings-title"
        tabIndex={-1}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="sheet-head">
          <h2 id="settings-title">设置</h2>
          <button type="button" className="icon-btn" aria-label="关闭设置" onClick={requestClose}>
            <Icon name="x" size={16} />
          </button>
        </div>

        <div className="sheet-body">
          <section className="set-section">
            <div className="set-section-title">比对与对齐</div>
            <div className="set-group">
              <label className="set-row col">
                <span className="set-label">低置信阈值</span>
                <input
                  className={`input narrow ${errors.low ? "is-invalid" : ""}`}
                  type="number" min={0} max={1} step={0.01}
                  value={lowText}
                  data-modal-initial-focus
                  aria-invalid={!!errors.low}
                  aria-describedby={errors.low ? "low-help low-error" : "low-help"}
                  onChange={(e) => setLowText(e.target.value)}
                />
                <span className="set-help" id="low-help">低于阈值的字段进入「待确认」，不直接判为差异（需 0–1 之间，例如 0.8）。</span>
                {errors.low && <span className="field-error" id="low-error">{errors.low}</span>}
              </label>
              <label className="set-row col">
                <span className="set-label">记录键</span>
                <input
                  className={`input ${errors.recordKey ? "is-invalid" : ""}`}
                  value={draft.record_key}
                  aria-invalid={!!errors.recordKey}
                  aria-describedby={errors.recordKey ? "rk-help rk-error" : "rk-help"}
                  onChange={(e) => setDraft({ ...draft, record_key: e.target.value })}
                  placeholder="account"
                />
                <span className="set-help" id="rk-help">逗号分隔，如 account 或 account,name；留空按行号对齐并提示风险。</span>
                {errors.recordKey && <span className="field-error" id="rk-error">{errors.recordKey}</span>}
              </label>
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
              <div className="set-row">
                <span className="set-label">使用系统代理（如已开启 Clash/V2Ray 系统代理则自动走代理）</span>
                <Switch
                  label="使用系统代理"
                  checked={draft.update?.use_system_proxy ?? true}
                  onChange={(v) => setDraft({
                    ...draft,
                    update: { ...(draft.update || {}), use_system_proxy: v },
                  })}
                />
              </div>
              <div className="set-row col">
                <div className="set-switch-line">
                  <span className="set-label">下载缓慢/失败时尝试国内加速镜像（ghproxy.net）</span>
                  <Switch
                    label="下载缓慢或失败时尝试国内加速镜像"
                    checked={draft.update?.enable_mirror ?? true}
                    onChange={(v) => setDraft({
                      ...draft,
                      update: { ...(draft.update || {}), enable_mirror: v },
                    })}
                  />
                </div>
                <span className="set-help">安装包始终经 ed25519 签名与 SHA-256 校验，镜像无法篡改安装内容。</span>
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
                      下载更新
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
                  <div
                    className="update-progress"
                    role="progressbar"
                    aria-label={`下载进度 ${progressPct}%`}
                    aria-valuemin={0}
                    aria-valuemax={100}
                    aria-valuenow={progressPct}
                  >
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
                  className={`input narrow ${errors.hotkey ? "is-invalid" : ""}`}
                  value={draft.hotkey}
                  disabled={!draft.hotkey_enabled}
                  aria-invalid={!!errors.hotkey}
                  aria-describedby={errors.hotkey ? "hk-error" : undefined}
                  onChange={(e) => setDraft({ ...draft, hotkey: e.target.value })}
                  placeholder="Alt+Space"
                />
              </label>
              {errors.hotkey && <div className="field-error set-row-error" id="hk-error">{errors.hotkey}</div>}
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
          <Button variant="tinted" onClick={requestClose}>取消</Button>
          <Button variant="primary" disabled={saving || !valid} onClick={save}>
            {saving ? "保存中…" : "保存"}
          </Button>
        </div>
      </div>
    </div>
  );
}
