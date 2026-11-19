import os
import time as real_time
import types
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import core.llm_manager as lm
from core import keep_awake as ka
from core.llm_manager import AllProvidersCoolingDown, ClaudeCLIError, MultiLLMManager
from core.sheet_algorithm import SheetAlgorithmRepository
from tests.test_resilient_wait import _opts, _q
from tests.test_worker_generation import FakeManager, NonBlockingStopEvent
import worker
from worker import run_generation


class KeepAwakeTests(unittest.TestCase):
    def setUp(self):
        ka._last_wall, ka._resumed_at = 0.0, None
        self.addCleanup(lambda: setattr(ka, "_resumed_at", None))  # global state must not leak into other tests

    def test_refcount_sets_once_and_clears_on_last_release(self):
        with patch.object(ka, "_set_state") as state, patch.object(ka, "_use_windows_api", return_value=True):
            with ka.keep_awake():
                with ka.keep_awake():
                    pass
                state.assert_called_once_with(ka.ES_CONTINUOUS | ka.ES_SYSTEM_REQUIRED)  # inner release keeps it
            self.assertEqual([c.args[0] for c in state.call_args_list],
                             [ka.ES_CONTINUOUS | ka.ES_SYSTEM_REQUIRED, ka.ES_CONTINUOUS])
            self.assertEqual(ka._count, 0)

    def test_released_when_body_raises(self):
        with patch.object(ka, "_set_state") as state, patch.object(ka, "_use_windows_api", return_value=True):
            with self.assertRaises(ValueError):
                with ka.keep_awake():
                    raise ValueError("boom")
            self.assertEqual(state.call_args_list[-1].args[0], ka.ES_CONTINUOUS)
            self.assertEqual(ka._count, 0)

    def test_noop_off_windows_or_when_disabled(self):
        with patch.object(ka, "_set_state") as state:
            with patch.object(ka.sys, "platform", "linux"), ka.keep_awake():
                pass
            with patch.dict(os.environ, {"KEEP_AWAKE": "0"}), ka.keep_awake():
                self.assertFalse(ka.enabled())
            state.assert_not_called()

    def test_sleep_gap_detection(self):
        m = real_time.monotonic()
        self.assertIsNone(ka.heartbeat(1000, m))
        self.assertIsNone(ka.heartbeat(1005, m + 5))
        self.assertFalse(ka.recently_resumed())
        self.assertEqual(ka.heartbeat(7000, m + 10), 5995)  # wall jumped, monotonic did not
        self.assertTrue(ka.recently_resumed())
        self.assertIsNone(ka.heartbeat(7005, m + 15))  # next tick is regular again


def _limit_reason(text="You've hit your limit · resets 3pm"):
    return lm._classify_claude_output(text)


NOW0 = 1_700_000_000.0


