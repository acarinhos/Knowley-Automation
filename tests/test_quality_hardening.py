"""Pre-production hardening: answer-key check (K1), language/echo leaks (Y1), same-answer dedup (Y2), in-flight topic
reservation (Y3), weak-model exclusion + 402 (O1), ledger re-read (O3). Mock only: no Firestore, network or LLM."""
import json
import os
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, Mock, patch

from core.answer_verifier import AnswerRejected, verify_answer
from core.llm_manager import MultiLLMManager, ProviderCallError
from core.question_gate import validate_question
from core.question_ledger import DedupGate, DuplicateQuestionError, Fingerprint, QuestionLedger
from core.text_quality import answer_key_mismatch, clean_topic_entity, language_leaks, looks_turkish
from core.topic_diversity import TopicDiversityTracker, avoid_line, topic_terms
from tests.test_question_gate import codes, doc
from tests.test_question_types import content


def en_doc(question, options, answer, **over):
    d = doc(correct_answer=answer, translations={"en": content(question, options, **over)}, supported_languages=["en"])
    d.pop("correct_option", None)
    return d


EIFFEL = dict(
    question="Which 19th-century spiral-free iron landmark stands in Paris?",
    options={"A": "Eiffel Tower", "B": "Great Wall of China", "C": "Colosseum", "D": "Big Ben"},
    explanation="The Eiffel Tower, completed in 1889, is the wrought-iron landmark of Paris.",
)


class AnswerKeyTests(unittest.TestCase):
    def test_eiffel_great_wall_regression_is_caught(self):
        self.assertIn("supports A", answer_key_mismatch(content(**EIFFEL), "B"))
        ok, issues = validate_question(en_doc(EIFFEL["question"], EIFFEL["options"], "B", explanation=EIFFEL["explanation"]), "multiple_choice")
        self.assertFalse(ok)
        self.assertIn("answer_key_mismatch", codes(issues))

    def test_correct_key_and_unrelated_explanation_pass(self):
        self.assertIsNone(answer_key_mismatch(content(**EIFFEL), "A"))
        vague = dict(EIFFEL, explanation="It was built for a world fair.")
        self.assertIsNone(answer_key_mismatch(content(**vague), "B"))  # nothing names another option: not suspicious
        both = dict(EIFFEL, explanation="Unlike the Eiffel Tower, the Great Wall of China is not in Paris.")
        self.assertIsNone(answer_key_mismatch(content(**both), "B"))  # correct answer is mentioned

    def test_switch_off(self):
        with patch.dict(os.environ, {"ANSWER_KEY_CHECK": "0"}):
            ok, _ = validate_question(en_doc(EIFFEL["question"], EIFFEL["options"], "B", explanation=EIFFEL["explanation"]), "multiple_choice")
        self.assertTrue(ok)


class VerifierTests(unittest.TestCase):
    C = dict(question="q", options={"A": "x", "B": "y"}, explanation="e")

    def mgr(self, result):
        m = Mock()
        m.generate_trivia.side_effect = result if isinstance(result, Exception) else None
        if not isinstance(result, Exception):
            m.generate_trivia.return_value = result
        return m

    def test_incorrect_and_uncertain_reject_correct_passes(self):
        with self.assertRaises(AnswerRejected):
            verify_answer(self.mgr({"verdict": "incorrect", "reason": "x"}), self.C, "A")
        with self.assertRaises(AnswerRejected):
            verify_answer(self.mgr({"verdict": "uncertain"}), self.C, "A")
        self.assertEqual(verify_answer(self.mgr({"verdict": "correct"}), self.C, "A"), "correct")
        with patch.dict(os.environ, {"QUESTION_VERIFY_STRICT": "0"}):
            self.assertIsNone(verify_answer(self.mgr({"verdict": "uncertain"}), self.C, "A"))

    def test_verifier_failure_is_skipped_never_fatal_and_claude_not_default(self):
        self.assertIsNone(verify_answer(self.mgr(RuntimeError("limit")), self.C, "A"))
        m = self.mgr({"verdict": "correct"})
        verify_answer(m, self.C, "A")
        self.assertNotIn("claude", m.generate_trivia.call_args.kwargs["providers"])
        self.assertTrue(m.generate_trivia.call_args.kwargs["fast"])

    def test_manager_providers_restriction(self):
        with patch.dict(os.environ, {"NVIDIA_API_KEY": "x", "COHERE_API_KEY": "y"}):
            for name in ("LLM_ALLOWED_PROVIDERS", "LLM_PRIMARY_PROVIDER", "TRANSLATION_ENGLISH_ONLY"):
                os.environ.pop(name, None)
            with patch("core.llm_manager.claude_ready", return_value=False):
                m = MultiLLMManager()
        m._call_nvidia, m._call_cohere = Mock(return_value='{"a": 1}'), Mock(return_value='{"a": 1}')
        self.assertEqual(m.generate_trivia("s", "u", providers=["nvidia"])["_provider"], "nvidia")
        m._call_cohere.assert_not_called()
        with self.assertRaises(RuntimeError):
            m.generate_trivia("s", "u", providers=["claude"])


