"""Legacy docs with letter references: reported (letter_refs), never deleted/stripped/rejected; remediation is checkpointed."""
import json
from pathlib import Path

import pytest

from sat_engine import consistency, llm, store
from sat_engine import remedy as R
from sat_engine import remedy_backfill as B
from sat_engine.pipeline import session
from sat_engine.pipeline.originality import OriginalityChecker
from tests.sat_engine.test_option_consistency import math_q
from tests.sat_engine.test_pipeline import FakeStore, fake_llm
from tests.sat_engine.test_remedy import _db, _real_plan, fake_rem


def test_audit_drop_failed_keeps_letter_bearing_legacy_docs(tmp_path):
    d = math_q(letters=True).model_dump()
    assert consistency.letter_refs(d)
    sid = "seed1-math"
    f = tmp_path / f"{sid}.json"
    f.write_text(json.dumps({"0": d}), encoding="utf-8")
    r = session.audit_session(sid, tmp_path, drop_failed=True, checker=OriginalityChecker(refs=[]))
    assert r["letter_refs"] == 1 and r["dropped"] == 0 and "inconsistent_diagnostics" not in r["by_check"]
    assert "0" in json.loads(f.read_text(encoding="utf-8"))


def test_enforce_counts_letter_refs_but_keeps_remediation():
    q = math_q(letters=True)
    c: dict = {}
    assert consistency.enforce(q, c) and q.option_diagnostics is not None
    assert c == {"letter_refs": 1}


def test_plan_in_applies_legacy_letters_but_skips_key_mismatch(monkeypatch, tmp_path):
    monkeypatch.setattr(llm, "generate_json", lambda *a, **k: pytest.fail("LLM called"))
    p = _real_plan(tmp_path, monkeypatch)
    plan = json.loads(p.read_text(encoding="utf-8"))
    od = plan["updates"]["m1"]["option_diagnostics"]
    k = next(k for k, v in od.items() if not v["is_correct"])
    od[k]["fix"] = "Choose Option B only after checking the arithmetic once more."
    plan["updates"]["r1"]["option_diagnostics"] = {x: {**v, "is_correct": not v["is_correct"]} for x, v in plan["updates"]["r1"]["option_diagnostics"].items()}  # key mismatch
    p.write_text(json.dumps(plan), encoding="utf-8")
    monkeypatch.setenv(store.WRITES_ENV, "1")
    r = B.apply_remediation_plan(p, db=_db())
    assert r["letter_refs"] == 1 and r["invalid"] == 1 and r["invalid_docs"][0]["id"] == "r1" and r["to_update"] == 2
    assert any(x in R.check_remediation.__code__.co_varnames for x in ("strict_letters",))


def test_remediation_checkpointed_on_crash(monkeypatch, tmp_path):
    monkeypatch.setattr(llm, "generate_json", fake_llm())
    monkeypatch.setattr(llm, "claude_ready", lambda: False)
    kw = dict(seed=5, limit=4, output_dir=tmp_path, blueprints=[], store=FakeStore(), checker=OriginalityChecker(refs=[]), workers=1, sections=("rw",))
    n = {"c": 0}

    from sat_engine import remediation as rmv
    from sat_engine.schema import ExplanationV2, OptionDiag

    def stub(q, providers=None, errors=None, stats=None):
        n["c"] += 1
        if n["c"] == 3:
            raise KeyboardInterrupt
        sub = (rmv.RW_TECHNIQUES.get(q.skill, []) + rmv.RW_SUBSKILLS.get(q.skill, []))[0].id
        mt = rmv.MISTAKE_TYPES["rw"][0].id
        od = {k: ({"is_correct": True, "mistake_type": None, "why_tempting": "right", "gap_subskill": None, "fix": "ok"} if k == q.correct_answer else
                  {"is_correct": False, "mistake_type": mt, "why_tempting": "x" * 45, "gap_subskill": sub, "fix": "y" * 45}) for k in "ABCD"}
        return {"option_diagnostics": od, "explanation_v2": {"key_idea": "Use the text.", "steps": ["Read it.", "Test it."], "common_trap": "A trap."}}

    def attach(q, data):
        q.option_diagnostics = {k: OptionDiag(**v) for k, v in data["option_diagnostics"].items()}
        q.explanation_v2 = ExplanationV2(**data["explanation_v2"])
    monkeypatch.setattr(R, "remediate", stub)
    monkeypatch.setattr(R, "attach", attach)
    monkeypatch.setattr(R, "has_remediation", lambda q: bool(q.option_diagnostics and q.explanation_v2))
    with pytest.raises(KeyboardInterrupt):
        session.run_session(**kw)
    st = json.loads((tmp_path / "seed5-rw.json").read_text(encoding="utf-8"))
    done = [d for d in st.values() if d.get("option_diagnostics")]
    assert len(done) >= 2 and len(done) < len(st)  # finished ones survive, the crashed one does not
    n["c"] = 99
    r = session.run_session(**{**kw, "checker": OriginalityChecker(refs=[])})
    assert r["remediation"]["ok"] == len(st) - len(done)
