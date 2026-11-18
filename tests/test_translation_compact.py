"""Compact (array-per-language) translation answers must parse to exactly what the verbose format parses to."""

import json
import unittest
from unittest.mock import patch

from core.translation_service import _compact_slots, _llm_translate, _clean_content

FULL = {"question": "Q", "options": {k: k + "1" for k in "ABCD"}, "explanation": "E", "filter_tag": "T",
        "hint": "H", "distractor_trap_note": "N", "keyword": "K", "binary_fallback": {"statement": "S", "is_true": True},
        "simplified_question": "SQ", "clarified_options": {k: k + "c" for k in "ABCD"}}
MINIMAL = {"question": "Q", "options": {k: k for k in "ABCD"}, "explanation": "E", "filter_tag": "T"}
LANGS = ["de", "ja"]


def verbose_answer(source, lang):
    c = _clean_content(source, "T")
    return {**c, "question": f"{lang}:{c['question']}", "binary_fallback": c["binary_fallback"] and {"statement": f"{lang}:S", "is_true": False}}


class FakeLLM:
    providers = ["claude"]

    def __init__(self, source, compact, primary="claude", mutate=None):
        self.source, self.compact, self.primary_provider, self.mutate, self.prompts = source, compact, primary, mutate, []

    def generate_trivia(self, system, prompt, response_schema=None, **_kw):
        self.prompts.append(json.loads(prompt))
        src = _clean_content(self.source, "T")
        out = {}
        for lang in LANGS:
            v = verbose_answer(self.source, lang)
            if self.compact:
                vals = [v["question"], *(v["options"][k] for k in "ABCD"), v["explanation"], v["filter_tag"]]
                vals += [v[f] for f in ("hint", "distractor_trap_note", "keyword", "simplified_question") if src[f]]
                if src["clarified_options"]:
                    vals += [v["clarified_options"][k] for k in "ABCD"]
                if src["binary_fallback"]:
                    vals.append(v["binary_fallback"]["statement"])
                out[lang] = vals
            else:
                out[lang] = v
        if self.mutate:
            self.mutate(out)
        return {"_provider": "claude", "translations": out}


class CompactTranslationTests(unittest.TestCase):
    def run_both(self, source):
        old = _llm_translate(source, "tr", LANGS, FakeLLM(source, False, primary="gemini"))
        new_llm = FakeLLM(source, True)
        new = _llm_translate(source, "tr", LANGS, new_llm)
        return old, new, new_llm

    def test_parsed_result_identical_to_verbose_format(self):
        for source in (FULL, MINIMAL, {**FULL, "binary_fallback": None}, {**FULL, "hint": "", "clarified_options": None}):
            old, new, llm = self.run_both(source)
            self.assertEqual(old, new)
            self.assertEqual(new[2], [])
            self.assertIn(f"exactly {len(_compact_slots(_clean_content(source, 'T')))} strings", llm.prompts[0]["output_shape"])

    def test_verbose_answer_still_accepted_when_compact_prompt_was_sent(self):
        llm = FakeLLM(FULL, False)  # primary=claude -> compact prompt, provider answers verbosely anyway
        self.assertEqual(_llm_translate(FULL, "tr", LANGS, llm)[0], _llm_translate(FULL, "tr", LANGS, FakeLLM(FULL, False, "gemini"))[0])

    def test_wrong_length_array_marks_language_missing_not_shifted(self):
        llm = FakeLLM(FULL, True, mutate=lambda out: out["ja"].pop(3))
        result, _p, missing = _llm_translate(FULL, "tr", LANGS, llm)
        self.assertEqual((missing, list(result)), (["ja"], ["de"]))

    def test_compact_only_for_claude_primary_unless_forced(self):
        llm = FakeLLM(FULL, False, "gemini")
        _llm_translate(FULL, "tr", LANGS, llm)
        self.assertIn('"question": "..."', llm.prompts[0]["output_shape"])
        with patch.dict("os.environ", {"TRANSLATION_COMPACT": "1"}):
            llm = FakeLLM(FULL, True, "gemini")
            _llm_translate(FULL, "tr", LANGS, llm)
            self.assertIn("minified", llm.prompts[0]["output_shape"])
        with patch.dict("os.environ", {"TRANSLATION_COMPACT": "0"}):
            llm = FakeLLM(FULL, False, "claude")
            _llm_translate(FULL, "tr", LANGS, llm)
            self.assertNotIn("minified", llm.prompts[0]["output_shape"])


if __name__ == "__main__":
    unittest.main()


class BalancedBatchTests(unittest.TestCase):
    def test_same_batch_count_cap_and_coverage_with_heavy_scripts_spread(self):
        from core.translation_service import SUPPORTED_LANGUAGE_CODES, _balanced_batches, _HEAVY_SCRIPT_LANGUAGES
        langs = [c for c in SUPPORTED_LANGUAGE_CODES if c != "tr"]
        batches = _balanced_batches(langs, 7)
        self.assertEqual(len(batches), 5)
        self.assertTrue(all(len(b) <= 7 for b in batches))
        self.assertEqual(sorted(sum(batches, [])), sorted(langs))
        heavy = [sum(l in _HEAVY_SCRIPT_LANGUAGES for l in b) for b in batches]
        self.assertLessEqual(max(heavy) - min(heavy), 1)
        self.assertEqual(_balanced_batches([], 7), [])
        self.assertEqual(_balanced_batches(["en", "de"], 7), [["en", "de"]])
