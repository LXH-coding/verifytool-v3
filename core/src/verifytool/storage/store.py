"""任务与结果存储：SQLite + 每任务 JSONL 审计。

可追溯要求：任务记录输入文件哈希、映射版本、模板版本与结果。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY,
  created_at TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'created',
  config_version TEXT,
  template_version TEXT,
  note TEXT
);
CREATE TABLE IF NOT EXISTS task_files (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL,
  side TEXT NOT NULL,
  path TEXT NOT NULL,
  sha256 TEXT,
  kind TEXT,
  sheet TEXT,
  size INTEGER,
  meta TEXT
);
CREATE TABLE IF NOT EXISTS mapping_versions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL,
  version INTEGER NOT NULL,
  mapping TEXT,
  record_key TEXT,
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS results (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL,
  result_json TEXT NOT NULL,
  summary_json TEXT,
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS field_confirmations (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL,
  item_index INTEGER,
  field TEXT,
  confirmed_value TEXT,
  action TEXT,
  created_at TEXT
);
"""


def file_sha256(path: str) -> str:
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return ""


def _safe(name: str) -> str:
    return re.sub(r"[^0-9A-Za-z_.-]", "_", name)


class TaskStore:
    def __init__(self, db_path: str, audit_dir: str | None = None):
        self.db_path = os.path.abspath(db_path)
        os.makedirs(os.path.dirname(self.db_path) or ".", exist_ok=True)
        self._conn = sqlite3.connect(self.db_path)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        self._conn.commit()
        self.audit_dir = audit_dir or os.path.join(
            os.path.dirname(self.db_path), "audit")
        os.makedirs(self.audit_dir, exist_ok=True)

    # ---- tasks ----
    def create_task(self, task_id: str | None = None, config_version: str = "1",
                    template_version: str = "1", note: str = "") -> str:
        from ..models import new_task_id
        tid = task_id or new_task_id()
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        self._conn.execute(
            "INSERT OR REPLACE INTO tasks (id, created_at, status, config_version, template_version, note)"
            " VALUES (?,?,?,?,?,?)",
            (tid, now, "created", str(config_version), str(template_version), note))
        self._conn.commit()
        self.log_event(tid, {"event": "task_created", "config_version": config_version,
                             "template_version": template_version})
        return tid

    def set_task_status(self, task_id: str, status: str) -> None:
        self._conn.execute("UPDATE tasks SET status=? WHERE id=?", (status, task_id))
        self._conn.commit()

    def add_file(self, task_id: str, side: str, path: str, kind: str = "",
                 sheet: str = "", meta: dict | None = None) -> None:
        size = os.path.getsize(path) if os.path.isfile(path) else 0
        self._conn.execute(
            "INSERT INTO task_files (task_id, side, path, sha256, kind, sheet, size, meta)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (task_id, side, str(path), file_sha256(path), kind, sheet or "",
             size, json.dumps(meta or {}, ensure_ascii=False)))
        self._conn.commit()
        self.log_event(task_id, {"event": "file_added", "side": side, "path": str(path),
                                 "kind": kind, "sheet": sheet})

    def add_mapping_version(self, task_id: str, mapping, record_key=None) -> int:
        row = self._conn.execute(
            "SELECT COALESCE(MAX(version), 0) FROM mapping_versions WHERE task_id=?",
            (task_id,)).fetchone()
        version = int(row[0] or 0) + 1
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        self._conn.execute(
            "INSERT INTO mapping_versions (task_id, version, mapping, record_key, created_at)"
            " VALUES (?,?,?,?,?)",
            (task_id, version, json.dumps(mapping or {}, ensure_ascii=False),
             json.dumps(record_key or [], ensure_ascii=False), now))
        self._conn.commit()
        self.log_event(task_id, {"event": "mapping_version", "version": version,
                                 "mapping": mapping, "record_key": record_key})
        return version

    def save_result(self, task_id: str, result) -> int:
        if hasattr(result, "to_dict"):
            result = result.to_dict()
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        cur = self._conn.execute(
            "INSERT INTO results (task_id, result_json, summary_json, created_at)"
            " VALUES (?,?,?,?)",
            (task_id, json.dumps(result, ensure_ascii=False, default=str),
             json.dumps(result.get("summary") or {}, ensure_ascii=False, default=str), now))
        self._conn.commit()
        self.set_task_status(task_id, "done")
        self.log_event(task_id, {"event": "result_saved",
                                 "summary": result.get("summary") or {}})
        return int(cur.lastrowid)

    def add_confirmation(self, task_id: str, item_index: int, field: str,
                         confirmed_value: str, action: str = "confirm") -> None:
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        self._conn.execute(
            "INSERT INTO field_confirmations (task_id, item_index, field, confirmed_value, action, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (task_id, item_index, field, confirmed_value, action, now))
        self._conn.commit()
        self.log_event(task_id, {"event": "confirmation", "item_index": item_index,
                                 "field": field, "action": action})

    def log_event(self, task_id: str, event: dict) -> None:
        path = os.path.join(self.audit_dir, f"{_safe(task_id)}.jsonl")
        record = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), **event}
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        except OSError:
            pass

    def get_task(self, task_id: str) -> dict | None:
        t = self._conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if t is None:
            return None
        files = [dict(r) for r in self._conn.execute(
            "SELECT * FROM task_files WHERE task_id=? ORDER BY id", (task_id,))]
        maps = [dict(r) for r in self._conn.execute(
            "SELECT * FROM mapping_versions WHERE task_id=? ORDER BY version", (task_id,))]
        results = [dict(r) for r in self._conn.execute(
            "SELECT id, summary_json, created_at FROM results WHERE task_id=? ORDER BY id",
            (task_id,))]
        return {"task": dict(t), "files": files, "mapping_versions": maps,
                "results": results}

    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:
            pass
