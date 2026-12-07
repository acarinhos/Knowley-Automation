"""Fewer LLM calls / tokens per question in English-only mode: compact English prompt, code-side expansion and repair,
cheaper verifier, escalating timeout cooldown. Mock-only: no network, no LLM, no Firestore."""
import os
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import core.generator as generator
from core.answer_verifier import _prompt as verify_prompt, verify_answer
from core.generator import SYSTEM_PROMPT, build_prompt, normalize_generated_payload
from core.llm_manager import AllProvidersCoolingDown, MultiLLMManager, ProviderCallError
from core.prompt_en import SYSTEM_PROMPT_EN, build_prompt_en, compact_prompt_enabled, digest_context, expand_compact_payload, max_output_tokens
from core.topic_diversity import TopicDiversityTracker, avoid_line

ON = {"TRANSLATION_ENGLISH_ONLY": "1", "QUARANTINE_ENABLED": "1"}
TR_CHARS = set("çğıöşüÇĞİÖŞÜ")
CTX = (
    "Kaynak sayfa: Almanya Kategorizasyon; Algoritma sürümü: 12.\nKategori: Sinema (Kredi Ağırlığı: 10)\n"
    "Alt Kategori: Temel Sinema (Kredi Ağırlığı: 4) [154 kredi havuzu]\nAlgoritma Bölümü: profil sayfası\n"
    "Kapsam Dengesi: %100 GL / %0 LO\nODAK NOKTALARI & REHBER:\n- Ana Kategori Odak Noktası: Dünya sinemasının ikonik filmleri\n"
    "- Alt Kategori Kapsam Kılavuzu: Herkesin bildiği klasik filmler.\n"
    "\nAVOID (already used): " + ", ".join(f"Entity number {i}" for i in range(40)) + ". Do not repeat these entities."
)
FLAT = {
    "question": "Which planet is the largest in our solar system?",
    "options": {"A": "Mars", "B": "Jupiter", "C": "Venus", "D": "Mercury"},
    "correct_answer": "B", "explanation": "Jupiter is the largest planet.", "hint": "A gas giant.", "keyword": "largest planet",
    "distractor_trap_note": "Mars is only the fourth planet.", "weakest_distractor_index": 3, "strongest_distractor_index": 0,
    "option_difficulty_order": [1, 0, 2, 3], "logical_order": None, "topic_entity": "Jupiter",
    "simplified_question": "Which planet is biggest?", "clarified_options": {"A": "Mars", "B": "Jupiter", "C": "Venus", "D": "Mercury"},
    "binary_fallback": {"statement": "Jupiter is the largest planet.", "is_true": True}, "difficulty_global_score": 3,
    "_provider": "groq", "_quota": {"input_tokens": 1500},
}
KW = dict(
    primary_category="Bilim", secondary_category=None, target_subcategory="Astronomi", scope="global", country=None,
    country_code="GL", credit=10, global_eligible=True, target_diff="Orta", target_score=6, target_global_difficulty=None,
    target_global_score=None, question_type="multiple_choice", true_false_answer=None, visual=False, version="1.1.0",
)


