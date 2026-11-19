"""Translation-only Gemini timeout, short transient cooldown, and partial-result retention (mock only)."""
import os
import time
import unittest
from unittest.mock import Mock, patch

from core import translation_service as ts
from core.llm_manager import AllProvidersCoolingDown, MultiLLMManager, _GeminiQuotaGuard


def _manager(providers):
    with patch.dict("os.environ", {"NVIDIA_API_KEY": "x"}):
        m = MultiLLMManager()
    m.providers = list(providers)
    return m


class DefaultsTest(unittest.TestCase):
    def test_defaults(self):
        with patch.dict(os.environ):
            for k in ("TRANSLATION_LLM_WORKERS", "TRANSLATION_LLM_BATCH_SIZE"):
                os.environ.pop(k, None)
            self.assertEqual((ts._llm_workers(), ts._llm_batch_size()), (5, 7))
        with patch.dict(os.environ, {"TRANSLATION_LLM_WORKERS": "2", "TRANSLATION_LLM_BATCH_SIZE": "9"}):
            self.assertEqual((ts._llm_workers(), ts._llm_batch_size()), (2, 9))


class GeminiTimeoutParamTest(unittest.TestCase):
    def test_timeout_reaches_only_fast_calls(self):
        m = _manager(["gemini"])
        m._call_gemini = Mock(return_value='{"a": 1}')
        m.generate_trivia("s", "u", fast=True)
        self.assertEqual(m._call_gemini.call_args.kwargs["request_timeout"], 15.0)
        m._call_gemini.reset_mock()
        m.generate_trivia("s", "u")
        self.assertNotIn("request_timeout", m._call_gemini.call_args.kwargs)

    def test_env_override(self):
        m = _manager(["gemini"])
        m._call_gemini = Mock(return_value='{"a": 1}')
        with patch.dict(os.environ, {"TRANSLATION_GEMINI_TIMEOUT_SECONDS": "12"}):
            m.generate_trivia("s", "u", fast=True)
        self.assertEqual(m._call_gemini.call_args.kwargs["request_timeout"], 12.0)

    def _gemini(self, timeout_side_effect=None):
        m = _manager(["gemini"])
        m.gemini_models = ["gm"]
        m.gemini_quota_guard = _GeminiQuotaGuard(["gm"])
        m.gemini_quota_guard.path = None  # never touch the real ledger
        m.gemini_quota_guard._save = lambda: None
        m.gemini_client = Mock()
        m.gemini_client.models.generate_content.side_effect = timeout_side_effect or [Mock(text="{}", usage_metadata=None)]
        return m

    def test_http_timeout_in_config_only_when_requested(self):
        m = self._gemini([Mock(text="{}", usage_metadata=None)] * 2)
        m._call_gemini("s", "u", request_timeout=15)
        self.assertEqual(m.gemini_client.models.generate_content.call_args.kwargs["config"]["http_options"].timeout, 15000)
        m._call_gemini("s", "u")
        self.assertNotIn("http_options", m.gemini_client.models.generate_content.call_args.kwargs["config"])

    def test_timeout_is_short_transient_cooldown_and_next_provider_answers(self):
        m = _manager(["gemini", "groq"])
        m.gemini_models = ["gm"]
        m.gemini_quota_guard = _GeminiQuotaGuard(["gm"])
        m.gemini_quota_guard._save = lambda: None
        m.gemini_client = Mock()
        m.gemini_client.models.generate_content.side_effect = TimeoutError("read timed out")
        m._call_groq = Mock(return_value='{"ok": 1}')
        res = m.generate_trivia("s", "u", fast=True)
        self.assertEqual(res["_provider"], "groq")
        self.assertNotIn("gemini", m._provider_disabled_reason)
        self.assertLessEqual(m._provider_cooldown_until["gemini"] - time.time(), 6)
        self.assertLessEqual(m.gemini_quota_guard.state["gm"]["cooldown_until"] - time.time(), 6)

    def test_generation_timeout_cooldown_unchanged(self):
        m = _manager(["gemini"])
        m.gemini_models = ["gm"]
        m.gemini_quota_guard = _GeminiQuotaGuard(["gm"])
        m.gemini_quota_guard._save = lambda: None
        m.gemini_client = Mock()
        m.gemini_client.models.generate_content.side_effect = TimeoutError("read timed out")
        with self.assertRaises(AllProvidersCoolingDown):
            m.generate_trivia("s", "u")
        self.assertGreater(m._provider_cooldown_until["gemini"] - time.time(), 20)


class PartialResultTest(unittest.TestCase):
    SRC = {"question": "Q", "options": {"A": "a", "B": "b", "C": "c", "D": "d"}}
    LANGS = ["en"] + [f"l{i:02d}" for i in range(14)]

    def test_finished_batches_survive_failed_sibling_and_are_not_redone(self):
        calls = []

        def fake(source, sl, langs, manager, compact=None):
            calls.append(list(langs))
            if "l07" in langs and not getattr(fake, "healed", False):
                raise AllProvidersCoolingDown(5, "cooling", retryable=True)
            return {l: {"question": l} for l in langs}, "P", []

        cache = {}
        env = {"TRANSLATION_LLM_BATCH_SIZE": "7", "TRANSLATION_LLM_WORKERS": "2"}
        with patch.dict(os.environ, env), patch.object(ts, "_llm_translate_with_cooldown", side_effect=fake):
            with self.assertRaises(AllProvidersCoolingDown):
                ts.translate_localized_content(self.SRC, "en", self.LANGS, llm_manager=Mock(), prefer_azure=False, azure_cache=cache)
            self.assertEqual(set(cache["llm_done"]["result"]), {f"l{i:02d}" for i in range(7)})
            fake.healed = True
            calls.clear()
            result, _ = ts.translate_localized_content(self.SRC, "en", self.LANGS, llm_manager=Mock(), prefer_azure=False, azure_cache=cache)
        self.assertEqual(set(result), set(self.LANGS))
        self.assertEqual(calls, [[f"l{i:02d}" for i in range(7, 14)]])


