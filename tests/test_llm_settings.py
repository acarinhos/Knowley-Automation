import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import llm_settings
from core.llm_settings import (
    DEFAULT_SELECTION, PROVIDERS, allowed_env_value, apply_selection, key_status, load_selection, save_selection,
    validate_selection,
)


class SelectionLogicTests(unittest.TestCase):
    def setUp(self):  # a developer's .env may set LLM_PRIMARY_PROVIDER=claude; these tests are about the plain default
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("LLM_PRIMARY_PROVIDER", None)

    def test_default_is_gemini_and_groq_only(self):
        self.assertEqual(DEFAULT_SELECTION, ("gemini", "groq"))
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(load_selection(Path(tmp) / "missing.json"), ["gemini", "groq"])

    def test_selection_to_allowed_list(self):
        self.assertEqual(allowed_env_value(["groq", "gemini"]), "gemini,groq")  # canonical order
        self.assertEqual(allowed_env_value(["Cohere", "gemini", "gemini"]), "gemini,cohere")
        self.assertEqual(validate_selection(PROVIDERS), list(PROVIDERS))

    def test_empty_or_unknown_selection_is_rejected(self):
        for bad in ([], [""], ["openai"], ["gemini", "bogus"]):
            with self.assertRaises(ValueError):
                validate_selection(bad)

    def test_save_and_load_round_trip_and_invalid_file_falls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sel.json"
            self.assertEqual(save_selection(["nvidia", "groq"], path), ["groq", "nvidia"])
            self.assertEqual(load_selection(path), ["groq", "nvidia"])
            with self.assertRaises(ValueError):
                save_selection([], path)
            self.assertEqual(load_selection(path), ["groq", "nvidia"])  # untouched by the rejected save
            path.write_text(json.dumps({"providers": []}), encoding="utf-8")
            self.assertEqual(load_selection(path), ["gemini", "groq"])
            path.write_text("not json", encoding="utf-8")
            self.assertEqual(load_selection(path), ["gemini", "groq"])

    def test_key_status_hides_values(self):
        status = key_status({"GEMINI_API_KEY": "x", "GROQ_API_KEY": " ", "COHERE_API_KEY": ""})
        self.assertEqual(status, {"gemini": True, "groq": False, "cohere": False, "nvidia": False})

    def test_apply_sets_env_and_resets_shared_manager(self):
        from core import llm_manager

        with patch.dict(os.environ, {}, clear=False):
            llm_manager._global_llm_manager = object()
            self.assertEqual(apply_selection(["groq"]), ["groq"])
            self.assertEqual(os.environ["LLM_ALLOWED_PROVIDERS"], "groq")
            self.assertIsNone(llm_manager._global_llm_manager)
            with self.assertRaises(ValueError):
                apply_selection([])
            self.assertEqual(os.environ["LLM_ALLOWED_PROVIDERS"], "groq")  # invalid input changes nothing

    def test_manager_honours_the_allowed_list(self):
        from core.llm_manager import MultiLLMManager

        env = {"GEMINI_API_KEY": "g", "GROQ_API_KEY": "r", "COHERE_API_KEY": "c", "NVIDIA_API_KEY": "n"}
        with patch.dict(os.environ, {**env, "LLM_ALLOWED_PROVIDERS": allowed_env_value(DEFAULT_SELECTION)}):
            with patch("core.llm_manager.genai.Client"), patch("core.llm_manager.Groq", create=True):
                manager = MultiLLMManager()
        self.assertEqual(manager.providers, ["gemini", "groq"])


if __name__ == "__main__":
    unittest.main()


