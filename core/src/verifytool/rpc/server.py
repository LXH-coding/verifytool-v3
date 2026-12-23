"""stdio JSON-lines RPC 服务端（Tauri sidecar 协议，纯本地 OCR）。

协议：
- 请求（stdin）：{"id": "...", "method": "...", "params": {...}}
- 响应（stdout）：{"id": "...", "ok": true, "result": ...}
                或 {"id": "...", "ok": false, "error": {"code","message","details"}}
- 事件：{"event": "...", "payload": {...}}

后台读线程统一读取 stdin，请求进入待处理队列由主循环顺序执行。
"""
from __future__ import annotations

import json
import queue
import sys
import threading

from ..config import load_config
from ..models import CompareResult
from ..registry import EXTRACTORS
from .. import service

VERSION = "3.0.2"


def _error_obj(e: Exception) -> dict:
    return {"code": type(e).__name__, "message": str(e), "details": {}}


def _preload_modules() -> None:
    """在启动读线程前预载重型依赖。

    Windows 下当后台线程阻塞在 stdin.readline 时，主线程再 import 带原生扩展的
    模块（openpyxl→numpy 等）会卡在 DLL 初始化；提前在主线程导入即可规避。
    """
    try:
        service._ensure_imports()
    except Exception:
        pass
    for mod in ("openpyxl", "xlrd", "pdfplumber", "pymupdf", "PIL.Image",
                "cv2", "numpy", "onnxruntime"):
        try:
            __import__(mod)
        except Exception:
            pass


class RpcServer:
    def __init__(self, stdin=None, stdout=None, cfg: dict | None = None,
                 store=None):
        self._stdin = stdin or sys.stdin
        self._stdout = stdout or sys.stdout
        self.cfg = cfg or load_config()
        self.store = store
        self.queue: list[dict] = []
        self._inbox: "queue.Queue[dict | None]" = queue.Queue()
        self._write_lock = threading.Lock()
        self._running = True
        self._cancel_event = threading.Event()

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
                if isinstance(msg, dict) and msg.get("method") == "cancel":
                    # 取消必须在读者线程立即生效，否则主循环执行 compare 时无法处理
                    self._cancel_event.set()
                    self.write({"id": msg.get("id"), "ok": True,
                                "result": {"cancelled": True}})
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
        if method == "cancel":
            self._cancel_event.set()
            return {"cancelled": True}
        if method == "extract":
            path = params.get("path")
            if not path:
                raise ValueError("缺少参数 path")
            sheet = params.get("sheet")
            dpi = int(params.get("dpi") or 300)
            ext = service.extract_file(path, cfg=self.cfg, sheet=sheet, dpi=dpi)
            return ext.to_dict()
        if method == "headers":
            path = params.get("path")
            if not path:
                raise ValueError("缺少参数 path")
            return service.extract_headers(path, cfg=self.cfg,
                                           dpi=int(params.get("dpi") or 300))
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
                                        progress=progress_inspect)
        if method == "infer_mapping":
            file1 = params.get("file1") or ([params["path1"]] if params.get("path1") else [])
            file2 = params.get("file2") or ([params["path2"]] if params.get("path2") else [])
            if not file1 or not file2:
                raise ValueError("缺少参数：file1 / file2（每侧为路径列表）")

            def progress_infer(msg):
                self.write({"event": "progress",
                            "payload": {"message": msg, "scope": "infer_mapping"}})

            return service.infer_mapping_files(
                list(file1), list(file2),
                file1_sheets=params.get("file1_sheets") or {},
                file2_sheets=params.get("file2_sheets") or {},
                cfg=self.cfg, dpi=int(params.get("dpi") or 300),
                progress=progress_infer,
            )
        if method == "compare":
            file1 = params.get("file1") or ([params["path1"]] if params.get("path1") else [])
            file2 = params.get("file2") or ([params["path2"]] if params.get("path2") else [])
            if not file1 or not file2:
                raise ValueError("缺少参数：file1 / file2（每侧为路径列表）")
            cfg = self.cfg
            if params.get("cfg_overrides"):
                cfg = load_config(params.get("cfg_overrides"))

            def progress(msg):
                self.write({"event": "progress",
                            "payload": {"message": msg, "scope": "compare"}})

            self._cancel_event.clear()
            try:
                result = service.compare_files(
                    list(file1), list(file2),
                    file1_sheets=params.get("file1_sheets") or {},
                    file2_sheets=params.get("file2_sheets") or {},
                    mapping=params.get("mapping"),
                    record_key=params.get("record_key"),
                    cfg=cfg, dpi=int(params.get("dpi") or 300),
                    progress=progress,
                    should_cancel=self._cancel_event.is_set,
                )
            finally:
                self._cancel_event.clear()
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
            rid = msg.get("id")
            method = msg.get("method")
            try:
                result = self.handle(method, msg.get("params") or {})
                self.write({"id": rid, "ok": True, "result": result})
            except Exception as e:
                self.write({"id": rid, "ok": False, "error": _error_obj(e)})
        return 0


def serve_stdio(cfg=None, store=None) -> int:
    return RpcServer(cfg=cfg, store=store).serve()
