import React from "react";
import { pct } from "../lib";
import { SOURCE_LABEL, STATUS_LABEL } from "../types";

export type IconName =
  | "sliders" | "plus" | "x" | "folder" | "refresh" | "check" | "alert" | "info"
  | "swap" | "play" | "download" | "chevron-down" | "paste" | "clock";

const PATHS: Record<IconName, React.ReactNode> = {
  sliders: (
    <>
      <line x1="4" y1="7" x2="14" y2="7" /><line x1="18" y1="7" x2="20" y2="7" />
      <circle cx="16" cy="7" r="2" />
      <line x1="4" y1="12" x2="6" y2="12" /><line x1="10" y1="12" x2="20" y2="12" />
      <circle cx="8" cy="12" r="2" />
      <line x1="4" y1="17" x2="12" y2="17" /><line x1="16" y1="17" x2="20" y2="17" />
      <circle cx="14" cy="17" r="2" />
    </>
  ),
  plus: <><line x1="12" y1="5" x2="12" y2="19" /><line x1="5" y1="12" x2="19" y2="12" /></>,
  x: <><line x1="6" y1="6" x2="18" y2="18" /><line x1="18" y1="6" x2="6" y2="18" /></>,
  folder: <path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z" />,
  refresh: (
    <>
      <path d="M20 12a8 8 0 1 1-2.34-5.66" />
      <path d="M20 4v5h-5" />
    </>
  ),
  check: <path d="M5 12.5l4.5 4.5L19 7" />,
  alert: (
    <>
      <circle cx="12" cy="12" r="9" />
      <line x1="12" y1="7.5" x2="12" y2="13" />
      <circle cx="12" cy="16.4" r="0.7" fill="currentColor" stroke="none" />
    </>
  ),
  info: (
    <>
      <circle cx="12" cy="12" r="9" />
      <line x1="12" y1="11" x2="12" y2="16.5" />
      <circle cx="12" cy="7.8" r="0.7" fill="currentColor" stroke="none" />
    </>
  ),
  swap: <><path d="M7 7h11l-3-3" /><path d="M17 17H6l3 3" /></>,
  play: <path d="M8 5.5v13l11-6.5z" fill="currentColor" stroke="none" />,
  download: <><path d="M12 4v11" /><path d="M7 11l5 5 5-5" /><path d="M5 20h14" /></>,
  "chevron-down": <path d="M6 9l6 6 6-6" />,
  paste: (
    <>
      <rect x="6" y="5" width="12" height="15" rx="2" />
      <path d="M9 5V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v1" />
      <path d="M9 11h6M9 15h4" />
    </>
  ),
  clock: <><circle cx="12" cy="12" r="9" /><path d="M12 7v5l3 2" /></>,
};

export function Icon({
  name, size = 16, className, label,
}: { name: IconName; size?: number; className?: string; label?: string }) {
  return (
    <svg
      className={`icon ${className || ""}`}
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={1.6}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden={label ? undefined : true}
      aria-label={label}
      role={label ? "img" : undefined}
    >
      {PATHS[name]}
    </svg>
  );
}

type ButtonProps = React.ButtonHTMLAttributes<HTMLButtonElement> & {
  variant?: "primary" | "tinted" | "plain" | "destructive";
  size?: "md" | "sm" | "icon";
  icon?: IconName;
};

export function Button({
  variant = "tinted", size = "md", icon, children, className = "", type = "button", ...rest
}: ButtonProps) {
  return (
    <button
      type={type}
      className={`btn ${variant} ${size} ${className}`}
      {...rest}
    >
      {icon && <Icon name={icon} size={size === "sm" ? 14 : 15} />}
      {children}
    </button>
  );
}

export function Segmented<T extends string>({
  options, value, onChange, ariaLabel,
}: {
  options: { value: T; label: string; count?: number }[];
  value: T;
  onChange: (v: T) => void;
  ariaLabel?: string;
}) {
  return (
    <div className="segmented" role="tablist" aria-label={ariaLabel}>
      {options.map((o) => (
        <button
          key={o.value}
          type="button"
          role="tab"
          aria-selected={value === o.value}
          className={`seg-btn ${value === o.value ? "is-on" : ""}`}
          onClick={() => onChange(o.value)}
        >
          {o.label}
          {typeof o.count === "number" && <span className="seg-count">{o.count}</span>}
        </button>
      ))}
    </div>
  );
}

export function Switch({
  checked, onChange, label, disabled,
}: { checked: boolean; onChange: (v: boolean) => void; label: string; disabled?: boolean }) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={label}
      disabled={disabled}
      className={`switch ${checked ? "is-on" : ""}`}
      onClick={() => onChange(!checked)}
    >
      <span className="switch-knob" />
    </button>
  );
}

export function StatusBadge({ status }: { status: string }) {
  return (
    <span className={`badge st-${status}`}>
      <span className="badge-dot" aria-hidden="true" />
      {STATUS_LABEL[status] || status}
    </span>
  );
}

export function MiniBar({ value, warn }: { value: number; warn?: boolean }) {
  return (
    <span className={`bar ${warn ? "bar-warn" : ""}`} title={pct(value)} aria-hidden="true">
      <span style={{ width: `${Math.round((value ?? 0) * 100)}%` }} />
    </span>
  );
}

export function SourceTag({ source }: { source: string }) {
  return <span className={`src-tag src-${source}`}>{SOURCE_LABEL[source] || source}</span>;
}

export function Spinner({ size = 14 }: { size?: number }) {
  return <span className="spinner" style={{ width: size, height: size }} aria-hidden="true" />;
}
