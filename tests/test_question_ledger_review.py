import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from core import question_ledger
from core.difficulty_balancer import DifficultyBalancer
from core.option_balancer import OptionBalancer
from core.question_ledger import DuplicateQuestionError, Fingerprint, QuestionLedger, _reset_shared, get_ledger
from core.sheet_algorithm import SheetAlgorithmRepository
from tests.test_worker_generation import FakeImageResolver, FakeManager, fake_question
from worker import GenerationOptions, run_generation


def fp(question, answer="x", qtype="multiple_choice"):
    return Fingerprint(question, answer, "en", qtype)


def doc(question, answer="x", letter="A", qtype=None):
    data = {"correct_answer": letter, "translations": {"en": {"question": question, "options": {letter: answer}}}}
    if qtype:
        data["question_type"] = qtype
    return data


class CorruptFileTests(unittest.TestCase):
    def write(self, tmp, data: bytes):
        path = os.path.join(tmp, "l.jsonl")
        with open(path, "wb") as fh:
            fh.write(data)
        return path

    def test_garbage_lines_are_skipped_and_counted(self):
        good = '{"i":"d1","l":"en","q":["who","wrote","hamlet","a:shakespeare"],"a":["shakespeare"],"s":[],"t":"Who wrote Hamlet?"}\n'
        bad = b'123\nnull\n[1,2]\n{"i":"d2","q":5}\n{"i":"d3","q":["a"],"s":7}\n\xff\xfe broken \xc3\n'
        tail = b'{"i":"d4","q":["who","wr'  # truncated last line, cut mid-UTF-8-ish
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write(tmp, good.encode() + bad + tail)
            with self.assertLogs("QuestionLedger", "WARNING") as logs:
                led = QuestionLedger(path=path, threshold=0.8)
            self.assertEqual(len(led), 1)
            self.assertGreaterEqual(led.skipped_rows, 6)
            self.assertTrue(any("bozuk" in m for m in logs.output))
            with self.assertRaises(DuplicateQuestionError):
                led.check_and_reserve(fp("Who wrote Hamlet?", "Shakespeare"))

    def test_append_after_truncated_line_is_not_swallowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write(tmp, b'{"i":"d4","q":["who","wr')  # no trailing newline
            led = QuestionLedger(path=path, threshold=0.8)
            led.add_doc("questions", "new1", doc("Who painted the Mona Lisa?", "Leonardo"))
            led.close()
            again = QuestionLedger(path=path, threshold=0.8)
            self.assertEqual(len(again), 1)
            self.assertEqual(again.skipped_rows, 1)  # only the truncated one
            with self.assertRaises(DuplicateQuestionError):
                again.check_and_reserve(fp("Who painted the Mona Lisa?", "Leonardo"))
            again.close()

    def test_append_5000_records_is_fast(self):
        with tempfile.TemporaryDirectory() as tmp:
            led = QuestionLedger(path=os.path.join(tmp, "l.jsonl"))
            start = time.perf_counter()
            for i in range(5000):
                led.add_doc("questions", f"d{i}", doc(f"question number {i} about topic t{i % 97}", f"a{i}"))
            elapsed = time.perf_counter() - start
            led.close()
            print(f"\n[perf] add_doc x5000 with persistence: {elapsed:.2f}s")
            self.assertEqual(len(QuestionLedger(path=led.path)), 5000)


class CompatAndHandleTests(unittest.TestCase):
    def test_old_rows_without_k_use_collection_type_and_bom_is_tolerated(self):
        row = '{"i":"t1","c":"tfquestions","l":"en","q":["the","sun","is","a","star"],"a":[],"s":[],"t":"The sun is a star."}\n'
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "l.jsonl")
            with open(path, "wb") as fh:
                fh.write(b"\xef\xbb\xbf" + row.encode())
            led = QuestionLedger(path=path)
            self.assertEqual(led.skipped_rows, 0)
            self.assertEqual(len(led), 1)
            with self.assertRaises(DuplicateQuestionError):
                led.check_and_reserve(fp("The sun is a star.", "", "true_false"))
            led.check_and_reserve(fp("The sun is a star.", "Star", "multiple_choice"))  # not matched as MCQ
            led.close()

    def test_closed_ledger_ignores_late_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "l.jsonl")
            led = QuestionLedger(path=path)
            led.close()
            led.add_doc("questions", "late", doc("Late background question?", "x"))
            self.assertIsNone(led._fh)
            self.assertFalse(os.path.exists(path))

    def test_open_failure_does_not_leave_handle(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "l.jsonl")
            with open(path, "wb") as fh:
                fh.write(b"{partial")
            led = QuestionLedger(path=path)
            real_open = open
            closed = []

            class Boom:
                def __init__(self, f):
                    self.f = f

                def write(self, *_):
                    raise OSError("disk full")

                def close(self):
                    self.f.close()
                    closed.append(1)

            def fake_open(p_, m="r", *a, **k):
                return Boom(real_open(p_, m, *a, **k)) if m == "a" else real_open(p_, m, *a, **k)

            with patch("builtins.open", fake_open):
                led.add_doc("questions", "d1", doc("Some question here?", "x"))
            self.assertIsNone(led._fh)
            self.assertEqual(closed, [1])
            self.assertEqual(len(led), 1)  # still indexed in-session


