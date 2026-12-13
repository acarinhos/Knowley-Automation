"""Pilot-50 fixes: prompt size, Groq oversize skip, answer-letter check, internal-field leak, difficulty/index repair."""
import unittest
from unittest.mock import Mock, patch

from core.generator import SYSTEM_PROMPT, build_prompt, normalize_generated_payload, repair_distractor_indices
from core.llm_manager import MultiLLMManager, ProviderCallError
from core.question_gate import validate_question
from tests.test_question_gate import codes, doc


class PromptSizeTests(unittest.TestCase):
    def test_english_only_prompt_fits_groq_itpm(self):
        avoid = "Bu alt kategoride daha önce işlenen konular: " + ", ".join(f"Entity number {i}" for i in range(40))
        user = build_prompt("Sinema", "Temel Sinema", languages=["en"], algorithm_context=avoid)
        total_chars = len(SYSTEM_PROMPT) + len(user)
        # measured ~3.7 chars/token on Groq (21.5k chars = 5760 tokens): < ~5000 tokens + 1800 output < qwen ITPM 7000
        self.assertLess(total_chars, 18_500)
        for anchor in ("TEMELDEN BAŞLAMA VE HALKIN BİLGİSİNE UYGUNLUK", "[ÇIKTI DİLİ]", "topic_entity", "Zorunlu JSON Şeması"):
            self.assertIn(anchor, user)


class GroqOversizeTests(unittest.TestCase):
    def manager(self):
        with patch.dict("os.environ", {"NVIDIA_API_KEY": "x"}):
            m = MultiLLMManager()
        m.groq_models = ["qwen/qwen3.8-27b", "openai/gpt-oss-120b"]
        m.groq_client = Mock()
        m.groq_client.chat.completions.with_raw_response.create.return_value.parse.return_value.choices = [Mock(message=Mock(content="{}"))]
        m.groq_client.chat.completions.with_raw_response.create.return_value.headers = {}
        m._record_success = Mock()
        return m

    def test_oversized_prompt_skips_qwen_only(self):
        m = self.manager()
        m._call_groq("s" * 12000, "u" * 9000)  # ~6200 est. tokens + 1800 output > 7000
        used = [c.kwargs["model"] for c in m.groq_client.chat.completions.with_raw_response.create.call_args_list]
        self.assertEqual(used, ["openai/gpt-oss-120b"])
        m.groq_client.chat.completions.with_raw_response.create.reset_mock()
        m._call_groq("s" * 6000, "u" * 4000)
        self.assertEqual(m.groq_client.chat.completions.with_raw_response.create.call_args_list[0].kwargs["model"], "qwen/qwen3.8-27b")

    def test_all_models_too_large_raises_provider_error_without_request(self):
        m = self.manager()
        m.groq_models = ["qwen/qwen3.8-27b"]
        with self.assertRaises(ProviderCallError):
            m._call_groq("s" * 12000, "u" * 9000)
        m.groq_client.chat.completions.with_raw_response.create.assert_not_called()


class AnswerLetterAndLeakTests(unittest.TestCase):
    def test_explanation_naming_wrong_letter_is_severe(self):
        d = doc()
        letter = d["correct_answer"]
        other = "B" if letter == "A" else "A"
        d["translations"]["en"]["explanation"] = f"The correct answer is {other} because of reasons."
        self.assertIn("answer_letter_mismatch", codes(validate_question(d, "multiple_choice")[1]))
        d["translations"]["en"]["explanation"] = f"The correct answer is {letter} because of reasons."
        self.assertNotIn("answer_letter_mismatch", codes(validate_question(d, "multiple_choice")[1]))

    def test_internal_field_leak_is_soft_visible_field_stays_severe(self):
        d = doc()
        d["translations"]["en"]["distractor_trap_note"] = "Bu seçenek çünkü yanlış değildir ve bu bir tuzak için"
        ok, issues = validate_question(d, "multiple_choice")
        self.assertNotIn("language_leak", codes(issues))
        self.assertIn("language_leak", codes(issues, "soft"))
        d = doc()
        d["translations"]["en"]["hint"] = "Bu ipucu için ve olan bir şey değil çünkü"
        self.assertIn("language_leak", codes(validate_question(d, "multiple_choice")[1]))


class ConservativeLetterTests(unittest.TestCase):
    def test_vitamin_c_and_not_clause(self):
        from core.text_quality import explanation_letter_mismatch as m
        opts = {"A": "Vitamin A", "B": "Vitamin B12", "C": "Vitamin C", "D": "Iron"}
        self.assertIsNone(m({"explanation": "The answer is C.", "options": opts}, "D"))  # 'C' is a bare token of an option: unsure
        plain = {"A": "Rome", "B": "Paris", "C": "Oslo", "D": "Bern"}
        self.assertIsNone(m({"explanation": "The correct answer is D, not B.", "options": plain}, "D"))
        self.assertIn("names option D", m({"explanation": "The correct answer is D, not B.", "options": plain}, "B"))


