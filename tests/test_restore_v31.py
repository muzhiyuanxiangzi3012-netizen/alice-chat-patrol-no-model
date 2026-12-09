"""v3.1.0 回归：确定性复读拦截在 planner2 关闭时仍然生效，且窗口重置真实清空。"""
from __future__ import annotations

import asyncio
import collections
import os
import sys
import types
import unittest
from unittest.mock import AsyncMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sentinel import SentinelMixin  # noqa: E402


class SpamConf:
    enabled = True
    repeat_limit = 4
    repeat_window_seconds = 60
    mute_seconds = 600


class LocalGuard:
    enabled = False
    fallback_to_llm = False
    recall_below_severity = 2


class FakeSentinel(SentinelMixin):
    def __init__(self, planner2_enabled: bool = False) -> None:
        self.config = types.SimpleNamespace(
            plugin=types.SimpleNamespace(enabled=True),
            planner2=types.SimpleNamespace(
                enabled=planner2_enabled, cooldown_seconds=0.0, mute_duration=600
            ),
            spam_guard=SpamConf(),
            local_guard=LocalGuard(),
        )
        self._sentinel_windows = collections.defaultdict(list)
        self._spam_windows = collections.defaultdict(collections.deque)
        self._sentinel_last_action = {}
        self._group_roles = {1: "admin"}
        self.ctx = types.SimpleNamespace(logger=types.SimpleNamespace(
            info=lambda *a, **k: None, warning=lambda *a, **k: None, error=lambda *a, **k: None))
        self._judge_message_safety = AsyncMock(return_value=(False, "none", ""))
        self._execute_sentinel_action = AsyncMock(return_value=True)
        self._is_protected = AsyncMock(return_value=(False, ""))

    def _get_group_role(self, gid):
        return "admin"

    def _is_group_enabled(self, gid):
        return True


class SentinelRestoreTests(unittest.IsolatedAsyncioTestCase):
    async def _feed(self, s: FakeSentinel, texts):
        results = []
        for i, text in enumerate(texts):
            results.append(
                await s.run_sentinel_inspection(
                    1, 2, {"processed_plain_text": text, "message_id": str(i)}, {}
                )
            )
        return results

    async def test_spam_triggers_with_planner2_disabled(self):
        s = FakeSentinel(planner2_enabled=False)
        results = await self._feed(s, ["same"] * 4)
        self.assertTrue(any(results), results)
        s._execute_sentinel_action.assert_awaited()
        args = s._execute_sentinel_action.await_args
        self.assertEqual(args.args[2], "spam")  # vtype
        self.assertFalse(s._review_tasks)  # 未进入第二轮复核

    async def test_spam_triggers_with_planner2_enabled(self):
        s = FakeSentinel(planner2_enabled=True)
        await self._feed(s, ["same"] * 4)
        s._execute_sentinel_action.assert_awaited()
        # 前 3 条未达阈值，会正常进入语义裁判；第 4 条被确定性规则拦截

    async def test_unique_short_messages_not_spam(self):
        """5 秒/30 秒条数阈值已取消：短时间连发不同内容不应因密度被判刷屏。"""
        s = FakeSentinel(planner2_enabled=False)
        results = await self._feed(s, [f"不同内容-{i}" for i in range(6)])
        self.assertFalse(any(results), results)
        s._execute_sentinel_action.assert_not_called()

    async def test_long_text_density_exempt(self):
        s = FakeSentinel(planner2_enabled=False)
        texts = [f"{i}-" + "长" * 250 for i in range(6)]
        results = await self._feed(s, texts)
        self.assertFalse(any(results), results)
        s._execute_sentinel_action.assert_not_called()

    async def test_reset_user_window_clears_real_state(self):
        s = FakeSentinel()
        s._sentinel_windows[(1, 2)] = [1, 2, 3]
        s._spam_windows[(1, 2)].append((0.0, "x"))
        s._sentinel_last_action[(1, 2)] = 123.0
        s.reset_user_window(1, 2)
        self.assertNotIn((1, 2), s._sentinel_windows)
        self.assertNotIn((1, 2), s._spam_windows)
        self.assertNotIn((1, 2), s._sentinel_last_action)


if __name__ == "__main__":
    unittest.main()
