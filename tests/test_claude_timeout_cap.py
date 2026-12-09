"""Hermetic: a hung claude CLI never blocks past its timeout, even if a grandchild keeps the pipes open."""
import os
import subprocess
import sys
import time
from unittest.mock import MagicMock, patch

import pytest

from core import llm_manager as lm
from sat_engine import llm

# child spawns a grandchild that inherits stdout/stderr and sleeps; child itself sleeps too
CHILD = ("import subprocess,sys,time;"
         "g=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']);"
         "open(sys.argv[1],'w').write(str(g.pid));time.sleep(60)")


def _real_popen(pidfile):
    real = subprocess.Popen
    return lambda argv, **kw: real([sys.executable, "-c", CHILD, pidfile], **kw)


def _kill_pid(pid):
    subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True) if os.name == "nt" else os.kill(pid, 9)


def _run_real(tmp_path, module, call, kill_name):
    pidfile = str(tmp_path / "gpid")
    real_kill = lambda p: p.kill()  # only the direct child dies: grandchild survives holding the pipes
    t0 = time.monotonic()
    try:
        with patch.object(module.subprocess, "Popen", _real_popen(pidfile)), patch.object(module, kill_name, real_kill):
            with pytest.raises(TimeoutError):
                call()
        assert time.monotonic() - t0 < 12
    finally:
        try:
            _kill_pid(int(open(pidfile).read()))
        except Exception:
            pass


def test_sat_real_grandchild_holding_pipes(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_TIMEOUT", "2")
    with patch.object(llm, "claude_cmd", return_value="claude"), patch.object(llm, "_claude_flags", return_value=()):
        _run_real(tmp_path, llm, lambda: llm._call_claude("hi", None, None, False), "_kill_tree")


def test_core_real_grandchild_holding_pipes(tmp_path):
    with patch.object(lm, "claude_cmd", return_value="claude"), patch.object(lm, "_claude_isolation_flags", return_value=lm._ISOLATION_FLAGS):
        _run_real(tmp_path, lm, lambda: lm.run_claude_cli("", "u", "sonnet", 2), "_kill_process_tree")


def test_sat_cap(monkeypatch):
    monkeypatch.setenv("CLAUDE_TIMEOUT", "9999")
    assert llm._timeout("claude") == 180.0


def test_core_cap(monkeypatch):
    monkeypatch.setenv("CLAUDE_TIMEOUT_SECONDS", "9999")
    m = lm.MultiLLMManager.__new__(lm.MultiLLMManager)
    m.claude_models = ["sonnet"]
    m._claude_slots = MagicMock()
    m._claude_slots.acquire.return_value = True
    seen = {}
    m._lock = MagicMock()
    with patch.object(lm, "run_claude_cli", side_effect=lambda s, u, mn, t, *a, **k: seen.setdefault("t", t) and TimeoutError("x")), \
         pytest.raises(Exception):
        m._call_claude("s", "u")
    assert seen["t"] <= 180.0


def test_reap_closes_all_pipes_without_blocking():
    p = MagicMock()
    p.wait.side_effect = subprocess.TimeoutExpired("c", 5)
    llm._reap(p)
    lm._reap_process(p)
    time.sleep(0.2)
    for s in (p.stdin, p.stdout, p.stderr):
        s.close.assert_called()
