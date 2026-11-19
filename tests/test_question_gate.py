import copy
import unittest
from unittest.mock import MagicMock, patch

from core import question_gate as gate
from core.question_gate import QuarantineResult, check_in_memory, validate_question
from tests.test_question_types import payload
from tests.test_worker_generation import FakeManager
from core.sheet_algorithm import SheetAlgorithmRepository
from worker import GenerationOptions, run_generation, save_worker_question


def doc(qtype="multiple_choice", **over):
    data = payload(qtype, categories=["Tarih"], sub_categories=["Siyasi Tarih"], difficulty="Orta", scope="global",
                   target_country="Global", target_country_code="GL", duration_local=15, duration_global=15, duration_seconds=15)
    data.update(over)
    return data


def codes(issues, severity="severe"):
    return {i.code for i in issues if i.severity == severity}


def bad_doc(qtype="multiple_choice"):
    return doc(qtype, categories=["Bilim"])  # category outside the taxonomy -> severe


class ValidatorTests(unittest.TestCase):
    def check(self, expected, qtype="multiple_choice", **over):
        ok, issues = validate_question(doc(qtype, **over), qtype)
        self.assertFalse(ok, issues)
        self.assertIn(expected, codes(issues))

    def test_valid_docs_pass_for_each_type(self):
        for qtype in ("multiple_choice", "true_false", "fill_blank"):
            ok, issues = validate_question(doc(qtype), qtype)
            self.assertTrue(ok, issues)

    def test_unknown_and_missing_category(self):
        self.check("unknown_category", categories=["Bilim"])
        self.check("missing_category", categories=[])

    def test_unknown_subcategory_is_only_soft(self):
        ok, issues = validate_question(doc(sub_categories=["Uydurma Alt"]), "multiple_choice")
        self.assertTrue(ok)
        self.assertIn("unknown_subcategory", codes(issues, "soft"))

    def test_scope_difficulty_and_country(self):
        self.check("bad_scope", scope="regional")
        self.check("local_without_country", scope="local", target_country="Global")
        self.check("bad_difficulty", difficulty="Imkansiz")
        self.check("bad_difficulty", difficulty_local_score=11)

    def test_correct_answer(self):
        self.check("bad_correct_answer", correct_answer="E")
        self.check("bad_correct_answer", correct_option="B")
        self.check("bad_correct_answer", qtype="true_false", correct_answer="C")

    def test_type_mismatch_and_option_shapes(self):
        ok, issues = validate_question(doc("true_false"), "multiple_choice")
        self.assertFalse(ok)
        self.assertIn("bad_question_type", codes(issues))
        d = doc("true_false")
        d["translations"]["en"]["options"]["C"] = "Maybe"
        self.assertIn("bad_options", codes(validate_question(d, "true_false")[1]))
        d = doc()
        del d["translations"]["en"]["options"]["D"]
        self.assertIn("bad_options", codes(validate_question(d, "multiple_choice")[1]))

    def test_empty_duplicate_and_placeholder(self):
        d = doc(); d["translations"]["en"]["options"]["B"] = "  "
        self.assertIn("empty_option", codes(validate_question(d, "multiple_choice")[1]))
        d = doc(); d["translations"]["en"]["question"] = ""
        self.assertIn("empty_question", codes(validate_question(d, "multiple_choice")[1]))
        d = doc(); d["translations"]["en"]["options"]["B"] = "jupiter"
        self.assertIn("duplicate_options", codes(validate_question(d, "multiple_choice")[1]))
        d = doc(); d["translations"]["en"]["question"] = "_probe which planet?"
        self.assertIn("placeholder_residue", codes(validate_question(d, "multiple_choice")[1]))

    def test_spanish_todo_is_not_a_placeholder(self):
        d = doc(); d["translations"]["en"]["question"] = "¿Cuál es la consola más vendida en todo el mundo?"
        self.assertTrue(validate_question(d, "multiple_choice")[0])

    def test_translations_missing_or_incomplete(self):
        self.check("missing_translations", translations={})
        self.check("missing_translations", supported_languages=["en", "tr"])

    def test_non_source_locale_duplicate_options_is_soft(self):
        d = doc()
        d["translations"]["tr"] = copy.deepcopy(d["translations"]["en"])
        d["translations"]["tr"]["options"]["B"] = "jupiter"
        ok, issues = validate_question(d, "multiple_choice")
        self.assertTrue(ok)
        self.assertIn("duplicate_options", codes(issues, "soft"))

    def test_fill_blank_tf_and_visual(self):
        d = doc("fill_blank"); d["translations"]["en"]["question"] = "No blank here"
        self.assertIn("bad_blank_marker", codes(validate_question(d, "fill_blank")[1]))
        d = doc("true_false"); d["translations"]["en"]["binary_fallback"]["is_true"] = False
        self.assertIn("tf_inconsistent", codes(validate_question(d, "true_false")[1]))
        self.check("visual_without_image", is_visual_question=True, question_image_url=None)

    def test_hash_mismatch_is_soft(self):
        ok, issues = validate_question(doc(question_hash="deadbeef"), "multiple_choice")
        self.assertTrue(ok)
        self.assertIn("hash_mismatch", codes(issues, "soft"))


class SaveGateTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.dict("os.environ", {"QUARANTINE_ENABLED": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def db(self):
        db = MagicMock()
        db.collection.return_value.document.return_value.get.return_value.exists = False
        return db

    @staticmethod
    def names(db):
        return [c.args[0] for c in db.collection.call_args_list]

    def test_valid_doc_goes_to_production_only(self):
        db = self.db()
        self.assertTrue(save_worker_question(db, doc()))
        self.assertIn("questions", self.names(db))
        self.assertNotIn("quarantine_questions", self.names(db))

    def test_severe_doc_is_quarantined_and_never_written_to_production(self):
        db = self.db()
        result = save_worker_question(db, bad_doc())
        self.assertIsInstance(result, QuarantineResult)
        self.assertFalse(result)
        self.assertTrue(result.written)
        self.assertEqual(set(self.names(db)), {"quarantine_questions"})
        saved = db.collection.return_value.document.return_value.set.call_args.args[0]
        self.assertIn("unknown_category", saved["_quarantine_reason"])
        self.assertEqual(saved["_original_collection"], "questions")
        self.assertIn("_quarantined_at", saved)
        self.assertTrue(saved["_quarantine_errors"])

    def test_typed_doc_records_its_original_collection(self):
        db = self.db()
        save_worker_question(db, bad_doc("true_false"))
        saved = db.collection.return_value.document.return_value.set.call_args.args[0]
        self.assertEqual(saved["_original_collection"], "tfquestions")

    def test_quarantine_write_failure_never_touches_production_and_does_not_raise(self):
        db = self.db()
        db.collection.return_value.document.return_value.set.side_effect = RuntimeError("firestore down")
        result = save_worker_question(db, bad_doc())
        self.assertIsInstance(result, QuarantineResult)
        self.assertFalse(result.written)
        self.assertEqual(set(self.names(db)), {"quarantine_questions"})

    def test_env_switch_disables_gate(self):
        with patch.dict("os.environ", {"QUARANTINE_ENABLED": "0"}):
            db = self.db()
            self.assertIs(save_worker_question(db, bad_doc()), True)
            self.assertIn("questions", self.names(db))


class MemoryModeTests(unittest.TestCase):
    def test_memory_check_counts_without_db(self):
        with patch.dict("os.environ", {"QUARANTINE_ENABLED": "1"}):
            before = gate.memory_count()
            self.assertIsNone(check_in_memory(doc(), "multiple_choice"))
            result = check_in_memory(bad_doc(), "multiple_choice")
            self.assertIsInstance(result, QuarantineResult)
            self.assertFalse(result.written)
            self.assertEqual(gate.memory_count(), before + 1)
        with patch.dict("os.environ", {"QUARANTINE_ENABLED": "0"}):
            self.assertIsNone(check_in_memory(bad_doc(), "multiple_choice"))


class FakeModel:
    """Minimal model_dump-able question for run_generation."""

    def __init__(self, data):
        self.data = data
        self.translations = {"en": type("T", (), {"question": "Q?"})()}
        self.categories, self.sub_categories = ["Tarih"], ["Siyasi Tarih"]
        self.categories_meta = self.sub_categories_meta = []
        self.algorithm_source = None
        self.generation_provider = "FAKE"
        self.is_visual_question = False
        self.question_image_url = None

    def model_dump(self, by_alias=False):
        return copy.deepcopy(self.data)


def options(**over):
    base = dict(question_count=1, generation_mode="basic", difficulty="Orta", combo_percent=0, sleep_between_requests=0,
                max_retries=1, write_to_firestore=False, visual_questions_enabled=False)
    base.update(over)
    return GenerationOptions(**base)


class RunFlowTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.dict("os.environ", {"QUARANTINE_ENABLED": "1", "QUARANTINE_MAX_CONSECUTIVE": "2"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_with(self, questions, opts, db=None):
        events = []
        extra = {"db": db} if db is not None else {}
        with patch("worker.generate_question_with_fallback", side_effect=questions), \
             patch("worker.TopicDiversityTracker.seed_from_db"):
            summary = run_generation(opts, repository=SheetAlgorithmRepository(), llm_manager=FakeManager(),
                                     on_event=events.append, **extra)
        return summary, events

    def test_mock_mode_quarantines_then_retries_slot_and_produces(self):
        summary, events = self.run_with([FakeModel(bad_doc()), FakeModel(doc())], options())
        self.assertEqual(summary["quarantined"], 1)
        self.assertEqual(summary["produced"], 1)
        self.assertEqual(summary["duplicates"], 0)
        self.assertEqual([e["event"] for e in events].count("quarantined"), 1)

    def test_consecutive_quarantine_rotates_then_halts_without_looping_forever(self):
        summary, events = self.run_with([FakeModel(bad_doc()) for _ in range(40)], options(question_count=5))
        self.assertEqual(summary["produced"], 0)
        self.assertTrue(summary["stopped"])  # 2 * 3 consecutive quarantines -> stop
        self.assertEqual(summary["quarantined"], 6)
        self.assertTrue(any(e["event"] == "quarantined" and e.get("rotated") for e in events))

    def test_write_mode_quarantine_failure_does_not_stop_the_run(self):
        db = MagicMock()
        db.collection.return_value.document.return_value.get.return_value.exists = False
        db.collection.return_value.document.return_value.set.side_effect = [RuntimeError("down"), None]
        summary, events = self.run_with([FakeModel(bad_doc()), FakeModel(doc())], options(write_to_firestore=True), db=db)
        self.assertEqual(summary["quarantined"], 1)
        self.assertEqual(summary["produced"], 1)
        self.assertFalse([e for e in events if e["event"] == "quarantined"][0]["written"])


class FollowUpTests(unittest.TestCase):
    def test_braces_are_soft_and_cache_clear_exists(self):
        d = doc(); d["translations"]["en"]["question"] = "What is {{x}} in set notation?"
        ok, issues = validate_question(d, "multiple_choice")
        self.assertTrue(ok)
        self.assertIn("template_braces", codes(issues, "soft"))
        gate.clear_taxonomy_cache()
        self.assertTrue(validate_question(doc(), "multiple_choice")[0])

    def test_pre_translation_check_skips_final_doc_checks_but_catches_source_defects(self):
        d = doc(categories=["Bilim"], is_visual_question=True)
        self.assertTrue(validate_question(d, "multiple_choice", pre_translation=True)[0])
        d["translations"]["en"]["options"]["B"] = "Jupiter"
        ok, issues = validate_question(d, "multiple_choice", pre_translation=True)
        self.assertFalse(ok)
        self.assertEqual(codes(issues), {"duplicate_options"})

    def test_raw_difficulty_values_pass_pre_gate_but_final_gate_checks_repaired_doc(self):
        raw = doc(difficulty_local_score=0, difficulty_global_score=11, difficulty_local="hard")
        self.assertTrue(validate_question(raw, "multiple_choice", pre_translation=True)[0])
        self.assertFalse(validate_question(raw, "multiple_choice")[0])
        repaired = doc(difficulty_local_score=1, difficulty_global_score=10, difficulty_local="Zor")
        self.assertTrue(validate_question(repaired, "multiple_choice")[0])

    def test_generator_regenerates_defective_source_before_translation(self):
        from tests.test_dedup_gate_flow import run_generator, other_payload
        broken = payload()
        broken["translations"]["en"]["options"]["B"] = broken["translations"]["en"]["options"]["A"]
        with patch.dict("os.environ", {"QUARANTINE_ENABLED": "1"}):
            q, manager, translate, err = run_generator([broken, other_payload()], None)
        self.assertIsNone(err)
        self.assertEqual(manager.generate_trivia.call_count, 2)
        self.assertEqual(translate.call_count, 1)  # the broken one never reached translation

    def test_db_manager_save_is_gated_for_production_collections(self):
        from database.db_manager import save_question_to_firestore
        db = MagicMock()
        db.collection.return_value.document.return_value.get.return_value.exists = False
        with patch.dict("os.environ", {"QUARANTINE_ENABLED": "1"}):
            self.assertFalse(save_question_to_firestore(db, bad_doc()))
        self.assertEqual({c.args[0] for c in db.collection.call_args_list}, {"quarantine_questions"})


class HaltTests(RunFlowTests):
    def test_halt_reason_provider_and_halt_event(self):
        summary, events = self.run_with([FakeModel(bad_doc()) for _ in range(40)], options(question_count=5))
        self.assertEqual(summary["halt_reason"], "quarantine_streak")
        self.assertTrue(any(e["event"] == "quarantine_halt" for e in events))
        self.assertEqual([e for e in events if e["event"] == "quarantined"][0]["provider"], "FAKE")
        ok_summary, _ = self.run_with([FakeModel(doc())], options())
        self.assertIsNone(ok_summary["halt_reason"])


if __name__ == "__main__":
    unittest.main()
