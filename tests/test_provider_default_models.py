import os
import unittest
from unittest.mock import MagicMock, patch

from core.llm_manager import MultiLLMManager


def _manager(**env):
    base = {"COHERE_API_KEY": "x", "NVIDIA_API_KEY": "x", "LLM_ALLOWED_PROVIDERS": "cohere,nvidia"}
    with patch.dict(os.environ, {**base, **env}):
        os.environ.pop("COHERE_MODELS", None) if "COHERE_MODELS" not in env else None
        os.environ.pop("NVIDIA_MODELS", None) if "NVIDIA_MODELS" not in env else None
        return MultiLLMManager()


class ProviderDefaultModelsTest(unittest.TestCase):
    def test_fast_models_first_slow_ones_last_or_gone(self):
        m = _manager()
        self.assertEqual(m.cohere_models[0], "command-r7b-12-2024")
        self.assertEqual(m.cohere_models[-1], "command-a-03-2025")  # times out on production prompts
        self.assertEqual(m.nvidia_models[0], "nvidia/nemotron-3.5-bolt-e4b")
        self.assertNotIn("openai/gpt-oss-20b", m.nvidia_models)

    def test_env_override_wins(self):
        m = _manager(NVIDIA_MODELS="a/b", COHERE_MODELS="command-a-03-2025")
        self.assertEqual(m.nvidia_models, ["a/b"])
        self.assertEqual(m.cohere_models, ["command-a-03-2025"])

    def test_cohere_max_tokens_clamped_for_command_r(self):
        m = _manager(COHERE_MODELS="command-r7b-12-2024,command-a-03-2025")
        m.cohere_client = MagicMock()
        m._record_success = MagicMock()
        m._call_cohere("s", "u", max_output_tokens=4900)
        self.assertEqual(m.cohere_client.chat.call_args.kwargs["max_tokens"], 4096)
        m.cohere_models = ["command-a-03-2025"]
        m._call_cohere("s", "u", max_output_tokens=4900)
        self.assertEqual(m.cohere_client.chat.call_args.kwargs["max_tokens"], 4900)

    def test_cohere_truncated_output_moves_to_next_model(self):
        m = _manager(COHERE_MODELS="command-r7b-12-2024,command-a-03-2025")
        m._record_success = MagicMock()
        truncated = MagicMock(finish_reason="MAX_TOKENS")
        ok = MagicMock(finish_reason="COMPLETE")
        ok.message.content = [MagicMock(text='{"a": 1}')]
        m.cohere_client = MagicMock()
        m.cohere_client.chat.side_effect = [truncated, ok]
        self.assertEqual(m._call_cohere("s", "u"), '{"a": 1}')
        self.assertEqual(m.cohere_client.chat.call_count, 2)
        m.cohere_client.chat.side_effect = [truncated, truncated]  # all truncated: fails, no loop
        with self.assertRaises(Exception):
            m._call_cohere("s", "u")
        self.assertEqual(m.cohere_client.chat.call_count, 4)


class StaleSavedModelsTest(unittest.TestCase):
    def test_stale_provider_list_resets_only_that_provider(self):
        import json, tempfile
        from pathlib import Path
        from core import llm_settings as ls
        groq = ls.available_models("groq")[:1]
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "s.json"
            f.write_text(json.dumps({"providers": ["groq", "nvidia"],
                                     "models": {"groq": groq, "nvidia": ["openai/gpt-oss-20b"]}}), encoding="utf-8")
            loaded = ls.load_models(f)
        self.assertEqual(loaded["groq"], groq)
        self.assertEqual(loaded["nvidia"], ls.available_models("nvidia"))


if __name__ == "__main__":
    unittest.main()
