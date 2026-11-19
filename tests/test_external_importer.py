import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from core.external_importer import (
    calculate_import_duration,
    parse_source_text,
    validate_and_transform,
)
from core.sheet_algorithm import get_sheet_algorithm_repository
from core.translation_service import SUPPORTED_LANGUAGE_CODES
from database.db_manager import save_question_to_firestore


class ExternalImporterTests(unittest.TestCase):
    def test_visual_question_without_image_url_is_not_written(self):
        db = Mock()
        question = {"is_visual_question": True, "question_image_url": None}

        self.assertFalse(save_question_to_firestore(db, question))
        db.collection.assert_not_called()

    def test_visual_question_image_url_is_copied_into_payload(self):
        db = Mock()
        db.collection.return_value.document.return_value.get.return_value.exists = False
        from tests.test_question_types import payload

        question = payload(
            categories=["Tarih"], sub_categories=["Siyasi Tarih"], scope="global", difficulty="Orta",
            is_visual_question=True, question_image_url="https://example.test/image.jpg",
            payload={"question_image_url": None, "question_image_search_query": "subject"},
            duration_local=15, duration_global=15, duration_seconds=15,
        )

        self.assertTrue(save_question_to_firestore(db, question))
        saved = db.collection.return_value.document.return_value.set.call_args.args[0]
        self.assertEqual(saved["payload"]["question_image_url"], question["question_image_url"])
        self.assertIsNone(saved["payload"]["question_image_search_query"])

    def sample(self):
        return {
            "category": "Geography",
            "question": "Türkiye'nin başkenti hangisidir?",
            "options": ["İstanbul", "Ankara", "İzmir", "Bursa"],
            "answer": "Ankara",
            "difficulty": "easy",
            "explanation": "Türkiye'nin başkenti Ankara'dır.",
            "language": "tr",
        }

    def test_transforms_generic_record_to_knowley_schema(self):
        report = validate_and_transform([self.sample()], source="fixture.json")
        self.assertEqual(report.accepted_count, 1)
        question = report.accepted[0]
        self.assertEqual(question["categories"], ["Coğrafya"])
        self.assertIn(question["sub_categories"][0], question["sub_categories_meta"][0]["name"])
        self.assertEqual(question["correct_answer"], "B")
        self.assertIsNone(question["question_image_url"])
        self.assertEqual(question["generation_provider"], "EXTERNAL_IMPORT")

    def test_accepts_long_but_rejects_unenrichable_questions(self):
        long_row = self.sample()
        long_row["question"] = "x" * 161
        incomplete = self.sample()
        incomplete["options"] = ["A", "B", "C"]
        report = validate_and_transform([long_row, incomplete])
        self.assertEqual(report.accepted_count, 1)
        self.assertEqual(report.rejected_count, 1)
        self.assertEqual(report.accepted[0]["translations"]["tr"]["question"], "x" * 161)

    def test_parses_opentdb_style_json(self):
        payload = {
            "results": [{
                "category": "Sports",
                "question": "Futbolda bir takım sahada kaç oyuncuyla oynar?",
                "correct_answer": "11",
                "incorrect_answers": ["9", "10", "12"],
                "difficulty": "easy",
            }]
        }
        records = parse_source_text(json.dumps(payload), "questions.json")
        report = validate_and_transform(records)
        self.assertEqual(report.accepted_count, 1)
        self.assertEqual(report.accepted[0]["correct_answer"], "A")

    def test_full_schema_translation_uses_all_supported_languages(self):
        class TranslationManager:
            def generate_trivia(self, _system, _prompt, response_schema=None, **_kw):
                # Answer exactly the languages the importer asked for (scope/country are chosen by the planner).
                languages = response_schema["properties"]["translations"]["properties"]
                return {
                    "_provider": "fixture",
                    "translations": {
                        lang: {
                            "question": f"{lang} soru",
                            "options": {"A": f"{lang} A", "B": f"{lang} B", "C": f"{lang} C", "D": f"{lang} D"},
                            "explanation": f"{lang} açıklama",
                            "filter_tag": f"{lang} etiket",
                            "simplified_question": f"{lang} sade",
                            "clarified_options": {k: f"{lang} net {k}" for k in "ABCD"},
                        }
                        for lang in languages
                    },
                }

        report = validate_and_transform(
            [self.sample()], translate_all=True, llm_manager=TranslationManager()
        )
        self.assertEqual(report.accepted_count, 1)
        question = report.accepted[0]
        if question["scope"] == "local":  # local: the country's Sheets languages + en
            expected = set(get_sheet_algorithm_repository().question_languages(question["target_country"]))
        else:
            expected = set(SUPPORTED_LANGUAGE_CODES)
        self.assertEqual(set(question["translations"]), expected)
        self.assertEqual(set(question["supported_languages"]), expected)
        self.assertIn("en", expected)
        if "tr" in expected:
            self.assertEqual(question["translations"]["tr"]["question"], self.sample()["question"])
        self.assertEqual(question["generation_provider"], "EXTERNAL_IMPORT_FIXTURE")
        for field in ("created_at", "shuffle_key", "difficulty_meta", "difficulty_profile", "algorithm_source", "algorithm_version"):
            self.assertIn(field, question)

    def test_duration_formula_matches_shared_document(self):
        self.assertEqual(calculate_import_duration("x" * 21, "Kolay"), 13)
        self.assertEqual(calculate_import_duration("x" * 21, "Orta"), 15)
        self.assertEqual(calculate_import_duration("x" * 400, "Zor"), 35)

    def test_parses_and_enriches_jeopardy_tsv(self):
        text = (
            "round\tclue_value\tdaily_double_value\tcategory\tcomments\tanswer\tquestion\tair_date\tnotes\n"
            "1\t200\t0\tWORLD GEOGRAPHY\t\tOnly nation to cover an entire continent\tAustralia\t1983-09-18\t\n"
            "1\t200\t0\tWORLD GEOGRAPHY\t\tThis country's capital is Ottawa\tCanada\t1983-09-18\t\n"
            "1\t200\t0\tWORLD GEOGRAPHY\t\tThis country contains the city of Kyoto\tJapan\t1983-09-18\t\n"
            "1\t200\t0\tWORLD GEOGRAPHY\t\tThis country contains the city of Recife\tBrazil\t1983-09-18\t\n"
        )
        records = parse_source_text(text, "jeopardy.tsv")
        report = validate_and_transform(records, source="jeopardy.tsv")
        self.assertEqual(report.accepted_count, 4)
        first = report.accepted[0]
        self.assertEqual(first["categories"], ["Coğrafya"])
        self.assertEqual(first["dbVersion"], "1.1.0")
        self.assertNotIn("version", first)
        self.assertEqual(len(first["translations"]["en"]["options"]), 4)
        self.assertIn("Australia", first["translations"]["en"]["options"].values())

    def test_firestore_write_replaces_version_with_db_version(self):
        class Snapshot:
            exists = False

        class Document:
            def __init__(self):
                self.saved = None

            def get(self):
                return Snapshot()

            def set(self, value):
                self.saved = value

        class Collection:
            def __init__(self, document):
                self._document = document

            def document(self, _doc_id):
                return self._document

        class Database:
            def __init__(self):
                self.document = Document()
                self.collection_name = None

            def collection(self, name):
                self.collection_name = name
                return Collection(self.document)

        database = Database()
        question = {
            "version": "1.1.0",
            "categories": ["Mitoloji"],
            "categories_meta": [{"name": "Mitoloji", "color": "#000000"}],
            "translations": {"tr": {"question": "Türkiye'nin başkenti hangisidir?", "options": {"A": "İzmir", "B": "Ankara", "C": "Bursa", "D": "Antalya"}}},
            "correct_answer": "B",
            "correct_option": "B",
            "duration_local": 14,
            "duration_global": 14,
            "duration_seconds": 14,
        }
        self.assertTrue(save_question_to_firestore(database, question, collection_name="dbquestions"))
        self.assertEqual(database.collection_name, "dbquestions")
        self.assertEqual(database.document.saved["dbVersion"], "1.1.0")
        self.assertEqual(database.document.saved["categories_meta"], [{"name": "Mitoloji", "color": "#AA00FF"}])
        self.assertNotIn("version", database.document.saved)


if __name__ == "__main__":
    unittest.main()