class SyncTests(unittest.TestCase):
    def setUp(self):
        _reset_shared()

    def tearDown(self):
        _reset_shared()

    def test_sync_is_capped_by_timeout(self):
        led = QuestionLedger(path=None)
        with patch.object(OptionBalancer, "get_instance", side_effect=lambda **kw: time.sleep(2)):
            start = time.perf_counter()
            self.assertFalse(led.sync_from_firestore(MagicMock(), timeout=0.2))
            self.assertLess(time.perf_counter() - start, 1.0)
        led.check_and_reserve(fp("Who wrote Hamlet?", "Shakespeare"))  # session ledger still works

    def test_late_finishing_sync_records_its_own_result(self):
        led = QuestionLedger(path=None)
        db = MagicMock()
        db.collection.return_value.select.return_value.stream.return_value = []

        def slow(**kw):
            time.sleep(0.5)
            led.add_doc("questions", "s1", doc("What is the capital of France?", "Paris"))

        with patch.object(OptionBalancer, "get_instance", side_effect=slow):
            self.assertFalse(led.sync_from_firestore(db, timeout=0.1))
            self.assertFalse(led.sync_ok)
            led._sync_thread.join(3)
        self.assertTrue(led.sync_ok)  # recorded by the thread itself
        self.assertEqual(len(led), 1)

    def test_failed_sync_is_retried_later_but_not_immediately(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"DEDUP_LEDGER_PATH": os.path.join(tmp, "a.jsonl")}):
            calls = []
            def fake_sync(self, db, **kw):
                self.last_sync_attempt = time.monotonic()
                calls.append(1)
                return False

            with patch.object(QuestionLedger, "sync_from_firestore", fake_sync):
                get_ledger(MagicMock(), persist=True)
                get_ledger(MagicMock(), persist=True)  # within the interval: no retry
                self.assertEqual(len(calls), 1)
                with patch.object(question_ledger, "RESYNC_INTERVAL_S", 0):
                    get_ledger(MagicMock(), persist=True)
                self.assertEqual(len(calls), 2)
            _reset_shared()

    def test_ledger_path_change_is_honoured_and_reset_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"DEDUP_LEDGER_PATH": os.path.join(tmp, "a.jsonl")}):
                a = get_ledger(None, persist=True)
                self.assertIs(a, get_ledger(None, persist=True))
            with patch.dict(os.environ, {"DEDUP_LEDGER_PATH": os.path.join(tmp, "b.jsonl")}):
                b = get_ledger(None, persist=True)
                self.assertIsNot(a, b)
                _reset_shared()
                self.assertIsNot(b, get_ledger(None, persist=True))
            _reset_shared()


class FalsePositiveTests(unittest.TestCase):
    def setUp(self):
        self.led = QuestionLedger(path=None, threshold=0.8, strict_threshold=0.9)

    def assertDistinct(self, existing, candidate):
        self.led.add_doc("questions", "e1", existing[0])
        self.led.check_and_reserve(candidate)

    def test_largest_country_world_vs_europe(self):
        self.assertDistinct((doc("What is the largest country in the world by area?", "Russia"),),
                            fp("What is the largest country in Europe by area?", "Russia"))

    def test_train_vs_car_numeric(self):
        self.assertDistinct((doc("A train travels 120 km in 2 hours. What is its average speed?", "60 km/h"),),
                            fp("A car travels 120 km in 2 hours. What is its average speed?", "60 km/h"))

    def test_generic_which_of_the_following(self):
        self.assertDistinct((doc("Which of the following is a prime number?", "7"),),
                            fp("Which of the following is a prime number?", "11"))

    def test_true_false_statements(self):
        led = self.led
        led.add_doc("tfquestions", "t1", doc("Mount Everest is the highest mountain on Earth.", "True", qtype="true_false"))
        led.check_and_reserve(fp("Mount Kilimanjaro is the highest mountain on Earth.", "True", "true_false"))
        led.add_doc("tfquestions", "t2", doc("Dolphins are mammals that live in the sea.", "True", qtype="true_false"))
        led.check_and_reserve(fp("Whales are mammals that live in the sea.", "True", "true_false"))
        # True vs False answers are ignored, an actual restatement is still caught
        with self.assertRaises(DuplicateQuestionError):
            led.check_and_reserve(fp("Mount Everest is the highest mountain on Earth.", "False", "true_false"))

    def test_strict_types_use_strict_threshold(self):
        self.assertEqual(self.led.threshold_for(fp("a b c", qtype="fill_blank")), 0.9)
        self.assertEqual(self.led.threshold_for(fp("a b c", qtype="multiple_choice")), 0.8)
        self.assertEqual(self.led.threshold_for(fp("what is 3 + 4", qtype="multiple_choice")), 0.9)
        with patch.dict(os.environ, {"DEDUP_SIMILARITY_THRESHOLD_STRICT": "0.95"}):
            self.assertEqual(QuestionLedger().strict_threshold, 0.95)

    def test_signature_is_multiset_but_keeps_operators(self):
        self.led.add_doc("questions", "m1", doc("What is 12 + 7 equal to in total?", "19"))
        with self.assertRaises(DuplicateQuestionError):
            self.led.check_and_reserve(fp("What is 7 + 12 equal to in total?", "19"))
        self.led.check_and_reserve(fp("What is 12 - 7 equal to in total?", "19"))
        self.led.add_doc("questions", "m2", doc("How many are there if you have 4 and 5 apples together?", "9"))
        with self.assertRaises(DuplicateQuestionError):
            self.led.check_and_reserve(fp("How many are there if you have 5 and 4 apples together?", "9"))

    def test_types_do_not_cross_match(self):
        self.led.add_doc("tfquestions", "t1", doc("The sun is a star.", "True", qtype="true_false"))
        self.led.check_and_reserve(fp("The sun is a star.", "Star", "multiple_choice"))


