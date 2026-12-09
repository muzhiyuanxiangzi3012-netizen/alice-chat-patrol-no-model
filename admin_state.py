"""聊天巡逻 — 持久化状态 (v3.3.6-34only)

拆分版仍读取以下状态，但不再提供 `#` 命令写入入口：
- disabled_groups: 旧 `#关闭管理` 留下的暂停群号；可由外部脚本/手工维护
- exempt_users:    旧 `#免罚` 留下的豁免名单 {group_id: [qq, ...]}

设计要点：
- 独立 JSON 文件，不依赖 SDK 的 config.toml 回写能力，避免容器内并发写配置损坏。
- 原子写入（tmp + os.replace），多协程下用线程锁保护。
"""

from __future__ import annotations

import json
import os
import threading
from typing import Any

# 测试可用 GROUP_ADMIN_DATA_DIR 指向临时目录，避免污染生产状态。
DEFAULT_DATA_DIR = os.environ.get(
    "GROUP_ADMIN_DATA_DIR", "/MaiMBot/data/plugins/alice.chat-patrol"
)


class AdminState:
    """管理员命令状态的读写封装。"""

    def __init__(self, path: str | None = None) -> None:
        self.path = path or os.path.join(DEFAULT_DATA_DIR, "admin_state.json")
        self._lock = threading.RLock()
        self._disabled: set[int] = set()
        self._exempt: dict[int, set[int]] = {}
        self._load()

    # ---------- 持久化 ----------

    def _load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self._disabled = {int(x) for x in (data.get("disabled_groups") or [])}
            exempt: dict[int, set[int]] = {}
            for gid, users in (data.get("exempt_users") or {}).items():
                exempt[int(gid)] = {int(u) for u in users if str(u).strip()}
            self._exempt = exempt
        except FileNotFoundError:
            self._disabled, self._exempt = set(), {}
        except Exception:
            # 文件损坏时保持空状态，绝不让插件启动失败
            self._disabled, self._exempt = set(), {}

    def _save(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            data = {
                "disabled_groups": sorted(self._disabled),
                "exempt_users": {
                    str(gid): sorted(users) for gid, users in self._exempt.items() if users
                },
            }
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
        except Exception as e:  # noqa: BLE001
            import logging

            logging.getLogger("plugin.maimai_group_admin").warning(
                f"[群管理] 管理员状态持久化失败: {e}"
            )

    # ---------- 群管开关 ----------

    def is_disabled(self, group_id: int) -> bool:
        with self._lock:
            return int(group_id) in self._disabled

    def set_disabled(self, group_id: int, disabled: bool) -> None:
        with self._lock:
            if disabled:
                self._disabled.add(int(group_id))
            else:
                self._disabled.discard(int(group_id))
            self._save()

    # ---------- 免罚名单 ----------

    def is_exempt(self, group_id: int, user_id: int) -> bool:
        with self._lock:
            return int(user_id) in self._exempt.get(int(group_id), set())

    def toggle_exempt(self, group_id: int, user_id: int) -> bool:
        """切换免罚状态，返回切换后是否处于免罚名单中。"""
        with self._lock:
            users = self._exempt.setdefault(int(group_id), set())
            uid = int(user_id)
            if uid in users:
                users.discard(uid)
                enabled = False
            else:
                users.add(uid)
                enabled = True
            if not users:
                self._exempt.pop(int(group_id), None)
            self._save()
            return enabled

    def exempt_list(self, group_id: int) -> list[int]:
        with self._lock:
            return sorted(self._exempt.get(int(group_id), set()))
