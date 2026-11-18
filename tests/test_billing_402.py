"""HTTP 402 / depleted credits disables a provider for the run (no cooldown loop); mock only."""
import time
import unittest
from unittest.mock import Mock, patch

import worker
from core.llm_manager import (
    AllProvidersCoolingDown, MultiLLMManager, ProviderCallError, _GeminiQuotaGuard, _is_billing_error,
)

BODY = ("402 RESOURCE_EXHAUSTED. {'error': {'code': 402, 'message': 'Your prepayment credits are depleted. "
        "Please go to AI Studio at https://ai.studio/projects to manage your project and billing.', "
        "'status': 'RESOURCE_EXHAUSTED'}}")


class _ClientError(Exception):
    code = 402


def _manager(providers):
    with patch.dict("os.environ", {"NVIDIA_API_KEY": "x"}):
        m = MultiLLMManager()
    m.providers = list(providers)
    return m


def _gemini(m):
    m.gemini_models = ["gm", "gm2"]
    m.gemini_quota_guard = _GeminiQuotaGuard(["gm", "gm2"])
    m.gemini_quota_guard._save = lambda: None
    m.gemini_client = Mock()
    m.gemini_client.models.generate_content.side_effect = _ClientError(BODY)


class ClassificationTest(unittest.TestCase):
    def test_402_and_markers_are_billing(self):
        self.assertTrue(_is_billing_error(_ClientError(BODY)))
        self.assertTrue(_is_billing_error(Exception("Payment Required")))
        self.assertTrue(ProviderCallError("Groq", Exception("HTTP 402 payment required")).billing_failure)
        self.assertFalse(ProviderCallError("Groq", Exception("HTTP 402 x")).retryable)

    def test_not_confused_with_429_or_timeout(self):
        e429 = Exception("429 RESOURCE_EXHAUSTED quota exceeded, check your plan and billing details. retry in 5s")
        e429.status_code = 429
        self.assertFalse(_is_billing_error(e429))
        err = ProviderCallError("Groq", e429)
        self.assertFalse(err.billing_failure)
        self.assertTrue(err.retryable)
        self.assertFalse(_is_billing_error(TimeoutError("read timed out")))


class DisableTest(unittest.TestCase):
    def test_gemini_402_disables_without_cooldown_and_never_called_again(self):
        m = _manager(["gemini", "groq"])
        _gemini(m)
        m._call_groq = Mock(return_value='{"ok": 1}')
        res = m.generate_trivia("s", "u")
        self.assertEqual(res["_provider"], "groq")
        reason = m._provider_disabled_reason["gemini"]
        self.assertIn("kredi", reason)
        self.assertIn("402", reason)
        self.assertNotIn("gemini", m._provider_cooldown_until)
        self.assertEqual(m.gemini_client.models.generate_content.call_count, 1)  # no second model retry
        for _ in range(3):
            m.generate_trivia("s", "u")
        self.assertEqual(m.gemini_client.models.generate_content.call_count, 1)

    def test_translation_fast_path_skips_disabled_gemini(self):
        m = _manager(["gemini", "groq"])
        _gemini(m)
        m._call_groq = Mock(return_value='{"ok": 1}')
        m.generate_trivia("s", "u", fast=True)
        m.generate_trivia("s", "u", fast=True)
        self.assertEqual(m.gemini_client.models.generate_content.call_count, 1)
        self.assertEqual(m._call_groq.call_count, 2)

    def test_all_disabled_is_non_retryable_with_readable_reasons_and_redaction(self):
        m = _manager(["gemini", "groq"])
        _gemini(m)
        m.gemini_key = "AIzaSECRETSECRETKEY123"
        m._call_groq = Mock(side_effect=ProviderCallError("Groq", Exception("402 Payment Required key=AIzaSECRETSECRETKEY123")))
        with self.assertRaises(AllProvidersCoolingDown) as ctx:
            m.generate_trivia("s", "u")
        err = ctx.exception
        self.assertFalse(err.retryable)
        self.assertFalse(err.quota_limited)
        reasons = worker.provider_reasons(err)
        self.assertIn("gemini: fatura/kredi tükendi", reasons)
        self.assertIn("groq: fatura/kredi tükendi", reasons)
        self.assertNotIn("SECRETSECRET", reasons)
        # second call: both disabled, immediate non-retryable abort, no more provider calls
        calls = m._call_groq.call_count
        with self.assertRaises(AllProvidersCoolingDown) as ctx2:
            m.generate_trivia("s", "u")
        self.assertFalse(ctx2.exception.retryable)
        self.assertEqual(m._call_groq.call_count, calls)
        self.assertIn("kredi", worker.provider_reasons(ctx2.exception))

    def test_status_exposes_disabled_reason(self):
        m = _manager(["gemini", "groq"])
        _gemini(m)
        m._call_groq = Mock(return_value='{"ok": 1}')
        m.generate_trivia("s", "u")
        self.assertIn("kredi", m.status(live=False)["gemini"]["disabled_reason"])

    def test_one_provider_cooling_plus_billing_disabled_still_retryable(self):
        m = _manager(["gemini", "groq"])
        m._provider_disabled_reason["gemini"] = "fatura/kredi tükendi (HTTP 402) — x"
        m._provider_cooldown_until["groq"] = time.time() + 20
        with self.assertRaises(AllProvidersCoolingDown) as ctx:
            m.generate_trivia("s", "u")
        self.assertTrue(ctx.exception.retryable)
        self.assertFalse(ctx.exception.quota_limited)


