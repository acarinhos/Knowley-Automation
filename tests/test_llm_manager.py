"""
Knowley Soru Üretim Motoru v1.0.3
MultiLLMManager Çoklu Sağlayıcı ve Fallback Birim Testleri
"""

import os
import time
import unittest
from unittest.mock import Mock, patch
from core.llm_manager import AllProvidersCoolingDown, MultiLLMManager, ProviderCallError


class TestMultiLLMManager(unittest.TestCase):

    def setUp(self):
        # Birim testleri gerçek anahtar veya ağ erişimi gerektirmemeli.
        with patch.dict(
            "os.environ",
            {
                "NVIDIA_API_KEY": "test-only-placeholder",
                "LLM_ALLOWED_PROVIDERS": "nvidia",
            },
        ):
            self.manager = MultiLLMManager()

    def test_providers_initialized(self):
        """Sağlayıcı havuzunda en az bir sağlayıcı bulunmalıdır."""
        self.assertGreaterEqual(len(self.manager.providers), 1)
        for p in self.manager.providers:
            self.assertIn(p, ["gemini", "groq", "cohere", "nvidia"])

    def test_default_enables_each_configured_provider_as_fallback(self):
        keys = {
            "GEMINI_API_KEY": "test-gemini",
            "GROQ_API_KEY": "test-groq",
            "COHERE_API_KEY": "test-cohere",
            "NVIDIA_API_KEY": "test-nvidia",
        }
        with patch.dict("os.environ", keys):
            os.environ.pop("LLM_ALLOWED_PROVIDERS", None)
            os.environ.pop("LLM_PRIMARY_PROVIDER", None)  # a developer .env may set it
            manager = MultiLLMManager()

        self.assertEqual(manager.providers, ["gemini", "groq", "cohere", "nvidia"])

    @patch.object(MultiLLMManager, "_call_nvidia")
    def test_nvidia_provider_is_supported(self, mock_nvidia):
        mock_nvidia.return_value = '{"question": "NVIDIA Question"}'
        self.manager.providers = ["nvidia"]

        result = self.manager.generate_trivia("sys", "user")

        self.assertEqual(result["_provider"], "nvidia")
        self.assertEqual(result["question"], "NVIDIA Question")

    @patch.object(MultiLLMManager, "_call_gemini")
    @patch.object(MultiLLMManager, "_call_groq")
    @patch.object(MultiLLMManager, "_call_cohere")
    @patch.object(MultiLLMManager, "_call_nvidia")
    def test_primary_provider_rotates_across_configured_providers(
        self, mock_nvidia, mock_cohere, mock_groq, mock_gemini
    ):
        """Başarılı soru çağrıları etkin sağlayıcılar arasında sırayla dağıtılır."""
        mock_gemini.return_value = '{"question": "Gemini Question"}'
        mock_groq.return_value = '{"question": "Groq Question"}'
        mock_cohere.return_value = '{"question": "Cohere Question"}'
        mock_nvidia.return_value = '{"question": "NVIDIA Question"}'

        self.manager.providers = ["gemini", "groq", "cohere", "nvidia"]
        providers = [
            self.manager.generate_trivia("sys", "user")["_provider"]
            for _ in range(4)
        ]

        self.assertEqual(providers, ["gemini", "groq", "cohere", "nvidia"])
        for mock_provider in (mock_gemini, mock_groq, mock_cohere, mock_nvidia):
            self.assertEqual(mock_provider.call_count, 1)

    @patch.object(MultiLLMManager, "_call_gemini")
    @patch.object(MultiLLMManager, "_call_groq")
    def test_fallback_on_error(self, mock_groq, mock_gemini):
        """Bir sağlayıcı hata (örn. 429 Rate Limit) verdiğinde otomatik olarak sıradaki motora geçmelidir."""
        mock_gemini.side_effect = Exception("429 Too Many Requests")
        mock_groq.return_value = '{"question": "Groq Fallback Question"}'

        self.manager.providers = ["gemini", "groq"]

        res = self.manager.generate_trivia("sys", "user")
        self.assertEqual(res["_provider"], "groq")
        self.assertEqual(res["question"], "Groq Fallback Question")

    @patch.object(MultiLLMManager, "_call_gemini")
    @patch.object(MultiLLMManager, "_call_groq")
    @patch.object(MultiLLMManager, "_call_cohere")
    def test_all_providers_fail_raises_runtime_error(self, mock_cohere, mock_groq, mock_gemini):
        """Tüm sağlayıcılar hata verdiğinde RuntimeError fırlatılmalıdır."""
        mock_gemini.side_effect = Exception("Gemini Error")
        mock_groq.side_effect = Exception("Groq Error")
        mock_cohere.side_effect = Exception("Cohere Error")

        self.manager.providers = ["gemini", "groq", "cohere"]

        with self.assertRaises(AllProvidersCoolingDown) as ctx:
            self.manager.generate_trivia("sys", "user")
        self.assertIn("Tüm LLM sağlayıcıları hata verdi", str(ctx.exception))

    @patch.object(MultiLLMManager, "_call_cohere")
    def test_cooldown_provider_is_not_called_again(self, mock_cohere):
        mock_cohere.side_effect = Exception("429 Too Many Requests")
        self.manager.providers = ["cohere"]
        with self.assertRaises(AllProvidersCoolingDown):
            self.manager.generate_trivia("sys", "user")
        with self.assertRaises(AllProvidersCoolingDown):
            self.manager.generate_trivia("sys", "user")
        self.assertEqual(mock_cohere.call_count, 1)

    def test_cohere_stops_model_cascade_on_rate_limit(self):
        client = Mock()
        client.chat.side_effect = Exception("429 Too Many Requests")
        self.manager.cohere_client = client
        self.manager.cohere_models = ["one", "two", "three"]

        with self.assertRaises(RuntimeError):
            self.manager._call_cohere("sys", "user")

        self.assertEqual(client.chat.call_count, 1)

    def test_gemini_error_keeps_correct_provider_label(self):
        client = Mock()
        client.models.generate_content.side_effect = Exception("invalid model")
        self.manager.gemini_client = client
        self.manager.gemini_models = ["test-model"]
        self.manager.gemini_quota_guard = None

        with self.assertRaises(ProviderCallError) as ctx:
            self.manager._call_gemini("sys", "user")

        self.assertIn("Gemini provider request failed", str(ctx.exception))

    @patch.object(MultiLLMManager, "_call_cohere")
    def test_markdown_code_block_stripping(self, mock_cohere):
        """Markdown kod blokları (```json ... ```) temizlenip geçerli JSON olarak ayrıştırılmalıdır."""
        mock_cohere.return_value = '```json\n{"question": "Cleaned Question"}\n```'
        self.manager.providers = ["cohere"]

        res = self.manager.generate_trivia("sys", "user")
        self.assertEqual(res["_provider"], "cohere")
        self.assertEqual(res["question"], "Cleaned Question")

