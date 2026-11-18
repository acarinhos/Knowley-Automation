"""Mock-only: translation-model fallback/negative cache, thinking-token aggregation, translation quality guards."""
import json
import os
import unittest
from unittest.mock import patch

import core.llm_manager as lm
from core.llm_manager import MultiLLMManager
from core.translation_service import _clean_content, _normalize_translation, translate_localized_content

SRC = {"question": "Türkiye'nin başkenti neresidir?", "options": {"A": "Ankara", "B": "İzmir", "C": "Bursa", "D": "Adana"},
       "explanation": "Başkent Ankara'dır ve 1923'ten beri böyledir."}


class FallbackTests(unittest.TestCase):
    def setUp(self):
        self.clear()
        env = patch.dict(os.environ, {"CLAUDE_TRANSLATION_MODELS": "claude-haiku-4-5"})
        env.start()
        self.addCleanup(env.stop)
        with patch.dict(os.environ, {"GROQ_API_KEY": "g", "LLM_ALLOWED_PROVIDERS": "groq,claude"}), \
             patch.object(lm, "claude_ready", return_value=True), patch("core.llm_manager.Groq"):
            self.m = MultiLLMManager()

    def tearDown(self):
        self.clear()

    @staticmethod
    def clear():
        lm._BAD_TRANSLATION_MODELS.clear()
        lm._TRANSLATION_MODEL_FAILS.clear()
        lm._WARNED_TRANSLATION_MODELS.clear()

    def test_failed_translation_model_falls_back_warns_once_and_is_cached(self):
        calls = []

        def fake(sp, up, model, timeout, usage, **kw):
            calls.append(model)
            if model == "claude-haiku-4-5":
                raise lm.ClaudeCLIError("claude CLI exit 1: model not found")
            usage.update(input_tokens=10, output_tokens=5, thinking_tokens=3)
            return '{"a": 1}'

        with patch.object(lm, "run_claude_cli", side_effect=fake), self.assertLogs("LLMManager", "WARNING") as logs:
            self.m._call_claude("s", "u", fast=True)
            self.m._call_claude("s", "u", fast=True)
        self.assertEqual(calls, ["claude-haiku-4-5", "haiku", "haiku"])  # 2nd call skips the bad model
        self.assertEqual(sum("Çeviri modeli claude-haiku-4-5" in o for o in logs.output), 1)
        self.assertNotIn("claude", self.m._provider_disabled_reason)
        self.assertEqual(self.m.usage["claude"]["thinking_tokens"], 6)
        lm._BAD_TRANSLATION_MODELS["claude-haiku-4-5"] = 0.0  # retry window passed
        with patch.object(lm, "run_claude_cli", side_effect=fake):
            self.m._call_claude("s", "u", fast=True)
        self.assertEqual(calls[-2], "claude-haiku-4-5")

    def test_negative_cache_rules(self):
        def run(exc):
            def fake(sp, up, model, timeout, usage, **kw):
                if model == "claude-haiku-4-5":
                    raise exc
                return '{"a": 1}'
            with patch.object(lm, "run_claude_cli", side_effect=fake), self.assertLogs("LLMManager", "INFO"):
                self.m._call_claude("s", "u", fast=True)
        run(lm.ClaudeCLIError("claude CLI exit 1: overloaded 529"))  # single transient failure: not cached
        self.assertEqual(lm._BAD_TRANSLATION_MODELS, {})
        run(lm.ClaudeCLIError("claude CLI exit 1: network"))  # 2nd consecutive: cached
        self.assertIn("claude-haiku-4-5", lm._BAD_TRANSLATION_MODELS)
        self.clear()
        run(lm.ClaudeCLIError("claude CLI exit 1: unknown option '--effort'"))  # model-specific: cached at once
        self.assertIn("claude-haiku-4-5", lm._BAD_TRANSLATION_MODELS)
        self.clear()
        with patch.object(lm, "run_claude_cli", side_effect=TimeoutError("timed out")), self.assertRaises(Exception):
            self.m._call_claude("s", "u", fast=True)  # timeout is not a model exclusion
        self.assertEqual(lm._BAD_TRANSLATION_MODELS, {})

    def test_default_has_no_translation_model(self):
        with patch.dict(os.environ):
            os.environ.pop("CLAUDE_TRANSLATION_MODELS")
            with patch.object(lm, "run_claude_cli", return_value='{"a": 1}') as run:
                self.m._call_claude("s", "u", fast=True)
        self.assertEqual(run.call_args.args[2], "haiku")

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


LONG_EN = {"question": "Which city is the capital of the country that borders Greece and Bulgaria today?",
           "options": {"A": "Ankara", "B": "Izmir", "C": "Bursa", "D": "Adana"},
           "explanation": "The capital of that country is Ankara and it has been so since the year 1923."}