class CompactPromptSizeTests(unittest.TestCase):
    def prompts(self):
        for qt, tf in (("multiple_choice", None), ("true_false", True), ("true_false", None), ("fill_blank", None)):
            yield qt, build_prompt_en("Sinema", "Temel Sinema", None, "Global", "GL", 10, "global", True, "Orta", 6, ["en"], CTX,
                                      False, None, None, qt, tf)

    def test_groq_budget_prompt_plus_max_tokens_under_3500(self):
        for qt, user in self.prompts():
            chars = len(SYSTEM_PROMPT_EN) + len(user)
            est = chars / 3.4 + max_output_tokens()  # the estimator _call_groq uses (pessimistic vs ~4 chars/token English)
            self.assertLess(chars, 7000, qt)
            self.assertLess(est, 3500, qt)

    def test_far_smaller_than_multilingual_prompt(self):
        old = len(SYSTEM_PROMPT) + len(build_prompt("Sinema", "Temel Sinema", languages=["en"], algorithm_context=CTX))
        new = len(SYSTEM_PROMPT_EN) + len(next(self.prompts())[1])
        self.assertLess(new * 3, old)

    def test_template_is_english_and_keeps_content_rules(self):
        for qt, user in self.prompts():
            template = user.replace("Sinema", "").replace("Temel Sinema", "")
            head = template.split("Topic guide", 1)[0]
            self.assertFalse(TR_CHARS & set(SYSTEM_PROMPT_EN + head), qt)
        mc = next(self.prompts())[1]
        for anchor in ("exactly ONE", "20-25 words", "basics", "strategy paper", "Easy 1-4", "Medium 5-8", "Hard 9-10", "distractor_trap_note",
                       "topic_entity", "weakest_distractor_index", "strongest_distractor_index", "binary_fallback", "clarified_options",
                       "Self-check", "Exactly 4 options", "0-based"):
            self.assertIn(anchor, SYSTEM_PROMPT_EN + mc)

    def test_context_digest_drops_sheet_noise_keeps_guide_and_avoid(self):
        out = digest_context(CTX)
        self.assertNotIn("Kredi", out)
        self.assertNotIn("Almanya Kategorizasyon", out)
        self.assertIn("klasik filmler", out)
        self.assertIn("Entity number 39", out)
        self.assertLess(len(digest_context("ODAK NOKTALARI & REHBER:\n- " + "x " * 2000)), 900)

    def test_avoid_line_is_english_only_in_english_mode(self):
        t = TopicDiversityTracker()
        t.record("A", "B", ["Saturn"])
        with patch.dict(os.environ, {"TRANSLATION_ENGLISH_ONLY": "0"}):
            self.assertIn("daha önce", avoid_line(t, "A", "B"))
        with patch.dict(os.environ, ON):
            self.assertIn("AVOID (already used)", avoid_line(t, "A", "B"))

    def test_switches(self):
        with patch.dict(os.environ, {"TRANSLATION_ENGLISH_ONLY": "0"}):
            self.assertFalse(compact_prompt_enabled())
        with patch.dict(os.environ, ON):
            self.assertTrue(compact_prompt_enabled())
        with patch.dict(os.environ, {**ON, "COMPACT_EN_PROMPT": "0"}):
            self.assertFalse(compact_prompt_enabled())


class ExpandAndRepairTests(unittest.TestCase):
    def test_expand_builds_full_payload_with_plan_fields_from_code(self):
        full = expand_compact_payload(dict(FLAT), **KW)
        en = full["translations"]["en"]
        self.assertEqual(full["categories"], ["Bilim"])
        self.assertEqual(full["sub_categories"], ["Astronomi"])
        self.assertEqual((full["difficulty_local"], full["difficulty_local_score"]), ("Orta", 6))
        self.assertEqual((full["difficulty_global"], full["difficulty_global_score"], full["difficulty"]), ("Kolay", 3, "Kolay"))
        self.assertEqual(full["difficulty_profile"]["local"], {"label": "Orta", "score": 6})
        self.assertEqual(full["supported_languages"], ["en"])
        self.assertEqual(en["hint"], "A gas giant.")
        self.assertEqual(full["hint"], en["hint"])
        self.assertEqual(full["_provider"], "groq")
        self.assertNotIn("difficulty_global_score", en)

    def test_target_global_wins_and_non_eligible_has_no_global(self):
        full = expand_compact_payload(dict(FLAT), **{**KW, "target_global_difficulty": "Zor", "target_global_score": 10})
        self.assertEqual((full["difficulty_global"], full["difficulty_global_score"]), ("Zor", 10))
        full = expand_compact_payload(dict(FLAT), **{**KW, "global_eligible": False})
        self.assertIsNone(full["difficulty_global"])
        self.assertIsNone(full["difficulty_profile"]["global"])

    def test_missing_global_score_defaults_instead_of_failing(self):
        flat = {k: v for k, v in FLAT.items() if k != "difficulty_global_score"}
        full = expand_compact_payload(flat, **KW)
        self.assertEqual((full["difficulty_global"], full["difficulty_global_score"]), ("Orta", 6))

    def test_true_false_plan_decides_answer_and_binary_truth(self):
        flat = {**FLAT, "options": {"A": "True", "B": "False", "C": "x", "D": "y"}, "correct_answer": "A",
                "binary_fallback": {"statement": "s", "is_true": True}, "weakest_distractor_index": 1}
        full = expand_compact_payload(flat, **{**KW, "question_type": "true_false", "true_false_answer": False})
        self.assertEqual(full["correct_answer"], "B")
        self.assertFalse(full["translations"]["en"]["binary_fallback"]["is_true"])
        self.assertEqual(set(full["translations"]["en"]["options"]), {"A", "B"})
        self.assertIsNone(full["weakest_distractor_index"])

    def test_expand_reads_answer_aliases(self):
        flat = {k: v for k, v in FLAT.items() if k != "correct_answer"}
        self.assertEqual(expand_compact_payload({**flat, "correct_option": "Option c"}, **KW)["correct_answer"], "C")
        self.assertEqual(expand_compact_payload({**flat, "answer": "D"}, **KW)["correct_answer"], "D")

    def test_keyword_not_filled_from_topic_when_topic_is_the_answer(self):
        flat = {**FLAT, "keyword": None}  # topic Jupiter == correct option B
        self.assertIsNone(expand_compact_payload(flat, **KW)["keyword"])
        self.assertEqual(expand_compact_payload({**flat, "topic_entity": "Solar system"}, **KW)["keyword"], "Solar system")
        self.assertIsNone(expand_compact_payload({**flat, "topic_entity": None}, **KW)["keyword"])

    def test_non_flat_payload_is_untouched(self):
        for data in ({"_provider": "gemini"}, {"translations": {"en": {}}, "question": "q"}):
            self.assertIs(expand_compact_payload(data, **KW), data)

    def test_answer_alias_and_profile_repaired_in_normalize(self):
        data = {"correct_option": "Option b", "difficulty_local": "Medium", "difficulty_local_score": 6,
                "translations": {"en": {"question": "q", "options": {"A": "a", "B": "b", "C": "c", "D": "d"}}}}
        out = normalize_generated_payload(data, "tag")
        self.assertEqual(out["correct_answer"], "B")
        self.assertEqual(out["difficulty_profile"]["local"], {"label": "Orta", "score": 6})
        # a text answer must not be mistaken for a letter
        data = {"correct_answer": "A Tale of Two Cities", "translations": {}}
        self.assertEqual(normalize_generated_payload(data, "t")["correct_answer"], "A Tale of Two Cities")

    def test_single_language_skill_fields_copied_both_ways_only_when_one_locale(self):
        data = {"correct_answer": "A", "hint": "root hint", "binary_fallback": {"statement": "s", "is_true": True},
                "translations": {"en": {"question": "q", "options": {"A": "a"}, "keyword": "inner kw"}}}
        out = normalize_generated_payload(data, "t")
        self.assertEqual(out["translations"]["en"]["hint"], "root hint")
        self.assertEqual(out["translations"]["en"]["binary_fallback"]["statement"], "s")
        self.assertEqual(out["keyword"], "inner kw")
        multi = {"correct_answer": "A", "hint": "root", "translations": {"en": {"question": "q"}, "tr": {"question": "t"}}}
        self.assertNotIn("hint", normalize_generated_payload(multi, "t")["translations"]["tr"])


