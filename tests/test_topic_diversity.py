import unittest
from unittest.mock import patch
from types import SimpleNamespace as NS
from unittest.mock import MagicMock

from core.question_ledger import DuplicateQuestionError
from core.topic_diversity import MAX_TERMS_PER_KEY, SEED_TIMEOUT_S, TopicDiversityTracker, avoid_line, topic_terms


class TopicDiversityTests(unittest.TestCase):
    def test_recent_orders_by_count_dedups_and_limits(self):
        t = TopicDiversityTracker()
        t.record("Bilim", "Astronomi", ["Mars"])
        t.record("bilim", "astronomi ", ["Satürn", "mars"])
        t.record("Bilim", "Astronomi", ["Satürn", "Jüpiter"])
        t.record("Bilim", "Satürn", ["x"])
        self.assertEqual(sorted(t.recent("Bilim", "Astronomi")[:2]), ["Mars", "Satürn"])
        self.assertEqual(len(t.recent("Bilim", "Astronomi")), 3)
        self.assertEqual(len(t.recent("Bilim", "Astronomi", limit=2)), 2)
        self.assertEqual(t.recent("Bilim", "Yok"), [])

    def test_avoid_line_only_when_topics(self):
        t = TopicDiversityTracker()
        self.assertEqual(avoid_line(t, "A", "B"), "")
        t.record("A", "B", ["Satürn"])
        self.assertIn("Satürn", avoid_line(t, "A", "B"))

    def test_topic_terms_and_seed(self):
        q = NS(correct_answer="B", translations={"en": NS(keyword="rings", options={"A": "Mars", "B": "Saturn"})})
        self.assertEqual(topic_terms(q), ["rings", "Saturn"])
        doc = MagicMock()
        doc.to_dict.return_value = {"categories": ["A"], "correct_answer": "A",
                                    "translations": {"en": {"keyword": "ring", "options": {"A": "Venus"}}}}
        db = MagicMock()
        db.collection().where().limit().stream.return_value = [doc]
        t = TopicDiversityTracker()
        t.seed_from_db(db, "A", "B")
        self.assertEqual(t.recent("A", "B"), ["Venus", "ring"])
        db.collection().where().limit().stream.assert_called_with(timeout=SEED_TIMEOUT_S)

    def test_topic_terms_priority_and_fallbacks(self):
        tr = {"en": NS(keyword="rings", options={"A": "Visible rings", "B": "x"})}
        base = dict(correct_answer="A", translations=tr)
        self.assertEqual(topic_terms(NS(topic_entity=" Saturn ", question_image_search_query="Jupiter", **base)), ["Saturn", "Visible rings"])  # entity first, then the correct answer
        self.assertEqual(topic_terms(NS(topic_entity="", question_image_search_query="Saturn rings Wikimedia Commons image", **base)), ["Saturn rings"])
        self.assertEqual(topic_terms(NS(topic_entity=None, question_image_search_query=None, **base)), ["rings", "Visible rings"])
        self.assertEqual(topic_terms({"topic_entity": "Photosynthesis", "translations": {}}), ["Photosynthesis"])
        self.assertEqual(topic_terms(NS(**base)), ["rings", "Visible rings"])  # fields missing entirely

    def test_image_query_stopwords_and_long_entity(self):
        base = dict(correct_answer="A", translations={"en": NS(keyword="kw", options={"A": "Ans"})})
        for query, expected in [
            ("Photo of Saturn rings", "Saturn rings"),
            ("a Wikimedia Commons image of Eiffel Tower", "Eiffel Tower"),
            ("Labeled diagram of human heart anatomy", "human heart anatomy"),
        ]:
            self.assertEqual(topic_terms(NS(topic_entity=None, question_image_search_query=query, **base)), [expected])
        # only stopwords -> falls back to keyword/answer
        self.assertEqual(topic_terms(NS(topic_entity=None, question_image_search_query="photo of a map", **base)), ["kw", "Ans"])
        long_entity = "The Treaty of Versailles signed after the First World War"
        self.assertEqual(topic_terms(NS(topic_entity=long_entity, question_image_search_query=None, **base)), ["The Treaty of Versailles", "Ans"])
        # still too long after 4 words -> fallback
        self.assertEqual(topic_terms(NS(topic_entity="Supercalifragilisticexpialidocious " * 2, question_image_search_query=None, **base)), ["kw", "Ans"])

    def test_generated_question_topic_entity_is_coerced(self):
        from core.generator import GeneratedQuestion
        self.assertEqual(GeneratedQuestion.coerce_topic_entity("  Saturn "), "Saturn")
        for bad in (["Saturn"], {"a": 1}, 5, None):
            self.assertIsNone(GeneratedQuestion.coerce_topic_entity(bad))

    def test_seed_failure_is_logged_and_retried(self):
        t = TopicDiversityTracker()
        bad = MagicMock()
        bad.collection.side_effect = RuntimeError("down")
        with self.assertLogs(level="WARNING"):
            t.seed_from_db(bad, "C", "D")  # swallowed, not marked seeded
        doc = MagicMock()
        doc.to_dict.return_value = {"translations": {"en": {"keyword": "Pulsar", "options": {}}}}
        ok = MagicMock()
        ok.collection().where().limit().stream.return_value = [doc]
        t.seed_from_db(ok, "C", "D")
        self.assertEqual(t.recent("C", "D"), ["Pulsar"])
        t.seed_from_db(bad, "C", "D")  # already seeded: DB untouched
        self.assertEqual(bad.collection.call_count, 1)

    def test_seed_is_per_collection(self):
        reads = []

        def make_db(fail=()):
            db = MagicMock()

            def coll(name):
                reads.append(name)
                c = MagicMock()
                if name in fail:
                    c.where().limit().stream.side_effect = RuntimeError("down")
                else:
                    d = MagicMock()
                    d.to_dict.return_value = {"translations": {"en": {"keyword": f"kw-{name}", "options": {}}}}
                    c.where().limit().stream.return_value = [d]
                return c
            db.collection.side_effect = coll
            return db

        t = TopicDiversityTracker()
        t.seed_from_db(make_db(), "A", "B")  # multiple_choice -> questions only
        t.seed_from_db(make_db(), "A", "B", question_type="true_false")
        self.assertEqual(reads.count("questions"), 1)
        self.assertEqual(len(reads), 2)
        self.assertEqual(t._terms[("a", "b")]["kw questions"][0], 1)  # counter not inflated
        # typed collection failing: questions is not re-read, typed is retried
        reads.clear()
        t2 = TopicDiversityTracker()
        with self.assertLogs(level="WARNING"):
            t2.seed_from_db(make_db(fail=("tfquestions",)), "A", "B", question_type="true_false")
        t2.seed_from_db(make_db(fail=("tfquestions",)), "A", "B", question_type="true_false")
        self.assertEqual(reads.count("questions"), 1)
        self.assertEqual(reads.count("tfquestions"), 2)

    def test_ties_prefer_newest_beyond_limit(self):
        t = TopicDiversityTracker()
        for i in range(60):
            t.record("A", "B", [f"konu{i:02d}"])
        got = t.recent("A", "B", limit=40)
        self.assertEqual(got[0], "konu59")
        self.assertIn("konu20", got)
        self.assertNotIn("konu19", got)
        t.record("A", "B", ["konu00"])  # repeated old topic rises by count
        self.assertEqual(t.recent("A", "B")[0], "konu00")

    def test_memory_cap(self):
        t = TopicDiversityTracker()
        for i in range(MAX_TERMS_PER_KEY + 50):
            t.record("A", "B", [f"konu{i:04d}"])
        self.assertEqual(len(t.recent("A", "B", limit=10**6)), MAX_TERMS_PER_KEY)

    def test_term_filter(self):
        t = TopicDiversityTracker()
        t.record("A", "B", ["42", "1,5", "ab", "x" * 41, "  Sirius   A ", "Ay"])
        self.assertEqual(t.recent("A", "B"), ["Sirius A"])

    def test_worker_records_only_saved(self):
        from tests.test_question_concurrency import Harness
        h = Harness(texts=lambda n: "q1" if n == 2 else f"q{n}")
        with patch.object(TopicDiversityTracker, "record") as rec:
            summary = h.run(1, count=5)
        self.assertEqual(summary["duplicates"], 1)
        self.assertEqual(rec.call_count, summary["produced"])


