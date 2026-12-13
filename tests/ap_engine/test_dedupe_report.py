import json

from ap_engine import llm, report, store, taxonomy as tx
from ap_engine.__main__ import main
from ap_engine.pipeline import dedupe, planner, run_session

from .helpers import q
from .test_pipeline import BANK, raw
from .test_store import DB


class ReadDB(DB):
    """Fake Firestore with a readable collection (where/stream)."""
    def collection(self, n):
        self.names.append(n)
        db = self

        class C:
            def __init__(s, flt=None): s.flt = flt
            def document(s, k): return super(ReadDB, db).collection(n).document(k)
            def where(s, f, op, v): return C((f, v))
            def stream(s):
                return [type("D", (), {"to_dict": lambda self, d=d: d})() for d in db.data.values() if not s.flt or d[s.flt[0]] == s.flt[1]]
        return C()


def _mock_llm(monkeypatch, bank_start=0):
    calls = {"n": bank_start}

    def fake(prompt, system=None, providers=None, exclude=(), **k):
        if "Evaluate EACH option" in prompt:
            return {"options": {x: {"correct": x == "A"} for x in "ABCD"}}
        calls["n"] += 1
        return raw(calls["n"])
    monkeypatch.setattr(llm, "generate_json", fake)
    monkeypatch.setattr(llm, "last_used", lambda: {"provider": "groq", "model": "m"})


def test_dedupe_check_hash_and_similarity():
    old = q(stem="Which action protested duties?", stimulus="Boston merchants refused imported tea after Parliament raised duties.")
    ex = {store.doc_id(old): old}
    assert dedupe.check(old, ex)[0]
    assert dedupe.check(q(stem="Another?", stimulus="Georgia planters expanded cotton acreage once ginning became mechanical."), ex) == (False, "")


def test_session_dedupes_against_firestore_mock(tmp_path, monkeypatch):
    db = ReadDB()
    first = q(stem=BANK[0][1], stimulus=BANK[0][0], options=dict(zip("ABCD", BANK[0][2])))  # == raw(0)/raw(5)
    db.data["x"] = {**first.model_dump(), "session_id": "old"}
    _mock_llm(monkeypatch)  # first generated question is raw(1), then 2, 3 ...
    monkeypatch.setattr(store, "get_db", lambda: (_ for _ in ()).throw(AssertionError("real Firestore")))
    r = run_session("ap_us_history", 5, providers=["gemini"], workers=1, out_dir=tmp_path, db=db, dedupe_remote=True)
    stems = {x.stimulus for x in r["accepted"]}
    assert BANK[0][0] not in stems and r["accepted"] and r["rejected"]  # the stored scenario is never regenerated
    assert r["saved"]["dry_run"] and not set(db.data) - {"x"}  # read-only in dry run


def test_dedupe_reads_local_sessions_and_firestore_failure_nonfatal(tmp_path, monkeypatch):
    f = q(stem="s", stimulus="Local scenario about wool markets.")
    (tmp_path / "old.json").write_text(json.dumps({"session_id": "old", "questions": [f.model_dump()]}), encoding="utf-8")
    monkeypatch.setattr(store, "get_db", lambda: (_ for _ in ()).throw(RuntimeError("no creds")))
    assert len(dedupe.load_existing("ap_us_history", remote=True, out_dir=tmp_path)) == 1
    assert dedupe.load_existing("ap_us_history", remote=True, out_dir=tmp_path, skip_session="old") == {}
    try:
        dedupe.load_existing("ap_us_history", remote=True, out_dir=tmp_path, strict=True)
        assert False
    except RuntimeError:
        pass


def test_planner_fills_gaps_first():
    units = [u["id"] for u in tx.course("ap_us_history")["units"]]
    plain = planner.plan_course("ap_us_history", 12, 1)
    top = max(units, key=lambda u: sum(x.unit == u for x in plain))
    ex = {"unit": {top: 50}, "skill": {}}  # the most-planned unit is already saturated
    gap = planner.plan_course("ap_us_history", 12, 1, ex)
    n0 = lambda s: sum(x.unit == top for x in s)  # noqa: E731
    assert len(gap) == 12 and n0(gap) == 0 < n0(plain)
    assert planner.plan_course("ap_us_history", 12, 1, ex) == gap  # deterministic


def test_report_local_and_cli(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(dedupe, "OUTPUT_DIR", tmp_path)
    (tmp_path / "s.json").write_text(json.dumps({"session_id": "s", "questions": [q().model_dump()]}), encoding="utf-8")
    monkeypatch.setattr(report, "get_env", lambda *a, **k: None)  # no credentials -> local
    rep, src = report.collect(["ap_us_history"])
    r = rep["ap_us_history"]
    assert src == "local" and r["total"] == 1 and sum(u["count"] for u in r["units"]) == 1 and r["uncovered_skills"]
    assert main(["--report", "--json", "--course", "ap_us_history"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["source"] == "local" and out["courses"]["ap_us_history"]["total"] == 1
    assert main(["--report", "--local"]) == 0 and "ap_biology: 0 questions" in capsys.readouterr().out


def test_report_firestore_mock():
    db = ReadDB()
    db.data["x"] = q().model_dump()
    rep, src = report.collect(["ap_us_history"], db=db)
    assert src == "firestore+local" and rep["ap_us_history"]["total"] >= 1 and db.names == ["ap_questions"]


def test_malformed_local_json_skipped_with_warning(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(dedupe, "OUTPUT_DIR", tmp_path)
    (tmp_path / "a.json").write_text('{"questions": null}', encoding="utf-8")
    (tmp_path / "b.json").write_text('{"questions": ["str", 3]}', encoding="utf-8")
    (tmp_path / "c.json").write_text("[1]", encoding="utf-8")
    with caplog.at_level("WARNING"):
        assert dedupe.load_existing("ap_us_history") == {}
        rep, src = report.collect(["ap_us_history"], local_only=True)
    assert rep["ap_us_history"]["total"] == 0 and "skipped 2" in caplog.text


def test_schema_mismatch_docs_warned(caplog):
    db = ReadDB()
    db.data["x"] = {"course": "ap_us_history", "stem": "no schema"}
    with caplog.at_level("WARNING"):
        assert dedupe.load_existing("ap_us_history", db=db, remote=True, out_dir="nonexistent") == {}
    assert "do not match the AP schema" in caplog.text


def test_save_without_flag_or_credentials_exits_before_generation(tmp_path, monkeypatch):
    import pytest
    monkeypatch.delenv("AP_GENERATION_WRITES_ENABLED", raising=False)
    monkeypatch.delenv("FIREBASE_CREDENTIALS_PATH", raising=False)
    monkeypatch.setattr(llm, "generate_json", lambda *a, **k: (_ for _ in ()).throw(AssertionError("LLM called")))
    with pytest.raises(SystemExit) as e:
        run_session("ap_us_history", 2, providers=["gemini"], save=True, out_dir=tmp_path)
    assert "AP_GENERATION_WRITES_ENABLED" in str(e.value) and "FIREBASE_CREDENTIALS_PATH" in str(e.value)


def test_report_local_error_not_masked_as_missing_firestore(monkeypatch):
    import pytest
    monkeypatch.setattr(dedupe, "local_questions", lambda *a, **k: (_ for _ in ()).throw(ValueError("local bug")))
    with pytest.raises(ValueError):
        report.collect(["ap_us_history"], db=ReadDB())