GROQ_413 = ("Error code: 413 - {'error': {'message': 'Request too large for model `qwen/qwen3.8-27b` in organization "
            "`org_x` service tier `on_demand` on input tokens per minute (ITPM): Limit 7000, Requested 9000, please "
            "reduce your message size and try again. Need more tokens? Upgrade to Dev Tier today at "
            "https://console.groq.com/settings/billing', 'type': 'tokens', 'code': 'rate_limit_exceeded'}}")
GROQ_429 = ("Error code: 429 - {'error': {'message': 'Rate limit reached for model `openai/gpt-oss-120b` on tokens per "
            "minute (TPM): Limit 8000, Used 5629, Requested 4746. Please try again in 17.81s. Need more tokens? "
            "Upgrade to Dev Tier today at https://console.groq.com/settings/billing', 'type': 'tokens'}}")


def _status_exc(text, status):
    e = Exception(text)
    e.status_code = status
    return e


class GroqBillingUrlFalsePositiveTest(unittest.TestCase):
    def test_groq_413_and_429_bodies_are_not_billing(self):
        for text, status in ((GROQ_413, 413), (GROQ_429, 429)):
            self.assertFalse(_is_billing_error(_status_exc(text, status)), status)
            self.assertFalse(_is_billing_error(Exception(text)), status)  # even without a status attribute
            self.assertFalse(ProviderCallError("Groq", _status_exc(text, status)).billing_failure)

    def test_groq_413_does_not_disable_groq(self):
        m = _manager(["groq"])
        m._call_groq = Mock(side_effect=ProviderCallError("Groq", _status_exc(GROQ_413, 413)))
        with self.assertRaises(AllProvidersCoolingDown):
            m.generate_trivia("s", "u")
        self.assertNotIn("groq", m._provider_disabled_reason)

    def test_phrase_ignored_on_other_status(self):
        self.assertFalse(_is_billing_error(_status_exc("payment required", 503)))
        self.assertTrue(_is_billing_error(_status_exc("payment required", 403)))

    def test_real_gemini_402_body_is_billing(self):
        self.assertTrue(_is_billing_error(_ClientError(BODY)))
        self.assertTrue(_is_billing_error(Exception(BODY)))


if __name__ == "__main__":
    unittest.main()