class ProviderCallErrorQuotaClassTest(unittest.TestCase):
    @staticmethod
    def _err(msg):
        exc = Exception(msg)
        exc.status_code = 429
        return ProviderCallError("Groq", exc)

    def test_groq_tpm_is_short_cooldown_not_exhausted(self):
        err = self._err(
            "Rate limit reached for model llama on tokens per minute (TPM): Limit 8000, Used 5629, "
            "Requested 4746. Please try again in 17.81s. Upgrade to Dev Tier today at https://console.groq.com"
        )
        self.assertFalse(err.quota_exhausted)
        self.assertEqual(err.retry_after, 18)

    def test_daily_limits_still_exhausted(self):
        for msg in (
            "Rate limit reached on tokens per day (TPD): Limit 100000, Used 99999. Please try again in 14m22s",
            "Quota exceeded for metric requests per day, limit: 20",
            "quotaId: GenerateRequestsPerDayPerProjectPerModel-FreeTier",
            "You exceeded your monthly request limit",
        ):
            self.assertTrue(self._err(msg).quota_exhausted, msg)

class FastTranslationFallbackTest(unittest.TestCase):
    def _manager(self):
        with patch.dict("os.environ", {"NVIDIA_API_KEY": "x", "COHERE_API_KEY": "y"}):
            os.environ.pop("LLM_ALLOWED_PROVIDERS", None)
            os.environ.pop("LLM_PRIMARY_PROVIDER", None)  # a developer .env may set it
            m = MultiLLMManager()
        m.providers = ["nvidia", "cohere"]
        return m

    def test_fast_skips_recent_timeout_provider_and_caps_timeout(self):
        m = self._manager()
        m._record_health("nvidia", 30.0, "timeout")
        m._call_nvidia = Mock(return_value="{}")
        m._call_cohere = Mock(return_value='{"a": 1}')
        res = m.generate_trivia("s", "u", max_output_tokens=100, fast=True)
        self.assertEqual(res["_provider"], "cohere")
        m._call_nvidia.assert_not_called()
        self.assertEqual(m._call_cohere.call_args.kwargs["request_timeout"], 20.0)

    def test_non_fast_keeps_slow_provider_and_no_timeout_cap(self):
        m = self._manager()
        m._record_health("nvidia", 30.0, "timeout")
        m._call_nvidia = Mock(return_value='{"a": 1}')
        m._call_cohere = Mock(return_value='{"a": 1}')
        m.generate_trivia("s", "u")
        called = m._call_nvidia if m._call_nvidia.called else m._call_cohere
        self.assertNotIn("request_timeout", called.call_args.kwargs)

