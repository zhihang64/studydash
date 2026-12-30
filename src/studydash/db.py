"""本地 SQLite 存储层（纯标准库 ``sqlite3``，零第三方依赖）。

为什么在 ``progress.json`` 之外补一层 SQLite：
  1. ``progress.json`` 仍作为静态看板 HTML 渲染和 CLI 导出的稳定契约文件继续写入；
  2. 任务执行历史（含课程关联元数据 ``meta`` 与日志）原来只放在内存里，重启服务
     或刷新页面后全部丢失；
  3. 单门课的章节任务点扫描结果原来每次都要重爬几十个知识卡接口，缓存到本地后
     单课工作台秒开（并支持显式强制重扫）。

所有写入都在模块级/实例级 ``RLock`` 与 WAL 模式下进行，避免多线程并发写锁库。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

__all__ = ["DEFAULT_CACHE_TTL", "LocalStore"]

DEFAULT_CACHE_TTL = 600.0  # 10 分钟

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks_history (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    state TEXT NOT NULL,
    progress REAL NOT NULL DEFAULT 0.0,
    message TEXT NOT NULL DEFAULT '',
    meta_json TEXT NOT NULL DEFAULT '{}',
    result_json TEXT,
    error_json TEXT,
    logs_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    started_at TEXT,
    ended_at TEXT,
    saved_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_saved_at ON tasks_history (saved_at DESC);

CREATE TABLE IF NOT EXISTS chapter_cache (
    cache_key TEXT PRIMARY KEY,
    updated_at REAL NOT NULL,
    payload_json TEXT NOT NULL
);
"""


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except ValueError:
        return default


class LocalStore:
    """线程安全的本地 SQLite 存储（任务历史 + 章节扫描缓存）。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._initialized = False

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        if not self._initialized:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(_SCHEMA)
            self._initialized = True
        return conn

    # -- 任务历史 ---------------------------------------------------------- #

    def save_task(self, snapshot: dict[str, Any], *, keep: int = 80) -> None:
        """持久化一条已完成/失败/取消的任务快照（绝不含 options/密码）。"""
        task_id = str(snapshot.get("id") or "").strip()
        if not task_id:
            return
        now_ts = time.time()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO tasks_history (
                        id, kind, state, progress, message,
                        meta_json, result_json, error_json, logs_json,
                        created_at, started_at, ended_at, saved_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        task_id,
                        str(snapshot.get("kind") or ""),
                        str(snapshot.get("state") or "done"),
                        float(snapshot.get("progress") or 0.0),
                        str(snapshot.get("message") or ""),
                        _dumps(snapshot.get("meta") or {}),
                        _dumps(snapshot["result"]) if snapshot.get("result") is not None else None,
                        _dumps(snapshot["error"]) if snapshot.get("error") is not None else None,
                        _dumps(snapshot.get("logs") or []),
                        str(snapshot.get("created_at") or ""),
                        snapshot.get("started_at"),
                        snapshot.get("ended_at"),
                        now_ts,
                    ),
                )
                if keep > 0:
                    conn.execute(
                        """
                        DELETE FROM tasks_history
                        WHERE id NOT IN (
                            SELECT id FROM tasks_history
                            ORDER BY saved_at DESC
                            LIMIT ?
                        )
                        """,
                        (int(keep),),
                    )
                conn.commit()
            finally:
                conn.close()

    def load_tasks(self, *, limit: int = 50) -> list[dict[str, Any]]:
        """按时间倒序读取历史任务快照。"""
        if not self.path.is_file():
            return []
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT id, kind, state, progress, message,
                           meta_json, result_json, error_json, logs_json,
                           created_at, started_at, ended_at
                    FROM tasks_history
                    ORDER BY saved_at DESC
                    LIMIT ?
                    """,
                    (max(1, int(limit)),),
                ).fetchall()
            finally:
                conn.close()

        out: list[dict[str, Any]] = []
        for row in rows:
            out.append(
                {
                    "id": row["id"],
                    "kind": row["kind"],
                    "state": row["state"],
                    "progress": float(row["progress"] or 0.0),
                    "message": row["message"] or "",
                    "meta": _loads(row["meta_json"], {}),
                    "result": _loads(row["result_json"], None),
                    "error": _loads(row["error_json"], None),
                    "logs": _loads(row["logs_json"], []),
                    "created_at": row["created_at"] or "",
                    "started_at": row["started_at"],
                    "ended_at": row["ended_at"],
                    "cancel_requested": False,
                }
            )
        return out

    def clear_tasks(self) -> int:
        if not self.path.is_file():
            return 0
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute("DELETE FROM tasks_history")
                conn.commit()
                return cur.rowcount
            finally:
                conn.close()

    # -- 章节/任务点扫描缓存 ----------------------------------------------- #

    def get_cache(self, cache_key: str, *, ttl: float = DEFAULT_CACHE_TTL) -> Any | None:
        """读取未过期的缓存载荷；不存在或已过期返回 ``None``。"""
        if not self.path.is_file():
            return None
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT updated_at, payload_json FROM chapter_cache WHERE cache_key = ?",
                    (cache_key,),
                ).fetchone()
            finally:
                conn.close()
        if row is None:
            return None
        if ttl > 0 and (time.time() - float(row["updated_at"])) > ttl:
            return None
        return _loads(row["payload_json"], None)

    def set_cache(self, cache_key: str, payload: Any) -> None:
        """写入/覆盖缓存载荷。"""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO chapter_cache (cache_key, updated_at, payload_json)
                    VALUES (?, ?, ?)
                    """,
                    (cache_key, time.time(), _dumps(payload)),
                )
                conn.commit()
            finally:
                conn.close()

    def invalidate_cache(self, prefix: str = "") -> int:
        """按前缀清理缓存（空串表示清空全部）。"""
        if not self.path.is_file():
            return 0
        with self._lock:
            conn = self._connect()
            try:
                if prefix:
                    cur = conn.execute(
                        "DELETE FROM chapter_cache WHERE cache_key LIKE ?",
                        (prefix + "%",),
                    )
                else:
                    cur = conn.execute("DELETE FROM chapter_cache")
                conn.commit()
                return cur.rowcount
            finally:
                conn.close()
