"""stdio JSON-lines RPC 服务端（Tauri sidecar 协议，v3 双模型）。

协议：
- 请求（stdin）：{"id": "...", "method": "...", "params": {...}}
- 响应（stdout）：{"id": "...", "ok": true, "result": ...}
                或 {"id": "...", "ok": false, "error": {"code","message","details"}}
- 模型桥接（双向）：
  Python → stdout: {"type": "ai_request", "id": "ai-...",
                    "payload": {"messages": [...], "max_tokens": N, "target": "mineru|agent",
                                "temperature": 0, ...}}
  Rust   → stdin : {"type": "ai_response", "id": "ai-...", "ok": true,
                    "result": {"content": "...", "finish_reason": "stop",
                               "usage": {...}, "model": "...", "elapsed": 1.2}}
- 事件：{"event": "...", "payload": {...}}

并发：文档解析会并行发起多个模型请求；后台读线程统一读取 stdin 并把
``ai_response`` 按 id 分发给等待的线程，其余请求进入待处理队列由主循环顺序执行。
"""
from __future__ import annotations

import json
import queue
import sys
import threading
import uuid

from ..config import load_config, load_model_defaults
from ..model.gateway import ModelError, ModelGateway
from ..models import CompareResult
from ..registry import EXTRACTORS
from .. import service

VERSION = "3.0.0"


def _error_obj(e: Exception) -> dict:
    return {"code": type(e).__name__, "message": str(e), "details": {}}


class BridgeGateway(ModelGateway):
    """Python 侧桥接网关：发 ai_request 到 stdout，等 Rust 写回 ai_response（线程安全）。"""

    def __init__(self, server: "RpcServer"):
        self.server = server

    def complete(self, messages, **kwargs) -> dict:
        rid = "ai-" + uuid.uuid4().hex[:10]
        ev = threading.Event()
        box: dict = {}
        self.server.register_waiter(rid, ev, box)
        payload = {
            "messages": messages,
            "max_tokens": kwargs.get("max_tokens"),
            "target": kwargs.get("target") or "agent",
        }
        for k in ("temperature", "presence_penalty", "frequency_penalty",
                  "top_p", "seed", "stream"):
            if kwargs.get(k) is not None:
                payload[k] = kwargs[k]
        timeout = float(kwargs.get("timeout") or self.server.ai_timeout)
        try:
            self.server.write({"type": "ai_request", "id": rid, "payload": payload})
            if not ev.wait(timeout=timeout):
                raise ModelError(f"等待模型响应超时（{int(timeout)}s）")
        finally:
            self.server.unregister_waiter(rid)
        if not box.get("ok"):
            err = box.get("error") or "模型调用失败"
            if isinstance(err, dict):
                err = err.get("message") or str(err)
            raise ModelError(str(err))
        return box.get("result") or {}


def _preload_modules() -> None:
    """在启动读线程前预载重型依赖。

    Windows 下当后台线程阻塞在 stdin.readline 时，主线程再 import 带原生扩展的
    模块（openpyxl→numpy 等）会卡在 DLL 初始化；提前在主线程导入即可规避。
    """
    try:
        service._ensure_imports()
    except Exception:
        pass
    for mod in ("openpyxl", "xlrd", "pdfplumber", "pymupdf", "PIL.Image"):
        try:
            __import__(mod)
        except Exception:
            pass