class EnvSwitchTests(GroqOversizeTests):
    def test_skip_can_be_disabled_and_limits_overridden(self):
        m = self.manager()
        with patch.dict("os.environ", {"GROQ_SKIP_OVERSIZE": "0"}):
            m._call_groq("s" * 12000, "u" * 9000)
        self.assertEqual(m.groq_client.chat.completions.with_raw_response.create.call_args_list[0].kwargs["model"], "qwen/qwen3.8-27b")
        m.groq_client.chat.completions.with_raw_response.create.reset_mock()
        with patch.dict("os.environ", {"GROQ_MODEL_ITPM_JSON": '{"qwen/qwen3.8-27b": 20000}'}):
            m._call_groq("s" * 12000, "u" * 9000)
        self.assertEqual(m.groq_client.chat.completions.with_raw_response.create.call_args_list[0].kwargs["model"], "qwen/qwen3.8-27b")
        with patch.dict("os.environ", {"GROQ_MODEL_ITPM_JSON": "not json"}):
            self.assertEqual(m._groq_itpm_limits()["qwen/qwen3.8-27b"], 7000)

    def test_turkish_keyword_stays_severe(self):
        d = doc()
        d["translations"]["en"]["keyword"] = "Bu bir şey için ve olan"
        self.assertIn("language_leak", codes(validate_question(d, "multiple_choice")[1]))


class PickByFractionTests(unittest.TestCase):
    def test_deterministic_and_count(self):
        import random
        from core.sheet_algorithm import _pick_by_fraction
        random.seed(7)
        a = _pick_by_fraction([0.9, 0.1, 0.0, 0.5, 1e-300], 2)
        random.seed(7)
        self.assertEqual(a, _pick_by_fraction([0.9, 0.1, 0.0, 0.5, 1e-300], 2))
        self.assertEqual(len(a), 2)
        self.assertNotIn(2, a)  # zero fraction never drawn


class RepairTests(unittest.TestCase):
    def test_trap_note_and_counter(self):
        import logging
        from core.generator import DISTRACTOR_REPAIRS
        before = DISTRACTOR_REPAIRS["count"]
        data = {"correct_answer": "A", "distractor_trap_note": "Many pick Lisbon because it is coastal.",
                "translations": {"en": {"options": {"A": "Madrid", "B": "Porto", "C": "Lisbon", "D": "Seville"}}}}
        with self.assertLogs(level="WARNING"):
            repair_distractor_indices(data)
        self.assertEqual(data["strongest_distractor_index"], 2)
        self.assertNotEqual(data["weakest_distractor_index"], 2)
        self.assertEqual(DISTRACTOR_REPAIRS["count"], before + 1)
        valid = {"correct_answer": "A", "weakest_distractor_index": 1, "strongest_distractor_index": 2}
        repair_distractor_indices(valid)  # nothing to fix: counter untouched
        self.assertEqual(DISTRACTOR_REPAIRS["count"], before + 1)

    def test_difficulty_synonyms_normalised_unknown_kept(self):
        data = {"difficulty": "Medium", "difficulty_local": "Easy", "difficulty_global": "Hard",
                "difficulty_profile": {"local": {"label": "Moderate"}, "global": {"label": "weird"}},
                "difficulty_meta": {"local": {"level": "medium"}, "global": None}}
        normalize_generated_payload(data, "x")
        self.assertEqual((data["difficulty"], data["difficulty_local"], data["difficulty_global"]), ("Orta", "Kolay", "Zor"))
        self.assertEqual(data["difficulty_profile"]["local"]["label"], "Orta")
        self.assertEqual(data["difficulty_profile"]["global"]["label"], "weird")  # not invented
        self.assertEqual(data["difficulty_meta"]["local"]["level"], "Orta")

    def test_distractor_indices(self):
        for given, expected_keep in [({}, None), ({"weakest_distractor_index": 2}, ("weakest", 2)),
                                     ({"weakest_distractor_index": "C", "strongest_distractor_index": "1"}, None),
                                     ({"weakest_distractor_index": 0, "strongest_distractor_index": 0}, None),
                                     ({"weakest_distractor_index": 1, "strongest_distractor_index": 7}, ("weakest", 1))]:
            data = {"correct_answer": "A", **given}
            repair_distractor_indices(data)
            w, s = data["weakest_distractor_index"], data["strongest_distractor_index"]
            self.assertEqual(len({0, w, s}), 3, given)
            self.assertTrue(w in (1, 2, 3) and s in (1, 2, 3))
            if expected_keep:
                self.assertEqual(w, expected_keep[1])
        data = {"correct_answer": "C", "weakest_distractor_index": "A", "strongest_distractor_index": 3}
        repair_distractor_indices(data)
        self.assertEqual((data["weakest_distractor_index"], data["strongest_distractor_index"]), (0, 3))
        data = {"correct_answer": "Z"}
        repair_distractor_indices(data)  # invalid key: nothing invented
        self.assertNotIn("weakest_distractor_index", data)


if __name__ == "__main__":
    unittest.main()
