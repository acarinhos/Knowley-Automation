"""Mock-only: translation-model fallback/negative cache, thinking-token aggregation, translation quality guards."""
import os
import unittest
from unittest.mock import patch

import core.llm_manager as lm
from core.llm_manager import MultiLLMManager
from core.translation_service import _normalize_translation

SRC = {"question": "Türkiye'nin başkenti neresidir?", "options": {"A": "Ankara", "B": "İzmir", "C": "Bursa", "D": "Adana"},
       "explanation": "Başkent Ankara'dır ve 1923'ten beri böyledir."}
from core.translation_service import _clean_content  # noqa: E402


class FallbackTests(unittest.TestCase):
    def setUp(self):
        lm._BAD_TRANSLATION_MODELS.clear()
        lm._WARNED_TRANSLATION_MODELS.clear()
        with patch.dict(os.environ, {"GROQ_API_KEY": "g", "LLM_ALLOWED_PROVIDERS": "groq,claude"}), \
             patch.object(lm, "claude_ready", return_value=True), patch("core.llm_manager.Groq"):
            self.m = MultiLLMManager()

    def test_failed_translation_model_falls_back_warns_once_and_is_cached(self):
        calls = []

        def fake(sp, up, model, timeout, usage, **kw):
            calls.append((model, kw))
            if model == "claude-haiku-4-5":
                raise lm.ClaudeCLIError("claude CLI exit 1: model not found")
            usage.update(input_tokens=10, output_tokens=5, thinking_tokens=3)
            return '{"a": 1}'

        with patch.object(lm, "run_claude_cli", side_effect=fake), self.assertLogs("LLMManager", "WARNING") as logs:
            self.m._call_claude("s", "u", fast=True)
            self.m._call_claude("s", "u", fast=True)
        self.assertEqual([c[0] for c in calls], ["claude-haiku-4-5", "haiku", "haiku"])  # 2nd call skips the bad model
        self.assertEqual(sum("Çeviri modeli claude-haiku-4-5" in o for o in logs.output), 1)
        self.assertNotIn("claude", self.m._provider_disabled_reason)
        self.assertEqual(self.m.usage["claude"]["thinking_tokens"], 6)
        # retried after the window
        lm._BAD_TRANSLATION_MODELS["claude-haiku-4-5"] = 0.0
        with patch.object(lm, "run_claude_cli", side_effect=fake):
            self.m._call_claude("s", "u", fast=True)
        self.assertEqual(calls[-2][0], "claude-haiku-4-5")

    def test_login_reason_not_negative_cached_and_non_fast_has_no_thinking_flags(self):
        def fake(sp, up, model, timeout, usage, **kw):
            raise lm.ClaudeCLIError("x", "Claude abonelik kullanım limiti doldu")
        with patch.object(lm, "run_claude_cli", side_effect=fake), self.assertRaises(Exception):
            self.m._call_claude("s", "u", fast=True)
        self.assertEqual(lm._BAD_TRANSLATION_MODELS, {})
        with patch.object(lm, "run_claude_cli", return_value='{"a": 1}') as run:
            self.m._call_claude("s", "u", fast=False)
        self.assertNotIn("no_thinking", run.call_args.kwargs)
        self.assertEqual(run.call_args.args[2], "haiku")


def _tr(**kw):
    base = {"question": "What is the capital of Turkey?", "options": {"A": "Ankara", "B": "Izmir", "C": "Bursa", "D": "Adana"},
            "explanation": "The capital is Ankara and has been since 1923."}
    base.update(kw)
    return base


class GuardTests(unittest.TestCase):
    def norm(self, content, src=SRC, lang="en", why=None):
        return _normalize_translation(content, _clean_content(src, "t"), why, lang, "tr")

    def test_valid_passes(self):
        self.assertIsNotNone(self.norm(_tr()))

    def test_identical_question_or_explanation_is_missing(self):
        why = []
        self.assertIsNone(self.norm(_tr(question=SRC["question"]), why=why))
        self.assertIn("identical", why[0])
        self.assertIsNone(self.norm(_tr(explanation=SRC["explanation"])))

    def test_empty_explanation_not_substituted(self):
        why = []
        self.assertIsNone(self.norm(_tr(explanation=""), why=why))
        self.assertEqual(why, ["explanation empty"])
        src = dict(SRC, explanation="")
        self.assertEqual(self.norm(_tr(explanation=""), src=src)["explanation"], "")

    def test_identical_allowed_cases(self):
        short = {"question": "2 + 2 = ?", "options": {"A": "1", "B": "2", "C": "3", "D": "4"}, "explanation": "4"}
        self.assertIsNotNone(self.norm(dict(short), src=short))
        proper = dict(SRC, question="Albert Einstein Üniversitesi")
        self.assertIsNotNone(self.norm(_tr(question="Albert Einstein Üniversitesi"), src=proper))
        long_num = dict(SRC, question="1234567890 + 1234567890")
        self.assertIsNotNone(self.norm(_tr(question="1234567890 + 1234567890"), src=long_num))
        self.assertIsNotNone(self.norm(_tr(question=SRC["question"], explanation=SRC["explanation"]), lang="tr-TR"))  # same base language

    def test_duplicate_options(self):
        why = []
        self.assertIsNone(self.norm(_tr(options={"A": "Ankara", "B": "ankara", "C": "Bursa", "D": "Adana"}), why=why))
        self.assertIn("duplicates", why[0])
        tf = dict(SRC, options={"A": "Doğru", "B": "Yanlış", "C": "Doğru", "D": "Yanlış"})  # true_false: source not distinct
        self.assertIsNotNone(self.norm(_tr(options={"A": "True", "B": "False", "C": "True", "D": "False"}), src=tf))

    def test_fill_blank_marker_must_survive(self):
        src = dict(SRC, question="Başkent _____ şehridir.")
        self.assertIsNotNone(self.norm(_tr(question="The capital is the city of _____."), src=src))
        self.assertIsNone(self.norm(_tr(question="The capital is the city of."), src=src))


if __name__ == "__main__":
    unittest.main()
