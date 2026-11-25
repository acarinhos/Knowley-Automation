"""The conftest safety net must turn any accidental real-Firestore access into an explicit RuntimeError."""
import json
import os

import pytest

from sat_engine import migrate_v2 as mg, store
from sat_engine.__main__ import main
from tests.sat_engine.test_store import q

MSG = "tests must not touch real Firestore"
pytestmark = pytest.mark.expects_block  # every test here deliberately triggers a block


def _plans(tmp_path):
    t = tmp_path / "t.json"
    t.write_text(json.dumps({"plan_version": 1, "summary": {"to_update": 0}, "updates": {}}), encoding="utf-8")
    v = tmp_path / "v.json"
    v.write_text(json.dumps({"plan_version": 1, "kind": "taxonomy_v2_migration", "summary": {"to_update": 0}, "updates": {}}), encoding="utf-8")
    return t, v


def test_write_flags_removed_by_default():
    assert not {"KNOWLEY_GENERATION_WRITES_ENABLED", "KNOWLEY_QUESTION_EDITS_ENABLED"} & set(os.environ)


def test_every_write_entry_point_fails_instead_of_reaching_firestore(monkeypatch, tmp_path):
    monkeypatch.setenv(store.WRITES_ENV, "1")
    t, v = _plans(tmp_path)
    calls = [
        lambda: store.save_questions([q()], dry_run=False),
        lambda: store.backfill_tur(dry_run=False),
        lambda: store.backfill_taxonomy(dry_run=False, classify=lambda *a, **k: {}, plan_out=tmp_path / "p.json"),
        lambda: store.apply_taxonomy_plan(t, dry_run=False),
        lambda: mg.migrate_taxonomy_v2(plan_out=tmp_path / "m.json"),
        lambda: mg.apply_v2_plan(v, dry_run=False),
    ]
    for c in calls:
        with pytest.raises(RuntimeError, match=MSG):
            c()


def test_cli_migrate_save_cannot_reach_firestore(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv(store.WRITES_ENV, "1")
    _, v = _plans(tmp_path)
    assert main(["--migrate-taxonomy-v2", "--plan-in", str(v), "--save"]) == 1
    assert MSG in capsys.readouterr().out


def test_low_level_constructors_blocked():
    import firebase_admin
    from google.cloud import firestore

    for f in (firebase_admin.initialize_app, firestore.Client):
        with pytest.raises(RuntimeError, match=MSG):
            f()


def test_http_blocked():
    import requests

    with pytest.raises(RuntimeError, match="real LLM/HTTP"):
        requests.get("http://example.invalid")


def test_claude_cli_blocked():
    import subprocess

    from tests.conftest import BLOCK_HITS

    n = len(BLOCK_HITS)
    for f, a in ((subprocess.run, ["claude", "-p"]), (subprocess.Popen, [r"C:\x\claude.exe", "-p"])):
        with pytest.raises(RuntimeError, match="real claude CLI"):
            f(a)
    assert len(BLOCK_HITS) == n + 2  # hits are recorded even if a caller swallows the error
    subprocess.run(["python", "--version"], capture_output=True)  # other executables are untouched
