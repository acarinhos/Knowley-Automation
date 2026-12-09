"""Hermetic: a hung claude CLI never blocks past its timeout, even if a grandchild keeps the pipes open."""
import subprocess
import time
from unittest.mock import MagicMock, patch

import pytest

from core import llm_manager as lm
from sat_engine import llm


def _hung_proc():
    p = MagicMock(returncode=None, pid=1)
    # first communicate times out; the post-kill drain also hangs (pipes held by a grandchild)
    p.communicate.side_effect = subprocess.TimeoutExpired("claude", 1)
    return p


def test_sat_engine_timeout_bounded_and_tree_killed(monkeypatch):
    p = _hung_proc()
    monkeypatch.setenv("CLAUDE_TIMEOUT", "9999")
    assert llm._timeout("claude") == 180.0
    with patch.object(llm, "claude_cmd", return_value="claude"), patch.object(llm, "_claude_flags", return_value=()), \
         patch.object(llm.subprocess, "Popen", return_value=p), patch.object(llm, "_kill_tree") as kill:
        t0 = time.monotonic()
        with pytest.raises(TimeoutError):
            llm._call_claude("hi", None, None, False)
    assert time.monotonic() - t0 < 5
    kill.assert_called_once_with(p)
    p.stdout.close.assert_called()  # pipes force-closed, no unbounded wait


def test_core_timeout_bounded_and_tree_killed():
    p = _hung_proc()
    with patch.object(lm, "claude_cmd", return_value="claude"), patch.object(lm, "_claude_isolation_flags", return_value=lm._ISOLATION_FLAGS), \
         patch.object(lm.subprocess, "Popen", return_value=p), patch.object(lm, "_kill_process_tree") as kill:
        with pytest.raises(TimeoutError):
            lm.run_claude_cli("", "u", "sonnet", 1)
    kill.assert_called_once_with(p)
    p.stdout.close.assert_called()