class GuardTests(unittest.TestCase):
    def norm(self, content, src=SRC, lang="en", src_lang="tr"):
        why, soft = [], []
        out = _normalize_translation(content, _clean_content(src, "t"), why, lang, src_lang, soft)
        return out, why, soft

    def test_valid_passes(self):
        out, why, soft = self.norm(_tr())
        self.assertIsNotNone(out)
        self.assertEqual(soft, [])

    def test_untranslated_is_soft_for_latin_targets_of_english_source(self):
        for lang in ("de", "fr", "es", "id", "ms", "az"):
            out, why, soft = self.norm(dict(LONG_EN), src=LONG_EN, lang=lang, src_lang="en")
            self.assertIsNotNone(out, lang)
            self.assertEqual(len(soft), 2, lang)
        self.assertEqual(self.norm(dict(LONG_EN), src=LONG_EN, lang="en-GB", src_lang="en")[2], [])  # same base language

    def test_untranslated_exemptions(self):
        questions = ["x² + 5x = 20, x = ?", "The Lord of the Rings",
                     'Who wrote the novel "Crime and Punishment" and when was it published first?',
                     "1234567890 + 1234567890 = ? 1234567890 + 1234567890 = ? 12 34 56 78 90"]
        for q in questions:
            out, _, soft = self.norm(_tr(question=q, explanation="Different."), src=dict(SRC, question=q))
            self.assertEqual(soft, [], q)

    def test_empty_explanation_is_hard_never_substituted(self):
        out, why, _ = self.norm(_tr(explanation=""))
        self.assertIsNone(out)
        self.assertEqual(why, ["explanation empty"])
        self.assertEqual(self.norm(_tr(explanation=""), src=dict(SRC, explanation=""))[0]["explanation"], "")

    def test_options_collapse_is_soft_and_binary_exempt(self):
        src = dict(SRC, options={"A": "Football", "B": "Basketball", "C": "Tennis", "D": "Golf"})
        out, _, soft = self.norm(_tr(options={"A": "Soccer", "B": "Soccer", "C": "Tennis", "D": "Golf"}), src=src)
        self.assertIsNotNone(out)
        self.assertIn("options collapsed", soft[0])
        tf = dict(SRC, options={"A": "Doğru", "B": "Yanlış", "C": "Doğru", "D": "Yanlış"})
        self.assertEqual(self.norm(_tr(options={"A": "True", "B": "False", "C": "True", "D": "False"}), src=tf)[2], [])

    def test_blank_marker_hard_and_normalised(self):
        src = dict(SRC, question="Başkent _ _ _ şehridir.")
        for variant in ("The capital is _____.", "The capital is _ _ _.", "The capital is ＿＿＿.", "The capital is ……."):
            out, _, _ = self.norm(_tr(question=variant), src=src)
            self.assertEqual(out["question"], "The capital is _____.", variant)
        out, why, _ = self.norm(_tr(question="The capital is the city."), src=src)
        self.assertIsNone(out)
        self.assertIn("marker", why[0])
        # (a) underscore marker present: genuine ellipsis stays; (b) ellipsis-only source is not a blank
        out, _, _ = self.norm(_tr(question="空白_____……然后……"), src=src)
        self.assertEqual(out["question"], "空白_____……然后……")
        out, _, _ = self.norm(_tr(question="是……还是＿＿＿……"), src=src)
        self.assertEqual(out["question"], "是_____还是＿＿＿……")  # only the first stand-in run is converted
        out, why, _ = self.norm(_tr(question="Le pays est la France."), src=dict(SRC, question="首都是……吗？"))
        self.assertIsNotNone(out)
        self.assertIn("...", self.norm(_tr(question="Wait... what?"))[0]["question"])  # untouched: source has no blank


class _LLM:
    providers = ["claude"]
    primary_provider = "claude"

    def __init__(self, untranslated):
        self.untranslated, self.calls = untranslated, 0

    def generate_trivia(self, system, prompt, response_schema=None, provider_prompts=None, **_kw):
        self.calls += 1
        out = {}
        for lang in json.loads(prompt)["target_languages"]:
            c = dict(LONG_EN)
            if lang not in self.untranslated:
                c.update(question="[%s] %s" % (lang, c["question"]), explanation="[%s] %s" % (lang, c["explanation"]))
            out[lang] = dict(c, filter_tag="t")
        return {"_provider": "claude", "translations": out}


class PipelineSoftGuardTests(unittest.TestCase):
    def test_soft_failure_repaired_once_then_accepted_with_warning(self):
        llm = _LLM({"de"})
        with self.assertLogs("QuestionTranslation", "WARNING") as logs:
            result, _ = translate_localized_content(LONG_EN, "en", ["en", "de", "fr"], llm_manager=llm, prefer_azure=False)
        self.assertEqual(result["de"]["question"], LONG_EN["question"])  # accepted, no TranslationIncompleteError
        self.assertTrue(any("accepted after repair with warning" in o for o in logs.output))
        self.assertEqual(llm.calls, 2)  # first pass + exactly one repair round
        self.assertTrue(result["fr"]["question"].startswith("[fr]"))


if __name__ == "__main__":
    unittest.main()