class LanguageLeakTests(unittest.TestCase):
    def test_turkish_detection(self):
        self.assertTrue(looks_turkish("Bu bir ipucu ve cevabı açıklamayan kısa bir not"))
        self.assertTrue(looks_turkish("Soru kökündeki anahtar ifade için"))
        self.assertFalse(looks_turkish("The Eiffel Tower was completed in 1889 for the World's Fair"))
        self.assertFalse(looks_turkish("Çatalhöyük"))
        self.assertFalse(looks_turkish("Café Münster"))

    def test_schema_echo_and_junk_entities_dropped(self):
        for bad in ("Age of Exploration, Global, 4-6 words",
                    "Sorunun ana konusu olan tek varlık/kavram, İngilizce, 1-4 kelime",
                    "...", "x", "one two three four five six", "Bu soru için bir konu"):
            self.assertIsNone(clean_topic_entity(bad), bad)
        for good in ("Saturn", "Treaty of Versailles", "Washington, D.C."):
            self.assertEqual(clean_topic_entity(good), good)

    def test_topic_terms_never_records_dirty_entity(self):
        q = {"topic_entity": "Age of Exploration, Global, 4-6 words", "correct_answer": "A",
             "translations": {"en": {"keyword": "Voyages", "options": {"A": "Magellan"}}}}
        self.assertEqual(topic_terms(q), ["Voyages", "Magellan"])
        q["translations"]["en"]["keyword"] = "Kilit ifade için bir"  # Turkish keyword is filtered too
        self.assertEqual(topic_terms(q), ["Magellan"])

    def test_gate_rejects_turkish_hint_and_keeps_valid_english(self):
        turkish = en_doc("Which planet is largest?", {"A": "Jupiter", "B": "Mars", "C": "Venus", "D": "Earth"}, "A",
                         hint="Bu gezegen çok büyük ve gaz devi olarak bilinir")
        ok, issues = validate_question(turkish, "multiple_choice")
        self.assertFalse(ok)
        self.assertIn("language_leak", codes(issues))
        self.assertEqual(language_leaks(content("q", {"A": "a"}, hint="It is huge")), [])
        with patch.dict(os.environ, {"LANG_LEAK_CHECK": "0"}):
            self.assertNotIn("language_leak", codes(validate_question(turkish, "multiple_choice")[1]))


def fp(question, answer, scope=("bilim", "astronomi")):
    return Fingerprint(question, answer, "en", "multiple_choice", scope)