class LimitParseTests(unittest.TestCase):
    NOW = datetime(2026, 11, 19, 10, 0, tzinfo=timezone(timedelta(hours=3))).timestamp()  # 10:00 Istanbul (UTC+3)

    def at(self, text):
        value = lm.parse_limit_reset(text, self.NOW)
        return None if value is None else datetime.fromtimestamp(value, timezone(timedelta(hours=3))).strftime("%m-%d %H:%M")

    def test_formats_with_zone(self):
        self.assertEqual(self.at("resets 3pm (Europe/Istanbul)"), "11-19 15:00")
        self.assertEqual(self.at("resets 3:30pm (Europe/Istanbul)"), "11-19 15:30")
        self.assertEqual(self.at("resets 7:40pm (Europe/Istanbul)"), "11-19 19:40")
        self.assertEqual(self.at("resets 9am (Europe/Istanbul)"), "11-20 09:00")  # already past today -> tomorrow
        self.assertEqual(self.at("resets 12am (Europe/Istanbul)"), "11-20 00:00")
        self.assertEqual(self.at("resets 12pm (Europe/Istanbul)"), "11-19 12:00")
        self.assertEqual(self.at("resets 15:00 (Europe/Istanbul)"), "11-19 15:00")
        self.assertEqual(self.at("resets 3pm (UTC)"), "11-19 18:00")
        self.assertEqual(self.at("resets Nov 20, 2pm (Europe/Istanbul)"), "11-20 14:00")
        self.assertEqual(self.at("resets Nov 20 at 2:15pm (Europe/Istanbul)"), "11-20 14:15")
        self.assertEqual(self.at("resets Fri 9am (Europe/Istanbul)"), "11-20 09:00")
        self.assertEqual(self.at("resets Thu 9am (Europe/Istanbul)"), "11-26 09:00")  # today is Thursday, 9am passed
        self.assertEqual(self.at("resets Nov 18, 2pm (Europe/Istanbul)"), None)  # would be next year: > 8 days

    def test_full_classifier_reason_roundtrip(self):
        reason = _limit_reason("You've hit your 5-hour limit · resets 7:40pm (Europe/Istanbul)")
        self.assertTrue(lm.is_claude_limit_reason(reason))
        self.assertEqual(self.at(reason), "11-19 19:40")

    def test_local_zone_when_unspecified(self):
        local = datetime.fromtimestamp(self.NOW).astimezone()
        value = lm.parse_limit_reset("resets 11:59pm", self.NOW)
        self.assertEqual(datetime.fromtimestamp(value).astimezone().strftime("%H:%M"), "23:59")
        self.assertGreater(value, self.NOW)
        self.assertIsNotNone(local)

    def test_unparseable(self):
        for text in ("", "resets soon", "resets 25pm", "limit reached", "resets 13pm"):
            self.assertIsNone(lm.parse_limit_reset(text, self.NOW), text)

    def test_retry_at_default_and_backoff(self):
        err = ClaudeCLIError("x", _limit_reason("You've hit your limit"))  # no reset time
        self.assertEqual(lm.claude_limit_retry_at(err, 1, now=NOW0), NOW0 + 5 * 3600 + 60)
        err = ClaudeCLIError("x", _limit_reason("You've hit your limit · resets 3pm (UTC)"))
        soon = datetime(2026, 11, 19, 14, 59, tzinfo=timezone.utc).timestamp()  # 1 min before reset
        self.assertEqual(lm.claude_limit_retry_at(err, 1, now=soon), soon + 120)
        self.assertEqual(lm.claude_limit_retry_at(err, 2, now=soon), soon + 900)  # still limited after reset: back off
        self.assertEqual(lm.claude_limit_retry_at(err, 4, now=soon), soon + 3600)
        self.assertEqual(lm.claude_limit_retry_at(err, 9, now=soon), soon + 7200)


