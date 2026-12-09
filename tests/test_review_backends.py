"""审议双后端配置与 WebUI schema 回归测试。"""
from __future__ import annotations

import asyncio
import types
import unittest
from unittest.mock import AsyncMock

from pydantic import ValidationError

from config_model import GroupAdminConfig
from sentinel import JudgeVerdict, SentinelMixin


class ReviewConfigTests(unittest.TestCase):
    def test_defaults_use_task_model_and_keep_prompt(self):
        cfg = GroupAdminConfig()
        self.assertEqual(cfg.review_first.backend_type, "llm")
        self.assertEqual(cfg.review_first.model_name, "__default__")
        self.assertTrue(cfg.review_first.prompt.strip())
        self.assertEqual(cfg.review_second.model_name, "__default__")
        self.assertTrue(cfg.review_second.prompt.strip())
        self.assertEqual(cfg.review_first.jev_base_url, "https://api.typesafe.ai/v1")
        self.assertEqual(cfg.review_first.jev_model, "jev-latest")
        self.assertEqual(cfg.jev.model, "jev-latest")

    def test_llm_first_rejects_empty_prompt(self):
        with self.assertRaises(ValidationError):
            GroupAdminConfig(review_first={"backend_type": "llm", "prompt": ""})

    def test_jev_first_allows_empty_prompt(self):
        cfg = GroupAdminConfig(
            review_first={"backend_type": "jev", "prompt": "", "jev_model": "jev-latest"},
            review_first_fallback={"backend_type": "jev", "prompt": ""},
        )
        self.assertEqual(cfg.review_first.backend_type, "jev")
        self.assertEqual(cfg.review_first.prompt, "")

    def test_fallback_llm_inherits_first_prompt(self):
        cfg = GroupAdminConfig(
            review_first={"backend_type": "llm", "prompt": "first prompt"},
            review_first_fallback={"backend_type": "llm", "prompt": ""},
        )
        self.assertEqual(cfg.review_first_fallback.prompt, "")

    def test_fallback_llm_rejects_empty_when_first_is_jev(self):
        with self.assertRaises(ValidationError):
            GroupAdminConfig(
                review_first={"backend_type": "jev", "prompt": ""},
                review_first_fallback={"backend_type": "llm", "prompt": ""},
            )


class FirstRoundBackendTests(unittest.IsolatedAsyncioTestCase):
    def make_sentinel(self):
        sentinel = SentinelMixin.__new__(SentinelMixin)
        sentinel.config = types.SimpleNamespace(
            local_guard=types.SimpleNamespace(enabled=True, fallback_to_llm=True),
            review_first=types.SimpleNamespace(
                backend_type="llm", model_name="__default__", prompt="first"
            ),
            review_first_fallback=types.SimpleNamespace(
                backend_type="llm", model_name="__default__", prompt=""
            ),
        )
        sentinel._judge_local_guard = AsyncMock(return_value=None)
        return sentinel

    async def test_first_success_returns_first(self):
        sentinel = self.make_sentinel()
        sentinel._judge_with_review_section = AsyncMock(
            return_value=JudgeVerdict(True, "abuse", "first hit")
        )
        verdict = await sentinel._judge_first_round("bad")
        self.assertTrue(verdict.violation)
        self.assertEqual(verdict.reason, "first hit")

    async def test_first_failure_uses_fallback(self):
        sentinel = self.make_sentinel()

        async def judge(section, text):
            if section == "review_first":
                return JudgeVerdict(False, "review", "first unavailable", ok=False)
            return JudgeVerdict(True, "abuse", "fallback hit")

        sentinel._judge_with_review_section = AsyncMock(side_effect=judge)
        verdict = await sentinel._judge_first_round("bad")
        self.assertTrue(verdict.violation)
        self.assertEqual(verdict.reason, "fallback hit")

    async def test_both_failure_forces_second_round(self):
        sentinel = self.make_sentinel()

        async def judge(section, text):
            return JudgeVerdict(False, "review", f"{section} unavailable", ok=False)

        sentinel._judge_with_review_section = AsyncMock(side_effect=judge)
        verdict = await sentinel._judge_first_round("bad")
        self.assertFalse(verdict.violation)
        self.assertTrue(verdict.force_review)


