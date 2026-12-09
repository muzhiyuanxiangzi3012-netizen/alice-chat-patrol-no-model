"""聊天巡逻 v3.3.6-34only — Planner2 自动安全巡检与聊天辅助

本拆分版只保留第 3、4 类能力：
- Planner2 两阶段自动巡检（确定性复读拦截、第一轮语义初筛、第二轮静默复核与处置）
- 结构化权限感知、提示词注入、回复守门、统一处罚护栏、自愈与持久化审计

不包含：
- 管理员 `#` 快捷命令（`commands.py` 已移除）
- LLM 管理工具 `group_mute_user` / `group_unmute_user`（`tools.py` 已移除）

因此本插件不会注册任何手动禁言/解禁/踢人入口；群内手动管理请直接使用 QQ 或另行部署命令插件。
"""

from __future__ import annotations

from .config_model import GroupAdminConfig
from .handlers import HandlerMixin
from .plugin_core import PluginCore
from .sentinel import SentinelMixin


class GroupAdminPlugin(PluginCore, HandlerMixin, SentinelMixin):
    """聊天巡逻 — 核心、事件处理器与 Planner2 巡检。"""
    config_model = GroupAdminConfig

    def __init__(self) -> None:
        super().__init__()
        self._ensure_sentinel_initialized()


def create_plugin() -> GroupAdminPlugin:
    """创建聊天巡逻实例。"""
    return GroupAdminPlugin()
