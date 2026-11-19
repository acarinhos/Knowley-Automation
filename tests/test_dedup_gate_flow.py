import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from core import generator
from core.question_ledger import DedupGate, DuplicateQuestionError, QuestionLedger
from tests.test_question_types import content, payload
from worker import GenerationOptions, run_generation
from tests.test_worker_generation import FakeManager, fake_question
from core.sheet_algorithm import SheetAlgorithmRepository


def run_generator(llm_payloads, gate):
    manager = Mock()
    manager.generate_trivia.side_effect = [{**p, "_provider": "gemini"} for p in llm_payloads]
    planner = MagicMock()
    planner.create_plan.return_value = SimpleNamespace(
        scope="global", target_country=None, target_country_credit=1, is_global_eligible=True
    )
    balancer = MagicMock()
    balancer.get_balanced_score_for_level.return_value = 5
    repo = MagicMock()
    repo.country_code.return_value = "GL"
    repo.question_languages.return_value = ["en"]
    planner.sheet_repository = repo
    translate = MagicMock(side_effect=lambda source, lang, langs, **kw: ({"en": source}, "P"))
    with patch.object(generator, "translate_localized_content", translate), \
         patch("core.sheet_algorithm.get_sheet_algorithm_repository", return_value=repo), \
         patch("core.option_balancer.get_option_balancer") as get_balancer:
        get_balancer.return_value.balance_question.side_effect = lambda question: question
        kwargs = dict(
            primary_category="Bilim", target_subcategory="Astronomi", languages=["en"], llm_manager=manager,
            generation_planner=planner, difficulty_balancer=balancer, base_difficulty="Orta", target_score=5,
            dedup_gate=gate,
        )
        try:
            return generator.generate_question_with_fallback(**kwargs), manager, translate, None
        except Exception as err:  # noqa: BLE001
            return None, manager, translate, err


def other_payload():
    opts = {"A": "Mars", "B": "Venus", "C": "Earth", "D": "Jupiter"}
    return payload(correct_answer="A", translations={"en": content("Which planet is called the red planet?", opts)})


class GeneratorGateTests(unittest.TestCase):
    def setUp(self):
        self.ledger = QuestionLedger(path=None, threshold=0.8)
        self.ledger.add_doc("questions", "old1", {
            "correct_answer": "A",
            "translations": {"en": {"question": "Which planet is largest?", "options": {"A": "Jupiter"}}},
        })
        self.rejected = []
        self.gate = DedupGate(self.ledger, on_reject=self.rejected.append)

    def test_duplicate_is_rejected_before_translation_then_retried_with_hint(self):
        q, manager, translate, err = run_generator([payload(), other_payload()], self.gate)
        self.assertIsNone(err)
        self.assertEqual(translate.call_count, 1)  # the duplicate never reached translation
        self.assertEqual(len(self.rejected), 1)
        self.assertEqual(self.rejected[0].similar_id, "old1")
        second_prompt = manager.generate_trivia.call_args_list[1].args[1]
        self.assertIn("zaten var", second_prompt)
        self.assertIn("Which planet is largest?", second_prompt)
        self.assertEqual(q.translations["en"].question, "Which planet is called the red planet?")

    def test_gives_up_after_bounded_attempts_with_duplicate_error_and_no_translation(self):
        q, manager, translate, err = run_generator([payload()] * 3, self.gate)
        self.assertIsInstance(err, DuplicateQuestionError)
        self.assertEqual(manager.generate_trivia.call_count, 3)
        translate.assert_not_called()

    def test_no_gate_means_old_behaviour(self):
        q, manager, translate, err = run_generator([payload()], None)
        self.assertIsNone(err)
        self.assertEqual(translate.call_count, 1)


class WorkerGateTests(unittest.TestCase):
    def test_worker_counts_exhausted_duplicate_and_continues(self):
        events = []
        options = GenerationOptions(
            question_count=1, generation_mode="basic", difficulty="Orta", combo_percent=0, sleep_between_requests=0,
            max_retries=3, write_to_firestore=False, visual_questions_enabled=False,
        )
        good = fake_question(primary_category="Genel", target_subcategory="Genel", visual_question=False)
        with patch("worker.generate_question_with_fallback", side_effect=[DuplicateQuestionError("old1", 0.9, "q"), good]):
            summary = run_generation(
                options, repository=SheetAlgorithmRepository(), llm_manager=FakeManager(), on_event=events.append,
            )
        self.assertEqual(summary["produced"], 1)
        self.assertEqual(summary["duplicates"], 1)

    def test_mock_mode_gets_in_memory_gate_and_commits(self):
        options = GenerationOptions(
            question_count=1, generation_mode="basic", difficulty="Orta", combo_percent=0, sleep_between_requests=0,
            write_to_firestore=False, visual_questions_enabled=False,
        )
        good = fake_question(primary_category="Genel", target_subcategory="Genel", visual_question=False)
        seen = {}

        def fake(**kwargs):
            seen["gate"] = kwargs["dedup_gate"]
            gate = kwargs["dedup_gate"]
            gate.check(SimpleNamespace(correct_answer="A", translations={"en": SimpleNamespace(
                question="Who wrote Hamlet in London?", options={"A": "Shakespeare"})}), "en")
            seen["ledger"] = gate.ledger
            return good

        with patch.dict("os.environ", {"DEDUP_ENABLED": "1"}), patch("worker.generate_question_with_fallback", side_effect=fake):
            summary = run_generation(options, repository=SheetAlgorithmRepository(), llm_manager=FakeManager())
        self.assertEqual(summary["produced"], 1)
        self.assertIsNone(seen["ledger"].path)  # mock mode never writes the local file
        self.assertEqual(len(seen["ledger"]), 1)  # committed in-session

    def test_ledger_disabled_by_env(self):
        options = GenerationOptions(
            question_count=1, generation_mode="basic", difficulty="Orta", combo_percent=0, sleep_between_requests=0,
            write_to_firestore=False, visual_questions_enabled=False,
        )
        good = fake_question(primary_category="Genel", target_subcategory="Genel", visual_question=False)
        with patch.dict("os.environ", {"DEDUP_ENABLED": "0"}), \
             patch("worker.generate_question_with_fallback", return_value=good) as gen:
            run_generation(options, repository=SheetAlgorithmRepository(), llm_manager=FakeManager())
        self.assertIsNone(gen.call_args.kwargs["dedup_gate"])


if __name__ == "__main__":
    unittest.main()
