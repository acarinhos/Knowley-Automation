"""Mock-only tests: Azure on/off for translation and the optional Claude CLI provider (no real calls)."""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import core.llm_manager as lm
import core.translation_service as ts
from core.llm_manager import MultiLLMManager
from core.llm_settings import apply_translation_mode, key_status, load_use_azure, save_selection

SOURCE = {"question": "Q", "options": {"A": "a", "B": "b", "C": "c", "D": "d"}}
LANGS = ["en"] + [f"l{i:02d}" for i in range(20)]


def _llm_fake(seen):
    def fake(source, source_language, langs, manager, compact=None):
        seen.extend(langs)
        return {lang: {"question": lang} for lang in langs}, "P", []

    return fake


class AzureSwitchTests(unittest.TestCase):
    def test_env_parsing(self):
        for value, expected in [("1", True), ("true", True), ("", True), ("0", False), ("false", False),
                                ("OFF", False)]:
            with patch.dict(os.environ, {"TRANSLATION_USE_AZURE": value}):
                self.assertIs(ts.translation_use_azure(), expected, value)
        with patch.dict(os.environ, {"TRANSLATION_USE_AZURE": "auto", "AZURE_TRANSLATOR_KEY": ""}):
            self.assertFalse(ts.translation_use_azure())
        with patch.dict(os.environ, {"TRANSLATION_USE_AZURE": "auto", "AZURE_TRANSLATOR_KEY": "k"}):
            self.assertTrue(ts.translation_use_azure())
        with patch.dict(os.environ):
            os.environ.pop("TRANSLATION_USE_AZURE", None)
            self.assertTrue(ts.translation_use_azure())

    def test_azure_off_makes_no_azure_calls_and_uses_llm_for_all(self):
        seen = []
        with patch.dict(os.environ, {"TRANSLATION_USE_AZURE": "0"}), \
             patch.object(ts, "_azure_translate", side_effect=AssertionError("azure called")) as azure, \
             patch.object(ts, "_wait_for_azure_character_budget", side_effect=AssertionError("budget wait")) as wait, \
             patch.object(ts, "_llm_translate_with_cooldown", side_effect=_llm_fake(seen)):
            result, provider = ts.translate_localized_content(SOURCE, "en", LANGS, llm_manager=Mock())
        azure.assert_not_called()
        wait.assert_not_called()
        self.assertEqual(sorted(seen), sorted(LANGS[1:]))
        self.assertEqual(set(result), set(LANGS))
        self.assertNotIn("AZURE", provider)

    def test_azure_on_unchanged(self):
        azure_result = {lang: {"question": lang} for lang in LANGS[1:]}
        with patch.dict(os.environ, {"TRANSLATION_USE_AZURE": "1"}), \
             patch.object(ts, "_azure_translate", return_value=(azure_result, [], "")) as azure, \
             patch.object(ts, "_llm_translate_with_cooldown", side_effect=AssertionError("llm called")):
            result, provider = ts.translate_localized_content(SOURCE, "en", LANGS, llm_manager=Mock())
        azure.assert_called_once()
        self.assertEqual(provider, "AZURE_TRANSLATOR")
        self.assertEqual(set(result), set(LANGS))

    def test_workers_cap_and_batch_env(self):
        with patch.dict(os.environ, {"TRANSLATION_LLM_WORKERS": "20", "TRANSLATION_LLM_BATCH_SIZE": "5"}):
            self.assertEqual(ts._llm_workers(), 6)
            self.assertEqual(ts._llm_batch_size(), 5)
        with patch.dict(os.environ):
            os.environ.pop("TRANSLATION_LLM_WORKERS", None)
            self.assertEqual(ts._llm_workers(), 5)
            os.environ.pop("TRANSLATION_LLM_BATCH_SIZE", None)
            self.assertEqual(ts._llm_batch_size(), 7)

    def test_settings_persist_and_survive_save_selection(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ):
            path = Path(tmp) / "s.json"
            os.environ.pop("TRANSLATION_USE_AZURE", None)
            self.assertTrue(load_use_azure(path))
            apply_translation_mode(False, path)
            self.assertEqual(os.environ["TRANSLATION_USE_AZURE"], "0")
            self.assertFalse(load_use_azure(path))
            save_selection(["groq"], path)
            self.assertFalse(load_use_azure(path))
            apply_translation_mode(True, path)
            self.assertTrue(load_use_azure(path))

    def test_explicit_env_beats_persisted(self):
        # New precedence: explicit non-empty env > persisted file > default on.
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ):
            path = Path(tmp) / "s.json"
            path.write_text('{"translation_use_azure": true}', encoding="utf-8")
            os.environ["TRANSLATION_USE_AZURE"] = "0"
            self.assertFalse(load_use_azure(path))
            os.environ["TRANSLATION_USE_AZURE"] = "auto"
            self.assertTrue(load_use_azure(path))
            self.assertEqual(os.environ["TRANSLATION_USE_AZURE"], "auto")  # reading never flattens
            os.environ["TRANSLATION_USE_AZURE"] = ""
            self.assertTrue(load_use_azure(path))
            path.write_text('{"translation_use_azure": false}', encoding="utf-8")
            self.assertFalse(load_use_azure(path))