class ShortWindow429Test(unittest.TestCase):
    TPM = ("Rate limit reached on tokens per minute (TPM): Limit 8000, Used 5629, Requested 4746. "
           "Please try again in 1.5s")

    def _manager(self, providers):
        with patch.dict("os.environ", {"NVIDIA_API_KEY": "x"}):
            m = MultiLLMManager()
        m.providers = list(providers)
        return m

    @staticmethod
    def _exc(msg):
        e = Exception(msg)
        e.status_code = 429
        return ProviderCallError("Groq", e)

    def test_cohere_monthly_trial_message_is_exhausted(self):
        self.assertTrue(self._exc("trial key limited to 1000 API calls / month").quota_exhausted)
        self.assertTrue(self._exc("limit of 100 requests/day reached").quota_exhausted)

    def test_repeated_short_429_never_disables(self):
        m = self._manager(["groq"])
        for _ in range(4):
            m._provider_cooldown_until.clear()
            m._call_groq = Mock(side_effect=self._exc(self.TPM))
            with self.assertRaises(AllProvidersCoolingDown):
                m.generate_trivia("s", "u")
        self.assertNotIn("groq", m._provider_disabled_reason)

    def test_groq_disabled_plus_gemini_cooldown_is_retryable(self):
        m = self._manager(["groq", "gemini"])
        m._provider_disabled_reason["groq"] = "repeated HTTP 429; paused for the rest of this run"
        m._provider_cooldown_until["gemini"] = time.time() + 30
        m._provider_cooldown_retryable["gemini"] = False
        with self.assertRaises(AllProvidersCoolingDown) as ctx:
            m.generate_trivia("s", "u")
        self.assertTrue(ctx.exception.retryable)
        self.assertLessEqual(ctx.exception.retry_after, 30)

    def test_all_disabled_is_not_retryable(self):
        m = self._manager(["groq"])
        m._provider_disabled_reason["groq"] = "authentication failed (HTTP 401)"
        with self.assertRaises(AllProvidersCoolingDown) as ctx:
            m.generate_trivia("s", "u")
        self.assertFalse(ctx.exception.retryable)

    def test_fast_mode_still_tries_slow_provider_when_others_disabled(self):
        m = self._manager(["nvidia", "cohere", "groq"])
        m._provider_disabled_reason.update({"cohere": "x", "groq": "y"})
        m._record_health("nvidia", 30.0, "timeout")
        m._call_nvidia = Mock(return_value='{"a": 1}')
        self.assertEqual(m.generate_trivia("s", "u", fast=True)["_provider"], "nvidia")

class GeminiLocalGuardWaitTest(unittest.TestCase):
    def _manager(self, reserves):
        with patch.dict("os.environ", {"NVIDIA_API_KEY": "x"}):
            m = MultiLLMManager()
        m.gemini_models = ["gm"]
        m.gemini_quota_guard = Mock()
        m.gemini_quota_guard.reserve.side_effect = reserves
        m.gemini_client = Mock()
        m.gemini_client.models.generate_content.return_value = Mock(text="{}", usage_metadata=None)
        return m

    def test_short_local_wait_sleeps_then_proceeds(self):
        from core import stage_timing
        m = self._manager([("", 3), ("gm", 0)])
        stage_timing.reset()
        with patch("core.llm_manager.time.sleep") as sleep:
            self.assertEqual(m._call_gemini("s", "u"), "{}")
        sleep.assert_called_once_with(3)
        self.assertIn("provider_wait", stage_timing.snapshot())

    def test_long_local_wait_still_raises(self):
        m = self._manager([("", 25)])
        with patch("core.llm_manager.time.sleep") as sleep:
            with self.assertRaises(AllProvidersCoolingDown) as ctx:
                m._call_gemini("s", "u")
        sleep.assert_not_called()
        self.assertEqual(ctx.exception.retry_after, 25)

class ShortWindowReviewFollowupTest(unittest.TestCase):
    @staticmethod
    def _exc(msg):
        e = Exception(msg)
        e.status_code = 429
        return ProviderCallError("X", e)

    def test_cohere_per_minute_body_is_short_not_exhausted(self):
        err = self._exc("trial key limited to 20 API calls / minute")
        self.assertFalse(err.quota_exhausted)
        self.assertTrue(err.short_window)

    def test_daily_marker_beats_short_retry_hint(self):
        self.assertTrue(self._exc("Limit reached for requests per day (RPD). Please try again in 30s").quota_exhausted)

    def test_groq_tpm_with_today_still_not_exhausted(self):
        err = self._exc("tokens per minute (TPM): Limit 8000. Please try again in 17.81s. Upgrade to Dev Tier today")
        self.assertFalse(err.quota_exhausted)

    def test_minute_second_hint_parsed(self):
        err = self._exc("Rate limit on tokens per minute. Please try again in 1m5.2s.")
        self.assertEqual(err.retry_after, 65)
        self.assertTrue(err.short_window)


if __name__ == "__main__":
    unittest.main()