class ReviewFixesTest(unittest.TestCase):
    SRC = PartialResultTest.SRC
    LANGS = PartialResultTest.LANGS

    def _run(self, fake, cache, env, src=None):
        with patch.dict(os.environ, env), patch.object(ts, "_llm_translate_with_cooldown", side_effect=fake):
            return ts.translate_localized_content(src or self.SRC, "en", self.LANGS, llm_manager=Mock(), prefer_azure=False, azure_cache=cache)

    def test_llm_done_not_reused_for_different_source(self):
        def failing(source, sl, langs, manager, compact=None):
            if "l07" in langs:
                raise AllProvidersCoolingDown(5, "c")
            return {l: {"question": l} for l in langs}, "P", []

        cache, seen = {}, []
        env = {"TRANSLATION_LLM_BATCH_SIZE": "7", "TRANSLATION_LLM_WORKERS": "2"}
        with self.assertRaises(AllProvidersCoolingDown):
            self._run(failing, cache, env)
        self.assertTrue(cache["llm_done"]["result"])

        def ok(source, sl, langs, manager, compact=None):
            seen.extend(langs)
            return {l: {"question": l} for l in langs}, "P", []

        other = {**self.SRC, "question": "Another question"}
        self._run(ok, cache, env, src=other)
        self.assertEqual(len(seen), 14)  # nothing reused from the other question

    def test_sequential_branch_keeps_finished_groups(self):
        def fake(source, sl, langs, manager, compact=None):
            if "l07" in langs:
                raise AllProvidersCoolingDown(5, "c")
            return {l: {"question": l} for l in langs}, "P", []

        cache = {}
        with self.assertRaises(AllProvidersCoolingDown):
            self._run(fake, cache, {"TRANSLATION_LLM_BATCH_SIZE": "7", "TRANSLATION_LLM_WORKERS": "1"})
        self.assertEqual(set(cache["llm_done"]["result"]), {f"l{i:02d}" for i in range(7)})

    def test_incomplete_path_keeps_finished_groups(self):
        def fake(source, sl, langs, manager, compact=None):
            miss = [l for l in langs if l == "l09"]
            return {l: {"question": l} for l in langs if l not in miss}, "P", miss

        cache = {}
        with self.assertRaises(ts.TranslationIncompleteError):
            self._run(fake, cache, {"TRANSLATION_LLM_BATCH_SIZE": "7", "TRANSLATION_LLM_WORKERS": "2"})
        self.assertNotIn("l09", cache["llm_done"]["result"])
        self.assertIn("l00", cache["llm_done"]["result"])

    def test_multi_failure_raises_shortest_retry_after(self):
        def fake(source, sl, langs, manager, compact=None):
            if "l00" in langs:
                raise AllProvidersCoolingDown(30, "slow")
            raise AllProvidersCoolingDown(4, "soon")

        for workers in ("2", "1"):
            with self.assertRaises(AllProvidersCoolingDown) as ctx:
                self._run(fake, {}, {"TRANSLATION_LLM_BATCH_SIZE": "7", "TRANSLATION_LLM_WORKERS": workers})
            self.assertEqual(ctx.exception.retry_after, 4)

    def test_keyboard_interrupt_propagates(self):
        def fake(source, sl, langs, manager, compact=None):
            raise KeyboardInterrupt()

        for workers in ("2", "1"):
            with self.assertRaises(KeyboardInterrupt):
                self._run(fake, {}, {"TRANSLATION_LLM_BATCH_SIZE": "7", "TRANSLATION_LLM_WORKERS": workers})

    def test_gemini_timeout_floor_10s(self):
        m = _manager(["gemini"])
        m._call_gemini = Mock(return_value='{"a": 1}')
        with patch.dict(os.environ, {"TRANSLATION_GEMINI_TIMEOUT_SECONDS": "2"}):
            m.generate_trivia("s", "u", fast=True)
        self.assertEqual(m._call_gemini.call_args.kwargs["request_timeout"], 10.0)

    def test_short_cooldown_not_triggered_by_message_text_only(self):
        # A non-timeout failure whose wrapper message merely mentions "timeout" keeps the normal cooldown.
        m = _manager(["gemini"])
        m._call_gemini = Mock(side_effect=AllProvidersCoolingDown(40, "Last API error: mentions timeout in text"))
        with self.assertRaises(AllProvidersCoolingDown):
            m.generate_trivia("s", "u", fast=True)
        self.assertGreater(m._provider_cooldown_until["gemini"] - time.time(), 20)


if __name__ == "__main__":
    unittest.main()