class HardTopicRejectTests(unittest.TestCase):
    @staticmethod
    def cand(entity, answer, q="Some brand new question text number one?"):
        return {"translations": {"en": {"question": q, "options": {"A": answer, "B": "Other"}}}, "correct_answer": "A", "topic_entity": entity}

    def gate(self, t):
        from core.question_ledger import DedupGate, QuestionLedger
        return DedupGate(QuestionLedger(path=None), scope=("Sanat", "Sinema"), topic_tracker=t)

    def test_canon_variants(self):
        from core.topic_diversity import canon
        self.assertEqual(canon("Wings (1927 film)"), canon("wings"))
        self.assertEqual(canon("Wings (1927)"), "wings")
        self.assertEqual(canon("The Matrix (1999 film)"), "matrix")
        self.assertEqual(canon("The Jazz Singer"), canon("Jazz Singer"))
        self.assertEqual(canon("Galápagos"), canon("Galapagos"))
        self.assertEqual(canon("São Paulo"), canon("Sao Paulo"))
        self.assertEqual(canon("Star-Wars!"), "star wars")
        self.assertNotEqual(canon("Star Wars"), canon("Star Trek"))
        # same-name different entities stay apart: qualifier without a year is kept
        self.assertNotEqual(canon("Mercury (planet)"), canon("Mercury (element)"))
        self.assertNotEqual(canon("Paris (film)"), canon("Paris"))
        self.assertNotEqual(canon("Paris (film)"), canon("Paris (1984 film)"))  # bare '(film)' is deliberately not a year qualifier
        self.assertNotEqual(canon("The Who"), canon("Who"))

    def test_recorded_entity_variants_rejected_answers_are_soft(self):
        t = TopicDiversityTracker()
        t.record_question("Sanat", "Sinema", self.cand("Wings", "Rick Blaine"))  # recorded entity Wings, answer Rick Blaine
        t.record("Sanat", "Sinema", ["Star Wars"])
        for entity, answer in [("Wings (1927 film)", "Zzz film"), ("wings", "x1y"), ("Star Wars", "Star Wars")]:
            with self.assertRaises(DuplicateQuestionError, msg=(entity, answer)):
                self.gate(t).check(self.cand(entity, answer), "en")
        for entity, answer in [("Oscar", "Wings"), ("Casablanca", "Rick Blaine"), (None, "Wings"), ("Hiroşima", "Star Wars")]:
            g = self.gate(t)  # answer-only matches / no clean entity: allowed (soft)
            g.check(self.cand(entity, answer), "en")
            g.release()
        with patch.dict("os.environ", {"TOPIC_REJECT_ANSWER": "1"}):
            with self.assertRaises(DuplicateQuestionError):
                self.gate(t).check(self.cand("Oscar", "Wings"), "en")
        g = self.gate(t)
        g.check(self.cand("Casablanca", "Rick Blaine"), "en")
        g.commit("d", "questions")
        self.assertIn("Casablanca", t.recent("Sanat", "Sinema"))

    def test_switch_off(self):
        t = TopicDiversityTracker()
        t.record("Sanat", "Sinema", ["Galapagos Islands"])
        with self.assertRaises(DuplicateQuestionError):
            self.gate(t).check(self.cand("Galápagos Islands", "Zzz"), "en")
        with patch.dict("os.environ", {"TOPIC_REJECT_RECORDED": "0"}):
            self.gate(t).check(self.cand("Galápagos Islands", "Zzz"), "en")

    def test_rejection_does_not_leak_reservations_and_concurrent_reserve(self):
        import threading
        t = TopicDiversityTracker()
        t.record("A", "B", ["Jaws"])
        with self.assertRaises(DuplicateQuestionError):
            t.reserve("A", "B", "Jaws", "Fresh")
        self.assertEqual(t.recent("A", "B"), ["Jaws"])  # nothing left in flight
        out, bar = [], threading.Barrier(5)

        def job():
            bar.wait()
            try:
                t.reserve("A", "B", "New Thing", "Answer X")
                out.append("ok")
            except DuplicateQuestionError:
                out.append("dup")
        ts = [threading.Thread(target=job) for _ in range(5)]
        [x.start() for x in ts]
        [x.join() for x in ts]
        self.assertEqual(sorted(out), ["dup"] * 4 + ["ok"])

    def test_unusable_answer_terms_are_not_reserved(self):
        t = TopicDiversityTracker()
        with patch.dict("os.environ", {"TOPIC_REJECT_ANSWER": "1"}):
            tok = t.reserve("A", "B", "Casablanca", "1927", "Hi")
            self.assertEqual(t._display[tok][1], ["casablanca"])
            t.reserve("A", "B", "Other Film", "1927")  # numeric answer never collides


if __name__ == "__main__":
    unittest.main()
