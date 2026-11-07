"""A translation batch must not be truncated by an output-token budget below real per-language cost."""

import os
import unittest
from unittest.mock import patch

from core.translation_service import translate_localized_content

FULL = {"question": "q", "options": {k: k for k in "ABCD"}, "explanation": "e", "filter_tag": "t", "hint": "h",
        "distractor_trap_note": "n", "keyword": "k", "simplified_question": "sq",
        "clarified_options": {k: k for k in "ABCD"}}
LANGS = ["de-DE", "fr-FR", "es-ES", "it-IT", "pt-PT", "nl-NL", "pl-PL", "sv-SE"]
REAL_TOKENS_PER_LANGUAGE = 600  # e.g. non-English scripts / long hints


class TruncatingLLM:
    providers = ["gemini"]

    def __init__(self):
        self.calls = 0

    def generate_trivia(self, system, prompt, response_schema=None, max_output_tokens=None, **_kw):
        import json
        self.calls += 1
        wanted = list(json.loads(prompt)["target_languages"])
        fits = (max_output_tokens or 10**9) // REAL_TOKENS_PER_LANGUAGE
        return {"_provider": "fake", "translations": {lang: dict(FULL) for lang in wanted[:fits]}}


def run(env):
    llm = TruncatingLLM()
    with patch.dict(os.environ, {"TRANSLATION_LLM_BATCH_SIZE": "8", **env}):  # budget test, independent of the default batch size
        result, _ = translate_localized_content(FULL, "en", LANGS, llm_manager=llm, prefer_azure=False)
    return llm.calls, len(result)


class TranslationCallCountTest(unittest.TestCase):
    def test_default_budget_translates_full_batch_in_one_call(self):
        self.assertEqual(run({}), (1, 8))

    def test_old_budget_needed_an_extra_repair_call(self):
        self.assertEqual(run({"TRANSLATION_TOKENS_PER_LANGUAGE": "450"}), (2, 8))


if __name__ == "__main__":
    unittest.main()