class GeneratorSelectionTests(unittest.TestCase):
    def call(self, env, manager, **over):
        planner = MagicMock()
        planner.create_plan.return_value = SimpleNamespace(scope="global", target_country=None, target_country_credit=10, is_global_eligible=True)
        planner.sheet_repository = repo = MagicMock()
        repo.country_code.return_value = "GL"
        repo.question_languages.return_value = ["en"]
        balancer = MagicMock()
        balancer.get_balanced_score_for_level.return_value = 6
        kwargs = dict(primary_category="Bilim", target_subcategory="Astronomi", languages=["en"], llm_manager=manager,
                      generation_planner=planner, difficulty_balancer=balancer, balance_options=False, base_difficulty="Orta",
                      target_score=6)
        with patch.dict(os.environ, env):
            return generator.generate_question_with_fallback(**{**kwargs, **over})

    def test_english_only_uses_compact_prompt_expands_and_validates_end_to_end(self):
        flat = {**FLAT, "weakest_distractor_index": None, "strongest_distractor_index": 1, "keyword": None, "topic_entity": "Solar system"}  # model slips are repaired in code
        manager = Mock()
        manager.generate_trivia.return_value = dict(flat)
        q = self.call(ON, manager)
        self.assertEqual(manager.generate_trivia.call_count, 1)
        system, user = manager.generate_trivia.call_args.args
        self.assertEqual(system, SYSTEM_PROMPT_EN)
        self.assertIn("Create ONE multiple-choice question in English.", user)
        self.assertEqual(manager.generate_trivia.call_args.kwargs, {"max_output_tokens": max_output_tokens()})
        self.assertEqual(q.correct_answer, "B")
        self.assertEqual(q.supported_languages, ["en"])
        self.assertEqual(q.translations["en"].keyword, "Solar system")  # keyword fell back to the topic entity
        self.assertNotIn(1, (q.weakest_distractor_index, q.strongest_distractor_index))  # 1 = the correct answer B (repaired)
        self.assertEqual(q.difficulty_local_score, 6)
        self.assertEqual(q.generation_provider, "GROQ")

    def test_multilingual_mode_keeps_turkish_prompt_and_no_token_cap(self):
        manager = Mock()
        manager.generate_trivia.return_value = {"_provider": "x"}  # invalid on purpose: only the call arguments matter
        with patch.object(generator, "build_prompt_en") as ben, patch.object(generator, "build_prompt", wraps=build_prompt) as bp:
            with self.assertRaises(Exception):
                self.call({"TRANSLATION_ENGLISH_ONLY": "0"}, manager, target_subcategory=None)
        bp.assert_called()
        ben.assert_not_called()
        self.assertEqual(manager.generate_trivia.call_args.args[0], SYSTEM_PROMPT)
        self.assertEqual(manager.generate_trivia.call_args.kwargs, {})

    def test_language_leak_retry_carries_english_feedback(self):
        turkish = {**FLAT, "question": "Güneş sistemindeki en büyük gezegen hangisidir ve neden böyle bilinir?",
                   "explanation": "Jüpiter en büyük gezegendir çünkü kütlesi çok fazla.", "hint": "Bir gaz devi olan gezegen için ipucu.",
                   "distractor_trap_note": "Mars dördüncü gezegen olduğu için yanlıştır.", "simplified_question": "Hangi gezegen en büyüktür?"}
        manager = Mock()
        manager.generate_trivia.side_effect = [dict(turkish), dict(FLAT)]
        q = self.call(ON, manager)
        self.assertEqual(manager.generate_trivia.call_count, 2)
        self.assertIn("contained Turkish", manager.generate_trivia.call_args_list[1].args[1])
        self.assertEqual(q.correct_answer, "B")