class SameAnswerDedupTests(unittest.TestCase):
    def ledger(self, **kw):
        led = QuestionLedger(path=None)
        for k, v in kw.items():
            setattr(led, k, v)
        return led

    def test_mercury_containment_regression(self):
        led = self.ledger()
        led.check_and_reserve(fp("Which planet is closest to the Sun?", "Mercury"))
        with self.assertRaises(DuplicateQuestionError):
            led.check_and_reserve(fp("Which is the planet closest to the Sun?", "Mercury"))
        led.check_and_reserve(fp("Which Roman god was the messenger of the gods?", "Mercury"))  # different question, same answer

    def test_jaws_paraphrase_is_duplicate_and_distinct_angles_pass(self):
        led = self.ledger()
        led.check_and_reserve(fp("1975 Spielberg film features a great white shark", "Jaws"))
        with self.assertRaises(DuplicateQuestionError):
            led.check_and_reserve(fp("Spielberg film from 1975 is about a great white shark", "Jaws"))
        led.check_and_reserve(fp("Who ruled the Greek gods from Mount Olympus?", "Zeus"))
        with self.assertRaises(DuplicateQuestionError):
            led.check_and_reserve(fp("Who ruled the Greek gods on Mount Olympus?", "Zeus"))
        led.check_and_reserve(fp("Which Greek god hurled lightning bolts?", "Zeus"))
        led.check_and_reserve(fp("Which Titan holds up the sky?", "Atlas"))
        led.check_and_reserve(fp("Atlas holds up the sky; which mythological race is he?", "Titan"))  # reversed question
        led.check_and_reserve(fp("Capital of France?", "Paris"))
        with self.assertRaises(DuplicateQuestionError):
            led.check_and_reserve(fp("What is the capital of France?", "Paris"))

    def test_by_answer_index_does_not_leak_on_release(self):
        led = self.ledger()
        for i in range(300):
            led.release(led.check_and_reserve(fp(f"Unique question number {i} topic{i}?", "Zeus")))
        self.assertEqual(sum(len(v) for v in led._by_answer.values()), 0)
        led.check_and_reserve(fp("A committed zeus question alpha?", "Zeus"))
        self.assertEqual(sum(len(v) for v in led._by_answer.values()), 1)

    def test_different_angle_same_answer_and_swapped_entity_stay_distinct(self):
        led = self.ledger()
        led.check_and_reserve(fp("Which planet is the largest?", "Jupiter"))
        led.check_and_reserve(fp("Which planet has the Great Red Spot?", "Jupiter"))
        led.check_and_reserve(fp("What is the largest country in the world by area?", "Russia"))
        led.check_and_reserve(fp("What is the largest country in Europe by area?", "Russia"))

    def test_answer_cap_per_scope_numeric_exempt_and_disable(self):
        led = self.ledger(max_same_answer=3)
        topics = ["moon landing", "volcano eruption", "ocean tide", "star birth"]
        for i, t in enumerate(topics[:3]):
            led.check_and_reserve(fp(f"Zeus ruled which {t} pantheon {i}?", "Zeus"))
        with self.assertRaises(DuplicateQuestionError) as ctx:
            led.check_and_reserve(fp("Who threw thunderbolts in Greek myth?", "Zeus"))
        self.assertIn("Zeus".casefold(), ctx.exception.text.casefold())
        led.check_and_reserve(fp("Who threw thunderbolts in Greek myth?", "Zeus", scope=("tarih", "mitoloji")))  # other scope
        for i in range(5):
            led.check_and_reserve(fp(f"How many sides does shape number {i} have?", "7"))  # numbers exempt
        off = self.ledger(max_same_answer=0)
        for i in range(6):
            off.check_and_reserve(fp(f"Entirely different question about topic {i} alpha{i} beta{i}?", "Zeus"))

    def test_scope_survives_reload_and_released_reservation_does_not_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "l.jsonl")
            led = QuestionLedger(path=path, threshold=0.8)
            led.max_same_answer = 1
            token = led.check_and_reserve(fp("First unique zeus question alpha?", "Zeus"))
            led.commit(token, "d1")
            led.close()
            again = QuestionLedger(path=path)
            again.max_same_answer = 1
            with self.assertRaises(DuplicateQuestionError):
                again.check_and_reserve(fp("Second unrelated zeus thing beta gamma?", "Zeus"))
            again.check_and_reserve(fp("Third zeus other scope delta?", "Zeus", scope=("x", "y")))
            again.close()

    def test_reread_picks_up_other_process_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "l.jsonl")
            with patch.dict(os.environ, {"DEDUP_REREAD_S": "0.001"}):
                mine = QuestionLedger(path=path)
                other = QuestionLedger(path=path)
                other.commit(other.check_and_reserve(fp("Who wrote the play Hamlet in England?", "Shakespeare")), "o1")
                import time
                time.sleep(0.01)
                with self.assertRaises(DuplicateQuestionError):
                    mine.check_and_reserve(fp("Who wrote the play Hamlet in England?", "Shakespeare"))
                mine.close()
                other.close()


