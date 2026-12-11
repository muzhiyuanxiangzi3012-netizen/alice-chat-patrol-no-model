"""聊天巡逻 — 核心生命周期与辅助方法 (v3.3.6)

精简重构：移除后台入群审批协程、警告积分系统与处罚阶梯，仅保留禁言/解禁相关核心逻辑。
修复 _call_api 成功校验漏洞，全面支持 MaiBot capability 与 OneBot/NapCat 错误返回识别。
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from datetime import datetime
import json
import os
from pathlib import Path
import re
import time
import urllib.request
from typing import Any, ClassVar, Optional

from maibot_sdk import MaiBotPlugin, PluginConfigBase

try:
    from .config_model import GroupAdminConfig
except (ImportError, ValueError):
    from config_model import GroupAdminConfig

try:
    from .admin_state import AdminState
    from .ledger import PunishLedger
except (ImportError, ValueError):
    from admin_state import AdminState
    from ledger import PunishLedger

# 会话/消息 → 群号/发言人缓存上限（LRU，按最近使用淘汰）
_STREAM_CACHE_MAX = 5000
_STREAM_CACHE_KEEP = 4000
_STATE_TTL_SECONDS = 86400
_BUFFER_TTL_SECONDS = 120
_LOCAL_MODEL_DEFAULT_URL = "http://127.0.0.1:8788"
_LOCAL_MODEL_HEARTBEAT_SECONDS = 20
_LOCAL_MODEL_LEASE_SECONDS = 90.0


class PluginCore(MaiBotPlugin):
    config_model: ClassVar[type[PluginConfigBase] | None] = GroupAdminConfig

    @classmethod
    def build_config_schema(cls, **kwargs: Any) -> dict[str, Any]:
        """只向 WebUI 暴露两个开关、两轮审议与 Jev 连接；模型下拉动态取 MaiBot 目录。"""
        schema = super().build_config_schema(**kwargs)
        source_sections = schema.get("sections") or {}
        keep_sections: dict[str, list[str]] = {
            "spam_guard": ["enabled"],
            "auto_moderate": ["enabled"],
            "review_first": [
                "backend_type", "model_name", "local_model", "temperature", "max_tokens",
                "jev_base_url", "jev_api_key", "jev_model", "jev_threshold",
                "timeout_seconds", "prompt",
            ],
            "review_first_fallback": [
                "backend_type", "model_name", "local_model", "temperature", "max_tokens",
                "jev_base_url", "jev_api_key", "jev_model", "jev_threshold",
                "timeout_seconds", "prompt",
            ],
            "review_second": [
                "model_name", "temperature", "max_tokens", "timeout_seconds",
                "wait_seconds", "context_messages", "hard_timeout", "prompt",
            ],
            "local_service": ["base_url"],
        }
        titles = {
            "spam_guard": "刷屏助手",
            "auto_moderate": "违规消息巡逻",
            "review_first": "第一轮审议主模型",
            "review_first_fallback": "第一轮审议主模型降级后",
            "review_second": "第二轮审议主模型",
            "local_service": "本地模型服务",
        }
        descriptions = {
            "spam_guard": "按 60 秒内完全相同内容重复次数拦截复读刷屏。",
            "auto_moderate": "第一轮命中后进入第二轮静默复核，确认后撤回、禁言并通报。",
            "review_first": "选择模型类型；LLM 复用 MaiBot 模型目录，Jev 需单独填写连接，本地模型从插件 model/ 目录加载并受生命周期管理。",
            "review_first_fallback": "第一轮审议不可用时启用；LLM 提示词留空则继承第一轮，Jev/本地连接独立填写。",
            "review_second": "第一轮命中后的静默复核模型，只使用 MaiBot LLM；提示词必填。",
            "local_service": "本地模型模式使用的推理服务地址；仅 backend_type=local 时生效。",
        }
        labels = {
            "enabled": "开关",
            "backend_type": "模型类型",
            "model_name": "MaiBot 模型",
            "local_model": "本地模型",
            "temperature": "温度",
            "max_tokens": "最大输出",
            "timeout_seconds": "请求超时",
            "prompt": "LLM 提示词",
            "jev_base_url": "Jev 基础 URL",
            "jev_api_key": "Jev API Key",
            "jev_model": "Jev 模型",
            "jev_threshold": "Jev 判定阈值",
            "wait_seconds": "静默等待",
            "context_messages": "上下文条数",
            "hard_timeout": "复核总超时",
            "base_url": "基础 URL",
            "api_key": "API Key",
            "model": "Jev 模型",
            "threshold": "判定阈值",
            "instructions": "默认判定问题",
            "criteria_true": "为是的标准",
            "criteria_false": "为否的标准",
        }
        prompt_labels = {
            "review_first": "第一轮提示词 / Jev 判定问题",
            "review_first_fallback": "降级后提示词 / Jev 判定问题",
            "review_second": "第二轮 LLM 提示词",
        }
        model_names = cls._mai_model_names()
        local_model_names = cls._local_model_names()
        sections: dict[str, Any] = {}
        for section_order, (section_name, field_names) in enumerate(keep_sections.items()):
            source = source_sections.get(section_name)
            if not source:
                continue
            section = dict(source)
            section["title"] = titles[section_name]
            section["description"] = descriptions.get(section_name, "")
            section["order"] = section_order
            source_fields = source.get("fields") or {}
            fields: dict[str, Any] = {}
            for field_order, field_name in enumerate(field_names):
                if field_name not in source_fields:
                    continue
                field = dict(source_fields[field_name])
                if field_name == "prompt":
                    field["label"] = prompt_labels.get(section_name, "LLM 提示词")
                elif section_name == "local_service" and field_name == "base_url":
                    field["label"] = "服务地址"
                else:
                    field["label"] = labels.get(field_name, field_name)
                field["description"] = ""
                field["order"] = field_order
                field["hidden"] = False
                if field_name == "api_key":
                    field["placeholder"] = "sk-..."
                elif field_name == "jev_api_key":
                    field["placeholder"] = "填写 Jev API Key"
                elif field_name == "backend_type":
                    field["i18n"] = {
                        "zh-CN": {
                            "choice:llm": "MaiBot LLM",
                            "choice:jev": "Jev SystemOne",
                            "choice:local": "本地模型",
                        }
                    }
                elif field_name == "model_name":
                    field["choices"] = ["__default__", *model_names]
                    field["default"] = "__default__"
                    field["placeholder"] = "选择 MaiBot 模型；__default__ 使用任务默认模型"
                    field["hint"] = "来自 MaiBot 模型配置；__default__ 表示任务默认模型"
                    field["i18n"] = {
                        "zh-CN": {
                            "choice:__default__": "任务默认模型",
                        }
                    }
                elif field_name == "local_model":
                    field["choices"] = local_model_names or [""]
                    field["default"] = cls._preferred_local_model(local_model_names)
                    field["placeholder"] = "选择 model/ 下的模型"
                    field["hint"] = "来自插件 model/ 目录；目录名即模型 ID；支持 HuggingFace causal LLM 与序列分类器"
                elif field_name == "jev_model":
                    field["placeholder"] = "jev-latest"
                fields[field_name] = field
            section["fields"] = fields
            sections[section_name] = section
        schema["sections"] = sections
        schema["layout"] = {"type": "auto", "tabs": []}
        return schema

    @staticmethod
    def _local_model_names() -> list[str]:
        """读取插件 model/ 下的模型目录名；目录名即本地模型 ID。"""
        try:
            root = Path(__file__).resolve().parent / "model"
            if not root.is_dir():
                return []
            return sorted(
                child.name
                for child in root.iterdir()
                if child.is_dir() and (child / "config.json").is_file()
            )
        except Exception:
            return []

    @staticmethod
    def _preferred_local_model(names: list[str]) -> str:
        """默认优先选序列分类器（第一轮审议的本职用途），没有则取字母序首个。"""
        if not names:
            return ""
        root = Path(__file__).resolve().parent / "model"
        for name in names:
            try:
                cfg = json.loads((root / name / "config.json").read_text(encoding="utf-8"))
            except Exception:
                continue
            archs = " ".join(str(a) for a in (cfg.get("architectures") or []))
            if "SequenceClassification" in archs or cfg.get("problem_type"):
                return name
        return names[0]

    @staticmethod
    def _mai_model_names() -> list[str]:
        """读取 MaiBot 当前 LLM 模型名；失败时只保留任务默认项。"""
        try:
            from src.config.config import config_manager

            models = getattr(config_manager.get_model_config(), "models", []) or []
            names: list[str] = []
            for model in models:
                if str(getattr(model, "model_type", "")) != "llm":
                    continue
                name = str(getattr(model, "name", "") or "").strip()
                if name and name not in names:
                    names.append(name)
            return names
        except Exception:
            return []

    def __init__(self) -> None:
        super().__init__()
        self._group_roles: dict[int, str] = {}
        self._role_refresh_time: dict[int, float] = {}
        self._known_roles: dict[tuple[int, int], tuple[str, float]] = {}
        self._last_sender_role_check: dict[tuple[int, int], float] = {}
        self._stream_sender: dict[str, int] = {}
        self._stream_sender_identity: dict[str, dict[str, Any]] = {}
        self._bot_self_id: Optional[int] = None
        self._stream_to_group: OrderedDict[str, int] = OrderedDict()
        self._disabled_groups: set[int] = set()
        self._daily_mute_count: dict[int, dict[str, int]] = {}
        self._op_log: deque[dict[str, Any]] = deque(maxlen=2000)
        self._last_mute_time: dict[tuple[int, int], float] = {}
        self._last_tool_executed: dict[tuple[int, str], float] = {}
        # 兼容旧 #关闭/#免罚 留下的持久化状态；拆分版没有命令写入入口
        self._admin_state = AdminState()
        self._ledger = PunishLedger()
        self._user_locks: dict[str, asyncio.Lock] = {}
        self._cleanup_task: Optional[asyncio.Task] = None
        self._local_model_task: Optional[asyncio.Task] = None
        self._last_cleanup_time: float = 0
        self._primary_planner_active_until: dict[int, float] = {}
        self._injection_marks: dict[str, float] = {}

    # ===== 生命周期 =====

    async def on_load(self) -> None:
        if not self.config.plugin.enabled:
            await self._local_model_deactivate()
            return
        self._ensure_op_log_capacity()
        self._start_cleanup()
        self._start_local_model_task()
        await self._local_model_sync(preload=True)

    async def on_unload(self) -> None:
        self._stop_cleanup()
        self._stop_local_model_task()
        await self._local_model_deactivate()

    async def on_config_update(self, scope: str, config_data: dict[str, Any], version: str) -> None:
        if scope != "self":
            return
        self.set_plugin_config(config_data)
        self._ensure_op_log_capacity()
        if self.config.plugin.enabled:
            self._start_local_model_task()
        else:
            self._stop_local_model_task()
        await self._local_model_sync(preload=True)
        if version:
            self.ctx.logger.debug(f"插件配置更新: {version}")

    # ===== 后台任务 =====

    def _start_cleanup(self):
        if self._cleanup_task and not self._cleanup_task.done():
            return
        self._cleanup_task = asyncio.create_task(self._cleanup_loop())

    def _stop_cleanup(self):
        if self._cleanup_task and not self._cleanup_task.done():
            self._cleanup_task.cancel()
        self._cleanup_task = None

    # ===== 本地模型生命周期 =====

    def _local_service_url(self) -> str:
        """本地推理服务地址：环境变量 > 插件配置 > 127.0.0.1 默认。调用时求值，改配置无需重启。"""
        env = str(os.environ.get("LOCAL_MODEL_URL", "") or "").strip()
        if env:
            return env.rstrip("/")
        conf = getattr(self.config, "local_service", None)
        url = str(getattr(conf, "base_url", "") or "").strip()
        return (url or _LOCAL_MODEL_DEFAULT_URL).rstrip("/")

    def _selected_local_model(self) -> str:
        if not self.config.plugin.enabled or not self.config.auto_moderate.enabled:
            return ""
        for section_name in ("review_first", "review_first_fallback"):
            section = getattr(self.config, section_name, None)
            if section is None or getattr(section, "backend_type", "") != "local":
                continue
            model = str(getattr(section, "local_model", "") or "").strip()
            if model:
                return model
        return ""

    async def _local_model_admin(
        self,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float = 6.0,
    ) -> dict[str, Any] | None:
        url = self._local_service_url() + path
        body = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        def _post() -> dict[str, Any]:
            req = urllib.request.Request(
                url,
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))

        try:
            return await asyncio.wait_for(asyncio.to_thread(_post), timeout=timeout)
        except Exception as exc:
            self.ctx.logger.warning(
                f"[本地模型] 服务请求失败 {path}: {type(exc).__name__}: {exc}"
            )
            return None

    async def _local_model_sync(self, *, preload: bool = False) -> None:
        model = self._selected_local_model()
        if not model:
            await self._local_model_deactivate()
            return
        await self._local_model_admin(
            "/admin/activate",
            {
                "model": model,
                "preload": bool(preload),
                "lease_seconds": _LOCAL_MODEL_LEASE_SECONDS,
            },
        )

    async def _local_model_deactivate(self) -> None:
        await self._local_model_admin("/admin/deactivate", {})

    def _start_local_model_task(self) -> None:
        if self._local_model_task and not self._local_model_task.done():
            return
        self._local_model_task = asyncio.create_task(self._local_model_loop())

    def _stop_local_model_task(self) -> None:
        if self._local_model_task and not self._local_model_task.done():
            self._local_model_task.cancel()
        self._local_model_task = None

    async def _local_model_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(_LOCAL_MODEL_HEARTBEAT_SECONDS)
                await self._local_model_sync(preload=False)
            except asyncio.CancelledError:
                break
            except Exception:
                self.ctx.logger.error("[本地模型] 心跳循环异常", exc_info=True)

    async def _cleanup_loop(self):
        while True:
            try:
                await asyncio.sleep(600)
                self._cleanup_memory()
            except asyncio.CancelledError:
                break
            except Exception:
                self.ctx.logger.error("[聊天巡逻] 清理循环异常", exc_info=True)

    def _cleanup_memory(self):
        now = time.time()
        # 清理过期的已知成员角色缓存
        ttl = max(self.config.identity.role_cache_ttl_seconds, 60)
        expired_keys = [k for k, (_, ts) in self._known_roles.items() if now - ts > ttl * 2]
        for k in expired_keys:
            self._known_roles.pop(k, None)

        # 有界缓存：普通 dict 也按插入顺序做 LRU 截断，避免长期运行无限增长。
        for cache_name in ("_stream_to_group", "_stream_sender", "_stream_sender_identity"):
            cache = getattr(self, cache_name, None)
            if isinstance(cache, dict):
                while len(cache) > _STREAM_CACHE_MAX:
                    cache.pop(next(iter(cache)), None)
                while len(cache) > _STREAM_CACHE_KEEP:
                    cache.pop(next(iter(cache)), None)

        for cache_name in ("_last_mute_time", "_last_tool_executed", "_last_sender_role_check"):
            cache = getattr(self, cache_name, {})
            for k, ts in list(cache.items()):
                try:
                    if now - float(ts) > _STATE_TTL_SECONDS:
                        cache.pop(k, None)
                except (TypeError, ValueError):
                    cache.pop(k, None)

        # Sentinel 短期状态：只删除已过期且无活跃复核的 key。
        active = set(getattr(self, "_evaluating", set()))
        for cache_name in ("_sentinel_last_action",):
            cache = getattr(self, cache_name, {})
            for k, ts in list(cache.items()):
                if k not in active and now - float(ts or 0) > _STATE_TTL_SECONDS:
                    cache.pop(k, None)
        for cache_name in ("_message_buffer", "_spam_windows"):
            cache = getattr(self, cache_name, {})
            for k, window in list(cache.items()):
                try:
                    while window and now - float(window[0][0]) > _BUFFER_TTL_SECONDS:
                        window.popleft()
                    if not window and k not in active:
                        cache.pop(k, None)
                except (IndexError, TypeError, ValueError):
                    if k not in active:
                        cache.pop(k, None)

        # 锁对象仅在未持有、无等待者、无活跃复核时淘汰。
        locks = getattr(self, "_user_locks", {})
        last_actions = getattr(self, "_sentinel_last_action", {})
        for str_key, lock in list(locks.items()):
            try:
                gid_s, uid_s = str_key.split(":", 1)
                key = (int(gid_s), int(uid_s))
                waiters = getattr(lock, "_waiters", None)
                if lock.locked() or waiters or key in active:
                    continue
                if now - float(last_actions.get(key, 0) or 0) > _STATE_TTL_SECONDS:
                    locks.pop(str_key, None)
            except (TypeError, ValueError, AttributeError):
                continue

        injected = getattr(self, "_injection_marks", {})
        for k, ts in list(injected.items()):
            if now - float(ts or 0) > 30:
                injected.pop(k, None)
        self._last_cleanup_time = now

    def _ensure_op_log_capacity(self):
        maxlen = max(getattr(self.config.logging, "max_log_entries", 2000), 2000)
        if self._op_log.maxlen is None or self._op_log.maxlen < maxlen:
            self._op_log = deque(self._op_log, maxlen=maxlen)

    # ===== 状态与工具执行辅助 =====

    def _get_group_role(self, group_id: int) -> Optional[str]:
        gid_str = str(group_id)
        override = self.config.identity.override_roles
        if gid_str in override:
            return override[gid_str]
        return self._group_roles.get(group_id)

    def _is_group_enabled(self, group_id: int) -> bool:
        # 兼容旧 #关闭管理 留下的 disabled 状态：先判持久化状态，再判配置
        try:
            if self._admin_state.is_disabled(group_id):
                return False
        except Exception:
            pass
        conf = self.config.auto_moderate
        if conf.enabled_groups and str(group_id) not in conf.enabled_groups:
            return False
        return group_id not in self._disabled_groups

    def _get_user_lock(self, group_id: int, user_id: int) -> asyncio.Lock:
        """单人处罚互斥锁：自动巡检、LLM 工具与管理员命令共享同一把锁。"""
        key = f"{int(group_id)}:{int(user_id)}"
        lock = self._user_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._user_locks[key] = lock
        return lock

    def _mark_tool_executed(self, group_id: int, action: str) -> None:
        """记录一次真实完成的工具执行，供守门校验使用。"""
        if group_id > 0 and action:
            self._last_tool_executed[(group_id, action)] = time.time()

    def _was_tool_executed_recently(self, group_id: int, action: str, window_seconds: float = 30.0) -> bool:
        """判断某类管理工具是否在最近 window_seconds 内真实执行成功过。"""
        executed_at = self._last_tool_executed.get((group_id, action), 0)
        return executed_at > 0 and (time.time() - executed_at) <= window_seconds

    def _cache_stream_group(self, key: str, group_id: int) -> None:
        """写入 会话/消息 → 群号 映射，并刷新 LRU 顺序。"""
        if not key or group_id <= 0:
            return
        self._stream_to_group[key] = group_id
        self._stream_to_group.move_to_end(key)

    def _lookup_stream_group(self, key: str) -> int:
        """按 key 查 会话/消息 → 群号 映射，命中时刷新 LRU 顺序。"""
        if not key:
            return 0
        gid = self._stream_to_group.get(key, 0)
        if gid:
            self._stream_to_group.move_to_end(key)
        return gid

    # ===== API 调用核心 (修复成功校验漏洞) =====

    async def _call_api(self, api_name: str, **api_args: Any) -> tuple[bool, Any]:
        """统一调用底层 API，严格校验成功状态与错误码。"""
        try:
            result = await self.ctx.api.call(api_name=api_name, version="1", **api_args)
            if result is None:
                return False, "接口返回空结果"
            if isinstance(result, dict):
                # 校验 MaiBot SDK 规范包装: success 字段
                if "success" in result and not bool(result.get("success")):
                    err = result.get("error") or result.get("result") or "API调用未成功"
                    return False, err
                # 校验 OneBot / NapCat 原生返回状态
                if result.get("status") in ("failed", "error"):
                    err = result.get("message") or result.get("wording") or result
                    return False, err
                retcode = result.get("retcode")
                if retcode is not None and str(retcode) not in ("0", ""):
                    err = result.get("message") or result.get("wording") or result
                    return False, err
                # 递归检查嵌套的 result 字典
                inner = result.get("result")
                if isinstance(inner, dict):
                    if inner.get("status") in ("failed", "error"):
                        err = inner.get("message") or inner.get("wording") or inner
                        return False, err
                    inner_ret = inner.get("retcode")
                    if inner_ret is not None and str(inner_ret) not in ("0", ""):
                        err = inner.get("message") or inner.get("wording") or inner
                        return False, err
            return True, result
        except Exception as e:
            self.ctx.logger.warning(f"[聊天巡逻] API调用失败: {api_name}: {e}")
            return False, str(e)

    async def _call_action_api(self, api_name: str, **params: Any) -> tuple[bool, Any]:
        return await self._call_api(api_name, params=params)

    # ===== 每日限制与身份检查 =====

    async def _check_daily_reset(self, group_id: int):
        today = self._today_key()
        if group_id not in self._daily_mute_count:
            self._daily_mute_count[group_id] = {}
        for old_day in list(self._daily_mute_count[group_id].keys()):
            if old_day != today:
                del self._daily_mute_count[group_id][old_day]
        if today not in self._daily_mute_count[group_id]:
            self._daily_mute_count[group_id][today] = 0

    async def _apply_safeguard(
        self, group_id: int, user_id: int, duration: int
    ) -> tuple[bool, int, str]:
        """自动巡检内部统一护栏：日配额、同用户冷却、当日阶梯翻倍与最大时长。"""
        sf = getattr(self.config, "safeguard", None)
        await self._check_daily_reset(group_id)
        unrestricted = await self._owner_unrestricted(group_id)
        today = self._today_key()
        daily = self._daily_mute_count.setdefault(group_id, {}).setdefault(today, 0)
        daily_limit = int(getattr(sf, "daily_mute_limit", 10) or 0)
        if not unrestricted and daily_limit > 0 and daily >= daily_limit:
            return False, duration, f"今天已经禁言了 {daily_limit} 个用户，已达每日上限"

        mute_key = (group_id, user_id)
        cooldown = int(getattr(sf, "mute_cooldown", 0) or 0)
        last_mute = float(self._last_mute_time.get(mute_key, 0) or 0)
        if not unrestricted and cooldown > 0 and (time.time() - last_mute) < cooldown:
            remain = max(1, int(cooldown - (time.time() - last_mute)))
            return False, duration, f"该用户处于禁言冷却中，请 {remain} 秒后再试"

        duration = int(duration)
        try:
            # 只按自然日累积；跨天不叠加，历史流水仍永久保留。
            if self._ledger.today_violation_count(group_id, user_id) >= 1:
                duration = min(duration * 2, 86400)
        except Exception:
            pass
        max_duration = int(getattr(sf, "max_mute_duration", 0) or 0)
        if not unrestricted and max_duration > 0:
            duration = min(duration, max_duration)
        return True, max(1, duration), ""

    def _mark_mute_success(self, group_id: int, user_id: int) -> None:
        """禁言真实成功后统一更新日配额、冷却与自动处置幂等时间戳。"""
        now = time.time()
        today = self._today_key()
        self._daily_mute_count.setdefault(group_id, {}).setdefault(today, 0)
        self._daily_mute_count[group_id][today] += 1
        self._last_mute_time[(group_id, user_id)] = now
        if hasattr(self, "_sentinel_last_action"):
            self._sentinel_last_action[(group_id, user_id)] = now

    async def _check_target_role(self, group_id: int, user_id: int, force_refresh: bool = False) -> Optional[str]:
        """查询群成员身份（owner/admin/member），带缓存。"""
        key = (group_id, user_id)
        if not force_refresh and key in self._known_roles:
            role, ts = self._known_roles[key]
            if time.time() - ts < max(self.config.identity.role_cache_ttl_seconds, 60):
                return role
        try:
            ok, data = await self._call_api(api_name="adapter.napcat.group.get_group_member_info", group_id=group_id, user_id=user_id, no_cache=True)
            if ok and isinstance(data, dict):
                role = data.get("role", "member")
                self._known_roles[key] = (role, time.time())
                return role
            return None
        except Exception as e:
            self.ctx.logger.warning(f"[聊天巡逻] 目标角色检测失败: group={group_id} user={user_id}: {e}")
            return None

    async def _refresh_sender_role(self, group_id: int, sender_id: int) -> Optional[str]:
        if group_id <= 0 or sender_id <= 0:
            return None
        key = (group_id, sender_id)
        now = time.time()
        last_check = self._last_sender_role_check.get(key, 0.0)
        refresh_sec = max(self.config.identity.sender_role_refresh_seconds, 30)
        force = (now - last_check) >= refresh_sec
        role = await self._check_target_role(group_id, sender_id, force_refresh=force)
        self._last_sender_role_check[key] = now
        return role

    async def _is_protected(self, group_id: int, user_id: int, chain: Optional[dict] = None) -> tuple[bool, str]:
        if await self._owner_unrestricted(group_id):
            self._chain_add(chain, "Bot 群主完整权限", True, "跳过插件保护名单与管理员豁免；操作结果以 QQ 接口为准")
            return False, ""
        def add(step: str, passed: bool, detail: str = "") -> None:
            self._chain_add(chain, step, passed, detail)
        user_str = str(user_id)
        try:
            if self._admin_state.is_exempt(group_id, user_id):
                add("旧 #免罚 名单", True, f"{user_str} 命中旧免罚名单")
                return True, "该用户在本群免罚名单中，不能操作"
        except Exception:
            pass
        if user_str in self.config.safeguard.protected_users:
            add("全局保护名单", True, f"{user_str} 命中 protected_users")
            return True, "该用户在全局保护名单中，不能操作"
        group_exempt = self.config.safeguard.exempt_users.get(str(group_id), [])
        if user_str in group_exempt:
            add("按群豁免名单", True, f"{user_str} 命中 exempt_users[{group_id}]")
            return True, "该用户在本群豁免名单中，不能操作"
        if user_str in self.config.admin.admins:
            add("bot管理员名单", True, f"{user_str} 在 admin.admins 中")
            return True, "该用户是bot管理员，与群主同级保护"
        if self.config.safeguard.auto_exempt_admins:
            role = await self._check_target_role(group_id, user_id)
            if role is None:
                add("自动豁免群主/管理员", False, "目标身份查询失败，按保护处理")
                return True, "目标成员身份查询失败，为避免误伤已拒绝本次操作"
            if role in ("owner", "admin"):
                add("自动豁免群主/管理员", True, f"目标身份={role}")
                return True, f"目标是本群{role}，系统自动保护"
            add("自动豁免群主/管理员", False, f"目标身份={role or 'unknown'}")
        else:
            add("自动豁免群主/管理员", False, "auto_exempt_admins=false")
        return False, ""

    async def _owner_unrestricted(self, group_id: int) -> bool:
        """仅 Bot 自身为群主时放开插件限制。"""
        return await self._ensure_bot_role(group_id) == "owner"

    async def _ensure_bot_role(self, group_id: int) -> Optional[str]:
        existing = self._get_group_role(group_id)
        refresh_interval = max(self.config.identity.bot_role_refresh_seconds, 60)
        if existing and (time.time() - self._role_refresh_time.get(group_id, 0) < refresh_interval):
            return existing
        if self.config.identity.auto_detect:
            try:
                self_id = None
                if self.config.identity.bot_qq and self.config.identity.bot_qq.strip():
                    self_id = self._to_int(self.config.identity.bot_qq)
                if not self_id:
                    self_id = self._bot_self_id
                if not self_id:
                    ok, login = await self._call_api(api_name="adapter.napcat.system.get_login_info")
                    if ok and isinstance(login, dict):
                        self_id = self._to_int(login.get("user_id"))
                        self._bot_self_id = self_id or None
                if not self_id:
                    return None
                ok, data = await self._call_api(api_name="adapter.napcat.group.get_group_member_info", group_id=group_id, user_id=self_id, no_cache=True)
                if ok and isinstance(data, dict):
                    role = data.get("role", "member")
                    self._group_roles[group_id] = role
                    self._role_refresh_time[group_id] = time.time()
                    self.ctx.logger.info(f"[聊天巡逻] 角色检测结果: group={group_id} role={role}")
                    return role
                else:
                    # 查询失败不等同于"非管理员"：保留旧角色，60 秒后重试
                    self._role_refresh_time[group_id] = time.time() - refresh_interval + 60
                    self.ctx.logger.warning(
                        f"[聊天巡逻] Bot角色查询失败，保留旧角色: group={group_id} role={existing} err={data}"
                    )
                    return existing
            except Exception as e:
                self.ctx.logger.warning(f"[聊天巡逻] Bot角色检测失败，保留旧角色: group={group_id}: {e}")
                self._role_refresh_time[group_id] = time.time() - refresh_interval + 60
                return existing
        else:
            gid_str = str(group_id)
            override = self.config.identity.override_roles
            if gid_str in override:
                self._group_roles[group_id] = override[gid_str]
                return override[gid_str]
            return None

    def _add_log(self, group_id: int, action: str, target_user_id: int, reason: str, success: bool):
        self._op_log.append({
            "timestamp": datetime.now().isoformat(),
            "group_id": group_id,
            "action": action,
            "target_user_id": target_user_id,
            "reason": reason,
            "success": success,
        })

    def _resolve_group_id(self, stream_id: str = "", kwargs: dict = None) -> int:
        """统一群号解析：缓存(LRU) → kwargs 顶层 → message 结构 → additional_config。"""
        kwargs = kwargs or {}
        for key in ("stream_id", "session_id", "reply_message_id", "message_id", "chat_id"):
            sid = stream_id if key == "stream_id" else str(kwargs.get(key, "") or "")
            gid = self._lookup_stream_group(str(sid or ""))
            if gid:
                return gid
        for key in ("group_id", "group", "gid"):
            gid = self._to_int(kwargs.get(key, 0))
            if gid:
                self._cache_stream_group(stream_id, gid)
                return gid
        msg = kwargs.get("message", {}) or {}
        if isinstance(msg, dict):
            for key in ("group_id", "group"):
                gid = self._to_int(msg.get(key, 0))
                if gid:
                    self._cache_stream_group(stream_id, gid)
                    return gid
            mi = msg.get("message_info", {}) or {}
            if isinstance(mi, dict):
                gi = mi.get("group_info", {}) or {}
                gid = self._to_int(gi.get("group_id", 0))
                if not gid:
                    gid = self._to_int(mi.get("group_id", 0))
                if not gid:
                    ac = mi.get("additional_config", {}) or {}
                    if isinstance(ac, dict):
                        gid = self._to_int(ac.get("platform_io_target_group_id", 0))
                if gid:
                    self._cache_stream_group(stream_id, gid)
                    return gid
        return 0

    async def _send_at_text(self, stream_id: str, prefix: str, qq: int, suffix: str = ""):
        segments = []
        if prefix:
            segments.append({"type": "text", "content": prefix + " "})
        segments.append({"type": "at", "data": {"target_user_id": str(qq)}})
        if suffix:
            segments.append({"type": "text", "content": suffix})
        await self.ctx.send.hybrid(segments, stream_id)

    def _extract_sender_id(self, kwargs: dict[str, Any], message: Any = None) -> int:
        """从 kwargs / message 结构中提取发送者 QQ 号。"""
        for key in ("user_id", "sender_id", "user"):
            val = kwargs.get(key)
            if val:
                return self._to_int(val)
        msg = message if isinstance(message, dict) else (kwargs.get("message") if isinstance(kwargs.get("message"), dict) else None)
        if msg:
            for key in ("user_id", "sender_id"):
                val = msg.get(key)
                if val:
                    return self._to_int(val)
            mi = msg.get("message_info", {}) or {}
            if isinstance(mi, dict):
                ui = mi.get("user_info", {}) or {}
                if isinstance(ui, dict):
                    for key in ("user_id", "sender_id", "uin"):
                        val = ui.get(key)
                        if val:
                            return self._to_int(val)
                si = mi.get("sender_info", {}) or {}
                if isinstance(si, dict):
                    for key in ("user_id", "sender_id", "uin"):
                        val = si.get(key)
                        if val:
                            return self._to_int(val)
        return 0

    def _extract_sender_identity(self, kwargs: dict[str, Any], message: Any = None) -> dict[str, Any]:
        """从 kwargs / message 结构中提取发送者的完整身份信息。"""
        qq = self._extract_sender_id(kwargs, message)
        platform = ""
        person_id = ""
        nickname = ""
        card = ""
        display_name = ""

        msg = message if isinstance(message, dict) else (kwargs.get("message") if isinstance(kwargs.get("message"), dict) else None)
        if msg:
            mi = msg.get("message_info", {}) or {}
            if isinstance(mi, dict):
                platform = str(mi.get("platform", "") or "")
                ui = mi.get("user_info", {}) or {}
                if isinstance(ui, dict):
                    person_id = str(ui.get("person_id", "") or "")
                    nickname = str(ui.get("nickname", "") or "")
                    card = str(ui.get("card", "") or "")
                    display_name = card or nickname
                si = mi.get("sender_info", {}) or {}
                if isinstance(si, dict):
                    nickname = nickname or str(si.get("nickname", "") or "")
                    card = card or str(si.get("card", "") or "")
                    display_name = display_name or card or nickname

        if not display_name and qq:
            display_name = str(qq)

        return {
            "qq": qq,
            "platform": platform,
            "person_id": person_id,
            "nickname": nickname,
            "card": card,
            "display_name": display_name,
        }

    def _cache_stream_sender(self, sid: str, user_id: int) -> None:
        if sid and user_id > 0:
            self._stream_sender[sid] = user_id

    def _lookup_stream_sender(self, sid: str) -> int:
        if not sid:
            return 0
        return self._stream_sender.get(sid, 0)

    def _cache_stream_sender_identity(self, sid: str, identity: dict[str, Any]) -> None:
        if sid and identity and identity.get("qq", 0) > 0:
            self._stream_sender_identity[sid] = identity

    def _lookup_stream_sender_identity(self, sid: str) -> dict[str, Any]:
        if not sid:
            return {}
        return self._stream_sender_identity.get(sid, {})

    def _today_key(self) -> str:
        return datetime.now().strftime("%Y-%m-%d")

    def _to_int(self, value: Any) -> int:
        if value is None:
            return 0
        if isinstance(value, int):
            return value
        s = str(value).strip()
        if not s:
            return 0
        try:
            return int(s)
        except ValueError:
            return 0

    def _new_permission_chain(self, group_id: int, user_id: int, action: str) -> dict[str, Any]:
        return {
            "group_id": group_id,
            "user_id": user_id,
            "action": action,
            "steps": [],
            "passed": None,
            "conclusion": "",
        }

    def _chain_add(self, chain: Optional[dict[str, Any]], step: str, passed: bool, detail: str = "") -> None:
        if chain is None:
            return
        chain["steps"].append({"step": step, "passed": passed, "detail": detail})

    def _chain_finish(self, chain: Optional[dict[str, Any]], passed: bool, conclusion: str) -> None:
        if chain is None:
            return
        chain["passed"] = passed
        chain["conclusion"] = conclusion

    def _chain_format_text(self, chain: dict[str, Any]) -> str:
        lines = [f"权限决策链: 目标 {chain.get('user_id', 0)} 在群 {chain.get('group_id', 0)} 的 [{chain.get('action', '')}] 权限"]
        for s in chain.get("steps", []):
            mark = "√" if s.get("passed") else "×"
            dt = f" ({s.get('detail')})" if s.get("detail") else ""
            lines.append(f"  [{mark}] {s.get('step')}{dt}")
        conc = "允许" if chain.get("passed") else "拒绝"
        rs = f" ({chain.get('conclusion')})" if chain.get("conclusion") else ""
        lines.append(f"最终结果: {conc}{rs}")
        return "\n".join(lines)

    def _mark_primary_planner_active(self, group_id: int, duration_seconds: float = 15.0) -> None:
        if group_id > 0:
            self._primary_planner_active_until[group_id] = time.time() + duration_seconds

    def _clear_primary_planner_active(self, group_id: int) -> None:
        self._primary_planner_active_until.pop(group_id, None)

    def _is_primary_planner_active(self, group_id: int) -> bool:
        until = self._primary_planner_active_until.get(group_id, 0.0)
        return time.time() < until
