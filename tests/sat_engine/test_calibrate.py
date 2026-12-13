"""Difficulty calibration: hermetic, synthetic attempts."""
import json

import pytest

from sat_engine import calibrate as cal, store, taxonomy as tx
from tests.sat_engine.test_taxonomy import _DB


def _attempts(spec):
    """spec {qid: (n, n_correct)} -> aggregate rows."""
    return [{"question_id": q, "n": n, "n_correct": c, "median_time_s": 50} for q, (n, c) in spec.items()]


def _setup(tmp_path, spec, scores, atype="mcq"):
    f = tmp_path / "att.json"
    f.write_text(json.dumps(_attempts(spec)), encoding="utf-8")
    return f, _DB({q: {"difficulty": tx.band_for(s), "difficulty_score": s, "answer_type": atype, "stem": "keep"} for q, s in scores.items()})


def test_load_raw_jsonl_dedupes_first_attempt_per_user(tmp_path):
    f = tmp_path / "a.jsonl"
    f.write_text("\n".join(json.dumps(r) for r in [
        {"question_id": "q", "user_id": "u1", "correct": True, "time_s": 10},
        {"question_id": "q", "user_id": "u1", "correct": False, "time_s": 99},  # retry ignored
        {"question_id": "q", "user_id": "u2", "correct": False, "time_s": 30}]), encoding="utf-8")
    a = cal.load_attempts(f)["q"]
    assert (a["n"], a["correct"], a["median_time_s"]) == (2, 1, 20)


def test_insufficient_data_keeps_score_and_is_listed(tmp_path):
    f, db = _setup(tmp_path, {"a": (29, 5), "b": (30, 5)}, {"a": 2, "b": 2})
    r = cal.recalibrate_difficulty(f, tmp_path / "p.json", db=db)
    plan = json.loads((tmp_path / "p.json").read_text(encoding="utf-8"))
    assert r["insufficient_data"] == ["a"] and "a" not in plan["updates"] and "b" in plan["updates"]


def test_shrinkage_small_n_moves_less_than_large_n():
    docs = {f"q{i}": {"difficulty_score": 4, "answer_type": "grid_in"} for i in range(4)}
    docs.update({f"r{i}": {"difficulty_score": 4, "answer_type": "grid_in"} for i in range(4)})
    # same observed rate (0.0 correct on q0, 1.0 on q3); n=30 vs n=3000
    small = {"q0": dict(n=30, correct=0, median_time_s=1), "q1": dict(n=30, correct=10, median_time_s=1), "q2": dict(n=30, correct=20, median_time_s=1),
             "q3": dict(n=30, correct=30, median_time_s=1)}
    big = {k.replace("q", "r"): dict(n=3000, correct=v["correct"] * 100, median_time_s=1) for k, v in small.items()}
    p = cal.plan_calibration({**small, **big}, docs)
    d = {x["id"]: x for x in p["details"]}
    assert abs(d["r0"]["new"] - 4) >= abs(d["q0"]["new"] - 4) and abs(d["r3"]["new"] - 4) >= abs(d["q3"]["new"] - 4)


def test_max_step_2_and_band_score_consistency():
    # 20 questions all at score 1 or 7 with reversed evidence: huge pull, still capped at 2
    docs = {f"e{i}": {"difficulty_score": 1, "answer_type": "mcq"} for i in range(10)}
    docs.update({f"h{i}": {"difficulty_score": 7, "answer_type": "mcq"} for i in range(10)})
    att = {f"e{i}": dict(n=5000, correct=1000, median_time_s=1) for i in range(10)}  # "easy" ones are hard in reality
    att.update({f"h{i}": dict(n=5000, correct=4900, median_time_s=1) for i in range(10)})
    p = cal.plan_calibration(att, docs)
    for q, u in p["updates"].items():
        old = docs[q]["difficulty_score"]
        assert abs(u["difficulty_score"] - old) <= 2 and 1 <= u["difficulty_score"] <= 7
        assert u["difficulty"] == tx.band_for(u["difficulty_score"]) and u["calibration"]["prior_score"] == old
    assert p["summary"]["by_type"]["mcq"]["band_changes"] > 0
    assert p["updates"]["e0"]["difficulty_score"] == 3 and p["updates"]["h0"]["difficulty_score"] == 5


