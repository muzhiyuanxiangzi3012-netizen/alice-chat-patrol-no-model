"""聊天巡逻 — SQLite 惩戒审计账本 (v3.3.6)

统一记录自动巡检、LLM 工具与管理员手动命令产生的全部处罚，
作为"今日违规计数 / 阶梯翻倍 / 违规原因追溯"的唯一状态源。
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
import threading
import time
from datetime import datetime
from typing import Any

# 测试可用 GROUP_ADMIN_DATA_DIR 指向临时目录，严禁写入生产账本。
DEFAULT_DATA_DIR = os.environ.get(
    "GROUP_ADMIN_DATA_DIR", "/MaiMBot/data/plugins/alice.chat-patrol"
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS punish_records (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id    INTEGER NOT NULL,
    user_id     INTEGER NOT NULL,
    action      TEXT    NOT NULL,
    duration    INTEGER NOT NULL DEFAULT 0,
    reason      TEXT    NOT NULL DEFAULT '',
    operator_id INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT    NOT NULL,
    day         TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_punish_day  ON punish_records (day, group_id, user_id);
CREATE INDEX IF NOT EXISTS idx_punish_user ON punish_records (group_id, user_id, id DESC);
"""


class PunishLedger:
    """惩戒账本。每次操作短连接，避免跨协程共享连接。"""

    def __init__(self, path: str | None = None) -> None:
        self.path = path or os.path.join(DEFAULT_DATA_DIR, "punish_records.db")
        self._lock = threading.Lock()
        self._init_db()

    def _init_db(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with contextlib.closing(self._connect()) as conn:
                conn.executescript(_SCHEMA)
                conn.commit()
        except Exception as e:  # noqa: BLE001
            import logging

            logging.getLogger("plugin.maimai_group_admin").error(
                f"[群管理] 惩戒账本初始化失败: {e}"
            )

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    @staticmethod
    def _today() -> str:
        return datetime.now().strftime("%Y-%m-%d")

    def record(
        self,
        group_id: int,
        user_id: int,
        action: str,
        duration: int = 0,
        reason: str = "",
        operator_id: int = 0,
    ) -> None:
        """写入一条处罚流水；失败只记日志，绝不影响主流程。"""
        try:
            with self._lock, contextlib.closing(self._connect()) as conn:
                conn.execute(
                    "INSERT INTO punish_records "
                    "(group_id, user_id, action, duration, reason, operator_id, created_at, day) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        int(group_id),
                        int(user_id),
                        str(action),
                        int(duration),
                        str(reason)[:500],
                        int(operator_id),
                        datetime.now().isoformat(timespec="seconds"),
                        self._today(),
                    ),
                )
                conn.commit()
        except Exception as e:  # noqa: BLE001
            import logging

            logging.getLogger("plugin.maimai_group_admin").warning(
                f"[群管理] 惩戒流水写入失败: {e}"
            )

    def today_violation_count(self, group_id: int, user_id: int) -> int:
        """今日被处罚次数（用于 600s → 1200s 阶梯翻倍）。"""
        try:
            with contextlib.closing(self._connect()) as conn:
                row = conn.execute(
                    "SELECT COUNT(*) AS c FROM punish_records "
                    "WHERE day = ? AND group_id = ? AND user_id = ? "
                    "AND action IN ('auto_sentinel', 'auto_spam', 'tool_mute', 'manual_mute')",
                    (self._today(), int(group_id), int(user_id)),
                ).fetchone()
                return int(row["c"]) if row else 0
        except Exception:
            return 0

    def recent_muted_users(self, group_id: int, hours: int = 24) -> list[int]:
        """近期被禁言且尚未解禁的用户（拆分版无 `#解禁`，供外部脚本/诊断使用）。"""
        try:
            since = time.time() - hours * 3600
            since_iso = datetime.fromtimestamp(since).isoformat(timespec="seconds")
            with contextlib.closing(self._connect()) as conn:
                rows = conn.execute(
                    "SELECT user_id, MAX(id) AS last_id FROM punish_records "
                    "WHERE group_id = ? AND created_at >= ? "
                    "AND action IN ('auto_sentinel', 'auto_spam', 'tool_mute', 'manual_mute') "
                    "GROUP BY user_id ORDER BY last_id DESC LIMIT 50",
                    (int(group_id), since_iso),
                ).fetchall()
                users: list[int] = []
                for row in rows:
                    uid = int(row["user_id"])
                    # 最后一次动作是禁言才算"待解禁"
                    last = conn.execute(
                        "SELECT action FROM punish_records WHERE group_id = ? AND user_id = ? "
                        "AND action IN ('auto_sentinel','auto_spam','tool_mute','manual_mute','unmute') "
                        "ORDER BY id DESC LIMIT 1",
                        (int(group_id), uid),
                    ).fetchone()
                    if last and last["action"] != "unmute" and uid not in users:
                        users.append(uid)
                return users
        except Exception:
            return []

    def last_reason(self, group_id: int, user_id: int) -> dict[str, Any] | None:
        """最近一次处罚记录（供大模型回答"为什么被禁言"）。"""
        try:
            with contextlib.closing(self._connect()) as conn:
                row = conn.execute(
                    "SELECT * FROM punish_records WHERE group_id = ? AND user_id = ? "
                    "ORDER BY id DESC LIMIT 1",
                    (int(group_id), int(user_id)),
                ).fetchone()
                return dict(row) if row else None
        except Exception:
            return None
