import { useCallback, useEffect, useRef, useState } from "react";
import { checkModelConnection } from "../api";
import { errText } from "../lib";
import type { ModelConnection, ModelTarget } from "../types";

const STALE_MS = 30_000;

/** 内网单模型（Qwen 助手复核）连通性：启动检测；回窗口且超 30s 自动重检；可手动重检。 */
export function useModelStatus() {
  const [agent, setAgent] = useState<ModelConnection | null>(null);
  const [checking, setChecking] = useState(false);
  const [checkingTarget, setCheckingTarget] = useState<ModelTarget | "all" | null>(null);
  const lastAt = useRef(0);
  const seq = useRef(0);

  const refreshOne = useCallback(async (target: ModelTarget) => {
    try {
      const r = await checkModelConnection(target);
      setAgent(r);
      return r;
    } catch (e: any) {
      const r: ModelConnection = {
        target,
        state: "error",
        latency_ms: null,
        error: errText(e),
        endpoint: "",
        model: "",
        checked_at: Math.floor(Date.now() / 1000),
      };
      setAgent(r);
      return r;
    }
  }, []);

  const refresh = useCallback(async () => {
    const id = ++seq.current;
    setChecking(true);
    setCheckingTarget("all");
    try {
      await refreshOne("agent");
      lastAt.current = Date.now();
    } finally {
      if (id === seq.current) {
        setChecking(false);
        setCheckingTarget(null);
      }
    }
  }, [refreshOne]);

  const refreshTarget = useCallback(async (target: ModelTarget) => {
    setCheckingTarget(target);
    try {
      await refreshOne(target);
      lastAt.current = Date.now();
    } finally {
      setCheckingTarget((cur) => (cur === target ? null : cur));
    }
  }, [refreshOne]);

  useEffect(() => {
    refresh();
    const onFocus = () => {
      if (Date.now() - lastAt.current > STALE_MS) refresh();
    };
    window.addEventListener("focus", onFocus);
    return () => window.removeEventListener("focus", onFocus);
  }, [refresh]);

  return {
    agent,
    checking,
    checkingTarget,
    refresh,
    refreshTarget,
  };
}