def test_mcq_and_grid_in_reported_separately_and_guess_corrected():
    docs = {"m1": {"difficulty_score": 4, "answer_type": "mcq"}, "g1": {"difficulty_score": 4, "answer_type": "grid_in"}}
    assert cal._difficulty(1000, 250, 4, "mcq") > 0.95  # 25% correct on mcq = pure guessing = maximally hard
    assert cal._difficulty(1000, 250, 4, "grid_in") == pytest.approx(0.75, abs=0.02)
    p = cal.plan_calibration({k: dict(n=40, correct=20, median_time_s=1) for k in docs}, docs)
    assert set(p["summary"]["by_type"]) == {"mcq", "grid_in"}


def test_plan_only_default_and_gates(monkeypatch, tmp_path):
    spec = {f"q{i}": (100, 10 + 8 * i) for i in range(10)}
    f, db = _setup(tmp_path, spec, {f"q{i}": 1 + i % 7 for i in range(10)})
    before = json.dumps(db.docs, sort_keys=True)
    monkeypatch.setenv(store.WRITES_ENV, "1")
    cal.recalibrate_difficulty(f, tmp_path / "p.json", db=db)
    assert json.dumps(db.docs, sort_keys=True) == before and not db.commits  # planning never writes
    r = cal.apply_calibration_plan(tmp_path / "p.json", db=db)  # no --save
    assert r["dry_run"] and r["to_update"] == 10 and not db.commits
    monkeypatch.delenv(store.WRITES_ENV)
    r = cal.apply_calibration_plan(tmp_path / "p.json", dry_run=False, db=db)  # --save but no env flag
    assert r["dry_run"] and not db.commits and json.dumps(db.docs, sort_keys=True) == before
    monkeypatch.setenv(store.WRITES_ENV, "1")
    r = cal.apply_calibration_plan(tmp_path / "p.json", dry_run=False, db=db, progress=lambda m: None)
    assert r["updated"] == 10 and not r["dry_run"]
    for d in db.docs.values():
        assert set(d) == {"difficulty", "difficulty_score", "answer_type", "stem", "calibration"} and d["stem"] == "keep"
        assert d["difficulty"] == tx.band_for(d["difficulty_score"])
    again = cal.apply_calibration_plan(tmp_path / "p.json", db=db)
    assert again["stale"] == sum(1 for u in json.loads((tmp_path / "p.json").read_text(encoding="utf-8"))["updates"].values()
                                 if u["difficulty_score"] != u["calibration"]["prior_score"])  # changed docs are stale now; unchanged ones re-apply


def test_apply_refuses_foreign_keys_bad_kind_and_inconsistent_band(tmp_path):
    db = _DB({"a": {"difficulty": "easy", "difficulty_score": 2, "answer_type": "mcq"}})
    cm = {"n_attempts": 40, "correct_rate": .5, "median_time_s": 1, "prior_score": 2, "method": "m", "calibrated_at": "t"}
    base = {"plan_version": 1, "kind": "difficulty_calibration", "summary": {"to_update": 1}}
    p = tmp_path / "p.json"
    for plan, exc in [({**base, "updates": {"a": {"stem": "x"}}}, ValueError), ({**base, "kind": "x", "updates": {"a": {}}}, ValueError)]:
        p.write_text(json.dumps(plan), encoding="utf-8")
        with pytest.raises(exc):
            cal.apply_calibration_plan(p, db=db)
    p.write_text(json.dumps({**base, "updates": {"a": {"difficulty_score": 4, "difficulty": "easy", "calibration": cm}}}), encoding="utf-8")  # band mismatch
    assert cal.apply_calibration_plan(p, db=db)["invalid"] == 1
    p.write_text(json.dumps({**base, "updates": {"a": {"difficulty_score": 5, "difficulty": "medium", "calibration": cm}}}), encoding="utf-8")  # step 3
    assert cal.apply_calibration_plan(p, db=db)["invalid"] == 1