class LimitManagerTests(unittest.TestCase):
    def manager(self):
        env = {"GROQ_API_KEY": "g", "LLM_ALLOWED_PROVIDERS": "groq,claude"}
        with patch.dict(os.environ, env), patch.object(lm, "claude_ready", return_value=True), patch("core.llm_manager.Groq"):
            return MultiLLMManager()

    def limit_error(self):
        return ClaudeCLIError("limit", _limit_reason())

    def test_limit_cools_down_not_disables_and_other_provider_takes_over(self):
        manager = self.manager()
        manager.primary_provider = "claude"
        with patch.object(manager, "_call_claude", side_effect=self.limit_error()) as claude, \
                patch.object(manager, "_call_groq", return_value='{"a": 1}'):
            self.assertEqual(manager.generate_trivia("s", "u")["_provider"], "groq")
            self.assertNotIn("claude", manager._provider_disabled_reason)
            self.assertGreater(manager._provider_cooldown_until["claude"], real_time.time() + 60)
            self.assertEqual(manager._provider_cooldown_until["claude"], manager._provider_limit_until["claude"])
            manager.generate_trivia("s", "u")
            self.assertEqual(claude.call_count, 1)  # skipped while the limit cooldown runs

    def test_all_limited_raises_with_reset_and_recovers_after_reset(self):
        manager = self.manager()
        with patch.object(manager, "_call_claude", side_effect=self.limit_error()), \
                patch.object(manager, "_call_groq", side_effect=RuntimeError("HTTP 503 high demand")):
            with self.assertRaises(AllProvidersCoolingDown) as short:
                manager.generate_trivia("s", "u")
            self.assertIsNone(short.exception.limit_reset_at)  # groq is merely cooling for seconds
            manager._provider_cooldown_until.pop("groq")
            manager._provider_disabled_reason["groq"] = "billing"  # nothing but the limit left
            with self.assertRaises(AllProvidersCoolingDown) as ctx:
                manager.generate_trivia("s", "u")
        err = ctx.exception
        self.assertTrue(err.retryable)
        self.assertEqual(err.limit_reset_at, manager._provider_limit_until["claude"])
        # reset time passes -> claude is tried again and success clears the limit state
        manager._provider_cooldown_until["claude"] = real_time.time() - 1
        manager._claude_limit_hits = 3
        with patch.object(manager, "_call_claude", return_value='{"a": 1}'):
            manager._provider_disabled_reason.pop("groq")
            manager.primary_provider = "claude"
            self.assertEqual(manager.generate_trivia("s", "u")["_provider"], "claude")
        self.assertEqual((manager._claude_limit_hits, manager._provider_limit_until), (0, {}))

    def test_login_failure_still_disables(self):
        manager = self.manager()
        manager.primary_provider = "claude"
        error = ClaudeCLIError("login", lm._CLAUDE_LOGIN_REASON)
        with patch.object(manager, "_call_claude", side_effect=error), patch.object(manager, "_call_groq", return_value='{"a": 1}'):
            manager.generate_trivia("s", "u")
        self.assertIn("claude", manager._provider_disabled_reason)

    def test_sleep_wake_timeouts_do_not_penalize_provider(self):
        manager = self.manager()
        manager.primary_provider = "groq"
        boom = TimeoutError("timed out after 1s")
        for woke, expected_timeouts in ((True, 0), (False, 1)):
            manager._provider_cooldown_until.clear()
            manager._primary_timeouts = 0
            manager._provider_health.clear()
            with patch.object(ka, "recently_resumed", return_value=woke), \
                    patch.object(manager, "_call_groq", side_effect=boom), \
                    patch.object(manager, "_call_claude", side_effect=boom):
                with self.assertRaises(AllProvidersCoolingDown):
                    manager.generate_trivia("s", "u")
            self.assertEqual(manager._primary_timeouts, expected_timeouts)
            if woke:
                self.assertLessEqual(manager._provider_cooldown_until["groq"] - real_time.time(), 10.5)
                self.assertFalse(manager._provider_health.get("groq"))
            else:
                self.assertGreater(manager._provider_cooldown_until["groq"] - real_time.time(), 30)


class FakeClockStop(NonBlockingStopEvent):
    """Stop event whose wait() advances a fake wall clock instead of sleeping."""

    def __init__(self, clock, stop_after=None):
        super().__init__()
        self.clock, self.stop_after = clock, stop_after

    def wait(self, seconds):
        self.waits.append(seconds)
        self.clock[0] += seconds
        if self.stop_after is not None and len(self.waits) >= self.stop_after:
            self.stopped = True
        return self.stopped