class ClaudeSelectionTests(unittest.TestCase):
    """The user's real file shape: gemini/groq/cohere, no claude marker."""
    FILE = {"providers": ["gemini", "groq", "cohere"], "models": {"gemini": ["gemini-2.5-flash"]}}

    def _path(self, data):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "sel.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def _load(self, data, primary, ready=True):
        env = {"LLM_PRIMARY_PROVIDER": primary} if primary else {}
        with patch.dict(os.environ, env), patch("core.llm_manager.claude_ready", return_value=ready):
            if not primary:
                os.environ.pop("LLM_PRIMARY_PROVIDER", None)
            return load_selection(self._path(data))

    def test_undecided_with_primary_claude_adds_it_first(self):
        self.assertEqual(self._load(self.FILE, "claude"), ["claude", "gemini", "groq", "cohere"])

    def test_without_primary_or_when_not_ready_nothing_changes(self):
        self.assertEqual(self._load(self.FILE, ""), ["gemini", "groq", "cohere"])
        self.assertEqual(self._load(self.FILE, "claude", ready=False), ["gemini", "groq", "cohere"])

    def test_explicit_false_is_respected(self):
        self.assertEqual(self._load({**self.FILE, "claude_selected": False}, "claude"), ["gemini", "groq", "cohere"])

    def test_save_writes_marker_and_keeps_models(self):
        path = self._path(self.FILE)
        save_selection(["claude", "groq"], path)
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertIs(data["claude_selected"], True)
        self.assertEqual(data["models"]["claude"], ["haiku", "sonnet", "opus"])
        save_selection(["groq"], path)
        self.assertIs(json.loads(path.read_text(encoding="utf-8"))["claude_selected"], False)
        with patch.dict(os.environ, {"LLM_PRIMARY_PROVIDER": "claude"}), patch("core.llm_manager.claude_ready", return_value=True):
            self.assertEqual(load_selection(path), ["groq"])  # the saved false sticks

    def test_selection_info_has_claude_with_hint(self):
        with patch("core.llm_settings.key_status", return_value={"claude": False, "gemini": True}):
            rows = {r["name"]: r for r in llm_settings.selection_info(["gemini"])}
        self.assertEqual(rows["claude"]["models"], ["haiku", "sonnet", "opus"])
        self.assertIn("claude auth login", rows["claude"]["hint"])
        self.assertEqual(rows["gemini"]["hint"], "")

    def test_ui_payload_with_claude_reaches_apply_and_manager_tries_it_first(self):
        import ui_server
        from core import llm_manager

        env = {"LLM_PRIMARY_PROVIDER": "claude", "GROQ_API_KEY": "gsk_test_key_value", "LLM_ALLOWED_PROVIDERS": "groq"}
        with patch.dict(os.environ, env), patch("core.llm_manager.claude_ready", return_value=True), \
                patch("core.llm_manager.claude_cmd", return_value="claude"):
            manager, err = ui_server.JobManager._make_manager(["groq", "claude"], {"claude": ["haiku"]})
            self.assertEqual(err, "")
            self.assertEqual(manager.providers[-1], "claude")
            self.assertEqual(manager._health_ordered_providers()[0], "claude")  # primary first, not just allowed
            with patch.object(ui_server, "save_selection", return_value=["groq", "claude"]) as save, \
                    patch.object(ui_server, "apply_selection") as apply:
                job = ui_server.JobManager.__new__(ui_server.JobManager)
                job.lock, job.jobs = __import__("threading").Lock(), {}
                job.set_providers(["groq", "claude"], {"claude": ["haiku"]})
            self.assertEqual(save.call_args[0][0], ["groq", "claude"])
            self.assertEqual(apply.call_args[0][0], ["groq", "claude"])
            self.assertEqual(job.models["claude"], ["haiku"])


class ProviderPayloadAndReadyCacheTests(unittest.TestCase):
    def test_bad_payloads_are_value_errors(self):
        import ui_server

        job = ui_server.JobManager.__new__(ui_server.JobManager)
        for sel, models in ((None, None), ("gemini", None), ([1], None), (["groq"], ["x"]), (["groq"], {"groq": "x"})):
            with self.assertRaises(ValueError):
                job.set_providers(sel, models)

    def test_claude_ready_false_expires_true_sticks(self):
        from core import llm_manager as lm

        lm.claude_ready.cache_clear()
        self.addCleanup(lm.claude_ready.cache_clear)
        calls = []

        def run(*a, **k):
            calls.append(1)
            return type("R", (), {"stdout": json.dumps({"loggedIn": len(calls) > 1})})()

        with patch.object(lm, "claude_cmd", return_value="claude"), patch.object(lm.subprocess, "run", run):
            self.assertFalse(lm.claude_ready())
            self.assertFalse(lm.claude_ready())
            self.assertEqual(len(calls), 1)  # False cached within the TTL
            lm._claude_ready_cache["at"] -= lm.CLAUDE_NOT_READY_TTL + 1
            self.assertTrue(lm.claude_ready())
            self.assertTrue(lm.claude_ready())
            self.assertEqual(len(calls), 2)  # True cached for good
