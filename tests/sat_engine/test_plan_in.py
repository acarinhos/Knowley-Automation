"""--backfill-taxonomy --plan-in: apply a reviewed plan exactly; no LLM, never overwrite, never create."""
import json

import pytest

from sat_engine import classify, store
from sat_engine.__main__ import main
from tests.sat_engine.test_taxonomy import _DB, _fdb  # fake Firestore


def _plan(tmp_path, updates, **summary):
    p = tmp_path / "plan.json"
    p.write_text(json.dumps({"plan_version": 1, "summary": {"total": len(updates), **summary}, "updates": updates}), encoding="utf-8")
    return p


GOOD = {"a": {"passage_topic": "science", "stem_form": "word_meaning", "tags": ["x"], "difficulty_score": 2, "taxonomy_version": 1, "est_time_s": 60},
        "b": {"math_topic": "slope", "context": "pure_math", "solve_steps": 2, "difficulty_score": 9, "visual_kind": "function_graph", "calculator": True}}


def _no_llm(monkeypatch):
    monkeypatch.setattr(classify, "classify_questions", lambda *a, **k: pytest.fail("LLM classifier called"))


def test_dry_run_and_gate_write_nothing(monkeypatch, tmp_path):
    _no_llm(monkeypatch)
    db, p = _fdb(), _plan(tmp_path, GOOD)
    monkeypatch.setenv(store.WRITES_ENV, "1")
    r = store.apply_taxonomy_plan(p, db=db)  # dry run even with the flag
    assert r["dry_run"] and r["to_update"] == 2 and r["keys"]["difficulty_score"] == 2 and not db.commits
    monkeypatch.delenv(store.WRITES_ENV)
    assert store.apply_taxonomy_plan(p, dry_run=False, db=db)["dry_run"] and not db.commits  # --save without env flag


def test_write_only_new_keys_never_overwrite_skips_missing(monkeypatch, tmp_path):
    _no_llm(monkeypatch)
    monkeypatch.setenv(store.WRITES_ENV, "1")
    db = _fdb()
    db.docs["a"]["tags"] = ["keep"]
    plan = {**GOOD, "ghost": {"tags": ["z"]}}
    r = store.apply_taxonomy_plan(_plan(tmp_path, plan), dry_run=False, db=db, progress=lambda m: None)
    assert r["updated"] == 2 and r["missing"] == 1 and r["missing_ids"] == ["ghost"] and "ghost" not in db.docs
    assert db.docs["a"]["tags"] == ["keep"] and db.docs["a"]["passage_topic"] == "science" and db.docs["a"]["weird_unknown"] == 1
    assert db.docs["b"]["difficulty_score"] == 9 and db.docs["c"] == {"stem": "no section"}
    assert store.apply_taxonomy_plan(_plan(tmp_path, plan), dry_run=False, db=db)["to_update"] == 0  # idempotent


def test_invalid_values_dropped(monkeypatch, tmp_path):
    _no_llm(monkeypatch)
    bad = {"a": {"passage_topic": "cooking", "difficulty_score": 9, "est_time_s": 5, "stem_form": "inference"}, "b": {"math_topic": "nope", "tags": []}}
    r = store.apply_taxonomy_plan(_plan(tmp_path, bad), db=_fdb())
    assert r["to_update"] == 0 and r["invalid"] == {"passage_topic": 1, "difficulty_score": 1, "est_time_s": 1, "stem_form": 1, "math_topic": 1, "tags": 1}


@pytest.mark.parametrize("plan", [{"summary": {"total": 5}, "updates": {"a": {"tags": ["x"]}}},
                                  {"summary": {"total": 1}, "updates": {"a": {"tur": "x"}}},
                                  {"summary": {"total": 1}, "updates": {"a": {"stem": "hacked"}}},
                                  {"plan_version": 2, "summary": {"total": 0}, "updates": {}}, [], {"updates": {}}])
def test_invalid_plan_rejected(tmp_path, plan):
    p = tmp_path / "bad.json"
    p.write_text(json.dumps(plan), encoding="utf-8")
    db = _fdb()
    with pytest.raises(ValueError):
        store.apply_taxonomy_plan(p, dry_run=False, db=db)
    assert not db.commits


def test_cli_plan_in_no_llm_and_atomic_versioned_plan(monkeypatch, tmp_path, capsys):
    _no_llm(monkeypatch)
    db = _fdb()
    monkeypatch.setattr(store, "get_db", lambda: db)
    assert main(["--backfill-taxonomy", "--plan-in", str(_plan(tmp_path, GOOD))]) == 0
    assert "DRY RUN" in capsys.readouterr().out and not db.commits
    monkeypatch.undo()
    monkeypatch.setattr(store, "get_db", lambda: db)
    monkeypatch.setattr(classify, "classify_questions", lambda qs, providers=None, stats=None: {})
    out = tmp_path / "n.json"
    store.backfill_taxonomy(db=db, plan_out=out)
    d = json.loads(out.read_text(encoding="utf-8"))
    assert d["plan_version"] == 1 and d["created_at"] and not list(tmp_path.glob("*.tmp"))
    assert store.apply_taxonomy_plan(out, db=db)["plan_docs"] == len(d["updates"])  # own plan round-trips
