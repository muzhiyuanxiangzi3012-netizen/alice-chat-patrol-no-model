"""v3.2 回归：A/B 并发第一轮、锁前置、第二轮改判、失败分类与幂等。"""
from __future__ import annotations

import asyncio
import collections
import os
import sys
import time
import types
import unittest
from unittest.mock import AsyncMock, MagicMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sentinel import SentinelMixin  # noqa: E402


class P2:
    enabled = True
    cooldown_seconds = 0.0
    second_round_task = "replyer"
    second_round_wait_seconds = 0.0
    second_round_context_messages = 3
    second_round_max_tokens = 256
    idempotency_seconds = 10.0
    mute_duration = 600


class Spam:
    enabled = True
    repeat_limit = 4
    repeat_window_seconds = 60
    mute_seconds = 600


class LG:
    enabled = True
    fallback_to_llm = False
    recall_below_severity = 2


class FakeSentinel(SentinelMixin):
    def __init__(self):
        self.config = types.SimpleNamespace(
            plugin=types.SimpleNamespace(enabled=True),
            planner2=P2(),
            spam_guard=Spam(),
            local_guard=LG(),
        )
        self._ensure_sentinel_initialized()
        self._group_roles = {1: "admin"}
        self._role_refresh_time = {}
        self._sentinel_last_action = {}
        self._daily_mute_count = {}
        self._last_mute_time = {}
        self._bot_self_id = 999
        self.ctx = types.SimpleNamespace(logger=types.SimpleNamespace(
            info=lambda *a, **k: None,
            debug=lambda *a, **k: None,
            warning=lambda *a, **k: None,
            error=lambda *a, **k: None,
        ))
        self._ledger = MagicMock()
        self._ledger.today_violation_count.return_value = 0
        self._judge_first_round = AsyncMock(return_value=(True, "abuse", "第一轮违规", 3))
        self._judge_second_round = AsyncMock(return_value=(True, "abuse", "第二轮违规"))
        self._execute_sentinel_action = AsyncMock(return_value=True)
        self._is_protected = AsyncMock(return_value=(False, ""))
        self._call_api = AsyncMock(return_value=(True, {}))
        self._call_action_api = AsyncMock(return_value=(True, {}))
        self._add_log = MagicMock()
        self._mark_tool_executed = MagicMock()
        self._send_at_text = AsyncMock()
        self._locks = {}

    def _get_user_lock(self, gid, uid):
        key = f"{gid}:{uid}"
        if key not in self._locks:
            self._locks[key] = asyncio.Lock()
        return self._locks[key]

    def _get_group_role(self, gid):
        return self._group_roles.get(gid)

    def _is_group_enabled(self, gid):
        return int(gid) == 1

    async def _apply_safeguard(self, gid, uid, duration):
        return True, int(duration), ""

    def _mark_mute_success(self, gid, uid):
        now = time.time()
        today = self._today_key()
        self._daily_mute_count.setdefault(gid, {}).setdefault(today, 0)
        self._daily_mute_count[gid][today] += 1
        self._last_mute_time[(gid, uid)] = now
        self._sentinel_last_action[(gid, uid)] = now

    def _today_key(self):
        return time.strftime("%Y-%m-%d")

    async def _check_daily_reset(self, gid):
        return None

    async def settle(self):
        for t in list(self._review_tasks.values()):
            try:
                await t
            except asyncio.CancelledError:
                pass


def msg(text="你妈死了", mid="1"):
    return {"processed_plain_text": text, "message_id": mid}