class VerifierCostTests(unittest.TestCase):
    C = dict(question="Which planet is the largest?", options={"A": "Mars", "B": "Jupiter", "C": "Venus", "D": "Mercury"},
             explanation="Jupiter is the largest planet. " * 30)

    def test_prompt_is_short_and_caps_explanation(self):
        text = verify_prompt(self.C, "B")
        self.assertLess(len(text), 600)
        self.assertLess(text.count("Jupiter is the largest planet."), 9)

    def test_small_output_cap_and_fast_single_call(self):
        m = Mock()
        m.generate_trivia.return_value = {"verdict": "correct"}
        verify_answer(m, self.C, "B")
        self.assertEqual(m.generate_trivia.call_count, 1)
        kw = m.generate_trivia.call_args.kwargs
        self.assertEqual(kw["max_output_tokens"], 400)
        self.assertTrue(kw["fast"])
        with patch.dict(os.environ, {"QUESTION_VERIFY_MAX_TOKENS": "100"}):
            verify_answer(m, self.C, "B")
        self.assertEqual(m.generate_trivia.call_args.kwargs["max_output_tokens"], 100)

    def test_generating_provider_goes_last_and_cohere_is_not_first(self):
        m = Mock()
        m.generate_trivia.return_value = {"verdict": "correct"}
        with patch.dict(os.environ, {"QUESTION_VERIFY_PROVIDERS": ""}):
            os.environ.pop("QUESTION_VERIFY_PROVIDERS")
            verify_answer(m, self.C, "B")
            self.assertEqual(m.generate_trivia.call_args.kwargs["providers"], ["gemini", "groq", "nvidia", "cohere"])
            verify_answer(m, self.C, "B", generated_by="GROQ")
            self.assertEqual(m.generate_trivia.call_args.kwargs["providers"], ["gemini", "nvidia", "cohere", "groq"])
            verify_answer(m, self.C, "B", generated_by="claude")
            self.assertNotIn("claude", m.generate_trivia.call_args.kwargs["providers"])


