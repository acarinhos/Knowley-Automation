"""Repo-wide test safety net: no test may reach real Firestore, real LLM/HTTP providers, or re-enable the write flags.

Patched at the lowest level (firebase_admin / credentials / Firestore client constructors, requests adapter, httpx transport),
so it holds however a module imported get_db/init_firebase. Tests that mock these themselves simply override the patch.
Marker `live_firestore` opts a test out of the Firestore block (no test uses it; do not add one without owner approval).
"""
import os

import pytest

WRITE_FLAGS = ("KNOWLEY_GENERATION_WRITES_ENABLED", "KNOWLEY_QUESTION_EDITS_ENABLED")
FS_MSG = "tests must not touch real Firestore"


def _strip_flags():
    for k in WRITE_FLAGS:
        os.environ.pop(k, None)


def _wrap_dotenv():
    # .env loading (sat_engine.config, core.*, database.*) must never turn the write flags back on.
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
    config.addinivalue_line("markers", "live_firestore: opt out of the real-Firestore block (NO test may use this)")


def _boom(msg):
    def f(*a, **k):
        raise RuntimeError(msg)
    return f


@pytest.fixture(autouse=True)
def _safety_net(request, monkeypatch):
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
    yield