class RpcServer:
    def __init__(self, stdin=None, stdout=None, cfg: dict | None = None,
                 gateway=None, store=None, ai_timeout: float = 600.0):
        self._stdin = stdin or sys.stdin
        self._stdout = stdout or sys.stdout
        self.cfg = cfg or load_config()
        self.store = store
        self.gateway = gateway if gateway is not None else BridgeGateway(self)
        self.queue: list[dict] = []
        self.ai_timeout = float(ai_timeout)
        self._waiters: dict[str, tuple[threading.Event, dict]] = {}
        self._waiters_lock = threading.Lock()
        self._inbox: "queue.Queue[dict | None]" = queue.Queue()
        self._write_lock = threading.Lock()
        self._running = True

    # ---- IO ----
    def write(self, obj: dict) -> None:
        with self._write_lock:
            self._stdout.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")
            self._stdout.flush()

    def read_line(self):
        while True:
            line = self._stdin.readline()
            if not line:
                return None
            if line.strip():
                return line

    # ---- AI waiters ----
    def register_waiter(self, rid: str, ev: threading.Event, box: dict) -> None:
        with self._waiters_lock:
            self._waiters[rid] = (ev, box)

    def unregister_waiter(self, rid: str) -> None:
        with self._waiters_lock:
            self._waiters.pop(rid, None)

    def _dispatch_ai_response(self, msg: dict) -> bool:
        rid = msg.get("id")
        with self._waiters_lock:
            item = self._waiters.get(rid)
        if item is None:
            return False
        ev, box = item
        box["ok"] = bool(msg.get("ok"))
        box["result"] = msg.get("result") or {}
        box["error"] = msg.get("error")
        ev.set()
        return True

    def _reader_loop(self) -> None:
        try:
            while True:
                line = self.read_line()
                if line is None:
                    self._inbox.put(None)
                    return
                try:
                    msg = json.loads(line)
                except Exception as e:
                    self._inbox.put({"ok": False,
                                     "error": _error_obj(ValueError(f"无效 JSON：{e}"))})
                    continue
                if isinstance(msg, dict) and msg.get("type") == "ai_response":
                    self._dispatch_ai_response(msg)
                    continue
                self._inbox.put(msg)
        except Exception as e:
            self._inbox.put({"ok": False, "error": _error_obj(e)})
            self._inbox.put(None)

    # ---- dispatch ----
    def handle(self, method: str, params: dict):
        params = params or {}
        if method == "ping":
            return {"pong": True, "version": VERSION}
        if method == "model_info":
            defaults = load_model_defaults()
            agent_model = defaults.get("agent_model") or defaults.get("model") or ""
            mineru_model = defaults.get("mineru_model") or defaults.get("model") or ""
            return {"configured": bool(defaults.get("base_url") and (mineru_model or agent_model)),
                    "base_url": defaults.get("base_url", ""),
                    "model": agent_model,
                    "mineru_model": mineru_model,
                    "agent_model": agent_model,
                    "has_api_key": bool(defaults.get("api_key"))}
        if method == "extract":
            path = params.get("path")
            if not path:
                raise ValueError("缺少参数 path")
            sheet = params.get("sheet")
            dpi = int(params.get("dpi") or 300)
            use_ai = bool(params.get("use_ai"))
            if use_ai:
                ext = service.extract_file_with_ai(path, cfg=self.cfg, sheet=sheet,
                                                   dpi=dpi, gateway=self.gateway)
            else:
                ext = service.extract_file(path, cfg=self.cfg, sheet=sheet, dpi=dpi,
                                           gateway=self.gateway)
            return ext.to_dict()
        if method == "headers":
            path = params.get("path")
            if not path:
                raise ValueError("缺少参数 path")
            return service.extract_headers(path, cfg=self.cfg,
                                           dpi=int(params.get("dpi") or 300),
                                           gateway=self.gateway)
        if method == "inspect":
            path = params.get("path")
            if not path:
                raise ValueError("缺少参数 path")

            def progress_inspect(msg):
                self.write({"event": "progress",
                            "payload": {"message": msg, "scope": "inspect",
                                        "path": path}})

            return service.inspect_file(path, sheet=params.get("sheet"),
                                        cfg=self.cfg, dpi=int(params.get("dpi") or 300),
                                        progress=progress_inspect,
                                        gateway=self.gateway)
        if method == "infer_mapping":
            file1 = params.get("file1") or ([params["path1"]] if params.get("path1") else [])
            file2 = params.get("file2") or ([params["path2"]] if params.get("path2") else [])
            if not file1 or not file2:
                raise ValueError("缺少参数：file1 / file2（每侧为路径列表）")
            use_ai = bool(params.get("use_ai"))

            def progress_infer(msg):
                self.write({"event": "progress",
                            "payload": {"message": msg, "scope": "infer_mapping"}})

            return service.infer_mapping_files(
                list(file1), list(file2),
                file1_sheets=params.get("file1_sheets") or {},
                file2_sheets=params.get("file2_sheets") or {},
                cfg=self.cfg, dpi=int(params.get("dpi") or 300),
                gateway=self.gateway, use_ai=use_ai,
                progress=progress_infer,
            )
        if method == "compare":
            file1 = params.get("file1") or ([params["path1"]] if params.get("path1") else [])
            file2 = params.get("file2") or ([params["path2"]] if params.get("path2") else [])
            if not file1 or not file2:
                raise ValueError("缺少参数：file1 / file2（每侧为路径列表）")
            use_ai = params.get("use_ai", False)
            cfg = self.cfg
            if params.get("cfg_overrides"):
                cfg = load_config(params.get("cfg_overrides"))

            def progress(msg):
                self.write({"event": "progress", "payload": {"message": msg}})

            result = service.compare_files(
                list(file1), list(file2),
                file1_sheets=params.get("file1_sheets") or {},
                file2_sheets=params.get("file2_sheets") or {},
                mapping=params.get("mapping"),
                record_key=params.get("record_key"),
                cfg=cfg, dpi=int(params.get("dpi") or 300),
                gateway=self.gateway, use_ai=use_ai,
                progress=progress,
            )
            if self.store is not None:
                tid = self.store.create_task()
                for p in file1:
                    self.store.add_file(tid, "file1", p, kind=params.get("file1_kind", ""),
                                        sheet=(params.get("file1_sheets") or {}).get(p, ""))
                for p in file2:
                    self.store.add_file(tid, "file2", p, kind=params.get("file2_kind", ""),
                                        sheet=(params.get("file2_sheets") or {}).get(p, ""))
                self.store.add_mapping_version(
                    tid, {"mapping": params.get("mapping"),
                          "file1_field_map": result.meta.get("file1", {}).get("field_map"),
                          "file2_field_map": result.meta.get("file2", {}).get("field_map")},
                    params.get("record_key"))
                self.store.save_result(tid, result)
                result.meta["task_id"] = tid
            return result.to_dict()
        if method == "export":
            from ..export import export_report
            out_path = params.get("out_path")
            if not out_path:
                raise ValueError("缺少参数 out_path")
            result = params.get("result")
            path = export_report(out_path, result or {}, params.get("ctx") or {})
            return {"path": path}
        if method == "model_suggest_mapping":
            from ..extractors.model_extractor import suggest_mapping
            return suggest_mapping(self.gateway, params.get("headers") or [], self.cfg)
        if method == "model_explain_diff":
            from ..extractors.model_extractor import explain_diff
            return {"explanation": explain_diff(self.gateway, params.get("item") or {}, self.cfg)}
        if method == "shutdown":
            self._running = False
            return {"bye": True}
        raise ValueError(f"未知方法：{method}")

    # ---- main loop ----
    def serve(self) -> int:
        _preload_modules()
        try:
            if hasattr(self._stdin, "reconfigure"):
                self._stdin.reconfigure(encoding="utf-8")
            if hasattr(self._stdout, "reconfigure"):
                self._stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
        reader = threading.Thread(target=self._reader_loop, name="vt-rpc-reader", daemon=True)
        reader.start()
        return self._serve_loop(reader)

    def _serve_loop(self, reader: threading.Thread) -> int:
        while self._running:
            if self.queue:
                msg = self.queue.pop(0)
            else:
                msg = self._inbox.get()
            if msg is None:
                break
            if not isinstance(msg, dict):
                continue
            if msg.get("type") == "ai_response":
                continue
            rid = msg.get("id")
            method = msg.get("method")
            try:
                result = self.handle(method, msg.get("params") or {})
                self.write({"id": rid, "ok": True, "result": result})
            except Exception as e:
                self.write({"id": rid, "ok": False, "error": _error_obj(e)})
        return 0


def serve_stdio(cfg=None, gateway=None, store=None) -> int:
    return RpcServer(cfg=cfg, gateway=gateway, store=store).serve()