class InFlightTopicTests(unittest.TestCase):
    def test_parallel_jobs_cannot_share_an_entity(self):
        t = TopicDiversityTracker()
        results, barrier = [], threading.Barrier(6)

        def job():
            barrier.wait()
            try:
                t.reserve("Sanat", "Sinema", "Jaws")
                results.append("ok")
            except DuplicateQuestionError:
                results.append("dup")

        threads = [threading.Thread(target=job) for _ in range(6)]
        [x.start() for x in threads]
        [x.join() for x in threads]
        self.assertEqual(sorted(results), ["dup"] * 5 + ["ok"])

    def test_release_frees_and_wings_jaws_regression_through_gates(self):
        t, led = TopicDiversityTracker(), QuestionLedger(path=None)
        cand = lambda q, a, e: {"translations": {"en": {"question": q, "options": {"A": a}}}, "correct_answer": "A", "topic_entity": e}
        g1 = DedupGate(led, scope=("Sanat", "Sinema"), topic_tracker=t)
        g2 = DedupGate(led, scope=("Sanat", "Sinema"), topic_tracker=t)
        g1.check(cand("Which film features a giant shark attacking a beach town?", "Jaws", "Jaws"), "en")
        with self.assertRaises(DuplicateQuestionError):
            g2.check(cand("Spielberg directed which 1975 summer thriller about a shark?", "Jaws film", "Jaws"), "en")
        self.assertIn("Jaws", t.recent("Sanat", "Sinema"))  # in-flight shows in the avoid list
        g1.release()
        g2.check(cand("Which 1927 film won the first Best Picture Oscar?", "Wings", "Wings"), "en")
        g2.commit("d2", "questions")
        self.assertIn("Wings", t.recent("Sanat", "Sinema"))  # committed -> recorded, reservation gone
        g3 = DedupGate(led, scope=("Sanat", "Sinema"), topic_tracker=t)
        with self.assertRaises(DuplicateQuestionError):  # recorded topics are rejected by default
            g3.check(cand("Which 1927 aviation film was the Academy's first big winner?", "Some other", "Wings"), "en")
        with patch.dict(os.environ, {"TOPIC_REJECT_RECORDED": "0"}):
            g3.check(cand("Which 1927 aviation film was the Academy's first big winner?", "Some other", "Wings"), "en")
        g3.release()

    def test_switch_off_and_ledger_token_released_on_topic_clash(self):
        t, led = TopicDiversityTracker(), QuestionLedger(path=None)
        t.reserve("A", "B", "Jaws")
        cand = {"translations": {"en": {"question": "Brand new question about sharks and beaches?", "options": {"A": "Jaws"}}}, "correct_answer": "A", "topic_entity": "Jaws"}
        gate = DedupGate(led, scope=("A", "B"), topic_tracker=t)
        with self.assertRaises(DuplicateQuestionError):
            gate.check(cand, "en")
        self.assertEqual(len(led), 0)  # ledger reservation rolled back
        with patch.dict(os.environ, {"TOPIC_INFLIGHT_RESERVE": "0"}):
            gate.check(cand, "en")
        gate.release()

    def test_seed_is_wide_sorted_and_avoid_line_longer(self):
        t = TopicDiversityTracker()
        old, new = {"created_at": "2026-01-01", "topic_entity": "Oldest"}, {"created_at": "2026-06-01", "topic_entity": "Newest"}
        db = MagicMock()
        db.collection().where().limit().stream.return_value = [MagicMock(to_dict=lambda d=new: d), MagicMock(to_dict=lambda d=old: d)]
        t.seed_from_db(db, "A", "B")
        db.collection().where().limit.assert_called_with(200)
        self.assertEqual(t.recent("A", "B"), ["Newest", "Oldest"])
        for i in range(30):
            t.record("A", "B", [f"Entity number {i}"])
        self.assertGreater(len(avoid_line(t, "A", "B").split(",")), 20)


class ProviderQualityTests(unittest.TestCase):
    def manager(self, env):
        base = {"COHERE_API_KEY": "y", "LLM_ALLOWED_PROVIDERS": "cohere"}
        with patch.dict(os.environ, {**base, **env}):
            for name in ("COHERE_MODELS", "LLM_EXCLUDED_MODELS"):
                if name not in env:
                    os.environ.pop(name, None)
            return MultiLLMManager()

    def test_weak_model_excluded_in_english_only_mode_strong_kept(self):
        m = self.manager({"TRANSLATION_ENGLISH_ONLY": "1"})
        self.assertNotIn("command-r7b-12-2024", m.cohere_models)
        self.assertIn("command-a-03-2025", m.cohere_models)
        self.assertIn("command-r-08-2024", m.cohere_models)

    def test_default_off_mode_keeps_all_and_env_overrides(self):
        self.assertIn("command-r7b-12-2024", self.manager({"TRANSLATION_ENGLISH_ONLY": "0"}).cohere_models)
        m = self.manager({"TRANSLATION_ENGLISH_ONLY": "0", "LLM_EXCLUDED_MODELS": "command-a-03-2025"})
        self.assertNotIn("command-a-03-2025", m.cohere_models)

    def test_provider_without_models_is_not_registered(self):
        with patch.dict(os.environ, {"NVIDIA_API_KEY": "x", "COHERE_API_KEY": "y", "LLM_ALLOWED_PROVIDERS": "nvidia,cohere",
                                     "LLM_EXCLUDED_MODELS": ",".join(MultiLLMManager.COHERE_MODELS)}):
            os.environ.pop("COHERE_MODELS", None)
            m = MultiLLMManager()
        self.assertEqual(m.providers, ["nvidia"])

    def test_402_disables_permanently_and_state_is_logged(self):
        m = self.manager({})
        m.providers = ["cohere", "nvidia"]
        m._call_cohere = Mock(side_effect=ProviderCallError("cohere", Exception("HTTP 402 payment required")))
        m._call_nvidia = Mock(return_value='{"a": 1}')
        m.generate_trivia("s", "u")
        m.generate_trivia("s", "u")
        self.assertEqual(m._call_cohere.call_count, 1)  # never retried
        self.assertTrue(m.provider_state()["cohere"].startswith("disabled"))
        self.assertEqual(m.provider_state()["nvidia"], "ready")
        m.log_provider_state()  # must not raise or expose keys


if __name__ == "__main__":
    unittest.main()
