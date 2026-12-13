"""Repo-wide test safety net: no test may reach real Firestore, real LLM/HTTP providers, or re-enable the write flags.

Patched at the lowest level (firebase_admin / credentials / Firestore client constructors, requests adapter, httpx transport),
so it holds however a module imported get_db/init_firebase. Tests that mock these themselves simply override the patch.
Marker `live_firestore` opts a test out of the Firestore block (no test uses it; do not add one without owner approval).
"""
import os
import subprocess

import pytest

WRITE_FLAGS = ("KNOWLEY_GENERATION_WRITES_ENABLED", "KNOWLEY_QUESTION_EDITS_ENABLED", "AP_GENERATION_WRITES_ENABLED")
FS_MSG = "tests must not touch real Firestore"


def _strip_flags():
    for k in WRITE_FLAGS:
        os.environ.pop(k, None)


def _wrap_dotenv():
    # .env loading (sat_engine.config, ap_engine.config, core.*, database.*) must never turn the write flags back on.
    import dotenv
    import dotenv.main

    orig = dotenv.main.load_dotenv

    def load_dotenv(*a, **k):
        try:
            return orig(*a, **k)
        finally:
            _strip_flags()

    dotenv.load_dotenv = dotenv.main.load_dotenv = load_dotenv


_wrap_dotenv()
_strip_flags()


def pytest_configure(config):
    config.addinivalue_line("markers", "expects_block: test deliberately triggers a safety-net block (asserts it with pytest.raises)")
    config.addinivalue_line("markers", "live_firestore: opt out of the real-Firestore block (NO test may use this)")


BLOCK_HITS: list = []  # every time a block fired (a swallowed RuntimeError stays detectable); entries: (test nodeid, msg)
_CURRENT = {"id": None}
EXPECTED_IDS: set = set()  # tests marked `expects_block` (they assert the RuntimeError with pytest.raises)


def _boom(msg):
    def f(*a, **k):
        BLOCK_HITS.append((_CURRENT["id"], msg))
        raise RuntimeError(msg)
    return f


def pytest_sessionfinish(session, exitstatus):
    bad = [h for h in BLOCK_HITS if h[0] not in EXPECTED_IDS]
    if bad and exitstatus == 0:
        print(f"SAFETY NET: block fired in tests that did not expect it: {sorted({h[0] for h in bad})}")
        session.exitstatus = 1


@pytest.fixture(autouse=True)
def _safety_net(request, monkeypatch):
    _CURRENT["id"] = request.node.nodeid
    if "expects_block" in request.keywords:
        EXPECTED_IDS.add(request.node.nodeid)
    for k in WRITE_FLAGS:
        monkeypatch.delenv(k, raising=False)
    for k in ("FIRESTORE_EMULATOR_HOST", "GOOGLE_APPLICATION_CREDENTIALS"):
        monkeypatch.delenv(k, raising=False)

    if "live_firestore" not in request.keywords:
        import firebase_admin
        from firebase_admin import credentials, firestore
        from google.cloud import firestore as gfs
        import google.cloud.firestore_v1 as v1
        import google.cloud.firestore_v1.client as v1c

        fs = _boom(FS_MSG)
        monkeypatch.setattr(firebase_admin, "initialize_app", fs)
        monkeypatch.setattr(firestore, "client", fs)
        monkeypatch.setattr(credentials, "Certificate", fs)
        for mod in (gfs, v1, v1c):
            monkeypatch.setattr(mod, "Client", fs)

    net = _boom("tests must not call real LLM/HTTP providers (mock them in the test)")
    import httpx
    import requests.adapters

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", net)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", net)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", net)
    claude_msg = "tests must not call the real claude CLI"
    real_run, real_popen = subprocess.run, subprocess.Popen

    def _is_claude(args):
        a0 = args[0] if isinstance(args, (list, tuple)) and args else args
        return isinstance(a0, (str, os.PathLike)) and os.path.basename(str(a0)).lower().removesuffix(".exe").removesuffix(".cmd") == "claude"

    def guarded(real):
        def f(args, *a, **k):
            if _is_claude(args):
                BLOCK_HITS.append((_CURRENT["id"], claude_msg))
                raise RuntimeError(claude_msg)
            return real(args, *a, **k)
        return f

    monkeypatch.setattr(subprocess, "run", guarded(real_run))
    monkeypatch.setattr(subprocess, "Popen", guarded(real_popen))
    yield