class ProviderTuningTests(unittest.TestCase):
    def make(self, providers=("nvidia", "cohere")):
        with patch.dict(os.environ, {"NVIDIA_API_KEY": "t", "LLM_ALLOWED_PROVIDERS": "nvidia"}):
            m = MultiLLMManager()
        m.providers = list(providers)
        return m

    def timeout(self):
        return ProviderCallError("NVIDIA", TimeoutError("Read timed out. (read timeout=20)"))

    def test_consecutive_timeouts_escalate_cooldown_success_resets(self):
        m = self.make(("nvidia",))
        cooldowns = []
        with patch.object(MultiLLMManager, "_call_nvidia", side_effect=self.timeout()):
            for _ in range(5):
                with self.assertRaises(AllProvidersCoolingDown):
                    m.generate_trivia("s", "u")
                cooldowns.append(round(m._provider_cooldown_until["nvidia"] - __import__("time").time()))
                m._provider_cooldown_until["nvidia"] = 0.0
        self.assertEqual(cooldowns, [60, 120, 240, 300, 300])
        self.assertNotIn("nvidia", m._provider_disabled_reason)  # slowed down, never disabled
        with patch.object(MultiLLMManager, "_call_nvidia", return_value='{"ok": 1}'):
            m.generate_trivia("s", "u")
        self.assertNotIn("nvidia", m._provider_timeouts)

    def test_concurrent_timeouts_in_one_wave_count_once(self):
        import time
        m = self.make(("nvidia",))
        err = self.timeout()

        def fail_during_other_workers_cooldown(*a, **k):
            m._provider_cooldown_until["nvidia"] = time.time() + 60  # another worker's failure already started the cooldown
            raise err

        m._provider_timeouts["nvidia"] = 1
        with patch.object(MultiLLMManager, "_call_nvidia", side_effect=fail_during_other_workers_cooldown):
            with self.assertRaises(AllProvidersCoolingDown):
                m.generate_trivia("s", "u")
        self.assertEqual(m._provider_timeouts["nvidia"], 1)  # not escalated by the same wave
        self.assertLessEqual(m._provider_cooldown_until["nvidia"] - time.time(), 61)

    def test_groq_400_without_reasoning_effort_in_message_gets_no_extra_request(self):
        m = self.make(("groq",))
        m.groq_models = ["openai/gpt-oss-120b"]
        m.groq_client = Mock()
        err = Exception("invalid json_object schema")
        err.status_code = 400
        raw = m.groq_client.chat.completions.with_raw_response.create
        raw.side_effect = err
        with patch.dict(os.environ, ON), self.assertRaises(ProviderCallError):
            m._call_groq("s", "u")
        self.assertEqual(raw.call_count, 1)

    def test_cohere_tail_is_english_only_in_english_mode(self):
        m = self.make(("cohere",))
        m.cohere_models = ["command-r-08-2024"]
        m.cohere_client = Mock()
        m.cohere_client.chat.return_value = SimpleNamespace(
            usage=None, finish_reason="COMPLETE", message=SimpleNamespace(content=[SimpleNamespace(text="{}")]))
        with patch.dict(os.environ, ON):
            m._call_cohere("s", "prompt")
        self.assertTrue(m.cohere_client.chat.call_args.kwargs["messages"][1]["content"].endswith("NOTE: Return only the raw JSON object."))
        with patch.dict(os.environ, {"TRANSLATION_ENGLISH_ONLY": "0"}):
            m._call_cohere("s", "prompt")
        self.assertIn("NOT:", m.cohere_client.chat.call_args.kwargs["messages"][1]["content"])

    def test_groq_reasoning_effort_low_for_gpt_oss_in_english_mode_with_400_fallback(self):
        m = self.make(("groq",))
        m.groq_models = ["openai/gpt-oss-120b", "qwen/qwen3.8-27b"]
        m._record_success = Mock()
        create = m.groq_client = Mock()
        rejected = Exception("Unknown parameter: reasoning_effort")
        rejected.status_code = 400
        ok = Mock()
        ok.parse.return_value.choices = [Mock(message=Mock(content="{}"))]
        ok.headers = {}
        raw = create.chat.completions.with_raw_response.create
        raw.side_effect = [rejected, ok]
        with patch.dict(os.environ, ON):
            m._call_groq("s", "u", max_output_tokens=1300)
        first, second = raw.call_args_list[0].kwargs, raw.call_args_list[1].kwargs
        self.assertEqual(first["reasoning_effort"], "low")
        self.assertNotIn("reasoning_effort", second)
        self.assertEqual(first["max_tokens"], 1300)
        raw.reset_mock(side_effect=True)
        raw.return_value = ok
        with patch.dict(os.environ, {"TRANSLATION_ENGLISH_ONLY": "0"}):
            os.environ.pop("GROQ_REASONING_EFFORT", None)
            m._call_groq("s", "u")
        self.assertNotIn("reasoning_effort", raw.call_args.kwargs)

    def test_nvidia_timeout_default_20_in_english_mode(self):
        m = self.make()
        m.nvidia_models, m.nvidia_base_url, m.nvidia_key = ["m"], "http://x", "k"
        resp = MagicMock()
        resp.json.return_value = {"choices": [{"message": {"content": "{}"}}]}
        with patch.dict(os.environ, ON), patch("core.llm_manager.requests.post", return_value=resp) as post:
            os.environ.pop("NVIDIA_TIMEOUT_SECONDS", None)
            m._call_nvidia("s", "u")
        self.assertEqual(post.call_args.kwargs["timeout"], 20.0)


if __name__ == "__main__":
    unittest.main()