class WorkerDuplicateTests(unittest.TestCase):
    def options(self, **kw):
        return GenerationOptions(
            question_count=kw.pop("question_count", 1), generation_mode="basic", difficulty=None, combo_percent=0,
            sleep_between_requests=0, max_retries=3, write_to_firestore=False, visual_questions_enabled=False, **kw,
        )

    def test_consecutive_duplicates_rotate_slot_and_return_difficulty(self):
        good = fake_question(primary_category="Genel", target_subcategory="Genel", visual_question=False)
        side_effect = [DuplicateQuestionError("old", 0.9, "q")] * 4 + [good]
        returned = []
        original = DifficultyBalancer.return_target

        def spy(self, target):
            returned.append(target)
            return original(self, target)

        with patch.dict(os.environ, {"DEDUP_MAX_CONSECUTIVE": "2"}), \
             patch.object(DifficultyBalancer, "return_target", spy), \
             patch("worker.generate_question_with_fallback", side_effect=side_effect):
            events = []
            summary = run_generation(
                self.options(), repository=SheetAlgorithmRepository(), llm_manager=FakeManager(), on_event=events.append,
            )
        self.assertEqual(summary["produced"], 1)
        self.assertEqual(summary["duplicates"], 4)
        self.assertGreaterEqual(len(returned), 4)  # every rejected slot gives its difficulty target back
        rotated = [e for e in events if e["event"] == "duplicate" and e.get("rotated")]
        self.assertEqual(len(rotated), 2)  # after every 2nd consecutive miss in the same subcategory

    def test_visual_mode_does_not_rotate_slots(self):
        events, calls = [], []

        def gen(**kwargs):
            calls.append(1)
            if len(calls) <= 3:
                raise DuplicateQuestionError("o", 0.9, "q")
            return fake_question(**kwargs)

        with patch.dict(os.environ, {"DEDUP_MAX_CONSECUTIVE": "1"}), patch("worker.generate_question_with_fallback", side_effect=gen):
            options = GenerationOptions(
                question_count=1, generation_mode="basic", difficulty="Orta", combo_percent=0, sleep_between_requests=0,
                max_retries=3, write_to_firestore=False, visual_questions_enabled=True,
            )
            run_generation(options, repository=SheetAlgorithmRepository(), llm_manager=FakeManager(),
                           image_resolver=FakeImageResolver(), on_event=events.append)
        dups = [e for e in events if e["event"] == "duplicate"]
        self.assertEqual(len(dups), 3)
        self.assertFalse(any(e.get("rotated") for e in dups))

    def test_total_streak_backs_off_instead_of_burning_calls(self):
        good = fake_question(primary_category="Genel", target_subcategory="Genel", visual_question=False)
        waits = []

        class Stop:
            def is_set(self):
                return False

            def wait(self, seconds):
                waits.append(seconds)
                return False

            def set(self):
                pass

        with patch.dict(os.environ, {"DEDUP_MAX_CONSECUTIVE": "1"}), \
             patch("worker.generate_question_with_fallback", side_effect=[DuplicateQuestionError("o", 0.9, "q")] * 10 + [good]):
            summary = run_generation(
                self.options(question_count=1), repository=SheetAlgorithmRepository(), llm_manager=FakeManager(),
                stop_event=Stop(),
            )
        self.assertEqual(summary["produced"], 1)
        self.assertIn(30, waits)


if __name__ == "__main__":
    unittest.main()