class LimitWaitWorkerTests(unittest.TestCase):
    def run_with_clock(self, reset_in, stop_after=None, extra_env=None):
        clock = [1_000_000.0]
        fake_time = types.SimpleNamespace(**{k: getattr(real_time, k) for k in dir(real_time) if not k.startswith("_")})
        fake_time.time = lambda: clock[0]
        reset_at = clock[0] + reset_in
        events = []

        def generate(**_kwargs):
            if clock[0] < reset_at:
                raise AllProvidersCoolingDown(int(reset_at - clock[0]), "x", limit_reset_at=reset_at,
                                              provider_errors={"claude": "limit"})
            return _q()

        stop = FakeClockStop(clock, stop_after)
        env = {"KEEP_AWAKE": "0", **(extra_env or {})}
        with patch.dict(os.environ, env), patch.object(worker, "time", fake_time), \
                patch("worker.generate_question_with_fallback", side_effect=generate):
            try:
                summary = run_generation(_opts(), repository=SheetAlgorithmRepository(), llm_manager=FakeManager(),
                                         stop_event=stop, on_event=events.append)
            except RuntimeError as exc:
                return exc, stop, events
        return summary, stop, events

    def test_long_wait_resumes_after_reset_without_burning_retries(self):
        summary, stop, events = self.run_with_clock(2 * 3600)
        self.assertEqual(summary["produced"], 1)
        self.assertTrue(all(w <= 33 for w in stop.waits))  # short slices -> stop and sleep/wake stay responsive
        self.assertGreater(len(stop.waits), 200)
        notices = [e for e in events if e["event"] == "provider_unavailable"]
        self.assertTrue(0 < len(notices) <= 10)  # rate-limited status events, not one per slice
        self.assertIn("Claude limiti doldu", notices[0]["message"])
        self.assertIn("otomatik devam", notices[0]["message"])
        self.assertTrue(notices[0]["limit_reset_at"])

    def test_stop_is_honoured_during_limit_wait(self):
        summary, stop, _events = self.run_with_clock(2 * 3600, stop_after=3)
        self.assertTrue(summary["stopped"])
        self.assertEqual(summary["produced"], 0)
        self.assertEqual(len(stop.waits), 3)

    def test_wait_beyond_cap_fails_with_message(self):
        exc, stop, _events = self.run_with_clock(3 * 3600, extra_env={"LLM_LIMIT_MAX_WAIT_SECONDS": "3600"})
        self.assertIsInstance(exc, RuntimeError)
        self.assertIn("limit", str(exc))
        self.assertEqual(stop.waits, [])

    def test_long_sleep_with_reset_already_past_keeps_going(self):
        clock = [1_000_000.0]
        fake_time = types.SimpleNamespace(**{k: getattr(real_time, k) for k in dir(real_time) if not k.startswith("_")})
        fake_time.time = lambda: clock[0]
        reset_at = clock[0] + 2 * 3600
        calls = []

        def generate(**_kwargs):
            calls.append(1)
            if len(calls) <= 2:  # 2nd call still sees the stale limit error although 9 h passed
                raise AllProvidersCoolingDown(5, "x", limit_reset_at=reset_at)
            return _q()

        class SleepyStop(FakeClockStop):
            def wait(self, seconds):
                if not self.waits:
                    self.clock[0] += 9 * 3600  # the PC slept through the reset
                return super().wait(seconds)

        with patch.dict(os.environ, {"KEEP_AWAKE": "0"}), patch.object(worker, "time", fake_time), \
                patch("worker.generate_question_with_fallback", side_effect=generate):
            summary = run_generation(_opts(), repository=SheetAlgorithmRepository(), llm_manager=FakeManager(),
                                     stop_event=SleepyStop(clock))
        self.assertEqual(summary["produced"], 1)

    def test_outage_cap_unchanged_for_short_outages(self):
        err = AllProvidersCoolingDown(299, "x")  # no limit_reset_at -> classic path still capped by LLM_OUTAGE_MAX_WAIT_SECONDS
        with patch.dict(os.environ, {"LLM_OUTAGE_MAX_WAIT_SECONDS": "0", "KEEP_AWAKE": "0"}), \
                patch("worker.generate_question_with_fallback", side_effect=err):
            with self.assertRaises(RuntimeError):
                run_generation(_opts(), repository=SheetAlgorithmRepository(), llm_manager=FakeManager(),
                               stop_event=NonBlockingStopEvent())

    def test_run_generation_holds_keep_awake(self):
        seen = []
        with patch.object(worker, "_run_generation", side_effect=lambda *a, **k: seen.append(ka._count) or {}):
            run_generation(_opts())
        self.assertEqual(seen, [1])
        self.assertEqual(ka._count, 0)


