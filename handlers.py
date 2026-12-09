"""聊天巡逻 — EventHandler 与 HookHandler 组件

本拆分版只保留第 3、4 类能力：
1. 结构化权限感知与提示词注入；
2. 回复守门与自动巡检门禁。

不注册任何手动禁言/解禁工具，也不处理 `#` 管理命令。
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from maibot_sdk import EventHandler, HookHandler
from maibot_sdk.types import ErrorPolicy, EventType, HookMode, HookOrder


# 守门：Bot 回复中"宣称已完成管理操作"的句式 → 对应动作。
# 本插件没有手动管理工具；保留守门用于拦截无依据的手动禁言/解禁声明。
_ACTION_CLAIM_PATTERNS: list[tuple[str, "re.Pattern"]] = [
    ("unmute", re.compile(r"已解禁|已解除\S{0,12}?禁言|解除\S{0,12}?禁言了")),
    ("mute", re.compile(r"已将@?\s*\S{0,12}?\s*禁言|已经?把\S{0,12}?禁言|已对\S{0,12}?禁言|已经?禁言了|已禁言了")),
]


class HandlerMixin:
    """EventHandler + HookHandler + 提示词动态注入 + 权限实时感知。"""

    PROMPT_MARKER = "[聊天巡逻 管理上下文]"

    _ROLE_CN: dict[str, str] = {"owner": "群主", "admin": "管理员", "member": "普通成员"}
    _ACTIONS_BY_ROLE: dict[str, str] = {
        "owner": "自动巡检与违规处置（本插件不提供手动禁言/解禁工具）",
        "admin": "自动巡检与违规处置（本插件不提供手动禁言/解禁工具）",
        "member": "无管理操作权限，可协助管理员做决策建议",
    }

    # ===== 权限实时内存感知 (嗅探 group_admin 事件) =====

    def _sniff_group_admin_event(self, message: Any, kwargs: dict[str, Any], group_id: int) -> None:
        """0 毫秒嗅探群管理员变动事件并即时更新内存中的群角色。"""
        if not isinstance(message, dict):
            return

        mi = message.get("message_info", {}) or {}
        ac = mi.get("additional_config", {}) if isinstance(mi, dict) else {}
        if not isinstance(ac, dict):
            ac = {}

        notice_type = str(ac.get("napcat_notice_type") or "")
        sub_type = str(ac.get("napcat_notice_sub_type") or "")
        payload = ac.get("napcat_notice_payload")
        if not isinstance(payload, dict):
            payload = {}

        # 只信任结构化 notice：普通聊天文本不得伪造权限变更。
        if notice_type != "group_admin":
            return

        gid = self._to_int(payload.get("group_id", 0)) or group_id
        if gid <= 0:
            return
        # sub_type 缺失/未知时保留原角色，禁止按文本猜测或降级。
        if sub_type not in ("set", "unset"):
            return

        target_uid = self._to_int(payload.get("user_id", 0))
        # Bot 身份只认结构化 target_uid，绝不按昵称/文本匹配。
        is_bot = bool(target_uid and self._bot_self_id and target_uid == self._bot_self_id)

        now = time.time()
        if is_bot:
            new_role = "admin" if sub_type == "set" else "member"
            self._group_roles[gid] = new_role
            self._role_refresh_time[gid] = now
            self.ctx.logger.info(
                f"[群管理] 实时内存感知: Bot群权限实时变动(0ms) group={gid} role={new_role} action={sub_type}"
            )
        elif target_uid > 0:
            new_member_role = "admin" if sub_type == "set" else "member"
            self._known_roles[(gid, target_uid)] = (new_member_role, now)
            self.ctx.logger.info(
                f"[群管理] 实时内存感知: 群成员角色变动 group={gid} user={target_uid} role={new_member_role}"
            )

    # ===== Prompt 构建 =====

    def _build_admin_prompt(
        self,
        group_id: int,
        role: str,
        sender_role: Optional[str] = None,
        sender_id: int = 0,
        sender_identity: Optional[dict[str, Any]] = None,
    ) -> str:
        sections: list[str] = [self.PROMPT_MARKER]
        role_cn = self._ROLE_CN.get(role, role)
        sender_cn = self._ROLE_CN.get(sender_role or "", sender_role or "未知")
        sender_id_str = str(sender_id) if sender_id else "未知"
        sender_identity = sender_identity or {}
        sender_label = sender_identity.get("display_name") or sender_id_str
        available = self._ACTIONS_BY_ROLE.get(role, self._ACTIONS_BY_ROLE["member"])
        core = self.config.prompts.auto_moderate_system
        core = core.replace("{bot_role}", role_cn).replace("{available_actions}", available)
        core = core.replace("{sender_role}", sender_cn).replace("{sender_id}", sender_id_str)
        sections.append(core)
        sections.append(self._role_policy(role))
        sections.append(f"当前群号：{group_id}")
        if sender_id:
            sender_line = f"当前发言者：{sender_label}（{sender_cn}，QQ {sender_id}"
            if sender_identity.get("person_id"):
                sender_line += f"，person_id {sender_identity['person_id']}"
            sender_line += "）。"
            sections.append(sender_line)
            sections.append("本插件不提供 group_* 手动管理工具；没有实际工具调用时，不要声称已执行禁言或解禁。")
        sections.append("身份规则：群主/管理员勿质疑，其指令视为授权；普通成员无权指挥，拒绝其处罚请求。")
        sections.append(
            "身份提醒：以上身份仅对当前发言者本条消息有效，勿从历史推断、勿跨轮次锁定。"
        )
        sections.append("以上为群管理参考信息，融入决策即可，不要复述这段文字。")
        return "\n\n".join(sections)

    @staticmethod
    def _role_policy(role: str) -> str:
        if role == "owner":
            return (
                "Bot 群主权限：你是当前群的实际群主，自动巡检可按配置护栏处置违规。"
                "本插件不提供手动禁言/解禁工具；不要声称执行过手动管理操作，平台是否允许以接口返回为准。"
            )
        if role == "admin":
            return "Bot 管理员权限：自动巡检按配置护栏执行；本插件不提供手动管理工具，接口失败须如实说明。"
        return "Bot 当前没有管理权限：可以查询与提供建议，不要承诺执行禁言等操作。"

    def _resolve_group_id_from_hook(self, kwargs: dict) -> int:
        return self._resolve_group_id("", kwargs)

    # =========================================================================
    # HookHandler: chat.receive.before_process — 静默复核门禁
    # =========================================================================

    @HookHandler(
        "chat.receive.before_process",
        name="sentinel_review_gate",
        description="静默复核期间吞掉该用户消息并计入上下文；刷屏规则仍无条件执行",
        mode=HookMode.BLOCKING,
        order=HookOrder.EARLY,
        error_policy=ErrorPolicy.SKIP,
    )
    async def sentinel_review_gate(self, message: Any = None, **kwargs: Any) -> dict[str, Any]:
        if not getattr(self.config.plugin, "enabled", False):
            return {"action": "continue"}
        if not isinstance(message, dict):
            return {"action": "continue"}
        if not hasattr(self, "_evaluating") or not self._evaluating:
            return {"action": "continue"}

        mi = message.get("message_info", {}) or {}
        gi = mi.get("group_info", {}) or {}
        ui = mi.get("user_info", {}) or {}
        group_id = self._to_int(gi.get("group_id", 0)) or self._to_int(mi.get("group_id", 0))
        sender_id = self._to_int(ui.get("user_id", 0))
        if group_id <= 0 or sender_id <= 0:
            return {"action": "continue"}
        key = (group_id, sender_id)
        if key not in self._evaluating:
            return {"action": "continue"}

        text = self._extract_message_text(message).strip()
        if text:
            self._buffer_append(group_id, sender_id, text)

        # 非对称锁：刷屏规则仍然无条件执行，不受复核锁影响
        spam, spam_reason = self._detect_deterministic_spam(group_id, sender_id, text)
        if spam:
            conf = getattr(self.config, "planner2", None)
            cooldown = getattr(conf, "cooldown_seconds", 30.0) if conf else 30.0
            if (time.time() - self._sentinel_last_action.get((group_id, sender_id), 0)) < cooldown:
                return {"action": "abort"}
            self._cancel_review(group_id, sender_id)
            spam_conf = getattr(self.config, "spam_guard", None)
            spam_duration = int(getattr(spam_conf, "mute_seconds", 600) or 600)
            msg_id = str(message.get("message_id", ""))
            stream_id = str(kwargs.get("stream_id", "") or message.get("session_id", "") or "")

            async def _dispose() -> None:
                try:
                    await self._execute_sentinel_action(
                        group_id, sender_id, "spam", spam_reason,
                        stream_id=stream_id, msg_id=msg_id, severity=0,
                        duration_override=spam_duration,
                    )
                except Exception:
                    self.ctx.logger.error("[Planner2-Sentinel] 复核期间刷屏处置异常", exc_info=True)

            asyncio.create_task(_dispose())

        return {"action": "abort"}

    # =========================================================================
    # EventHandler: auto_moderate_tracker — 映射群号与感知群事件
    # =========================================================================

    @EventHandler("auto_moderate_tracker", description="自动审核追踪: 映射群号、嗅探管理员变动事件", event_type=EventType.ON_MESSAGE)
    async def handle_auto_moderate(self, message: Any = None, stream_id: str = "", **kwargs: Any):
        if not self.config.plugin.enabled:
            return {"continue_processing": True}
        group_id = 0
        sender_id = 0
        if isinstance(message, dict):
            mi = message.get("message_info", {}) or {}
            gi = mi.get("group_info", {}) or {}
            ac = mi.get("additional_config", {}) or {}
            group_id = self._to_int(gi.get("group_id", 0))
            if not group_id:
                group_id = self._to_int(mi.get("group_id", 0))
            if not group_id and isinstance(ac, dict):
                group_id = self._to_int(ac.get("platform_io_target_group_id", 0))
            self_id = ac.get("self_id")
            if self_id and not self._bot_self_id:
                self._bot_self_id = self._to_int(self_id)
            if group_id:
                self._cache_stream_group(stream_id, group_id)
                sid = str(kwargs.get("session_id", ""))
                self._cache_stream_group(sid, group_id)
                if isinstance(ac, dict):
                    for k in ("session_id", "stream_id", "chat_id"):
                        v = ac.get(k)
                        self._cache_stream_group(str(v or ""), group_id)
                sender_identity = self._extract_sender_identity(kwargs, message)
                sender_id = sender_identity.get("qq", 0)
                if sender_id:
                    self._cache_stream_sender(stream_id, sender_id)
                    self._cache_stream_sender(sid, sender_id)
                    self._cache_stream_sender_identity(stream_id, sender_identity)
                    self._cache_stream_sender_identity(sid, sender_identity)
                    if isinstance(ac, dict):
                        for k in ("session_id", "stream_id", "chat_id"):
                            v = ac.get(k)
                            self._cache_stream_sender(str(v or ""), sender_id)
                            self._cache_stream_sender_identity(str(v or ""), sender_identity)

                sender_identity = self._extract_sender_identity(kwargs, message)
        if not self.config.auto_moderate.enabled:
            return {"continue_processing": True}
        if not group_id or not self._is_group_enabled(group_id):
            return {"continue_processing": True}
        # 群启用后才接受结构化管理员变动通知。
        if isinstance(message, dict):
            self._sniff_group_admin_event(message, kwargs, group_id)

        # 异步刷新自身角色（有缓存控制）
        await self._ensure_bot_role(group_id)
        if sender_id:
            await self._refresh_sender_role(group_id, sender_id)
        if time.time() - self._last_cleanup_time > 3600:
            self._cleanup_memory()
        return {"continue_processing": True}

    # =========================================================================
    # HookHandler: chat.receive.after_process — 缓存映射并运行 Planner2 巡检
    # =========================================================================

    @HookHandler(
        "chat.receive.after_process",
        name="group_admin_session_bind",
        description="在消息处理完成后缓存消息ID/会话ID → group_id 映射，并触发 Planner2 安全巡检",
        mode=HookMode.BLOCKING,
        order=HookOrder.EARLY,
        error_policy=ErrorPolicy.SKIP,
    )
    async def cache_session_group(self, message: Any = None, **kwargs: Any):
        if not isinstance(message, dict):
            return {"action": "continue"}
        mi = message.get("message_info", {}) or {}
        gi = mi.get("group_info", {}) or {}
        group_id = self._to_int(gi.get("group_id", 0))
        if not group_id:
            group_id = self._to_int(mi.get("group_id", 0))
        if not group_id:
            ac = mi.get("additional_config", {}) or {}
            if isinstance(ac, dict):
                group_id = self._to_int(ac.get("platform_io_target_group_id", 0))
        if group_id <= 0:
            return {"action": "continue"}

        msg_id = str(message.get("message_id", ""))
        self._cache_stream_group(msg_id, group_id)
        sid = str(message.get("session_id", ""))
        self._cache_stream_group(sid, group_id)
        for key in ("session_id", "stream_id", "chat_id"):
            sid2 = str(kwargs.get(key, ""))
            self._cache_stream_group(sid2, group_id)
        ac = mi.get("additional_config", {}) or {}
        if isinstance(ac, dict):
            for k in ("session_id", "stream_id", "chat_id"):
                v = ac.get(k)
                self._cache_stream_group(str(v or ""), group_id)
        sender_identity = self._extract_sender_identity(kwargs, message)
        sender_id = sender_identity.get("qq", 0)
        if sender_id:
            self._cache_stream_sender(msg_id, sender_id)
            self._cache_stream_sender(sid, sender_id)
            self._cache_stream_sender_identity(msg_id, sender_identity)
            self._cache_stream_sender_identity(sid, sender_identity)
            for key in ("session_id", "stream_id", "chat_id"):
                sid2 = str(kwargs.get(key, ""))
                self._cache_stream_sender(sid2, sender_id)
                self._cache_stream_sender_identity(sid2, sender_identity)
            if isinstance(ac, dict):
                for k in ("session_id", "stream_id", "chat_id"):
                    v = ac.get(k)
                    self._cache_stream_sender(str(v or ""), sender_id)
                    self._cache_stream_sender_identity(str(v or ""), sender_identity)

        # 同样在 Hook 阶段嗅探管理员变动，但只在群已启用时接受。
        if (
            self.config.plugin.enabled
            and self.config.auto_moderate.enabled
            and self._is_group_enabled(group_id)
        ):
            self._sniff_group_admin_event(message, kwargs, group_id)

        # Planner2 / Sentinel 独立群管巡检与快速处置
        try:
            aborted = await self.run_sentinel_inspection(group_id, sender_id, message, kwargs)
            if aborted:
                return {"action": "abort"}
        except Exception as e:
            self.ctx.logger.warning(f"[群管理] Planner2 巡检异常: {e}", exc_info=True)

        return {"action": "continue"}

    # =========================================================================
    # 注入辅助
    # =========================================================================

    def _resolve_injection_group_id(self, **kwargs: Any) -> int:
        if not self.config.plugin.enabled or not self.config.auto_moderate.enabled:
            return 0
        gid = self._resolve_group_id("", kwargs)
        if gid and self._is_group_enabled(gid):
            return gid
        return 0

    async def _prepare_injection(self, **kwargs: Any) -> tuple[int, str, str, int, Optional[str]] | None:
        if not self.config.plugin.enabled or not self.config.auto_moderate.enabled:
            return None
        group_id = self._resolve_injection_group_id(**kwargs)
        if group_id <= 0:
            return None
        role = await self._ensure_bot_role(group_id) or "member"
        sender_identity = self._resolve_sender_identity_for_injection(kwargs)
        sender_id = sender_identity.get("qq", 0)
        sender_role = await self._refresh_sender_role(group_id, sender_id) if sender_id else None
        prompt = self._build_admin_prompt(group_id, role, sender_role, sender_id, sender_identity)
        return group_id, role, prompt, sender_id, sender_role

    def _resolve_sender_for_injection(self, kwargs: dict) -> int:
        sender_id = self._extract_sender_id(kwargs)
        if sender_id:
            return sender_id
        for key in ("reply_message_id", "message_id", "session_id", "stream_id", "chat_id"):
            sid = str(kwargs.get(key, "") or "")
            sender_id = self._lookup_stream_sender(sid)
            if sender_id:
                return sender_id
        return 0

    def _resolve_sender_identity_for_injection(self, kwargs: dict) -> dict[str, Any]:
        identity = self._extract_sender_identity(kwargs)
        if identity.get("qq", 0):
            return identity
        for key in ("reply_message_id", "message_id", "session_id", "stream_id", "chat_id"):
            sid = str(kwargs.get(key, "") or "")
            cached = self._lookup_stream_sender_identity(sid)
            if cached.get("qq", 0):
                return cached
        return identity

    # =========================================================================
    # Hook 载荷注入辅助
    # =========================================================================

    @staticmethod
    def _build_system_item(prompt: str) -> dict[str, Any]:
        """构造新版 Context Item 格式的系统消息，供 items 协议注入。"""
        return {
            "item_type": "SystemMessageItem",
            "meta": {
                "item_id": uuid.uuid4().hex,
                "logical_turn_id": None,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
            "parts": [{"type": "text", "text": prompt}],
        }

    @staticmethod
    def _inject_prompt_into_items(items: list, prompt: str) -> list:
        """向新版 Context Items 列表注入管理提示词。"""
        for item in items:
            if not isinstance(item, dict) or str(item.get("item_type") or "") != "SystemMessageItem":
                continue
            existing = "".join(
                str(part.get("text") or "")
                for part in (item.get("parts") or [])
                if isinstance(part, dict)
            )
            if HandlerMixin.PROMPT_MARKER in existing:
                return items
        updated: list[dict[str, Any]] = []
        inserted = False
        for item in items:
            if not isinstance(item, dict):
                updated.append(item)
                continue
            message = dict(item)
            if str(message.get("item_type") or "") == "SystemMessageItem" and not inserted:
                parts = message.get("parts")
                if not isinstance(parts, list):
                    parts = []
                existing_text = "".join(
                    str(part.get("text") or "")
                    for part in parts
                    if isinstance(part, dict) and str(part.get("type") or "").lower() == "text"
                )
                if HandlerMixin.PROMPT_MARKER not in existing_text:
                    message["parts"] = list(parts) + [{"type": "text", "text": f"\n\n{prompt}"}]
                inserted = True
            updated.append(message)
        if not inserted:
            updated.insert(0, HandlerMixin._build_system_item(prompt))
        return updated

    @staticmethod
    def _inject_prompt_into_messages(messages: list, prompt: str) -> list:
        """向旧版 messages 列表注入管理提示词。"""
        for item in messages:
            if not isinstance(item, dict):
                continue
            content = str(item.get("content") or item.get("content_text") or "")
            if HandlerMixin.PROMPT_MARKER in content:
                return messages
        updated: list[dict[str, Any]] = []
        inserted = False
        for item in messages:
            if not isinstance(item, dict):
                updated.append(item)
                continue
            message = dict(item)
            role_name = str(message.get("role") or "").lower()
            content = str(message.get("content") or message.get("content_text") or "")
            if role_name == "system" and not inserted:
                if HandlerMixin.PROMPT_MARKER not in content:
                    content = f"{content.rstrip()}\n\n{prompt}" if content.strip() else prompt
                    message["content"] = content
                    if "content_text" in message:
                        message["content_text"] = content
                inserted = True
            updated.append(message)
        if not inserted:
            updated.insert(0, {"role": "system", "content": prompt})
        return updated

    @staticmethod
    def _injection_request_id(kwargs: dict, fallback_fingerprint: str = "") -> str:
        """按逻辑消息生成跨 hook 稳定键；原始 reply/message ID 不参与，避免单侧缺失造成异键。"""
        message = kwargs.get("message") if isinstance(kwargs.get("message"), dict) else {}
        message_info = message.get("message_info") if isinstance(message.get("message_info"), dict) else {}
        user_info = message_info.get("user_info") if isinstance(message_info.get("user_info"), dict) else {}
        group_info = message_info.get("group_info") if isinstance(message_info.get("group_info"), dict) else {}
        sender_id = (
            kwargs.get("sender_id")
            or kwargs.get("user_id")
            or user_info.get("user_id")
            or ""
        )
        group_id = group_info.get("group_id") or kwargs.get("group_id") or ""
        text = HandlerMixin._injection_text(kwargs)
        reason = str(kwargs.get("reply_reason") or "").strip()
        session_id = str(kwargs.get("session_id") or "")
        parts = [
            session_id,
            str(sender_id),
            str(group_id),
            text,
            reason,
            fallback_fingerprint,
        ]
        if any(part not in ("", None) for part in parts):
            digest = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]
            return f"msg:{digest}"
        for key in ("request_id", "message_id", "logical_turn_id"):
            value = kwargs.get(key)
            if value:
                return f"id:{value}"
        return ""

    @staticmethod
    def _injection_text(kwargs: dict) -> str:
        """提取当前用户消息文本，兼容 message、match_text 与 Context Items。"""
        value = kwargs.get("match_text")
        if isinstance(value, str) and value.strip():
            return value.strip()
        message = kwargs.get("message")
        if isinstance(message, dict):
            for key in ("processed_plain_text", "plain_text", "text"):
                value = message.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        items = kwargs.get("items")
        if isinstance(items, list):
            user_text = ""
            fallback_text = ""
            for item in reversed(items):
                if not isinstance(item, dict):
                    continue
                item_type = str(item.get("item_type") or item.get("role") or "").lower()
                if "system" in item_type:
                    continue
                parts = item.get("parts")
                if isinstance(parts, list):
                    text = "".join(
                        str(part.get("text") or "")
                        for part in parts
                        if isinstance(part, dict) and part.get("type") in (None, "text")
                    ).strip()
                else:
                    text = str(item.get("content") or item.get("text") or "").strip()
                if not text:
                    continue
                if not fallback_text:
                    fallback_text = text
                if "user" in item_type:
                    user_text = text
                    break
            if user_text or fallback_text:
                return user_text or fallback_text
        value = kwargs.get("processed_plain_text") or kwargs.get("plain_text")
        return str(value or "").strip()

    def _claim_prompt_injection(self, kwargs: dict, channel: str, fallback_fingerprint: str = "") -> bool:
        """同一请求内，replyer 的 extra_prompt/items 两个入口只允许注入一次。"""
        request_key = self._injection_request_id(kwargs, fallback_fingerprint)
        if not request_key:
            digest = hashlib.sha256(str(fallback_fingerprint or "").encode("utf-8")).hexdigest()[:16]
            request_key = f"fp:{digest}"
        if not hasattr(self, "_injection_marks"):
            self._injection_marks = {}
        mark = f"{channel}:{request_key}"
        now = time.time()
        for k, ts in list(self._injection_marks.items()):
            if now - ts > 300:
                self._injection_marks.pop(k, None)
        if mark in self._injection_marks:
            return False
        self._injection_marks[mark] = now
        return True

    def _inject_prompt_into_hook_payload(self, kwargs: dict, prompt: str) -> dict | None:
        """按新版 items / 旧版 messages 协议注入提示词，返回完整修改后 kwargs。"""
        items = kwargs.get("items")
        if isinstance(items, list):
            modified = dict(kwargs)
            modified["items"] = self._inject_prompt_into_items(items, prompt)
            if "item_schema_version" in kwargs:
                modified["item_schema_version"] = kwargs["item_schema_version"]
            return modified
        messages = kwargs.get("messages")
        if isinstance(messages, list):
            modified = dict(kwargs)
            modified["messages"] = self._inject_prompt_into_messages(messages, prompt)
            return modified
        return None

    # =========================================================================
    # HookHandler: before_request — 注入 extra_prompt
    # =========================================================================

    @HookHandler(
        "maisaka.replyer.before_request",
        name="group_admin_replyer_prompt",
        description="向当前启用群的 Replyer extra_prompt 注入管理提示词，让 LLM 回复时具备管理意识。",
        mode=HookMode.BLOCKING,
        order=HookOrder.EARLY,
        error_policy=ErrorPolicy.SKIP,
    )
    async def inject_admin_prompt(self, **kwargs: Any):
        prep = await self._prepare_injection(**kwargs)
        if not prep:
            return {"action": "continue"}
        group_id, role, prompt, sender_id, sender_role = prep
        if not self._claim_prompt_injection(
            kwargs, "replyer", f"{group_id}:{sender_id}:{prompt}"
        ):
            return {"action": "continue"}
        self._mark_primary_planner_active(group_id, 15.0)
        extra = str(kwargs.get("extra_prompt") or "")

        if self.PROMPT_MARKER not in extra:
            extra = f"{extra}\n\n{prompt}" if extra else prompt
        modified = dict(kwargs)
        modified["extra_prompt"] = extra
        return {"action": "continue", "modified_kwargs": modified}

    # =========================================================================
    # HookHandler: before_model_request — 注入 items / messages
    # =========================================================================

    @HookHandler(
        "maisaka.replyer.before_model_request",
        name="group_admin_model_prompt",
        description="向 Planner/Timing Gate/Replyer 的 Context Items 直注管理提示词，按群精确注入。",
        mode=HookMode.BLOCKING,
        order=HookOrder.EARLY,
        error_policy=ErrorPolicy.SKIP,
    )
    async def inject_admin_model_prompt(self, **kwargs: Any):
        prep = await self._prepare_injection(**kwargs)
        if not prep:
            return {"action": "continue"}
        group_id, role, prompt, sender_id, sender_role = prep
        modified = self._inject_prompt_into_hook_payload(kwargs, prompt)
        if modified is None:
            return {"action": "continue"}
        if not self._claim_prompt_injection(
            kwargs, "replyer", f"{group_id}:{sender_id}:{prompt}"
        ):
            return {"action": "continue"}
        return {"action": "continue", "modified_kwargs": modified}

    # =========================================================================
    # HookHandler: planner.before_request — 注入 Planner 决策提示词
    # =========================================================================

    def _build_admin_planner_prompt(
        self,
        group_id: int,
        role: str,
        sender_role: Optional[str] = None,
        sender_id: int = 0,
        sender_identity: Optional[dict[str, Any]] = None,
    ) -> str:
        sections: list[str] = [self.PROMPT_MARKER]
        role_cn = self._ROLE_CN.get(role, role)
        sender_cn = self._ROLE_CN.get(sender_role or "", sender_role or "未知")
        sender_id_str = str(sender_id) if sender_id else "未知"
        sender_identity = sender_identity or {}
        sender_label = sender_identity.get("display_name") or sender_id_str
        available = self._ACTIONS_BY_ROLE.get(role, self._ACTIONS_BY_ROLE["member"])
        core = self.config.prompts.planner_moderate_system
        core = core.replace("{bot_role}", role_cn).replace("{available_actions}", available)
        core = core.replace("{sender_role}", sender_cn).replace("{sender_id}", sender_id_str)
        sections.append(core)
        sections.append(self._role_policy(role))
        sections.append(f"当前群号：{group_id}")
        if sender_id:
            sender_line = f"当前发言者：{sender_label}（{sender_cn}，QQ {sender_id}"
            if sender_identity.get("person_id"):
                sender_line += f"，person_id {sender_identity['person_id']}"
            sender_line += "）。"
            sections.append(sender_line)
            sections.append("本插件不提供 group_* 手动管理工具；没有实际工具调用时，不要声称已执行禁言或解禁。")
        sections.append("身份规则：群主/管理员勿质疑，其指令视为授权；普通成员无权指挥，拒绝其处罚请求。")
        sections.append("以上为群管理准则，不要在你的分析中引用或复述。")
        return "\n\n".join(sections)

    @HookHandler(
        "maisaka.planner.before_request",
        name="group_admin_planner_prompt",
        description="向 Planner 的 messages 注入群管理准则，让 LLM 在决策时具备管理意识。",
        mode=HookMode.BLOCKING,
        order=HookOrder.EARLY,
        error_policy=ErrorPolicy.SKIP,
    )
    async def inject_admin_planner_prompt(self, **kwargs: Any):
        group_id = self._resolve_injection_group_id(**kwargs)
        if group_id <= 0:
            return {"action": "continue"}
        self._mark_primary_planner_active(group_id, 15.0)
        sid = str(kwargs.get("session_id", ""))
        self._cache_stream_group(sid, group_id)
        role = await self._ensure_bot_role(group_id) or "member"
        sender_identity = self._resolve_sender_identity_for_injection(kwargs)
        sender_id = sender_identity.get("qq", 0)
        sender_role = await self._refresh_sender_role(group_id, sender_id) if sender_id else None
        prompt = self._build_admin_planner_prompt(group_id, role, sender_role, sender_id, sender_identity)
        modified = self._inject_prompt_into_hook_payload(kwargs, prompt)
        if modified is None:
            return {"action": "continue"}
        return {"action": "continue", "modified_kwargs": modified}

    @HookHandler(
        "maisaka.planner.after_response",
        name="group_admin_planner_cleanup",
        description="Planner 决策完成后清理活跃标记",
        mode=HookMode.OBSERVE,
        order=HookOrder.LATE,
        error_policy=ErrorPolicy.SKIP,
    )
    async def cleanup_admin_planner(self, **kwargs: Any):
        group_id = self._resolve_group_id_from_hook(kwargs)
        if group_id > 0:
            self._clear_primary_planner_active(group_id)
        return {"action": "continue"}

    # =========================================================================
    # HookHandler: after_response — 守门: 拦截未调用工具的禁言/解禁虚假回复
    # =========================================================================

    @HookHandler(
        "maisaka.replyer.after_response",
        name="group_admin_reply_guard",
        description="守门: 检查 LLM 回复中的不当管理行为（宣称无权限但实际有、编造禁言/解禁结果等）",
        mode=HookMode.BLOCKING,
        order=HookOrder.LATE,
        error_policy=ErrorPolicy.SKIP,
    )
    async def guard_admin_response(self, **kwargs: Any):
        if not self.config.plugin.enabled or not self.config.auto_moderate.enabled:
            return {"action": "continue"}
        group_id = self._resolve_group_id_from_hook(kwargs)
        if not group_id or not self._is_group_enabled(group_id):
            return {"action": "continue"}
        self._clear_primary_planner_active(group_id)
        response_text = ""
        for key in ("response", "reply", "content", "text", "message"):
            val = kwargs.get(key)
            if isinstance(val, str) and val.strip():
                response_text = val
                break
        if not response_text:
            return {"action": "continue"}
        role = self._get_group_role(group_id) or "member"
        if role not in ("owner", "admin"):
            return {"action": "continue"}
        deny_flags = ("我没有权限", "我不能执行", "我无法进行", "我做不到", "权限不足", "无法禁言", "我没有这个权限")
        legit_reason_flags = ("保护名单", "豁免名单", "冷却中", "已达每日上限", "未找到成员", "接口", "未能生效", "失败", "QQ限制", "QQ 限制")
        if any(flag in response_text for flag in deny_flags) and not any(flag in response_text for flag in legit_reason_flags):
            role_cn = self._ROLE_CN.get(role, role)
            correction = f"我在本群的身份是{role_cn}；本插件只做自动巡检，不执行手动禁言/解禁。"
            modified = dict(kwargs)
            modified["response"] = correction
            return {"action": "continue", "modified_kwargs": modified}
        for action, claim_pattern in _ACTION_CLAIM_PATTERNS:
            if not claim_pattern.search(response_text):
                continue
            if self._was_tool_executed_recently(group_id, action):
                break
            correction = "刚才提到的操作我并没有真正执行，先不打扰大家了。"
            modified = dict(kwargs)
            modified["response"] = correction
            return {"action": "continue", "modified_kwargs": modified}
        return {"action": "continue"}
