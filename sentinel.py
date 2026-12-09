"""聊天巡逻 — Planner2 独立安全巡检与快速处置 (Sentinel) 模块 (v3.3.6)

职责:
1. 纯内存硬门禁：插件、群开关和 Bot 身份放行后才进入巡检。
2. 第一轮 A/B 并行：确定性复读拦截与本地语义检测同时执行。
3. 本地语义不可用时按配置先走 LLM 降级第一轮；无有效判决才升级第二轮。
4. 第二轮静默等待后抓取同一用户后续消息，按次指定思考低档模型复核。
5. 裁判 JSON 严格校验；第二轮异常、超时或无有效判决均显式告警，不自动处罚。
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import hashlib
import json
import logging
import math
import os
import random
import re
import threading
import time
import urllib.request
from datetime import datetime, timezone
from typing import Any, Optional

_AUDIT_FILE_LOCK = threading.Lock()
_AUDIT_FILE_MAX_BYTES = 20 * 1024 * 1024
_DEFAULT_DATA_DIR = "/MaiMBot/data/plugins/alice.chat-patrol"


class _NullAsyncLock:
    async def __aenter__(self):
        return None

    async def __aexit__(self, *exc):
        return False


class FirstRoundVerdict:
    """可按旧四元组解包，同时携带“即使未判违规也强制二审”的标志。"""

    def __init__(
        self,
        violation: bool,
        vtype: str,
        reason: str,
        severity: int,
        force_review: bool = False,
        labels: tuple[str, ...] = (),
    ):
        self.violation = violation
        self.vtype = vtype
        self.reason = reason
        self.severity = severity
        self.force_review = force_review
        self.labels = tuple(labels)

    def __iter__(self):
        yield self.violation
        yield self.vtype
        yield self.reason
        yield self.severity


class JudgeVerdict:
    """可按旧三元组解包，并显式区分“合规放行”与“响应不可用/解析失败”。"""

    def __init__(self, violation: bool, vtype: str, reason: str, ok: bool = True):
        self.violation = violation
        self.vtype = vtype
        self.reason = reason
        self.ok = ok

    def __iter__(self):
        yield self.violation
        yield self.vtype
        yield self.reason


class SecondRoundUnavailable(RuntimeError):
    """第二轮模型/解析不可用；调用方必须告警，不得静默当成合规。"""


try:
    from .review_prompts import DEFAULT_JEV_INSTRUCTIONS, DEFAULT_REVIEW_PROMPT
except (ImportError, ValueError):
    from review_prompts import DEFAULT_JEV_INSTRUCTIONS, DEFAULT_REVIEW_PROMPT

SENTINEL_JUDGE_PROMPT = DEFAULT_REVIEW_PROMPT


class SentinelMixin:
    """Planner2 / Sentinel 独立群管安全巡检与快速处置 Mixin"""

    def _ensure_sentinel_initialized(self) -> None:
        """确保 Sentinel 内部状态字典已就绪"""
        if not hasattr(self, "_sentinel_last_action"):
            self._sentinel_last_action = {}
        if not hasattr(self, "_sentinel_windows"):
            self._sentinel_windows = collections.defaultdict(list)
        if not hasattr(self, "_spam_windows"):
            # 确定性复读拦截：{(group_id, user_id): deque[(ts, text)]}
            self._spam_windows = collections.defaultdict(collections.deque)
        if not hasattr(self, "_message_buffer"):
            # 近期消息缓冲：{(gid, uid): deque[(ts, text)]}
            self._message_buffer = collections.defaultdict(lambda: collections.deque(maxlen=30))
        if not hasattr(self, "_evaluating"):
            # 正在进行第二轮静默复核的用户
            self._evaluating = set()
        if not hasattr(self, "_review_tasks"):
            self._review_tasks = {}
        if not hasattr(self, "_review_contexts"):
            # key -> _second_round_review 的完整位置参数，供人工优先取消/失败恢复
            self._review_contexts = {}
        if not hasattr(self, "_disposing"):
            # 已进入 QQ 处置 API 的 key：此时不得 cancel，避免半完成状态
            self._disposing = set()
        if not hasattr(self, "_second_round_failures"):
            self._second_round_failures = 0
        if not hasattr(self, "_local_guard_failures"):
            self._local_guard_failures = 0
        if not hasattr(self, "_llm_fallback_judgments"):
            self._llm_fallback_judgments = 0
        if not hasattr(self, "_embed_anchor_cache"):
            self._embed_anchor_cache = {}
        if not hasattr(self, "_embed_anchor_lock"):
            self._embed_anchor_lock = None

    @staticmethod
    def _message_hash(text: str) -> str:
        """规范化原文的短哈希；日志只记哈希，不落违规正文。"""
        normalized = " ".join(str(text or "").split())
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def _extract_usage(result: Any) -> dict[str, int | None]:
        """从不同 SDK 返回结构提取 token 统计；缺失字段明确写 None。"""

        def pick(container: Any, name: str) -> Any:
            if container is None:
                return None
            if isinstance(container, dict):
                return container.get(name)
            return getattr(container, name, None)

        usage = pick(result, "usage")
        if usage is None and isinstance(result, dict):
            usage = result
        if usage is None:
            provider = pick(result, "provider_response")
            usage = pick(provider, "usage") or provider
        reasoning = pick(usage, "reasoning_tokens")
        if reasoning is None:
            details = pick(usage, "completion_tokens_details")
            reasoning = pick(details, "reasoning_tokens")
        prompt_tokens = pick(usage, "prompt_tokens")
        completion_tokens = pick(usage, "completion_tokens")
        total_tokens = pick(usage, "total_tokens")
        if prompt_tokens is None:
            prompt_tokens = pick(result, "prompt_tokens")
        if completion_tokens is None:
            completion_tokens = pick(result, "completion_tokens")
        if total_tokens is None:
            total_tokens = pick(result, "total_tokens")
        return {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "reasoning_tokens": reasoning,
            "total_tokens": total_tokens,
        }

    @staticmethod
    def _write_sentinel_audit(audit: dict[str, Any]) -> bool:
        """写入独立 JSONL；只有实际落盘成功才设置 audit_written，失败必须可见。"""
        audit["audit_written"] = False
        audit.pop("audit_write_error", None)
        try:
            record = {
                "ts": datetime.now(timezone.utc).isoformat(),
                "event": "second_round",
                "msg_id": str(audit.get("msg_id") or ""),
                "message_hash": str(audit.get("message_hash") or ""),
                "first_labels": list(audit.get("first_labels") or ()),
                "model_source": str(audit.get("model_source") or ""),
                "model_name": str(audit.get("model_name") or ""),
                "usage": audit.get("usage") or {},
                "prompt_chars": int(audit.get("prompt_chars") or 0),
                "context_count": int(audit.get("context_count") or 0),
                "ok": bool(audit.get("ok", False)),
                "error": str(audit.get("error") or ""),
                "raw": str(audit.get("raw") or "")[:2000],
            }
            data_dir = os.environ.get("GROUP_ADMIN_DATA_DIR", _DEFAULT_DATA_DIR)
            path = os.path.join(data_dir, "sentinel_audit.jsonl")
            with _AUDIT_FILE_LOCK:
                os.makedirs(data_dir, exist_ok=True)
                if os.path.exists(path) and os.path.getsize(path) >= _AUDIT_FILE_MAX_BYTES:
                    os.replace(path, path + ".1")
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(record, ensure_ascii=False) + "\n")
                try:
                    os.chmod(path, 0o600)
                except OSError:
                    pass
            audit["audit_written"] = True
            return True
        except Exception as e:
            audit["audit_write_error"] = str(e)[:500]
            logging.getLogger(__name__).error(
                "[Planner2-Sentinel] 第二轮审计写盘失败: %s", audit["audit_write_error"],
                exc_info=True,
            )
            return False

    def reset_user_window(self, group_id: int, user_id: int) -> None:
        """解禁时清空该用户的全部滑动窗口与冷却状态。

        否则被解禁用户在 100 秒窗口内的历史仍会命中，
        说一句话就会被阶梯翻倍二次封禁（解禁即秒复封）。
        """
        key = (int(group_id), int(user_id))
        self._ensure_sentinel_initialized()
        if hasattr(self, "_cancel_review"):
            self._cancel_review(group_id, user_id)
        self._sentinel_windows.pop(key, None)
        self._spam_windows.pop(key, None)
        self._sentinel_last_action.pop(key, None)
        self._message_buffer.pop(key, None)
        self._evaluating.discard(key)

    def _detect_deterministic_spam(
        self, group_id: int, user_id: int, text: str
    ) -> tuple[bool, str]:
        """纯规则复读拦截（零模型开销）。

        仅保留：60 秒内同一文本重复 ≥ 4 次 → 复读刷屏。
        5 秒 > 5 条、30 秒 > 15 条的高频条数阈值已取消，不再参与判定。
        """
        conf = getattr(self.config, "spam_guard", None)
        if conf is not None and not getattr(conf, "enabled", True):
            return False, ""
        now = time.time()
        key = (int(group_id), int(user_id))
        window = self._spam_windows[key]
        window.append((now, text[:500]))

        # 清理超过 100 秒的历史
        while window and now - window[0][0] > 100:
            window.popleft()

        repeat_limit = int(getattr(conf, "repeat_limit", 4) or 4)
        repeat_window = int(getattr(conf, "repeat_window_seconds", 60) or 60)
        same = sum(1 for ts, t in window if now - ts <= repeat_window and t == text[:500])
        if same >= repeat_limit:
            return True, f"{repeat_window}秒内完全相同内容重复 {same} 次"

        return False, ""

    # ================= 第二轮静默复核与并发仲裁 =================

    def _buffer_append(self, group_id: int, user_id: int, text: str, ts: float | None = None) -> None:
        key = (int(group_id), int(user_id))
        self._message_buffer[key].append((float(ts if ts is not None else time.time()), text[:500]))

    def _buffer_context(
        self, group_id: int, user_id: int, since_ts: float, limit: int
    ) -> list[str]:
        """取原文之后、等待期间到达的消息作为第二轮上下文（最多 limit 条）。"""
        key = (int(group_id), int(user_id))
        items = [t for ts, t in self._message_buffer.get(key, ()) if ts > since_ts]
        return items[-max(1, int(limit)):]

    def _cancel_review(self, group_id: int, user_id: int):
        """取消等待/模型阶段的复核并返回其参数；处置在途时拒绝取消。"""
        self._ensure_sentinel_initialized()
        key = (int(group_id), int(user_id))
        if key in self._disposing:
            return None
        context = self._review_contexts.pop(key, None)
        task = self._review_tasks.pop(key, None)
        if task and not task.done():
            task.cancel()
        self._evaluating.discard(key)
        return context

    def _start_second_round_review(self, context: tuple) -> bool:
        """用完整参数创建复核任务；同一用户已有复核时不重复创建。"""
        self._ensure_sentinel_initialized()
        if not context or len(context) not in (8, 9):
            return False
        group_id, user_id = int(context[0]), int(context[1])
        key = (group_id, user_id)
        if key in self._evaluating:
            return False
        self._evaluating.add(key)
        self._review_contexts[key] = context
        task = asyncio.create_task(self._second_round_review(*context))
        self._review_tasks[key] = task
        return True

    async def _verify_bot_role_cloud(self, group_id: int) -> Optional[str]:
        """云端 no_cache 复查 Bot 身份，用于 ERR_NOT_GROUP_ADMIN 的二次确认。"""
        self_id = int(getattr(self, "_bot_self_id", 0) or 0)
        try:
            if not self_id:
                ok, login = await self._call_api("adapter.napcat.system.get_login_info")
                if ok and isinstance(login, dict):
                    payload = login
                    for k in ("data", "result"):
                        if isinstance(payload.get(k), dict):
                            payload = payload[k]
                            break
                    self_id = int(payload.get("user_id") or 0)
                    self._bot_self_id = self_id
            if not self_id:
                return None
            ok, data = await self._call_api(
                "adapter.napcat.group.get_group_member_info",
                group_id=group_id,
                user_id=self_id,
                no_cache=True,
            )
            payload = data
            if isinstance(payload, dict):
                for k in ("data", "result"):
                    if isinstance(payload.get(k), dict):
                        payload = payload[k]
                        break
            if ok and isinstance(payload, dict) and payload.get("role"):
                return str(payload["role"])
        except Exception:
            return None
        return None

    async def _judge_second_round(
        self, text: str, context: list[str], audit: Optional[dict[str, Any]] = None
    ) -> tuple[bool, str, str]:
        """第二轮：日常聊天模型静默复核（原始发言 + 等待期间抓取的后续消息）。"""
        audit = audit if audit is not None else {}
        conf = getattr(self.config, "planner2", None)
        review_second = getattr(self.config, "review_second", None)
        task_name = getattr(conf, "second_round_task", "replyer") or "replyer"
        model_name = str(getattr(conf, "second_round_model_name", "") or "").strip()
        if review_second is not None:
            raw_model = str(getattr(review_second, "model_name", "") or "").strip()
            if raw_model not in ("", "__default__"):
                model_name = raw_model
        template = str(getattr(review_second, "prompt", "") or "").strip() if review_second is not None else ""
        if not template:
            template = SENTINEL_JUDGE_PROMPT
        prompt = self._render_review_prompt(template, text, "\n".join(context))
        raw = ""
        audit.update(
            {
                "model_source": "unavailable",
                "model_name": model_name or task_name,
                "prompt_chars": len(prompt),
                "context_count": len(context),
                "usage": {"prompt_tokens": None, "completion_tokens": None, "reasoning_tokens": None, "total_tokens": None},
            }
        )
        try:
            from src.services.llm_service import LLMServiceClient
            client = LLMServiceClient(task_name=task_name, request_type="sentinel.second_round")
            from src.common.data_models.llm_service_data_models import LLMGenerationOptions
            default_max_tokens = int(getattr(conf, "second_round_max_tokens", 1024) or 1024)
            temperature = (
                self._review_temperature("review_second", 0.1)
                if review_second is not None else 0.1
            )
            max_tokens = (
                self._review_max_tokens("review_second", default_max_tokens)
                if review_second is not None else default_max_tokens
            )
            request_timeout = (
                self._review_timeout("review_second", 60.0)
                if review_second is not None else 60.0
            )
            option_kwargs = {
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
            if model_name:
                # 只覆盖本次调用的目录模型，replyer 任务与日常聊天绑定保持不变。
                option_kwargs["model_name"] = model_name
            opts = LLMGenerationOptions(**option_kwargs)
            try:
                result = await asyncio.wait_for(
                    client.generate_response(prompt, options=opts),
                    timeout=request_timeout,
                )
                audit["model_source"] = "second_round_model"
            except TypeError as e:
                # 仅兼容 SDK 参数签名差异；其他异常必须进入显式兜底，不能静默丢参数。
                if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
                    self.ctx.logger.warning(f"[Planner2-Sentinel] 第二轮 options 不兼容，改用默认调用: {e}")
                result = await client.generate_response(prompt)
                audit["model_source"] = "second_round_default_retry"
            audit["usage"] = self._extract_usage(result)
            actual_model = getattr(result, "model_name", None) or (result.get("model_name") if isinstance(result, dict) else None)
            if actual_model:
                audit["model_name"] = str(actual_model)
            raw = result.response if hasattr(result, "response") else str(result)
        except Exception as e:
            if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
                self.ctx.logger.error(f"[Planner2-Sentinel] 第二轮主模型调用异常，尝试服务内兜底: {e}")
            raw = await self._call_service_fallback(prompt, audit)

        if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
            self.ctx.logger.debug(
                f"[Planner2-Sentinel] 第二轮响应: task={task_name} model={model_name or 'task-default'} "
                f"msg_id={audit.get('msg_id', '')} message_hash={audit.get('message_hash', '')} "
                f"first_labels={list(audit.get('first_labels') or ())} "
                f"prompt_chars={len(prompt)} context={len(context)} source={audit.get('model_source')} "
                f"usage={audit.get('usage')} raw={str(raw)[:2000]}"
            )
        audit["raw"] = str(raw)[:2000]
        verdict = self._parse_judge_result(raw)
        audit["ok"] = bool(getattr(verdict, "ok", False))
        audit["error"] = "" if audit["ok"] else "invalid_or_empty_verdict"
        self._write_sentinel_audit(audit)
        if not getattr(verdict, "ok", False):
            raise SecondRoundUnavailable(f"第二轮无有效判决: {str(raw)[:200]}")
        return verdict

    async def _second_round_review(
        self,
        group_id: int,
        user_id: int,
        text: str,
        original_ts: float,
        msg_id: str,
        stream_id: str,
        severity: int,
        first_reason: str,
        first_labels: tuple[str, ...] | None = None,
    ) -> bool:
        """静默复核任务：锁覆盖等待 → 抓取 → 第二轮 → 处置。"""
        key = (int(group_id), int(user_id))
        conf = getattr(self.config, "planner2", None)
        review_second = getattr(self.config, "review_second", None)
        message_hash = self._message_hash(text)
        labels = list(first_labels or ())
        if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
            self.ctx.logger.debug(
                f"[Planner2-Sentinel] 复核开始: group={group_id} user={user_id} msg_id={msg_id} "
                f"message_hash={message_hash} severity={severity} first={first_reason} "
                f"first_labels={labels} original_ts={original_ts}"
            )
        try:
            async with self._get_user_lock(group_id, user_id):
                if review_second is not None:
                    wait = float(getattr(review_second, "wait_seconds", 5.0) or 0.0)
                    limit = int(getattr(review_second, "context_messages", 3) or 3)
                    timeout = float(getattr(review_second, "hard_timeout", 60.0) or 60.0)
                else:
                    wait = float(getattr(conf, "second_round_wait_seconds", 5.0) or 0.0)
                    limit = int(getattr(conf, "second_round_context_messages", 3) or 3)
                    timeout = float(getattr(conf, "second_round_hard_timeout", 60.0) or 60.0)
                await asyncio.sleep(max(0.0, wait))
                context = self._buffer_context(group_id, user_id, original_ts, limit)
                audit = {
                    "msg_id": msg_id,
                    "message_hash": message_hash,
                    "first_labels": tuple(labels),
                    "prompt_chars": 0,
                    "context_count": len(context),
                }
                try:
                    is_violation, vtype, reason = await asyncio.wait_for(
                        self._judge_second_round(text, context, audit), timeout=timeout
                    )
                except SecondRoundUnavailable as e:
                    self._second_round_failures = getattr(self, "_second_round_failures", 0) + 1
                    if not audit.get("audit_written"):
                        audit["ok"] = False
                        audit["error"] = "second_round_unavailable"
                        self._write_sentinel_audit(audit)
                    if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
                        self.ctx.logger.error(
                            f"[Planner2-Sentinel] 第二轮不可用，保留首轮结论但不自动处罚: "
                            f"group={group_id} user={user_id} msg_id={msg_id} message_hash={message_hash} "
                            f"failures={self._second_round_failures}: {e}"
                        )
                    return False
                except asyncio.TimeoutError:
                    self._second_round_failures = getattr(self, "_second_round_failures", 0) + 1
                    if not audit.get("audit_written"):
                        audit["ok"] = False
                        audit["error"] = "second_round_timeout"
                        self._write_sentinel_audit(audit)
                    if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
                        self.ctx.logger.error(
                            f"[Planner2-Sentinel] 第二轮超时，保留首轮结论但不自动处罚: "
                            f"group={group_id} user={user_id} msg_id={msg_id} message_hash={message_hash} "
                            f"failures={self._second_round_failures}"
                        )
                    return False
                if not is_violation:
                    if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
                        self.ctx.logger.info(
                            f"[Planner2-Sentinel] 第二轮改判放行: group={group_id} user={user_id} "
                            f"first={first_reason} context={len(context)}条"
                        )
                    return False
                self._disposing.add(key)
                return await self._execute_sentinel_action(
                    group_id,
                    user_id,
                    vtype,
                    reason,
                    stream_id=stream_id,
                    msg_id=msg_id,
                    severity=severity,
                    lock_held=True,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            audit = locals().get("audit")
            if isinstance(audit, dict) and not audit.get("audit_written"):
                audit["ok"] = False
                audit["error"] = "review_exception"
                self._write_sentinel_audit(audit)
            if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
                self.ctx.logger.error("[Planner2-Sentinel] 第二轮复核异常", exc_info=True)
            return False
        finally:
            current_task = asyncio.current_task()
            is_current = self._review_tasks.get(key) is current_task
            # 若人工失败后已恢复新复核，旧任务的 finally 不得清理新任务状态。
            if is_current or key not in self._review_tasks:
                self._evaluating.discard(key)
                self._review_contexts.pop(key, None)
                self._disposing.discard(key)
                if is_current:
                    self._review_tasks.pop(key, None)

    def __init__(self) -> None:
        super().__init__()
        self._ensure_sentinel_initialized()

    @staticmethod
    def _extract_message_text(message: dict) -> str:
        """安全提取消息中的纯文本内容"""
        if not isinstance(message, dict):
            return ""
        text = str(message.get("processed_plain_text") or message.get("plain_text") or "")
        if text:
            return text
        raw_msg = message.get("raw_message")
        if isinstance(raw_msg, list):
            texts = []
            for seg in raw_msg:
                if isinstance(seg, dict) and seg.get("type") == "text":
                    data = seg.get("data", {})
                    if isinstance(data, dict):
                        texts.append(str(data.get("text", "") or ""))
            if texts:
                return "".join(texts)
        mi = message.get("message_info", {})
        if isinstance(mi, dict):
            for k in ("processed_plain_text", "plain_text", "content", "text"):
                val = mi.get(k)
                if val:
                    return str(val)
        return ""

    @staticmethod
    def _message_media_key(message: dict) -> str:
        """媒体消息的稳定比对键：优先用组件二进制哈希，避免不同图片共用同一占位文本。"""
        if not isinstance(message, dict):
            return ""
        raw_msg = message.get("raw_message")
        if not isinstance(raw_msg, list):
            return ""
        parts: list[str] = []
        for seg in raw_msg:
            if not isinstance(seg, dict):
                continue
            seg_type = seg.get("type")
            if seg_type not in ("image", "emoji", "voice"):
                continue
            seg_hash = seg.get("hash")
            if seg_hash:
                parts.append(f"{seg_type}:{seg_hash}")
        return "|".join(parts)

    @staticmethod
    def _parse_judge_result(raw_text: str) -> tuple[bool, str, str]:
        """严格解析裁判 JSON；空响应/非布尔 violation/非法 JSON 均标记 ok=False。"""
        if not raw_text or not str(raw_text).strip():
            return JudgeVerdict(False, "none", "", ok=False)
        cleaned = str(raw_text).strip()
        if cleaned.startswith("```"):
            cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.I)
            cleaned = re.sub(r"\s*```$", "", cleaned, flags=re.I).strip()
        start = cleaned.find("{")
        if start < 0:
            return JudgeVerdict(False, "none", "", ok=False)
        try:
            data, _end = json.JSONDecoder().raw_decode(cleaned[start:])
            if not isinstance(data, dict) or "violation" not in data:
                return JudgeVerdict(False, "none", "", ok=False)
            violation = data.get("violation")
            if not isinstance(violation, bool):
                return JudgeVerdict(False, "none", "", ok=False)
            vtype = str(data.get("type", "none")).strip().lower()
            reason = str(data.get("reason", "发言违规")).strip()
            if not violation:
                # 合规结果必须没有冲突的违规类型；缺省 type/none 视为合法。
                if vtype not in ("", "none"):
                    return JudgeVerdict(False, "none", "", ok=False)
                return JudgeVerdict(False, "none", "", ok=True)
            if vtype not in ("abuse", "politics"):
                return JudgeVerdict(False, "none", "", ok=False)
            return JudgeVerdict(True, vtype, reason or "发言违规", ok=True)
        except (ValueError, TypeError, json.JSONDecodeError):
            return JudgeVerdict(False, "none", "", ok=False)

    async def _call_service_fallback(
        self, prompt: str, audit: Optional[dict[str, Any]] = None
    ) -> str:
        """服务内兜底：复用 LLMServiceClient，不再直连失效的 new-api/硬编码模型。"""
        audit = audit if audit is not None else {}
        conf = getattr(self.config, "planner2", None)
        task_name = str(getattr(conf, "second_round_task", "replyer") or "replyer")
        model_name = str(getattr(conf, "fallback_model_name", "") or "").strip()
        audit.update(
            {
                "model_source": "service_fallback",
                "model_name": model_name or task_name,
                "usage": {"prompt_tokens": None, "completion_tokens": None, "reasoning_tokens": None, "total_tokens": None},
            }
        )
        try:
            from src.services.llm_service import LLMServiceClient
            from src.common.data_models.llm_service_data_models import LLMGenerationOptions
            client = LLMServiceClient(task_name=task_name, request_type="sentinel.fallback")
            option_kwargs = {
                "temperature": 0.1,
                "max_tokens": int(getattr(conf, "second_round_max_tokens", 1024) or 1024),
            }
            if model_name:
                option_kwargs["model_name"] = model_name
            result = await client.generate_response(
                prompt, options=LLMGenerationOptions(**option_kwargs)
            )
            audit["usage"] = self._extract_usage(result)
            actual_model = getattr(result, "model_name", None) or (result.get("model_name") if isinstance(result, dict) else None)
            if actual_model:
                audit["model_name"] = str(actual_model)
            raw = result.response if hasattr(result, "response") else str(result)
            if not str(raw or "").strip():
                raise RuntimeError("兜底模型返回空响应")
            return str(raw)
        except Exception as e:
            audit["usage"] = {"prompt_tokens": None, "completion_tokens": None, "reasoning_tokens": None, "total_tokens": None}
            if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
                self.ctx.logger.error(
                    f"[Planner2-Sentinel] 服务内兜底调用失败: task={task_name} "
                    f"model={model_name or 'task-default'}: {e}"
                )
            return ""

    @staticmethod
    def _normalize_vector(vec: Any) -> list[float]:
        """校验并将向量归一化为单位 L2 向量，供余弦点积使用。"""
        if not isinstance(vec, (list, tuple)) or not vec:
            raise RuntimeError("embedding 向量为空或格式无效")
        vals = [float(x) for x in vec]
        norm = math.sqrt(sum(x * x for x in vals))
        if norm <= 1e-12:
            raise RuntimeError("embedding 零向量")
        return [x / norm for x in vals]

    @staticmethod
    def _cosine_dot(a: list[float], b: list[float]) -> float:
        """计算单位向量点积（余弦相似度）。"""
        if len(a) != len(b):
            raise RuntimeError(f"向量维度不一致: {len(a)} != {len(b)}")
        return sum(x * y for x, y in zip(a, b))

    @staticmethod
    def _build_embeddings_url(base_url: str) -> str:
        """规范化 OpenAI 兼容 Embeddings 接口地址。"""
        base = base_url.rstrip("/")
        if base.endswith("/embeddings"):
            return base
        if base.endswith("/v1"):
            return f"{base}/embeddings"
        return f"{base}/v1/embeddings"

    @staticmethod
    def _resolve_local_guard_mode(conf: Any) -> str:
        """解析第一轮语义模式: embedding 或 moderate。"""
        mode = str(getattr(conf, "mode", "auto") or "auto").strip().lower()
        if mode in ("embedding", "moderate"):
            return mode
        base_url = str(getattr(conf, "base_url", "") or "").strip().lower()
        api_key = str(getattr(conf, "api_key", "") or "").strip()
        if base_url.endswith("/v1") or base_url.endswith("/embeddings") or bool(api_key):
            return "embedding"
        return "moderate"

    def _get_embed_anchor_lock(self) -> asyncio.Lock:
        """按当前事件循环惰性获取锚点缓存初始化锁。"""
        lock = getattr(self, "_embed_anchor_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._embed_anchor_lock = lock
        return lock

    async def _fetch_embeddings(self, texts: list[str], conf: Any) -> list[list[float]]:
        """调用 OpenAI 兼容 /v1/embeddings（每次最多 64 条、单条截断 4096 字符）。"""
        import aiohttp

        base_url = str(getattr(conf, "base_url", "") or "").strip()
        if not base_url:
            raise RuntimeError("local_guard.base_url 未配置")
        endpoint = self._build_embeddings_url(base_url)
        model = str(getattr(conf, "model", "bge-small-zh-v1.5") or "bge-small-zh-v1.5").strip()
        api_key = str(getattr(conf, "api_key", "") or "").strip()
        timeout = float(getattr(conf, "timeout_seconds", 5.0) or 5.0)
        ignore_proxy = bool(getattr(conf, "ignore_proxy", True))

        cleaned = [str(t or "").strip()[:4096] for t in texts]
        if not cleaned or any(not t for t in cleaned):
            raise RuntimeError("embedding 输入文本为空")

        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        vectors: list[list[float]] = []
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=timeout),
            trust_env=not ignore_proxy,
        ) as session:
            for start in range(0, len(cleaned), 64):
                chunk = cleaned[start:start + 64]
                payload = {
                    "model": model,
                    "input": chunk,
                    "encoding_format": "float",
                }
                async with session.post(endpoint, json=payload, headers=headers) as resp:
                    if resp.status != 200:
                        body = (await resp.text())[:300]
                        raise RuntimeError(f"HTTP {resp.status}: {body}")
                    data = await resp.json()
                    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
                        raise RuntimeError("embedding 响应缺少 data 数组")
                    items = sorted(
                        enumerate(data["data"]),
                        key=lambda pair: int(pair[1].get("index", pair[0])) if isinstance(pair[1], dict) else pair[0],
                    )
                    if len(items) != len(chunk):
                        raise RuntimeError(f"embedding 返回条数不匹配: {len(items)} != {len(chunk)}")
                    for _, item in items:
                        if not isinstance(item, dict):
                            raise RuntimeError("embedding 条目非 JSON 对象")
                        vectors.append(self._normalize_vector(item.get("embedding")))
        return vectors

    async def _ensure_anchor_embeddings(self, conf: Any) -> list[tuple[str, list[float]]]:
        """缓存锚点句向量，避免每条群消息重复计算锚点。"""
        anchors_cfg = getattr(conf, "embedding_anchors", None)
        pairs: list[tuple[str, str]] = []
        if isinstance(anchors_cfg, dict):
            for label, phrases in anchors_cfg.items():
                lbl = str(label or "").strip()
                if not lbl or not isinstance(phrases, (list, tuple)):
                    continue
                for phrase in phrases:
                    txt = str(phrase or "").strip()[:4096]
                    if txt:
                        pairs.append((lbl, txt))
        if not pairs:
            raise RuntimeError("embedding_anchors 未配置任何有效锚点")

        endpoint = self._build_embeddings_url(str(getattr(conf, "base_url", "") or "").strip())
        model = str(getattr(conf, "model", "bge-small-zh-v1.5") or "bge-small-zh-v1.5").strip()
        cache_key = (endpoint, model, tuple(pairs))

        self._ensure_sentinel_initialized()
        cached = self._embed_anchor_cache.get(cache_key)
        if cached is not None:
            return cached

        async with self._get_embed_anchor_lock():
            cached = self._embed_anchor_cache.get(cache_key)
            if cached is not None:
                return cached
            vecs = await self._fetch_embeddings([text for _, text in pairs], conf)
            result = [(lbl, vec) for (lbl, _), vec in zip(pairs, vecs)]
            self._embed_anchor_cache.clear()
            self._embed_anchor_cache[cache_key] = result
            if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
                self.ctx.logger.info(
                    f"[Planner2-Sentinel] Embedding 锚点向量缓存就绪: model={model} count={len(result)}"
                )
            return result

    async def _judge_embedding_guard(self, text: str, conf: Any) -> dict:
        """使用 /v1/embeddings 在机器人侧计算余弦相似度并按阈值分流二轮复核。"""
        anchors = await self._ensure_anchor_embeddings(conf)
        query_vecs = await self._fetch_embeddings([text], conf)
        query_vec = query_vecs[0]

        best_score = -1.0
        best_label = "abuse"
        for lbl, anchor_vec in anchors:
            score = self._cosine_dot(query_vec, anchor_vec)
            if score > best_score:
                best_score = score
                best_label = lbl

        sim_thresh = float(getattr(conf, "similarity_threshold", 0.68) or 0.68)
        direct_thresh = float(getattr(conf, "direct_punish_threshold", 0.0) or 0.0)
        sim_tag = f"sim:{best_score:.3f}"
        if direct_thresh > 0 and best_score >= direct_thresh:
            return {
                "violation": True,
                "severity": 2,
                "labels": [best_label, sim_tag],
                "reason": f"语义相似度={best_score:.3f}>={direct_thresh:.2f}({best_label})",
            }
        if best_score >= sim_thresh:
            return {
                "violation": False,
                "severity": 0,
                "labels": [best_label, sim_tag],
                "reason": f"语义相似度={best_score:.3f}>={sim_thresh:.2f}({best_label})",
            }
        if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
            self.ctx.logger.debug(
                f"[Planner2-Sentinel] Embedding 放行: score={best_score:.3f} < {sim_thresh:.2f} ({best_label})"
            )
        return {"violation": False, "severity": 0, "labels": []}

    async def _judge_moderate_guard(self, text: str, conf: Any) -> dict:
        """调用旧版 toxicity-guard /moderate 分类接口。"""
        import aiohttp

        base_url = (getattr(conf, "base_url", "") or "").rstrip("/")
        timeout = float(getattr(conf, "timeout_seconds", 3.0) or 3.0)
        ignore_proxy = bool(getattr(conf, "ignore_proxy", True))
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=timeout),
            trust_env=not ignore_proxy,
        ) as session:
            async with session.post(f"{base_url}/moderate", json={"text": text}) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"HTTP {resp.status}")
                data = await resp.json()
                if not isinstance(data, dict):
                    raise RuntimeError("响应不是 JSON 对象")
                return data

    async def _judge_local_guard(self, text: str) -> Optional[dict]:
        """调用语义模型（Embedding 余弦相似度 或 /moderate 分类）做第一次裁决。

        返回 None 表示语义服务不可用（未启用 / 连接失败 / 超时），由调用方决定是否回落 LLM。
        """
        conf = getattr(self.config, "local_guard", None)
        if not conf or not getattr(conf, "enabled", False):
            return None
        base_url = (getattr(conf, "base_url", "") or "").rstrip("/")
        if not base_url:
            return None
        mode = self._resolve_local_guard_mode(conf)
        try:
            if mode == "embedding":
                return await self._judge_embedding_guard(text, conf)
            return await self._judge_moderate_guard(text, conf)
        except Exception as e:
            if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
                self.ctx.logger.error(f"[Planner2-Sentinel] 语义审核({mode})不可用，将执行降级审查: {e}")
            return None

    async def _judge_message_safety(self, text: str) -> tuple[bool, str, str]:
        """兼容旧调用：返回 (violation, vtype, reason)，丢弃 severity。"""
        violation, vtype, reason, _severity = await self._judge_first_round(text)
        return violation, vtype, reason

    # ================= 第一轮/降级审议：LLM + Jev 双后端 =================

    def _review_section_config(self, section_name: str):
        return getattr(self.config, section_name, None)

    def _review_backend_type(self, section_name: str) -> str:
        conf = self._review_section_config(section_name)
        backend = str(getattr(conf, "backend_type", "llm") or "llm").strip().lower()
        return backend if backend in ("llm", "jev", "local") else "llm"

    def _jev_config(self):
        return getattr(self.config, "jev", None)

    def _section_jev_value(self, section_name: str, field: str, default: Any = None) -> Any:
        """读取当前审议节自己的 Jev 参数；空值回退到旧版共享 jev 配置。"""
        conf = self._review_section_config(section_name)
        raw = getattr(conf, f"jev_{field}", None)
        if isinstance(raw, str):
            raw = raw.strip()
        if raw is not None and raw != "":
            return raw
        jev = self._jev_config()
        fallback = getattr(jev, field, None)
        if isinstance(fallback, str):
            fallback = fallback.strip()
        if fallback is not None and fallback != "":
            return fallback
        return default

    def _review_model_configured(self, section_name: str) -> bool:
        """本轮是否具备可执行条件。LLM 默认模型/任务模型均可，Jev 必须有连接地址和模型。"""
        conf = self._review_section_config(section_name)
        if conf is None:
            return False
        backend = self._review_backend_type(section_name)
        if backend == "jev":
            base_url = str(self._section_jev_value(section_name, "base_url", "") or "").strip()
            model = str(self._section_jev_value(section_name, "model", "") or "").strip()
            return bool(base_url and model)
        if backend == "local":
            model = str(getattr(conf, "local_model", "") or "").strip()
            return bool(model and self._review_prompt_template(section_name).strip())
        # LLM：model_name 为空或 __default__ 时使用 planner2 任务默认模型；
        # 真正阻止调用的是空提示词，而不是空模型名。
        return bool(self._review_prompt_template(section_name).strip())

    def _review_prompt_template(self, section_name: str) -> str:
        conf = self._review_section_config(section_name)
        template = str(getattr(conf, "prompt", "") or "").strip()
        if not template and section_name == "review_first_fallback":
            first = self._review_section_config("review_first")
            template = str(getattr(first, "prompt", "") or "").strip()
        return template

    def _review_temperature(self, section_name: str, default: float) -> float:
        conf = self._review_section_config(section_name)
        try:
            value = float(getattr(conf, "temperature", default) or default)
        except (TypeError, ValueError):
            value = default
        return max(0.0, min(2.0, value))

    def _review_max_tokens(self, section_name: str, default: int) -> int:
        conf = self._review_section_config(section_name)
        try:
            value = int(getattr(conf, "max_tokens", default) or default)
        except (TypeError, ValueError):
            value = default
        return max(1, min(8192, value))

    def _review_timeout(self, section_name: str, default: float) -> float:
        conf = self._review_section_config(section_name)
        try:
            value = float(getattr(conf, "timeout_seconds", default) or default)
        except (TypeError, ValueError):
            value = default
        return max(1.0, min(300.0, value))

    def _render_review_prompt(self, template: str, text: str, context: str = "") -> str:
        template = str(template or "")
        if "{text}" in template or "{context}" in template:
            return template.replace("{text}", text).replace("{context}", context)
        result = f"{template}\n{text}"
        if context:
            result += f"\n\n等待期间同一用户的后续消息：\n{context}"
        return result

    async def _call_review_llm(
        self,
        section_name: str,
        prompt: str,
        *,
        max_tokens: int,
        timeout_seconds: float,
    ) -> tuple[bool, str]:
        conf = self._review_section_config(section_name)
        planner2 = getattr(self.config, "planner2", None)
        task_name = str(getattr(planner2, "model_task_name", "replyer") or "replyer")
        request_type = str(getattr(planner2, "model_request_type", "sentinel.review") or "sentinel.review")
        raw_model = str(getattr(conf, "model_name", "") or "").strip()
        model_name = "" if raw_model in ("", "__default__") else raw_model
        temperature = self._review_temperature(section_name, 0.1)
        max_tokens = self._review_max_tokens(section_name, max_tokens)
        timeout_seconds = self._review_timeout(section_name, timeout_seconds)

        try:
            from src.services.llm_service import LLMServiceClient
            from src.common.data_models.llm_service_data_models import LLMGenerationOptions

            client = LLMServiceClient(task_name=task_name, request_type=request_type)
            option_kwargs = {
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
            if model_name:
                option_kwargs["model_name"] = model_name
            try:
                call = client.generate_response(
                    prompt,
                    options=LLMGenerationOptions(**option_kwargs),
                )
            except TypeError:
                call = client.generate_response(prompt)
            result = await asyncio.wait_for(call, timeout=timeout_seconds)
            raw = result.response if hasattr(result, "response") else str(result)
            if not str(raw or "").strip():
                return False, ""
            return True, str(raw)
        except Exception as e:
            if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
                self.ctx.logger.warning(
                    f"[Planner2-Sentinel] {section_name} LLM 审议不可用"
                    f"（model={model_name or 'task-default'}，{type(e).__name__}）: {e}"
                )
            return False, ""

    async def _call_review_local(
        self,
        section_name: str,
        prompt: str,
        *,
        text: str = "",
        max_tokens: int,
        timeout_seconds: float,
    ) -> tuple[bool, str]:
        conf = self._review_section_config(section_name)
        model_id = str(getattr(conf, "local_model", "") or "").strip()
        base_url = os.environ.get("LOCAL_MODEL_URL", "http://172.18.0.1:8788").rstrip("/")
        payload = {
            "model": model_id,
            "messages": [{"role": "user", "content": prompt}],
            "text": text,
            "temperature": 0.0,
            "max_tokens": max_tokens,
        }
        def _post() -> str:
            req = urllib.request.Request(
                base_url + "/v1/chat/completions",
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return str(data["choices"][0]["message"]["content"] or "").strip()
        try:
            raw = await asyncio.wait_for(asyncio.to_thread(_post), timeout=timeout_seconds)
            if not raw:
                return False, ""
            return True, raw
        except Exception as e:
            if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
                self.ctx.logger.warning(
                    f"[Planner2-Sentinel] {section_name} 本地模型审议不可用"
                    f"（model={model_id or '未选择'}，{type(e).__name__}）: {e}"
                )
            return False, ""

    def _jev_endpoint(self, base_url: str) -> str:
        base = str(base_url or "").strip().rstrip("/")
        if base.endswith("/systemone"):
            return base
        if base.endswith("/v1"):
            return f"{base}/systemone"
        return f"{base}/v1/systemone"

    async def _call_review_jev(
        self,
        section_name: str,
        text: str,
    ) -> tuple[bool, float, str]:
        conf = self._review_section_config(section_name)
        jev = self._jev_config()
        base_url = str(self._section_jev_value(section_name, "base_url", "") or "").strip()
        if not base_url:
            return False, 0.0, "Jev 基础 URL 未配置"

        model = str(self._section_jev_value(section_name, "model", "jev-latest") or "jev-latest").strip()
        instructions = str(getattr(conf, "prompt", "") or "").strip() or str(
            getattr(jev, "instructions", "") or DEFAULT_JEV_INSTRUCTIONS
        ).strip()
        criteria_true = str(getattr(jev, "criteria_true", "") or "").strip()
        criteria_false = str(getattr(jev, "criteria_false", "") or "").strip()
        timeout_seconds = self._review_timeout(
            section_name, float(getattr(jev, "timeout_seconds", 30.0) or 30.0)
        )
        api_key = str(self._section_jev_value(section_name, "api_key", "") or "").strip()

        question: dict[str, object] = {
            "type": "noul",
            "instructions": instructions,
        }
        criteria: dict[str, str] = {}
        if criteria_true:
            criteria["true"] = criteria_true
        if criteria_false:
            criteria["false"] = criteria_false
        if criteria:
            question["criteria"] = criteria
        payload = {
            "model": model,
            "state": text,
            "questions": {"violation": question},
        }
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        try:
            import aiohttp

            endpoint = self._jev_endpoint(base_url)
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    endpoint,
                    json=payload,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=timeout_seconds),
                ) as resp:
                    if resp.status >= 400:
                        body = (await resp.text())[:200]
                        return False, 0.0, f"Jev HTTP {resp.status}: {body}"
                    data = await resp.json()
            if not isinstance(data, dict):
                return False, 0.0, "Jev 响应不是 JSON 对象"
            answer = (data.get("answers") or {}).get("violation") or {}
            if "noul" not in answer:
                return False, 0.0, "Jev 响应缺少 answers.violation.noul"
            probability = float(answer["noul"])
            probability = max(0.0, min(1.0, probability))
            return True, probability, ""
        except Exception as e:
            if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
                self.ctx.logger.warning(
                    f"[Planner2-Sentinel] {section_name} Jev 审议不可用"
                    f"（model={model}，{type(e).__name__}）: {e}"
                )
            return False, 0.0, f"Jev 调用失败: {type(e).__name__}"

    async def _judge_with_review_section(self, section_name: str, text: str) -> JudgeVerdict:
        if not self._review_model_configured(section_name):
            return JudgeVerdict(False, "review", f"{section_name} 未配置", ok=False)
        backend = self._review_backend_type(section_name)
        if backend == "jev":
            ok, probability, detail = await self._call_review_jev(section_name, text)
            if not ok:
                return JudgeVerdict(False, "review", detail, ok=False)
            try:
                threshold = float(self._section_jev_value(section_name, "threshold", 0.7))
            except (TypeError, ValueError):
                threshold = 0.7
            threshold = max(0.0, min(1.0, threshold))
            if probability >= threshold:
                reason = f"Jev p={probability:.3f} >= {threshold:.2f}"
                if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
                    self.ctx.logger.info(f"[Planner2-Sentinel] {section_name} Jev 命中: {reason}")
                return JudgeVerdict(True, "review", reason, ok=True)
            return JudgeVerdict(False, "none", f"Jev p={probability:.3f} < {threshold:.2f}", ok=True)

        prompt = self._render_review_prompt(
            self._review_prompt_template(section_name), text
        )
        if backend == "local":
            # 0.5B 级小模型对“提示词末尾换行”很敏感；本地路径直接拼接正文，避免误判。
            if prompt.endswith("\n" + text):
                prompt = prompt[: -(len(text) + 1)] + text
            ok, raw = await self._call_review_local(
                section_name,
                prompt,
                text=text,
                max_tokens=self._review_max_tokens(section_name, 512),
                timeout_seconds=max(120.0, self._review_timeout(section_name, 60.0)),
            )
            if not ok:
                return JudgeVerdict(False, "review", "", ok=False)
            verdict = self._parse_judge_result(raw)
            if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
                self.ctx.logger.debug(
                    f"[Planner2-Sentinel] {section_name} 本地模型返回 "
                    f"chars={len(raw)} violation={verdict.violation} ok={verdict.ok}"
                )
            return verdict
        ok, raw = await self._call_review_llm(
            section_name,
            prompt,
            max_tokens=self._review_max_tokens(section_name, 512),
            timeout_seconds=self._review_timeout(section_name, 30.0),
        )
        if not ok:
            return JudgeVerdict(False, "review", "", ok=False)
        verdict = self._parse_judge_result(raw)
        if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
            self.ctx.logger.debug(
                f"[Planner2-Sentinel] {section_name} LLM 返回 "
                f"chars={len(raw)} violation={verdict.violation} ok={verdict.ok}"
            )
        return verdict

    async def _judge_first_round(self, text: str) -> tuple[bool, str, str, int]:
        """第一轮本地裁判；返回对象可四元组解包，并携带 force_review 标志。"""
        clean_text = text.strip()
        if not clean_text:
            return FirstRoundVerdict(False, "none", "", 0)

        local = await self._judge_local_guard(clean_text)
        if local is not None:
            violation = local.get("violation")
            invalid_reason = ""
            if not isinstance(violation, bool):
                invalid_reason = "violation 缺失或非 bool"
            try:
                severity = int(local.get("severity", 0) or 0)
                if not 0 <= severity <= 3:
                    invalid_reason = invalid_reason or "severity 超出 0-3"
            except (TypeError, ValueError):
                severity = 0
                invalid_reason = invalid_reason or "severity 非整数"
            raw_labels = local.get("labels")
            if raw_labels is None:
                raw_labels = []
            if not isinstance(raw_labels, (list, tuple)):
                invalid_reason = invalid_reason or "labels 非数组"
                raw_labels = []
            labels = [str(x) for x in raw_labels]
            if invalid_reason:
                self._local_guard_failures = getattr(self, "_local_guard_failures", 0) + 1
                if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
                    self.ctx.logger.error(
                        f"[Planner2-Sentinel] 本地语义裁判结果无效，强制二审: "
                        f"{invalid_reason}; local_failures={self._local_guard_failures}"
                    )
                return FirstRoundVerdict(
                    False, "review", f"本地语义裁判结果无效: {invalid_reason}", 0,
                    force_review=True, labels=tuple(labels),
                )
            if not violation:
                # 模型给出非零严重度/非空标签时不直接吞掉，交给异构二审。
                first_reason = str(local.get("reason") or "")
                return FirstRoundVerdict(
                    False, "none", first_reason, severity,
                    force_review=bool(severity > 0 or labels),
                    labels=tuple(labels),
                )
            conf_lg = getattr(self.config, "local_guard", None)
            threshold = int(getattr(conf_lg, "recall_below_severity", 2) or 0)
            if severity < threshold:
                return FirstRoundVerdict(
                    False, "none", "第一轮低严重度，升级复核", severity,
                    force_review=True, labels=tuple(labels),
                )
            vtype = "politics" if ("identity_attack" in labels or "politics" in labels) else "abuse"
            reason = str(local.get("reason") or ("本地语义审核: " + ("/".join(labels) if labels else f"severity={severity}")))
            if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
                self.ctx.logger.info(
                    f"[Planner2-Sentinel] 本地模型判定违规 sev={severity} labels={labels}"
                )
            return FirstRoundVerdict(True, vtype, reason, severity, labels=tuple(labels))

        conf_lg = getattr(self.config, "local_guard", None)
        if conf_lg is not None and not bool(getattr(conf_lg, "enabled", True)):
            # 临时停用插件侧本地语义：不记故障、不打错误日志，直接走审议回退
            pass
        else:
            # 本地服务异常必须显式告警，不再静默放行。
            self._local_guard_failures = getattr(self, "_local_guard_failures", 0) + 1
            if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
                self.ctx.logger.error(
                    f"[Planner2-Sentinel] 本地语义服务不可用，进入降级审查: "
                    f"local_failures={self._local_guard_failures}"
                )
        if conf_lg is not None and not bool(getattr(conf_lg, "fallback_to_llm", True)):
            return FirstRoundVerdict(False, "review", "本地语义服务不可用", 0, force_review=True)
        review_first = self._review_section_config("review_first")
        review_fallback = self._review_section_config("review_first_fallback")
        if review_first is None and review_fallback is None:
            # 兼容旧配置：没有新审议节时沿用 planner2 的 LLM 兜底。
            verdict = await self._judge_by_llm(clean_text)
            v, t, r = verdict
            if not getattr(verdict, "ok", True):
                return FirstRoundVerdict(False, "review", "本地与LLM降级裁判均不可用", 0, force_review=True)
            self._llm_fallback_judgments = getattr(self, "_llm_fallback_judgments", 0) + 1
            if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
                self.ctx.logger.info(
                    f"[Planner2-Sentinel] LLM降级第一轮有效判决: violation={v} type={t} "
                    f"count={self._llm_fallback_judgments}"
                )
            return FirstRoundVerdict(v, t, r, 0)

        first_verdict = await self._judge_with_review_section("review_first", clean_text)
        if getattr(first_verdict, "ok", False):
            self._llm_fallback_judgments = getattr(self, "_llm_fallback_judgments", 0) + 1
            if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
                self.ctx.logger.info(
                    f"[Planner2-Sentinel] 第一轮审议有效判决: "
                    f"backend={self._review_backend_type('review_first')} "
                    f"violation={first_verdict.violation} type={first_verdict.vtype} "
                    f"count={self._llm_fallback_judgments}"
                )
            return FirstRoundVerdict(
                first_verdict.violation, first_verdict.vtype, first_verdict.reason, 0
            )

        if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
            self.ctx.logger.warning(
                f"[Planner2-Sentinel] 第一轮审议不可用，进入降级审议: {first_verdict.reason}"
            )
        fallback_verdict = await self._judge_with_review_section("review_first_fallback", clean_text)
        if getattr(fallback_verdict, "ok", False):
            self._llm_fallback_judgments = getattr(self, "_llm_fallback_judgments", 0) + 1
            if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
                self.ctx.logger.info(
                    f"[Planner2-Sentinel] 降级审议有效判决: "
                    f"backend={self._review_backend_type('review_first_fallback')} "
                    f"violation={fallback_verdict.violation} type={fallback_verdict.vtype} "
                    f"count={self._llm_fallback_judgments}"
                )
            return FirstRoundVerdict(
                fallback_verdict.violation, fallback_verdict.vtype, fallback_verdict.reason, 0
            )

        if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
            self.ctx.logger.error(
                f"[Planner2-Sentinel] 第一轮与降级审议均不可用，强制二审: "
                f"first={first_verdict.reason}; fallback={fallback_verdict.reason}"
            )
        return FirstRoundVerdict(
            False, "review", "第一轮与降级审议均不可用", 0, force_review=True
        )

    async def _judge_by_llm(self, text: str) -> tuple[bool, str, str]:
        """本地不可用时的 LLM 兜底裁判。"""
        prompt = SENTINEL_JUDGE_PROMPT + text
        conf = getattr(self.config, "planner2", None)
        task_name = getattr(conf, "model_task_name", "replyer")
        request_type = getattr(conf, "model_request_type", "sentinel.judge")
        model_name = str(getattr(conf, "fallback_model_name", "") or "").strip()
        raw_response = ""
        try:
            from src.services.llm_service import LLMServiceClient
            from src.common.data_models.llm_service_data_models import LLMGenerationOptions
            client = LLMServiceClient(task_name=task_name, request_type=request_type)
            option_kwargs = {"temperature": 0.1, "max_tokens": 512}
            if model_name:
                option_kwargs["model_name"] = model_name
            result = await client.generate_response(
                prompt, options=LLMGenerationOptions(**option_kwargs)
            )
            raw_response = result.response if hasattr(result, "response") else str(result)
        except Exception as e:
            if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
                self.ctx.logger.warning(f"[Planner2-Sentinel] LLMServiceClient 调用异常，尝试降级: {e}")
            raw_response = await self._call_service_fallback(prompt)
        return self._parse_judge_result(raw_response)

    def _build_sentinel_announcement(self, user_id: int, reason: str) -> str:
        """客观系统通报 (脱离人设)"""
        return f"@{user_id} 提示：该发言涉及违规（{reason}），已执行禁言。"

    async def _execute_sentinel_action(
        self,
        group_id: int,
        user_id: int,
        vtype: str,
        reason: str,
        stream_id: str = "",
        msg_id: str = "",
        severity: int = 0,
        duration_override: int = 0,
        lock_held: bool = False,
    ) -> bool:
        """执行 Planner2 处置: 禁言 600 秒并发送客观系统通报。若捕获 ERR_NOT_GROUP_ADMIN 则熔断并自愈。"""
        now = time.time()
        mute_key = (group_id, user_id)

        # 处置前复检：等待/第二轮期间可能已被管理员关闭群管或停用插件。
        if not getattr(self.config.plugin, "enabled", False):
            return False
        if hasattr(self, "_is_group_enabled") and not self._is_group_enabled(group_id):
            if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
                self.ctx.logger.info(f"[Planner2-Sentinel] 群管已关闭，取消处置: group={group_id}")
            return False

        # 检查是否受保护
        if hasattr(self, "_is_protected"):
            is_protected, protect_msg = await self._is_protected(group_id, user_id)
            if is_protected:
                if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
                    self.ctx.logger.info(
                        f"[Planner2-Sentinel] 跳过处置(目标受保护): group={group_id} user={user_id}: {protect_msg}"
                    )
                return False

        conf = getattr(self.config, "planner2", None)
        duration = getattr(conf, "mute_duration", 600) if conf else 600
        if duration_override > 0:
            duration = duration_override

        # 按本地模型的严重度覆盖禁言时长（sev2=300s / sev3=600s）
        conf_lg = getattr(self.config, "local_guard", None)
        if severity > 0 and conf_lg is not None:
            mapping = getattr(conf_lg, "mute_by_severity", None) or {}
            if isinstance(mapping, dict) and str(severity) in mapping:
                try:
                    duration = int(mapping[str(severity)])
                except Exception:
                    pass

        lock_cm = _NullAsyncLock() if lock_held else self._get_user_lock(group_id, user_id)
        async with lock_cm:
            # 幂等：锁内二次检查，消除检查与上锁之间的竞态窗口
            _conf_idem = getattr(self.config, "planner2", None)
            _idem = float(getattr(_conf_idem, "idempotency_seconds", 10.0) or 0)
            if _idem > 0 and (time.time() - self._sentinel_last_action.get(mute_key, 0)) < _idem:
                if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
                    self.ctx.logger.info(
                        f"[Planner2-Sentinel] 幂等跳过: group={group_id} user={user_id} 近期已处置"
                    )
                return False
            allowed, duration, safeguard_msg = await self._apply_safeguard(group_id, user_id, int(duration))
            if not allowed:
                if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
                    self.ctx.logger.info(
                        f"[Planner2-Sentinel] 处罚护栏拦截: group={group_id} user={user_id}: {safeguard_msg}"
                    )
                return False

            # 先撤回违规消息（撤回失败不阻断后续禁言处置）
            if msg_id:
                ok_del, data_del = await self._call_api(
                    "adapter.napcat.message.delete_msg",
                    message_id=msg_id,
                )
                if hasattr(self, "_add_log"):
                    self._add_log(
                        group_id, "recall", user_id,
                        f"[Planner2-Sentinel] 撤回消息 {msg_id}", bool(ok_del),
                    )
                if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
                    if ok_del:
                        self.ctx.logger.info(f"[Planner2-Sentinel] 已撤回违规消息 {msg_id}")
                    else:
                        self.ctx.logger.warning(f"[Planner2-Sentinel] 撤回失败 {msg_id}: {data_del}")
            today = self._today_key() if hasattr(self, "_today_key") else ""
            if hasattr(self, "_daily_mute_count") and today:
                self._daily_mute_count.setdefault(group_id, {}).setdefault(today, 0)

            # 调用禁言接口
            ok, data = await self._call_api(
                api_name="adapter.napcat.group.set_group_ban",
                group_id=group_id,
                user_id=user_id,
                duration=duration,
            )

            if not ok:
                err_str = str(data)
                # 只有 ERR_NOT_GROUP_ADMIN 才允许云端复查并降级角色；
                # 其他失败（超时/限流/目标非法）一律保留角色，且不发送任何通报。
                if "ERR_NOT_GROUP_ADMIN" in err_str:
                    cloud_role = await self._verify_bot_role_cloud(group_id)
                    if cloud_role is not None and cloud_role not in ("owner", "admin"):
                        if hasattr(self, "_group_roles"):
                            self._group_roles[group_id] = "member"
                        if hasattr(self, "_role_refresh_time"):
                            self._role_refresh_time[group_id] = now
                        if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
                            self.ctx.logger.error(
                                f"[Planner2-Sentinel] 云端复查确认非管理员，自愈为 member: group={group_id} role={cloud_role}"
                            )
                    elif cloud_role in ("owner", "admin"):
                        if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
                            self.ctx.logger.warning(
                                f"[Planner2-Sentinel] 底层报 ERR_NOT_GROUP_ADMIN，但云端复查仍为 {cloud_role}，保留角色"
                            )
                    else:
                        if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
                            self.ctx.logger.warning(
                                "[Planner2-Sentinel] 底层报 ERR_NOT_GROUP_ADMIN，云端复查失败，保留原角色（避免误降级）"
                            )
                    if hasattr(self, "_add_log"):
                        self._add_log(group_id, "mute", user_id, f"[Planner2-Sentinel] [{vtype}] ERR_NOT_GROUP_ADMIN (cloud={cloud_role})", False)
                    return False

                if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
                    self.ctx.logger.warning(
                        f"[Planner2-Sentinel] 禁言执行未成功（保留角色、不通报）: group={group_id} user={user_id}: {data}"
                    )
                if hasattr(self, "_add_log"):
                    self._add_log(group_id, "mute", user_id, f"[Planner2] [{vtype}] {reason} (执行失败，未通报)", False)
                return False

            # 更新系统记录与审计日志
            self._mark_mute_success(group_id, user_id)
            if hasattr(self, "_mark_tool_executed"):
                self._mark_tool_executed(group_id, "mute")
            try:
                action = "auto_spam" if vtype == "spam" else "auto_sentinel"
                self._ledger.record(
                    group_id, user_id, action, duration, reason, 0
                )
            except Exception:
                pass
            if hasattr(self, "_add_log"):
                self._add_log(group_id, "mute", user_id, f"[Planner2-Sentinel] [{vtype}] {reason}", True)

            if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
                self.ctx.logger.info(
                    f"[Planner2-Sentinel] 违规处置生效: group={group_id} user={user_id} vtype={vtype} dur={duration}s reason={reason}"
                )

            # 发送客观系统通报
            suffix = f" 提示：该发言涉及违规（{reason}），已执行禁言。"
            try:
                if stream_id and hasattr(self, "_send_at_text"):
                    await self._send_at_text(stream_id, prefix="", qq=user_id, suffix=suffix)
                else:
                    await self._call_action_api(
                        api_name="adapter.napcat.group.send_group_msg",
                        group_id=group_id,
                        message=[
                            {"type": "at", "data": {"qq": str(user_id)}},
                            {"type": "text", "data": {"text": suffix}},
                        ],
                    )
            except Exception as e:
                if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
                    self.ctx.logger.warning(f"[Planner2-Sentinel] 通报发送异常: {e}")

            return True

    async def run_sentinel_inspection(
        self,
        group_id: int,
        sender_id: int,
        message: dict,
        kwargs: dict,
    ) -> bool:
        """A/B 并发第一轮：A=确定性复读拦截，B=本地语义模型；B 违规后进入静默复核。"""
        self._ensure_sentinel_initialized()
        if not getattr(self.config.plugin, "enabled", False):
            return False
        if not getattr(getattr(self.config, "auto_moderate", None), "enabled", True):
            return False
        conf = getattr(self.config, "planner2", None)
        if group_id <= 0 or sender_id <= 0:
            return False
        if hasattr(self, "_is_group_enabled") and not self._is_group_enabled(group_id):
            return False

        bot_role = self._get_group_role(group_id) if hasattr(self, "_get_group_role") else getattr(self, "_group_roles", {}).get(group_id)
        if bot_role not in ("owner", "admin"):
            return False

        text = self._extract_message_text(message).strip()
        if not text:
            return False

        # 媒体消息用组件二进制哈希做复读比对键，避免不同图片被压成同一占位文本而误判
        spam_key = self._message_media_key(message) or text

        now = time.time()
        key = (group_id, sender_id)
        self._buffer_append(group_id, sender_id, text, now)

        if key in self._evaluating:
            # 复核期间 A（刷屏）仍无条件执行，B 不再新建复核任务
            spam, spam_reason = self._detect_deterministic_spam(group_id, sender_id, spam_key)
            if spam:
                self._cancel_review(group_id, sender_id)
                spam_conf = getattr(self.config, "spam_guard", None)
                spam_duration = int(getattr(spam_conf, "mute_seconds", 600) or 600)
                return await self._execute_sentinel_action(
                    group_id, sender_id, "spam", spam_reason,
                    stream_id=str(kwargs.get("stream_id", "") or message.get("session_id", "") or ""),
                    msg_id=str(message.get("message_id", "")),
                    severity=0, duration_override=spam_duration,
                )
            return False
        return await self._inspect_message(
            group_id, sender_id, text, message, kwargs, conf, now, key
        )

    async def _inspect_message(
        self, group_id, sender_id, text, message, kwargs, conf, now, key
    ) -> bool:
        spam_key = self._message_media_key(message) or text
        if hasattr(self, "_is_protected"):
            is_protected, _ = await self._is_protected(group_id, sender_id)
            if is_protected:
                return False

        cooldown = getattr(conf, "cooldown_seconds", 30.0) if conf else 30.0
        if (now - self._sentinel_last_action.get(key, 0)) < cooldown:
            return False

        # 并发：语义第一轮先发起，A（刷屏）同时同步执行
        judge_task = asyncio.create_task(self._judge_first_round(text))
        spam, spam_reason = self._detect_deterministic_spam(group_id, sender_id, spam_key)
        if spam:
            judge_task.cancel()
            self._cancel_review(group_id, sender_id)
            spam_conf = getattr(self.config, "spam_guard", None)
            spam_duration = int(getattr(spam_conf, "mute_seconds", 600) or 600)
            msg_id = str(message.get("message_id", ""))
            stream_id = str(kwargs.get("stream_id", "") or message.get("session_id", "") or "")
            return await self._execute_sentinel_action(
                group_id, sender_id, "spam", spam_reason,
                stream_id=stream_id, msg_id=msg_id, severity=0,
                duration_override=spam_duration,
            )

        if not conf or not getattr(conf, "enabled", False):
            judge_task.cancel()
            return False

        try:
            verdict = await judge_task
            is_violation, vtype, reason, severity = verdict
            force_review = bool(getattr(verdict, "force_review", False))
        except Exception as e:
            # 第一轮异常不再静默放行，交给第二轮做最后审查。
            is_violation, vtype, reason, severity = False, "review", "第一轮裁判异常", 0
            force_review = True
            if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
                self.ctx.logger.error(f"[Planner2-Sentinel] 第一轮裁判异常，升级复核: {e}")

        if not is_violation:
            sample_rate = float(getattr(conf, "second_round_sample_rate", 0.0) or 0.0)
            sample_rate = min(1.0, max(0.0, sample_rate))
            if sample_rate > 0 and random.random() < sample_rate:
                force_review = True
                reason = f"放行消息抽样复核({sample_rate:.3f})"
            if getattr(conf, "first_message_review", False):
                # run_sentinel_inspection 已把当前消息入缓冲；len==1 表示插件首见。
                if len(self._message_buffer.get(key, ())) <= 1:
                    force_review = True
                    reason = "插件首见成员发言复核"
            if not force_review:
                return False

        # 第一轮违规或强制复核：保存完整参数，复核任务持锁，并 abort 原消息。
        msg_id = str(message.get("message_id", ""))
        stream_id = str(kwargs.get("stream_id", "") or message.get("session_id", "") or "")
        first_labels = tuple(getattr(verdict, "labels", ()) or ())
        context = (group_id, sender_id, text, now, msg_id, stream_id, severity, reason, first_labels)
        self._start_second_round_review(context)
        if hasattr(self, "ctx") and hasattr(self.ctx, "logger"):
            self.ctx.logger.info(
                f"[Planner2-Sentinel] 进入静默复核: group={group_id} user={sender_id} "
                f"sev={severity} violation={is_violation} reason={reason}"
            )
        return True