class ReviewFixTests(unittest.TestCase):
    def manager(self):
        return LimitManagerTests.manager(self)

    def test_limit_stops_after_first_model_and_login_too(self):
        for reason in (_limit_reason(), lm._CLAUDE_LOGIN_REASON):
            manager = self.manager()
            with patch.object(lm, "run_claude_cli", side_effect=ClaudeCLIError("x", reason)) as cli:
                for _ in range(3):
                    with self.assertRaises(Exception):
                        manager._call_claude("s", "u")
            self.assertEqual(cli.call_count, 3)  # one CLI call per request, not 3 models each (9)

    def test_model_named_limit_skips_only_that_model(self):
        manager = self.manager()
        reason = _limit_reason("Opus weekly limit reached · resets 3pm")
        calls = []

        def fake(system, user, model, *a, **k):
            calls.append(model)
            if model == "haiku":
                raise ClaudeCLIError("claude CLI exit 1: You've hit your Haiku limit", reason)
            return '{"a": 1}'
        with patch.object(lm, "run_claude_cli", side_effect=fake):
            self.assertEqual(manager._call_claude("s", "u"), '{"a": 1}')
        self.assertEqual(calls, ["haiku", "sonnet"])

    def test_unknown_zone_is_not_guessed(self):
        now = 1_700_000_000.0
        for zone in ("America/New_York", "Asia/Tokyo"):
            self.assertIsNone(lm.parse_limit_reset(f"resets 3pm ({zone})", now))
            err = ClaudeCLIError("x", _limit_reason(f"You've hit your limit · resets 3pm ({zone})"))
            self.assertEqual(lm.claude_limit_retry_at(err, 1, now=now), now + 5 * 3600 + 60)
        self.assertIsNotNone(lm.parse_limit_reset("resets 3pm (Europe/Istanbul)", now))

    def test_concurrent_limit_errors_count_once(self):
        manager = self.manager()
        manager.primary_provider = "claude"
        with patch.object(manager, "_call_claude", side_effect=ClaudeCLIError("limit", _limit_reason())), \
                patch.object(manager, "_call_groq", return_value='{"a": 1}'):
            manager.generate_trivia("s", "u")
            first = manager._provider_limit_until["claude"]
            manager._provider_cooldown_until.pop("claude")  # a concurrent worker was already past the cooldown check
            manager.generate_trivia("s", "u")
        self.assertEqual(manager._claude_limit_hits, 1)
        self.assertEqual(manager._provider_limit_until["claude"], first)

    def test_classifier_forms_and_false_positives(self):
        for text in ("Opus weekly limit reached ∙ resets Nov 20, 2pm", "Sonnet limit reached · resets 3pm",
                     "Claude AI usage limit reached|1700000000"):
            self.assertTrue(lm.is_claude_limit_reason(lm._classify_claude_output(text)), text)
        self.assertEqual(lm.parse_limit_reset(lm._classify_claude_output("Claude AI usage limit reached|1700000000"),
                                              1_700_000_000.0 - 3600), 1_700_000_000.0)
        for text in ("Approaching usage limit · resets 3pm", "Credit balance is too low", "API Error: 429 rate limited",
                     'API Error: 429 {"error": "rate limit exceeded"}'):
            self.assertIsNone(lm._classify_claude_output(text), text)
        self.assertIsNone(lm._classify_claude_output("Sure.\nOpus weekly limit reached · resets 3pm\nBye", whole=True))
        self.assertIsNone(lm._classify_claude_output("Opus weekly limit reached · resets 3pm" + " x" * 200, whole=True))

    def test_sleep_resume_default_cooldown_is_ten_seconds(self):
        manager = self.manager()
        manager.primary_provider = "groq"
        with patch.object(ka, "recently_resumed", return_value=True), \
                patch.object(manager, "_call_groq", side_effect=TimeoutError("timed out after 1s")), \
                patch.object(manager, "_call_claude", side_effect=TimeoutError("timed out after 1s")):
            with self.assertRaises(AllProvidersCoolingDown):
                manager.generate_trivia("s", "u")
        left = manager._provider_cooldown_until["groq"] - real_time.time()
        self.assertTrue(8 < left <= 10.5, left)


if __name__ == "__main__":
    unittest.main()