class RestoreV32Tests(unittest.IsolatedAsyncioTestCase):
    async def test_first_round_starts_locked_review_then_disposes(self):
        s = FakeSentinel()
        lock_held = {}

        async def judge2(text, context, audit=None):
            lock = s._get_user_lock(1, 2)
            lock_held["locked"] = lock.locked()
            lock_held["context"] = list(context)
            return True, "abuse", "第二轮违规"

        s._judge_second_round = judge2
        s._buffer_append(1, 2, "后续消息", time.time() + 1)
        r = await s.run_sentinel_inspection(1, 2, msg(), {})
        self.assertTrue(r)
        await s.settle()
        self.assertTrue(lock_held.get("locked"), "第二轮必须在单人锁内执行")
        s._execute_sentinel_action.assert_awaited()
        self.assertFalse(s._evaluating)
        self.assertFalse(s._review_tasks)

    async def test_second_round_release_without_disposal(self):
        s = FakeSentinel()
        s._judge_second_round = AsyncMock(return_value=(False, "none", ""))
        r = await s.run_sentinel_inspection(1, 2, msg(), {})
        self.assertTrue(r)
        await s.settle()
        s._execute_sentinel_action.assert_not_called()
        self.assertFalse(s._evaluating)

    async def test_spam_cancels_pending_review(self):
        s = FakeSentinel()
        s._judge_first_round = AsyncMock(return_value=(False, "none", "", 0))

        async def long_review():
            await asyncio.sleep(5)

        task = asyncio.create_task(long_review())
        s._evaluating.add((1, 2))
        s._review_tasks[(1, 2)] = task

        for i in range(6):
            await s.run_sentinel_inspection(1, 2, msg(text="刷", mid=str(i)), {})
        await asyncio.sleep(0.05)
        self.assertTrue(task.cancelled())
        vtypes = [c.args[2] for c in s._execute_sentinel_action.await_args_list if len(c.args) > 2]
        self.assertIn("spam", vtypes)

    def test_real_group_allowlist_logic(self):
        try:
            from plugin_core import PluginCore
        except ModuleNotFoundError as exc:
            self.skipTest(f"maibot_sdk 不可用，跳过插件核心测试: {exc}")

        class G:
            class AdminState:
                def __init__(self, disabled=False):
                    self.disabled = disabled

                def is_disabled(self, gid):
                    return self.disabled

            config = types.SimpleNamespace(
                auto_moderate=types.SimpleNamespace(enabled_groups=["1105776366"])
            )
            _disabled_groups = set()
            _admin_state = AdminState(False)

        g = G()
        self.assertTrue(PluginCore._is_group_enabled(g, 1105776366))
        self.assertFalse(PluginCore._is_group_enabled(g, 2222222222))
        g._admin_state = G.AdminState(True)
        self.assertFalse(PluginCore._is_group_enabled(g, 1105776366))

    async def test_group_not_enabled_skips(self):
        s = FakeSentinel()
        r = await s.run_sentinel_inspection(2, 2, msg(), {})
        self.assertFalse(r)
        s._judge_first_round.assert_not_called()
        s._execute_sentinel_action.assert_not_called()

    async def test_failure_err_not_admin_cloud_confirms_member_downgrades(self):
        s = FakeSentinel()
        s._execute_sentinel_action = SentinelMixin._execute_sentinel_action.__get__(s, FakeSentinel)
        s._call_api = AsyncMock(return_value=(False, "ERR_NOT_GROUP_ADMIN"))
        s._verify_bot_role_cloud = AsyncMock(return_value="member")
        ok = await s._execute_sentinel_action(1, 2, "abuse", "r")
        self.assertFalse(ok)
        self.assertEqual(s._group_roles[1], "member")
        s._send_at_text.assert_not_called()

    async def test_failure_err_not_admin_cloud_still_admin_keeps_role(self):
        s = FakeSentinel()
        s._execute_sentinel_action = SentinelMixin._execute_sentinel_action.__get__(s, FakeSentinel)
        s._call_api = AsyncMock(return_value=(False, "ERR_NOT_GROUP_ADMIN"))
        s._verify_bot_role_cloud = AsyncMock(return_value="admin")
        ok = await s._execute_sentinel_action(1, 2, "abuse", "r")
        self.assertFalse(ok)
        self.assertEqual(s._group_roles[1], "admin")
        s._send_at_text.assert_not_called()

    async def test_other_failure_keeps_role_and_no_announcement(self):
        s = FakeSentinel()
        s._execute_sentinel_action = SentinelMixin._execute_sentinel_action.__get__(s, FakeSentinel)
        s._call_api = AsyncMock(return_value=(False, "network timeout"))
        ok = await s._execute_sentinel_action(1, 2, "abuse", "r")
        self.assertFalse(ok)
        self.assertEqual(s._group_roles[1], "admin")
        s._send_at_text.assert_not_called()

    async def test_idempotency_skips_recent_disposal(self):
        s = FakeSentinel()
        s._execute_sentinel_action = SentinelMixin._execute_sentinel_action.__get__(s, FakeSentinel)
        s._sentinel_last_action[(1, 2)] = time.time()
        ok = await s._execute_sentinel_action(1, 2, "abuse", "r")
        self.assertFalse(ok)
        s._call_api.assert_not_called()


if __name__ == "__main__":
    unittest.main()
