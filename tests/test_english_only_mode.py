"""English-only mode (TRANSLATION_ENGLISH_ONLY): no translation, tagged docs, gate/dedup intact, API-first provider order.
Everything is mocked: no Firestore, no network, no LLM."""
import os
import unittest
from unittest.mock import MagicMock, Mock, patch

from core import english_only
from core.english_only import BATCH_FIELD, TAG_FIELD, TAG_PENDING, tag_document
from core.llm_manager import MultiLLMManager
from core.question_gate import QuarantineResult, validate_question
from scripts.list_en_only_pending import summarize
from tests.test_perf_normal_generation import SourceReuseTests
from tests.test_question_gate import bad_doc, doc
from worker import save_worker_question

ON = {"TRANSLATION_ENGLISH_ONLY": "1", "QUARANTINE_ENABLED": "1"}


def db_mock(exists=False):
    db = MagicMock()
    db.collection.return_value.document.return_value.get.return_value.exists = exists
    return db


def written(db):
    return db.collection.return_value.document.return_value.set.call_args.args[0]


class FlagTests(unittest.TestCase):
    def test_default_off_and_values(self):
        with patch.dict(os.environ):
            os.environ.pop("TRANSLATION_ENGLISH_ONLY", None)
            self.assertFalse(english_only.english_only_enabled())
            for value, expected in (("1", True), ("true", True), ("0", False), ("off", False), ("", False)):
                os.environ["TRANSLATION_ENGLISH_ONLY"] = value
                self.assertEqual(english_only.english_only_enabled(), expected, value)

    def test_tag_noop_when_off_and_tags_payload_when_on(self):
        d = {"payload": {}, "x": 1}
        with patch.dict(os.environ, {"TRANSLATION_ENGLISH_ONLY": "0"}):
            self.assertEqual(tag_document(d), {"payload": {}, "x": 1})
        with patch.dict(os.environ, {"TRANSLATION_ENGLISH_ONLY": "1", "ENGLISH_ONLY_BATCH": "2026-01-02T03:04:05Z"}):
            tag_document(d)
        for target in (d, d["payload"]):
            self.assertEqual(target[TAG_FIELD], TAG_PENDING)
            self.assertEqual(target[BATCH_FIELD], "2026-01-02T03:04:05Z")

    def test_default_batch_is_utc_timestamp_stable_per_process(self):
        with patch.dict(os.environ, {"ENGLISH_ONLY_BATCH": ""}):
            first = english_only.batch_id()
            self.assertRegex(first, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
            self.assertEqual(english_only.batch_id(), first)


class GeneratorStageTests(SourceReuseTests):
    def test_on_never_translates_and_keeps_english_only(self):
        translate = Mock(side_effect=AssertionError("translation must not run"))
        self._run_stage(translate, ON)
        translate.assert_not_called()
        self.assertEqual(self.candidate.supported_languages, ["en"])
        self.assertIsNone(self.candidate.translation_provider)
        self.assertEqual(list(self.candidate.translations), ["en"])

    def test_off_still_translates(self):
        translate = Mock(return_value=({"en": {"question": "q"}}, "P"))
        with patch.dict(os.environ):
            os.environ.pop("TRANSLATION_ENGLISH_ONLY", None)
            self._run_stage(translate)
        translate.assert_called_once()
        self.assertEqual(self.candidate.translation_provider, "P")


class SaveTests(unittest.TestCase):
    def english_doc(self, **over):
        return doc(supported_languages=["en"], **over)

    def test_gate_accepts_english_only_doc(self):
        ok, issues = validate_question(self.english_doc(), "multiple_choice")
        self.assertTrue(ok, issues)

    def test_on_writes_tag_and_english_only_doc(self):
        db = db_mock()
        with patch.dict(os.environ, {**ON, "ENGLISH_ONLY_BATCH": "B1"}):
            self.assertTrue(save_worker_question(db, self.english_doc()))
        saved = written(db)
        self.assertEqual((saved[TAG_FIELD], saved[BATCH_FIELD]), (TAG_PENDING, "B1"))
        self.assertEqual(saved["supported_languages"], ["en"])
        self.assertEqual(list(saved["translations"]), ["en"])

    def test_off_writes_no_tag(self):
        db = db_mock()
        with patch.dict(os.environ, {"QUARANTINE_ENABLED": "1", "TRANSLATION_ENGLISH_ONLY": "0"}):
            self.assertTrue(save_worker_question(db, doc()))
        self.assertNotIn(TAG_FIELD, written(db))
        self.assertNotIn(BATCH_FIELD, written(db))

    def test_dedup_still_skips_existing(self):
        db = db_mock(exists=True)
        with patch.dict(os.environ, ON):
            self.assertIs(save_worker_question(db, self.english_doc()), False)
        db.collection.return_value.document.return_value.set.assert_not_called()

    def test_quarantine_still_catches_severe_defects(self):
        db = db_mock()
        with patch.dict(os.environ, ON):
            result = save_worker_question(db, bad_doc())
        self.assertIsInstance(result, QuarantineResult)
        self.assertEqual({c.args[0] for c in db.collection.call_args_list}, {"quarantine_questions"})


class DbManagerAndImporterTests(unittest.TestCase):
    def save(self, **kwargs):
        from database.db_manager import save_question_to_firestore
        db = db_mock()
        with patch.dict(os.environ, ON):
            save_question_to_firestore(db, doc(supported_languages=["en"]), **kwargs)
        return db

    def test_default_path_is_tagged(self):
        self.assertEqual(written(self.save())[TAG_FIELD], TAG_PENDING)

    def test_explicit_collection_path_is_not_tagged(self):
        self.assertNotIn(TAG_FIELD, written(self.save(collection_name="dbquestions")))

    def test_quarantined_doc_carries_tag(self):
        db = db_mock()
        with patch.dict(os.environ, ON):
            save_worker_question(db, bad_doc())
        self.assertEqual(written(db)[TAG_FIELD], TAG_PENDING)

    def test_importer_skips_translation_when_on_and_translates_when_off(self):
        from core import external_importer as imp
        def q():
            return {"supported_languages": ["en"], "translations": {"en": {"question": "q"}}, "import_audit": {}}
        fake = Mock(return_value=({"en": {"question": "q"}, "tr": {"question": "t"}}, "P"))
        with patch("core.translation_service.translate_localized_content", fake):
            with patch.dict(os.environ, ON):
                out = imp.enrich_question_translations(q())
            fake.assert_not_called()
            self.assertEqual(out["supported_languages"], ["en"])
            self.assertEqual(out["import_audit"]["translation_status"], "skipped_english_only")
            with patch.dict(os.environ, {"TRANSLATION_ENGLISH_ONLY": "0"}):
                out = imp.enrich_question_translations(q())
            fake.assert_called_once()
            self.assertEqual(out["supported_languages"], ["en", "tr"])
            self.assertEqual(out["import_audit"]["translation_status"], "complete")


class ProviderOrderTests(unittest.TestCase):
    def manager(self, env):
        with patch.dict(os.environ, {"NVIDIA_API_KEY": "x", "COHERE_API_KEY": "y", **env}):
            for name in ("LLM_ALLOWED_PROVIDERS", "LLM_PRIMARY_PROVIDER", "LLM_LAST_RESORT_PROVIDERS"):
                if name not in env:
                    os.environ.pop(name, None)
            m = MultiLLMManager()
        m.providers = ["claude", "nvidia", "cohere"]  # claude first in rotation on purpose
        return m

    def order(self, m, env):
        with patch.dict(os.environ, env):
            return m._health_ordered_providers()

    def test_on_claude_last_even_when_first_in_rotation(self):
        m = self.manager(ON)
        self.assertEqual(self.order(m, ON)[-1], "claude")

    def test_off_order_unchanged(self):
        m = self.manager({})
        self.assertEqual(self.order(m, {"TRANSLATION_ENGLISH_ONLY": "0"})[0], "claude")

    def test_on_api_first_then_claude_takes_over_on_failure(self):
        m = self.manager(ON)
        m._call_nvidia = Mock(side_effect=RuntimeError("limit"))
        m._call_cohere = Mock(side_effect=RuntimeError("limit"))
        m._call_claude = Mock(return_value='{"a": 1}')
        with patch.dict(os.environ, ON):
            res = m.generate_trivia("s", "u")
        self.assertEqual(res["_provider"], "claude")
        self.assertTrue(m._call_nvidia.called and m._call_cohere.called)

    def test_on_api_success_never_calls_claude(self):
        m = self.manager(ON)
        m._call_nvidia = Mock(return_value='{"a": 1}')
        m._call_cohere = Mock(return_value='{"a": 1}')
        m._call_claude = Mock(return_value='{"a": 1}')
        with patch.dict(os.environ, ON):
            m.generate_trivia("s", "u")
        m._call_claude.assert_not_called()

    def test_explicit_last_resort_env_works_without_mode(self):
        env = {"LLM_LAST_RESORT_PROVIDERS": "claude"}
        m = self.manager(env)
        self.assertEqual(self.order(m, env)[-1], "claude")

    def test_on_adds_claude_to_default_allowlist_only_when_cli_ready(self):
        with patch("core.llm_manager.claude_ready", return_value=True), patch.dict(os.environ, {"NVIDIA_API_KEY": "x", **ON}):
            os.environ.pop("LLM_ALLOWED_PROVIDERS", None)
            self.assertIn("claude", MultiLLMManager().providers)
        with patch("core.llm_manager.claude_ready", return_value=False), patch.dict(os.environ, {"NVIDIA_API_KEY": "x", **ON}):
            os.environ.pop("LLM_ALLOWED_PROVIDERS", None)
            self.assertNotIn("claude", MultiLLMManager().providers)


class ListScriptTests(unittest.TestCase):
    def test_counts_by_batch_and_is_read_only(self):
        snap = MagicMock(id="d1")
        snap.to_dict.return_value = {BATCH_FIELD: "B1"}
        db = MagicMock()
        db.collection.return_value.where.return_value.select.return_value.stream.return_value = [snap, snap]
        result = summarize(db, ["questions"], list_ids=1)
        self.assertEqual(result["questions"], {"pending": 2, "by_batch": {"B1": 2}, "ids": ["d1"]})
        db.collection.return_value.where.assert_called_once_with(TAG_FIELD, "==", TAG_PENDING)
        db.collection.return_value.document.return_value.set.assert_not_called()


if __name__ == "__main__":
    unittest.main()
