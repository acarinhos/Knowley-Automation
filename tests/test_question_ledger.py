import os
import random
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, patch

from core.option_balancer import OptionBalancer
from core.question_ledger import (
    DedupGate, DuplicateQuestionError, Fingerprint, QuestionLedger, fingerprint_of, threshold_from_env,
)


def fp(question, answer="Paris", lang="en"):
    return Fingerprint(question, answer, lang)


def doc(question, letter="A", answer="Paris"):
    return {"correct_answer": letter, "translations": {"en": {"question": question, "options": {letter: answer}}}}


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.ledger = QuestionLedger(path=None, threshold=0.8)

    def test_exact_duplicate(self):
        self.ledger.add_doc("questions", "d1", doc("What is the capital of France?"))
        with self.assertRaises(DuplicateQuestionError) as ctx:
            self.ledger.check_and_reserve(fp("What is the capital of France?"))
        self.assertEqual(ctx.exception.similar_id, "d1")
        self.assertEqual(ctx.exception.score, 1.0)

    def test_near_duplicate_reordered_and_diacritics(self):
        self.ledger.add_doc("questions", "d1", doc("Which city is the capital of France today?"))
        with self.assertRaises(DuplicateQuestionError):
            self.ledger.check_and_reserve(fp("Today, which city is the capital of France?"))
        self.ledger.add_doc("questions", "d2", doc("Türkiye'nin başkenti neresidir?", "A", "Ankara"))
        with self.assertRaises(DuplicateQuestionError):
            self.ledger.check_and_reserve(fp("TURKIYE'NIN BASKENTI NERESIDIR", "ankara"))

    def test_different_question_not_similar(self):
        self.ledger.add_doc("questions", "d1", doc("What is the capital of France?"))
        self.ledger.check_and_reserve(fp("What is the capital of Spain?", "Madrid"))
        self.ledger.check_and_reserve(fp("What is the capital of France?", "Lyon"))  # contradictory answer: different fact

    def test_math_with_different_numbers_not_similar(self):
        self.ledger.add_doc("questions", "m1", doc("What is 12 + 7 equal to in total?", "B", "19"))
        self.ledger.check_and_reserve(fp("What is 13 + 7 equal to in total?", "20"))
        self.ledger.check_and_reserve(fp("What is 12 - 7 equal to in total?", "5"))
        self.ledger.check_and_reserve(fp("What is 12 + 7 equal to in total?", "20"))  # same numbers but other answer
        with self.assertRaises(DuplicateQuestionError):
            self.ledger.check_and_reserve(fp("In total, what is 12 + 7 equal to?", "19"))

    def test_language_is_respected(self):
        self.ledger.add_doc("questions", "d1", doc("What is the capital of France?"))
        self.ledger.check_and_reserve(fp("What is the capital of France?", lang="tr"))

    def test_concurrent_reservation_only_one_wins(self):
        wins, rejects = [], []

        def worker(i):
            try:
                wins.append(self.ledger.check_and_reserve(fp("Which planet has the most famous rings?", "Saturn")))
            except DuplicateQuestionError:
                rejects.append(i)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual((len(wins), len(rejects)), (1, 15))

    def test_release_frees_and_commit_persists(self):
        token = self.ledger.check_and_reserve(fp("Which planet has the most famous rings?", "Saturn"))
        self.ledger.release(token)
        token = self.ledger.check_and_reserve(fp("Which planet has the most famous rings?", "Saturn"))
        self.ledger.commit(token, "doc9", "questions")
        with self.assertRaises(DuplicateQuestionError) as ctx:
            self.ledger.check_and_reserve(fp("Which planet has the most famous rings?", "Saturn"))
        self.assertEqual(ctx.exception.similar_id, "doc9")

    def test_local_file_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "l.jsonl")
            first = QuestionLedger(path=path, threshold=0.8)
            first.add_doc("questions", "d1", doc("What is the capital of France?"))
            token = first.check_and_reserve(fp("Who painted the Mona Lisa?", "Leonardo"))
            first.commit(token, "d2", "questions")
            first.close()
            second = QuestionLedger(path=path, threshold=0.8)
            self.assertEqual(len(second), 2)
            with self.assertRaises(DuplicateQuestionError):
                second.check_and_reserve(fp("Who painted the Mona Lisa?", "Leonardo"))
            second.close()

    def test_threshold_env(self):
        with patch.dict(os.environ, {"DEDUP_SIMILARITY_THRESHOLD": "0.5"}):
            self.assertEqual(threshold_from_env(), 0.5)
            self.assertEqual(QuestionLedger().threshold, 0.5)
        with patch.dict(os.environ, {"DEDUP_SIMILARITY_THRESHOLD": "abc"}):
            self.assertEqual(threshold_from_env(), 0.8)
        loose = QuestionLedger(threshold=0.5, strict_threshold=0.5)
        loose.add_doc("q", "d1", doc("What is the capital of France?"))
        with self.assertRaises(DuplicateQuestionError):
            loose.check_and_reserve(fp("What is the capital of Spain?", "Paris"))

    def test_sync_failure_does_not_raise_and_session_ledger_works(self):
        db = MagicMock()
        db.collection.side_effect = RuntimeError("firestore down")
        with patch.object(OptionBalancer, "get_instance", side_effect=RuntimeError("no creds")):
            self.ledger.sync_from_firestore(db)  # must not raise
        self.ledger.check_and_reserve(fp("Who wrote Hamlet?", "Shakespeare"))
        with self.assertRaises(DuplicateQuestionError):
            self.ledger.check_and_reserve(fp("Who wrote Hamlet?", "Shakespeare"))

    def test_sync_shares_option_balancer_scan_and_scans_typed(self):
        d = MagicMock(id="s1")
        d.to_dict.return_value = doc("What is the capital of France?")
        t = MagicMock(id="t1")
        t.to_dict.return_value = doc("Who wrote Hamlet?", "A", "Shakespeare")
        db = MagicMock()
        db.collection.return_value.stream.return_value = [d]
        db.collection.return_value.select.return_value.stream.return_value = [t]
        saved = OptionBalancer._instance
        OptionBalancer._instance = None
        try:
            self.ledger.sync_from_firestore(db)
        finally:
            OptionBalancer._instance = saved
        self.assertEqual(len(self.ledger), 2)
        scanned = [c.args[0] for c in db.collection.call_args_list]
        self.assertEqual(scanned.count("questions"), 1)  # no second full scan of questions
        self.assertIn("tfquestions", scanned)

    def test_gate_rejects_and_emits(self):
        self.ledger.add_doc("questions", "d1", doc("What is the capital of France?"))
        seen = []
        gate = DedupGate(self.ledger, on_reject=seen.append)
        cand = NS(correct_answer="A", translations={"en": NS(question="What is the capital of France?", options={"A": "Paris"})})
        with self.assertRaises(DuplicateQuestionError):
            gate.check(cand, "en")
        self.assertEqual(seen[0].similar_id, "d1")
        cand.translations["en"].question = "Who wrote Hamlet?"
        cand.translations["en"].options = {"A": "Shakespeare"}
        gate.check(cand, "en")
        gate.release()
        gate.check(cand, "en")  # released: can reserve again

    def test_fingerprint_of_missing_and_dict(self):
        self.assertIsNone(fingerprint_of({"translations": {}}))
        self.assertEqual(fingerprint_of(doc("Q one two?")).lang, "en")

    def test_perf_20k(self):
        rnd = random.Random(1)
        vocab = [f"w{i}" for i in range(3000)]
        common = ["what", "is", "the", "of", "which", "who", "in", "a"]
        led = QuestionLedger(path=None, threshold=0.8)
        led.max_same_answer = 0  # random answers repeat ~7x here; the answer cap is not what this measures
        for i in range(20000):
            words = rnd.choices(common, k=4) + rnd.choices(vocab, k=7)
            led.add_doc("questions", f"d{i}", doc(" ".join(words), "A", rnd.choice(vocab)))
        probe = [fp(" ".join(rnd.choices(common, k=4) + rnd.choices(vocab, k=7)), rnd.choice(vocab)) for _ in range(200)]
        start = time.perf_counter()
        for f in probe:
            led.check_and_reserve(f)
        per_check_ms = (time.perf_counter() - start) / len(probe) * 1000
        print(f"\n[perf] check_and_reserve @20k entries: {per_check_ms:.2f} ms")
        self.assertLess(per_check_ms, 25)


if __name__ == "__main__":
    unittest.main()