class JevSectionValueTests(unittest.TestCase):
    def test_section_jev_values_override_global(self):
        sentinel = SentinelMixin.__new__(SentinelMixin)
        sentinel.config = types.SimpleNamespace(
            review_first=types.SimpleNamespace(
                backend_type="jev",
                jev_base_url="https://section.example/v1",
                jev_api_key="section-key",
                jev_model="section-model",
                jev_threshold=0.8,
            ),
            jev=types.SimpleNamespace(
                base_url="https://global.example/v1",
                api_key="global-key",
                model="global-model",
                threshold=0.6,
            ),
        )
        self.assertEqual(
            sentinel._section_jev_value("review_first", "base_url"),
            "https://section.example/v1",
        )
        self.assertEqual(sentinel._section_jev_value("review_first", "api_key"), "section-key")
        self.assertEqual(sentinel._section_jev_value("review_first", "model"), "section-model")
        self.assertEqual(sentinel._section_jev_value("review_first", "threshold"), 0.8)

    def test_empty_section_jev_values_fall_back_to_global(self):
        sentinel = SentinelMixin.__new__(SentinelMixin)
        sentinel.config = types.SimpleNamespace(
            review_first=types.SimpleNamespace(
                backend_type="jev", jev_base_url="", jev_api_key="", jev_model="", jev_threshold=None
            ),
            jev=types.SimpleNamespace(
                base_url="https://global.example/v1",
                api_key="global-key",
                model="global-model",
                threshold=0.6,
            ),
        )
        self.assertEqual(
            sentinel._section_jev_value("review_first", "base_url"),
            "https://global.example/v1",
        )
        self.assertEqual(sentinel._section_jev_value("review_first", "api_key"), "global-key")
        self.assertEqual(sentinel._section_jev_value("review_first", "model"), "global-model")
        self.assertEqual(sentinel._section_jev_value("review_first", "threshold"), 0.6)


class WebUISchemaTests(unittest.TestCase):
    def test_schema_exposes_required_sections(self):
        try:
            from plugin_core import PluginCore
        except ModuleNotFoundError as exc:
            self.skipTest(f"maibot_sdk 不可用: {exc}")
        schema = PluginCore.build_config_schema()
        sections = schema["sections"]
        for name in ("spam_guard", "auto_moderate", "review_first", "review_first_fallback", "review_second"):
            self.assertIn(name, sections)
        self.assertNotIn("jev", sections)
        first = sections["review_first"]["fields"]
        for name in (
            "backend_type", "model_name", "temperature", "max_tokens",
            "jev_base_url", "jev_api_key", "jev_model", "jev_threshold",
            "timeout_seconds", "prompt",
        ):
            self.assertIn(name, first)
        self.assertEqual(first["model_name"]["default"], "__default__")
        self.assertIn("__default__", first["model_name"]["choices"])
        self.assertEqual(first["model_name"]["depends_on"], "backend_type")
        self.assertEqual(first["model_name"]["depends_value"], "llm")
        self.assertEqual(first["jev_base_url"]["depends_on"], "backend_type")
        self.assertEqual(first["jev_base_url"]["depends_value"], "jev")
        self.assertEqual(first["jev_api_key"]["label"], "Jev API Key")
        self.assertEqual(first["jev_model"]["label"], "Jev 模型")
        self.assertEqual(first["backend_type"]["label"], "模型类型")
        self.assertEqual(first["backend_type"]["i18n"]["zh-CN"]["choice:llm"], "MaiBot LLM")


if __name__ == "__main__":
    unittest.main()