class ClaudeProviderTests(unittest.TestCase):
    def setUp(self):
        lm.claude_ready.cache_clear()
        self.addCleanup(lm.claude_ready.cache_clear)
        self.orig_flags = lm._claude_isolation_flags
        self.flags_patch = patch.object(lm, "_claude_isolation_flags", return_value=lm._ISOLATION_FLAGS)
        self.flags_patch.start()
        self.addCleanup(lambda: self.flags_patch.stop() if self.flags_patch.is_local else None)

    def manager(self, allowed, ready):
        env = {"GROQ_API_KEY": "g", "LLM_ALLOWED_PROVIDERS": allowed}
        with patch.dict(os.environ, env), patch.object(lm, "claude_ready", return_value=ready), \
             patch("core.llm_manager.Groq"):
            return MultiLLMManager()

    def test_not_selected_unless_explicit_and_ready(self):
        self.assertNotIn("claude", self.manager("groq", True).providers)
        self.assertNotIn("claude", self.manager("groq,claude", False).providers)
        self.assertIn("claude", self.manager("groq,claude", True).providers)
        with patch.dict(os.environ, {"GROQ_API_KEY": "g"}):
            os.environ.pop("LLM_ALLOWED_PROVIDERS", None)
            os.environ.pop("LLM_PRIMARY_PROVIDER", None)  # a developer .env may set it
            with patch.object(lm, "claude_ready", return_value=True), patch("core.llm_manager.Groq"):
                self.assertNotIn("claude", MultiLLMManager().providers)

    def test_ready_false_without_cli_or_login(self):
        with patch.object(lm, "claude_cmd", return_value=None):
            self.assertFalse(lm.claude_ready())
        lm.claude_ready.cache_clear()
        with patch.object(lm, "claude_cmd", return_value="claude"), \
             patch.object(lm.subprocess, "run", return_value=Mock(stdout='{"loggedIn": false}')):
            self.assertFalse(lm.claude_ready())
        lm.claude_ready.cache_clear()
        with patch.object(lm, "claude_cmd", return_value="claude"), \
             patch.object(lm.subprocess, "run", side_effect=OSError("boom")):
            self.assertFalse(lm.claude_ready())
        lm.claude_ready.cache_clear()
        with patch.object(lm, "claude_cmd", return_value="claude"), \
             patch.object(lm.subprocess, "run", return_value=Mock(stdout='{"loggedIn": true}')):
            self.assertTrue(lm.claude_ready())

    def test_key_status_includes_claude(self):
        with patch.object(lm, "claude_ready", return_value=False):
            self.assertFalse(key_status()["claude"])
        self.assertNotIn("claude", key_status({"GEMINI_API_KEY": "x"}))

    def test_subprocess_safe_argv_env_and_json_output(self):
        proc = MagicMock(returncode=0)
        proc.communicate.return_value = ('{"answer": 1}', "")
        env = {"ANTHROPIC_API_KEY": "secret", "GROQ_API_KEY": "secret", "PATH": "p", "FIREBASE_X": "y"}
        with patch.dict(os.environ, env), patch.object(lm, "claude_cmd", return_value="claude"), \
             patch.object(lm.subprocess, "Popen", return_value=proc) as popen:
            out = lm.run_claude_cli("SYS", "USER", "sonnet", 60)
        argv = popen.call_args.args[0]
        self.assertEqual(argv[:8], ["claude", "-p", "--model", "sonnet", "--tools", "", "--no-session-persistence",
                                    "--disable-slash-commands"])
        self.assertEqual(argv[-2:], ["--system-prompt", "SYS"])
        child_env = popen.call_args.kwargs["env"]
        self.assertNotIn("ANTHROPIC_API_KEY", child_env)
        self.assertNotIn("GROQ_API_KEY", child_env)
        self.assertNotIn("FIREBASE_X", child_env)
        self.assertEqual(child_env["PATH"], "p")
        self.assertNotEqual(Path(popen.call_args.kwargs["cwd"]).resolve(), Path.cwd().resolve())
        self.assertTrue(proc.communicate.call_args.args[0].startswith("USER"))  # prompt via stdin
        self.assertEqual(json.loads(out), {"answer": 1})

    def test_timeout_kills_process_tree(self):
        proc = MagicMock(returncode=None, pid=123)
        proc.communicate.side_effect = [subprocess.TimeoutExpired("claude", 1), ("", "")]
        with patch.object(lm, "claude_cmd", return_value="claude"), \
             patch.object(lm.subprocess, "Popen", return_value=proc), \
             patch.object(lm, "_kill_process_tree") as kill:
            with self.assertRaises(TimeoutError):
                lm.run_claude_cli("", "u", "sonnet", 1)
        kill.assert_called_once_with(proc)

    def test_generate_trivia_routes_to_claude_and_parses_json(self):
        manager = self.manager("claude", True)
        manager.providers = ["claude"]
        with patch.object(lm, "run_claude_cli", return_value='```json\n{"ok": true}\n```') as run:
            data = manager.generate_trivia("s", "u")
        self.assertTrue(data["ok"])
        self.assertEqual(data["_provider"], "claude")
        self.assertEqual(run.call_args.args[2], "haiku")  # cheapest model first

    def test_provider_prompts_override_applies_only_to_that_provider(self):
        manager = self.manager("claude,groq", True)
        manager.providers = ["groq", "claude"]
        seen = {}
        manager._health_ordered_providers = lambda: ["groq", "claude"]
        manager._call_groq = lambda system, user, **kw: seen.setdefault("groq", user) and "not json"
        manager._call_claude = lambda system, user, **kw: seen.setdefault("claude", user) and '{"ok": true}'
        data = manager.generate_trivia("s", "VERBOSE", provider_prompts={"claude": "COMPACT"})
        self.assertEqual(seen, {"groq": "VERBOSE", "claude": "COMPACT"})
        self.assertTrue(data["ok"])

    def test_claude_cmd_finds_claude_data_install(self):
        lm._discover_claude.cache_clear()
        self.addCleanup(lm._discover_claude.cache_clear)
        with tempfile.TemporaryDirectory() as tmp:
            old = Path(tmp, "Claude-Data", "abc", "claude-code", "1.0", "h", "claude.exe")
            new = Path(tmp, "Claude-Data", "xyz", "claude-code", "2.0", "h", "claude.exe")
            for i, f in enumerate((old, new)):
                f.parent.mkdir(parents=True)
                f.write_text("x")
                os.utime(f, (1000 + i, 1000 + i))
            with patch.dict(os.environ, {"LOCALAPPDATA": tmp, "APPDATA": os.path.join(tmp, "none"), "CLAUDE_CLI_CMD": ""}),                  patch.object(lm.shutil, "which", return_value=None):
                self.assertEqual(lm.claude_cmd(), str(new))
                with patch.dict(os.environ, {"CLAUDE_CLI_CMD": "/env/claude"}):
                    self.assertEqual(lm.claude_cmd(), "/env/claude")  # env keeps priority

    def test_primary_provider_first_and_not_demoted(self):
        env = {"GROQ_API_KEY": "g", "LLM_ALLOWED_PROVIDERS": "groq,claude", "LLM_PRIMARY_PROVIDER": "claude"}
        with patch.dict(os.environ, env), patch.object(lm, "claude_ready", return_value=True),              patch("core.llm_manager.Groq"):
            m = MultiLLMManager()
        self.assertEqual(m.providers, ["groq", "claude"])
        for _ in range(3):
            m._record_health("claude", 50.0, "timeout")
        self.assertEqual(m._health_ordered_providers()[0], "claude")
        m._provider_disabled_reason["claude"] = "x"
        self.assertEqual(m._health_ordered_providers()[0], "groq")

    def test_primary_implies_enabled_only_without_explicit_exclusion(self):
        base = {"GROQ_API_KEY": "g", "LLM_PRIMARY_PROVIDER": "claude"}
        with patch.object(lm, "claude_ready", return_value=True), patch("core.llm_manager.Groq"):
            with patch.dict(os.environ, {**base, "LLM_ALLOWED_PROVIDERS": ""}):
                self.assertIn("claude", MultiLLMManager().providers)
            with patch.dict(os.environ, {**base, "LLM_ALLOWED_PROVIDERS": "groq"}),                  self.assertLogs("LLMManager", "WARNING") as logs:
                self.assertEqual(MultiLLMManager().providers, ["groq"])
            self.assertEqual(len(logs.output), 1)

    def test_primary_repeated_timeouts_get_long_cooldown(self):
        manager = self.manager("claude", True)
        manager.providers = ["claude", "groq"]
        manager.primary_provider = "claude"
        with patch.object(lm, "run_claude_cli", side_effect=TimeoutError("claude CLI timed out after 1s")):
            for _ in range(2):
                manager._provider_cooldown_until.clear()
                with self.assertRaises(Exception):
                    manager.generate_trivia("s", "u")
        self.assertGreater(manager._provider_cooldown_until["claude"] - __import__("time").time(), 200)

    def test_slot_wait_counts_against_timeout(self):
        manager = self.manager("claude", True)
        manager._claude_slots = __import__("threading").Semaphore(0)
        with patch.dict(os.environ, {"CLAUDE_TIMEOUT_SECONDS": "0.05"}), patch.object(lm, "run_claude_cli") as run:
            with self.assertRaises(Exception):
                manager._call_claude("s", "u")
        run.assert_not_called()

    def test_invalid_model_names_dropped(self):
        with patch.dict(os.environ, {"CLAUDE_MODELS": "--help,haiku,opus"}):
            self.assertEqual(self.manager("claude", True).claude_models, ["haiku", "opus"])

    def test_short_json_answer_mentioning_limits_is_not_a_failure(self):
        for body in ('{"q": "about rate limiting and the /login endpoint"}', '{"a": "usage limit reached"}'):
            proc = MagicMock(returncode=0)
            proc.communicate.return_value = (body, "")
            with patch.object(lm, "claude_cmd", return_value="claude"), patch.object(lm.subprocess, "Popen", return_value=proc):
                self.assertEqual(lm.run_claude_cli("", "u", "haiku", 5), body)

    def test_primary_not_ready_warns_and_continues(self):
        env = {"GROQ_API_KEY": "g", "LLM_ALLOWED_PROVIDERS": "groq", "LLM_PRIMARY_PROVIDER": "claude"}
        with patch.dict(os.environ, env), patch.object(lm, "claude_ready", return_value=False),              patch("core.llm_manager.Groq"), self.assertLogs("LLMManager", "WARNING") as logs:
            m = MultiLLMManager()
        self.assertEqual(m.providers, ["groq"])
        self.assertIn("LLM_PRIMARY_PROVIDER", logs.output[0])

    def test_failure_classification_disables_provider(self):
        for text in ("Claude usage limit reached. Your limit will reset at 5pm", "5-hour limit reached"):
            manager = self.manager("claude", True)  # usage limit: cooldown until reset, never a permanent disable
            manager.providers = ["claude"]
            with patch.object(lm, "run_claude_cli", side_effect=lm.ClaudeCLIError(text, lm._classify_claude_output(text))):
                with self.assertRaises(Exception):
                    manager.generate_trivia("s", "u")
            self.assertNotIn("claude", manager._provider_disabled_reason)
            self.assertIn("claude", manager._provider_limit_until)
        text = "Not logged in · Please run /login"
        manager = self.manager("claude", True)
        manager.providers = ["claude"]
        with patch.object(lm, "run_claude_cli", side_effect=lm.ClaudeCLIError(text, lm._classify_claude_output(text))):
            with self.assertRaises(Exception):
                manager.generate_trivia("s", "u")
        self.assertIn("giriş yapılmamış", manager._provider_disabled_reason["claude"])
        manager = self.manager("claude", True)
        manager.providers = ["claude"]
        with patch.object(lm, "run_claude_cli", side_effect=RuntimeError("claude CLI exit 2: boom")):
            with self.assertRaises(Exception):
                manager.generate_trivia("s", "u")
        self.assertNotIn("claude", manager._provider_disabled_reason)  # generic failure = short cooldown only

    def test_limit_text_with_exit_zero_is_a_failure(self):
        proc = MagicMock(returncode=0)
        proc.communicate.return_value = ("Claude usage limit reached", "")
        with patch.object(lm, "claude_cmd", return_value="claude"), patch.object(lm.subprocess, "Popen", return_value=proc):
            with self.assertRaises(RuntimeError):
                lm.run_claude_cli("", "u", "haiku", 5)

    def test_loose_json_shapes_seen_live(self):
        extra_brace = '{"translations":{"tr":{"question":"Q","clarified_options":null}}}}\n'  # live haiku output
        accepted = (extra_brace, '```json\n{"a": 1}\n```', '{"a": [1,],}', '{"a": 1}\n\nHope that helps!',
                    'Here is JSON: {"a": 1}', '\ufeff{"a": 1}', '```JSON\n{"a": 1}\n```',
                    'Sure:\n```json\n{"a": 1}\n```', '{"a":1}\nNote: use {x}', '{"a":1} see [1]',
                    '```json\n{"a": 1}\n```\nHope that helps {x}')
        for raw in accepted:
            self.assertIsInstance(lm._loads_json_loose(raw), dict, raw)
        rejected = ('{"a": ', '{"a": {"b":1}, "c": ', '{"a":1}{"b":2}', '{"a": 1}\n{"b": 2}', '{"a": 1} [2]',
                    '[{"a": 1}]', '"x"')
        for bad in rejected:
            with self.assertRaises(json.JSONDecodeError, msg=bad):
                lm._loads_json_loose(bad)
        self.assertEqual(lm._loads_json_loose(extra_brace)["translations"]["tr"]["question"], "Q")

    def test_unparsable_answer_retried_once_on_same_provider(self):
        manager = self.manager("claude", True)
        manager.providers = ["claude"]
        with patch.object(lm, "run_claude_cli", side_effect=['{"a": ', '{"ok": true}']) as run:
            self.assertTrue(manager.generate_trivia("s", "u")["ok"])
        self.assertEqual(run.call_count, 2)
        self.assertEqual({c.args[2] for c in run.call_args_list}, {"haiku"})

    def test_json_wrapper_unwrapped_and_usage_recorded(self):
        wrapper = json.dumps({"type": "result", "session_id": "x", "result": '{"a": 1}', "stop_reason": "end_turn", "total_cost_usd": 0.01,
                              "usage": {"input_tokens": 2, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 5,
                                        "output_tokens": 8}})
        proc = MagicMock(returncode=0)
        proc.communicate.return_value = (wrapper, "")
        usage = {}
        with patch.object(lm, "claude_cmd", return_value="claude"), patch.object(lm.subprocess, "Popen", return_value=proc) as popen:
            self.assertEqual(lm.run_claude_cli("", "u", "haiku", 5, usage), '{"a": 1}')
        self.assertIn("json", popen.call_args.args[0])
        self.assertEqual((usage["input_tokens"], usage["output_tokens"], usage["cost_usd"]), (107, 8, 0.01))
        manager = self.manager("claude", True)
        with patch.object(lm, "run_claude_cli", side_effect=lambda *a: a[4].update(input_tokens=107, output_tokens=8, cost_usd=0.01) or '{"a": 1}'):
            manager._call_claude("s", "u")
        self.assertEqual((manager.usage["claude"]["input_tokens"], manager.usage["claude"]["cost_usd"]), (107, 0.01))

    def test_real_limit_and_login_forms(self):
        for text in ("You've hit your limit · resets 3pm", "You've hit your session limit · resets 5pm",
                     "You've hit your 5-hour limit · resets 7:40pm (Europe/Istanbul)"):
            self.assertIn("limit", lm._classify_claude_output(text))
        self.assertIn("3pm", lm._classify_claude_output("You've hit your limit · resets 3pm"))
        self.assertEqual(lm._classify_claude_output("Invalid API key · Please run /login"), lm._CLAUDE_LOGIN_REASON)
        self.assertIsNone(lm._classify_claude_output("The invalid API key page says to /login"))

    def test_exit_zero_requires_whole_short_text(self):
        self.assertIsNone(lm._classify_claude_output("Sure.\nYou've hit your limit · resets 3pm\nBye", whole=True))
        self.assertIsNone(lm._classify_claude_output("Not logged in\nand more text", whole=True))
        proc = MagicMock(returncode=0)
        proc.communicate.return_value = ("You've hit your limit · resets 3pm", "")
        with patch.object(lm, "claude_cmd", return_value="claude"), patch.object(lm.subprocess, "Popen", return_value=proc):
            with self.assertRaises(lm.ClaudeCLIError) as ctx:
                lm.run_claude_cli("", "u", "haiku", 5)
            self.assertIn("limit", ctx.exception.reason)

    def test_slot_wait_timeout_does_not_count_for_primary(self):
        manager = self.manager("claude", True)
        manager.providers = ["claude", "groq"]
        manager.primary_provider = "claude"
        with patch.object(lm, "run_claude_cli", side_effect=lm.ClaudeSlotTimeout("slot")):
            for _ in range(3):
                manager._provider_cooldown_until.clear()
                with self.assertRaises(Exception):
                    manager.generate_trivia("s", "u")
        self.assertEqual(manager._primary_timeouts, 0)

    def test_default_concurrency_is_six(self):
        self.assertEqual(MultiLLMManager._claude_slots._value, 6)


    def test_isolation_flags_only_when_help_lists_them(self):
        original = self.orig_flags
        self.flags_patch.stop()
        self.addCleanup(self.flags_patch.start)  # tearDown stop stays balanced
        self.addCleanup(lm._ISOLATION_CACHE.clear)
        def probe(help_text):
            lm._ISOLATION_CACHE.clear()
            with patch.object(lm.subprocess, "run", return_value=MagicMock(stdout=help_text)):
                return original("claude")
        self.assertEqual(probe("--safe-mode  x\n--strict-mcp-config y"), ("--safe-mode", "--strict-mcp-config"))
        self.assertEqual(probe("--strict-mcp-config y"), ("--strict-mcp-config",))
        self.assertEqual(probe("--safe-mode-extra z"), ())  # exact token, not substring
        lm._ISOLATION_CACHE.clear()
        with patch.object(lm.subprocess, "run", side_effect=OSError("boom")):
            self.assertIsNone(original("claude"))
        self.assertNotIn("claude", lm._ISOLATION_CACHE)  # failed probe is not cached

    def test_missing_isolation_flags_refuse_provider_unless_opted_out(self):
        proc = MagicMock(returncode=0)
        proc.communicate.return_value = ('{"a": 1}', "")
        with patch.object(lm, "claude_cmd", return_value="claude"), patch.object(lm.subprocess, "Popen", return_value=proc) as popen:
            with patch.object(lm, "_claude_isolation_flags", return_value=("--safe-mode",)):
                with self.assertRaises(lm.ClaudeCLIError) as ctx:
                    lm.run_claude_cli("", "u", "haiku", 5)
                self.assertIn("CLAUDE_REQUIRE_ISOLATION", ctx.exception.reason)
                popen.assert_not_called()
                with patch.dict(os.environ, {"CLAUDE_REQUIRE_ISOLATION": "0"}):
                    self.assertEqual(lm.run_claude_cli("", "u", "haiku", 5), '{"a": 1}')

    def _effort_argv(self, flags, effort="low"):
        proc = MagicMock(returncode=0)
        proc.communicate.return_value = ('{"a": 1}', "")
        with patch.object(lm, "claude_cmd", return_value="claude"), patch.object(lm.subprocess, "Popen", return_value=proc) as popen, \
             patch.object(lm, "_claude_isolation_flags", return_value=flags):
            lm.run_claude_cli("", "u", "haiku", 5, effort=effort)
        return popen.call_args.args[0]

    def test_effort_flag_only_when_cli_lists_it(self):
        argv = self._effort_argv(lm._ISOLATION_FLAGS + ("--effort",))
        self.assertEqual(argv[argv.index("--effort") + 1], "low")
        self.assertNotIn("--effort", self._effort_argv(lm._ISOLATION_FLAGS))  # help lacks it
        self.assertNotIn("--effort", self._effort_argv(lm._ISOLATION_FLAGS + ("--effort",), effort="bogus"))

    def test_translation_calls_default_to_low_effort_generation_to_cli_default(self):
        manager = self.manager("claude", True)
        for fast, env, expected in ((True, {}, "low"), (True, {"CLAUDE_TRANSLATION_EFFORT": "medium"}, "medium"),
                                    (False, {}, None), (False, {"CLAUDE_GENERATION_EFFORT": "high"}, "high")):
            with patch.dict(os.environ, env), patch.object(lm, "run_claude_cli", return_value='{"a": 1}') as run:
                os.environ.pop("CLAUDE_GENERATION_EFFORT", None) if "CLAUDE_GENERATION_EFFORT" not in env else None
                manager._call_claude("s", "u", fast=fast)
            self.assertEqual(run.call_args.kwargs.get("effort"), expected, (fast, env))

    def test_translation_calls_disable_thinking_via_child_env(self):
        manager = self.manager("claude", True)
        for fast, env, expected in ((True, {}, True), (True, {"CLAUDE_TRANSLATION_THINKING": "1"}, False), (False, {}, False)):
            with patch.dict(os.environ, env), patch.object(lm, "run_claude_cli", return_value='{"a": 1}') as run:
                manager._call_claude("s", "u", fast=fast)
            self.assertEqual(bool(run.call_args.kwargs.get("no_thinking")), expected, (fast, env))
        proc = MagicMock(returncode=0)
        proc.communicate.return_value = ('{"a": 1}', "")
        for flag in (True, False):
            with patch.object(lm, "claude_cmd", return_value="claude"), patch.object(lm.subprocess, "Popen", return_value=proc) as popen,                  patch.object(lm, "_claude_isolation_flags", return_value=lm._ISOLATION_FLAGS):
                lm.run_claude_cli("", "u", "haiku", 5, no_thinking=flag)
            child_env = popen.call_args.kwargs["env"]
            self.assertEqual(child_env.get("MAX_THINKING_TOKENS"), "0" if flag else None)
            self.assertEqual(child_env.get("CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING"), "1" if flag else None)

    def test_translation_model_override_is_opt_in(self):
        manager = self.manager("claude", True)
        for fast, env, expected in ((True, {}, "haiku"), (True, {"CLAUDE_TRANSLATION_MODELS": "claude-haiku-4-5"}, "claude-haiku-4-5"),
                                    (False, {}, "haiku")):
            with patch.dict(os.environ, env), patch.object(lm, "run_claude_cli", return_value='{"a": 1}') as run:
                manager._call_claude("s", "u", fast=fast)
            self.assertEqual(run.call_args.args[2], expected, (fast, env))

    def test_context_bloat_warns_once(self):
        lm._claude_context_warned = False
        self.addCleanup(setattr, lm, "_claude_context_warned", False)
        with self.assertLogs("LLMManager", "WARNING") as logs:
            lm._warn_if_context_bloat({"input_tokens": 460000}, 3000)
            lm._warn_if_context_bloat({"input_tokens": 460000}, 3000)
        self.assertEqual(len(logs.output), 1)
        lm._claude_context_warned = False
        with self.assertNoLogs("LLMManager", "WARNING"):
            lm._warn_if_context_bloat({"input_tokens": 1500}, 3000)


    def test_error_wrapper_is_failure_not_answer(self):
        for wrapper in ({"type": "result", "subtype": "error_max_turns", "is_error": False, "session_id": "x"},
                        {"type": "result", "subtype": "success", "is_error": True, "result": "boom", "session_id": "x"}):
            proc = MagicMock(returncode=0)
            proc.communicate.return_value = (json.dumps(wrapper), "")
            with patch.object(lm, "claude_cmd", return_value="claude"), patch.object(lm.subprocess, "Popen", return_value=proc):
                with self.assertRaises(lm.ClaudeCLIError):
                    lm.run_claude_cli("", "u", "haiku", 5)

    def test_unparsable_not_recorded_as_success_and_max_tokens_not_retried(self):
        manager = self.manager("claude", True)
        def fake(*a):
            a[4].update(input_tokens=10, output_tokens=5, cost_usd=0.5, stop_reason="max_tokens")
            return '{"a": '
        with patch.object(lm, "run_claude_cli", side_effect=fake) as run:
            with self.assertRaises(Exception):
                manager._call_claude("s", "u")
        self.assertEqual(run.call_count, 1)
        self.assertEqual(manager.usage["claude"]["requests"], 0)
        self.assertEqual(manager.usage["claude"]["output_tokens"], 5)
        self.assertEqual(manager.usage["claude"]["cost_usd"], 0.5)


if __name__ == "__main__":
    unittest.main()
