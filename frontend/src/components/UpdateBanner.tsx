import React, { useEffect, useState } from "react";
import { fmtBytes } from "../lib";
import type { UpdateSnapshot } from "../types";
import { Button, Icon, Spinner } from "./ui";

type Props = {
  update: UpdateSnapshot | null;
  checking: boolean;
  onCheck: () => void;
  onDownload: () => void;
  onInstall: (mode: "restart" | "on_exit" | "cancel") => void;
  onOpenSettings: () => void;
};

/** 顶部更新横幅：发现新版本 / 下载进度 / 已下载可安装 / 退出时安装 / 失败。 */
export default function UpdateBanner({
  update, checking, onCheck, onDownload, onInstall, onOpenSettings,
}: Props) {
  const [collapsed, setCollapsed] = useState(false);
  const version = update?.release?.version || "";
  useEffect(() => { setCollapsed(false); }, [version, update?.status]);

  if (!update) return null;
  const st = update.status;
  if (collapsed) return null;
  if (!["available", "downloading", "downloaded", "ready_on_exit", "installing", "error"].includes(st)) {
    return null;
  }
  if (st === "error" && !update.error) return null;

  const rel = update.release;
  const p = update.progress;
  const percent = p ? Math.max(0, Math.min(100, Math.round(p.percent || 0))) : 0;

  return (
    <div className={`update-banner st-${st}`}>
      <div className="update-icon">
        {st === "downloading" || st === "installing" ? <Spinner size={16} /> : <Icon name="download" size={17} />}
      </div>
      <div className="update-body" role="status" aria-live="polite">
        {st === "available" && rel && (
          <>
            <div className="update-title">发现新版本 v{rel.version}</div>
            <div className="update-sub">
              {rel.size ? `安装包 ${fmtBytes(rel.size)}` : "新版本已发布"}
              {rel.notes ? ` · ${rel.notes.split("\n")[0].slice(0, 90)}` : ""}
            </div>
          </>
        )}
        {st === "downloading" && rel && (
          <>
            <div className="update-title">正在下载更新 v{rel.version}… {percent}%</div>
            <div
              className="update-progress"
              role="progressbar"
              aria-label={`下载进度 ${percent}%`}
              aria-valuemin={0}
              aria-valuemax={100}
              aria-valuenow={percent}
            >
              <span style={{ width: `${percent}%` }} />
            </div>
            <div className="update-sub">
              {fmtBytes(p?.downloaded)} / {fmtBytes(p?.total || rel.size)}
            </div>
          </>
        )}
        {st === "downloaded" && rel && (
          <>
            <div className="update-title">更新 v{rel.version} 已下载并通过签名与 SHA-256 校验</div>
            <div className="update-sub">安装时程序会退出，约数秒后自动重启为新版本；用户数据与设置在升级后保留。</div>
          </>
        )}
        {st === "ready_on_exit" && rel && (
          <>
            <div className="update-title">已设置：退出程序时安装 v{rel.version}</div>
            <div className="update-sub">退出后会静默覆盖安装并自动重启为新版本。</div>
          </>
        )}
        {st === "installing" && (
          <>
            <div className="update-title">正在退出并安装更新…</div>
            <div className="update-sub">请稍候，安装完成后会自动重启新版本。</div>
          </>
        )}
        {st === "error" && (
          <>
            <div className="update-title">更新失败</div>
            <div className="update-sub">{update.error}</div>
          </>
        )}
      </div>
      <div className="update-actions">
        {st === "available" && (
          <>
            <Button size="sm" variant="primary" icon="download" onClick={onDownload}>下载更新</Button>
            <Button size="sm" variant="tinted" onClick={onOpenSettings}>详情</Button>
            <Button size="sm" variant="plain" onClick={() => setCollapsed(true)}>稍后</Button>
          </>
        )}
        {st === "downloading" && (
          <Button size="sm" variant="plain" onClick={() => setCollapsed(true)}>收起</Button>
        )}
        {st === "downloaded" && (
          <>
            <Button size="sm" variant="primary" onClick={() => onInstall("restart")}>立即重启安装</Button>
            <Button size="sm" variant="tinted" onClick={() => onInstall("on_exit")}>退出时安装</Button>
            <Button size="sm" variant="plain" onClick={() => setCollapsed(true)}>稍后</Button>
          </>
        )}
        {st === "ready_on_exit" && (
          <Button size="sm" variant="tinted" onClick={() => onInstall("cancel")}>取消退出安装</Button>
        )}
        {st === "error" && (
          <>
            <Button size="sm" variant="tinted" icon="refresh" disabled={checking} onClick={onCheck}>
              {checking ? "检查中…" : "重试"}
            </Button>
            <Button size="sm" variant="plain" onClick={() => setCollapsed(true)}>关闭</Button>
          </>
        )}
      </div>
    </div>
  );
}
