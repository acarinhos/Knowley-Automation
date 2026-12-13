"""Review fixes for the taxonomy backfill: idempotence, failing batches, absurd LLM values, field docs, open-ended balance, difficulty re-spread."""
import json
from collections import Counter

import pytest

from sat_engine import classify, report, store
from sat_engine import taxonomy as tx
from tests.sat_engine.test_taxonomy import _DB, _cls, _fdb, mt, rw


def _counting(calls):
    def f(qs, providers=None, stats=None):
        calls.append([q["id"] for q in qs])
        full = {"passage_genre": "essay", "distractor_types": ["too_extreme"]}
        return {i: {**v, **(full if "passage_topic" in v else {})} for i, v in _cls(qs).items()}
    return f


def test_backfill_never_overwrites_fills_none_and_rerun_is_free(monkeypatch, tmp_path):
    monkeypatch.setenv(store.WRITES_ENV, "1")
    db = _fdb()
    db.docs["a"].update(passage_topic="literature", est_time_s=90, difficulty_score=None, stem_form="boundaries", taxonomy_version=7)
    calls = []
    kw = dict(classify=_counting(calls), plan_out=tmp_path / "p.json", progress=lambda m: None, dry_run=False)
    store.backfill_taxonomy(db=db, **kw)
    a = db.docs["a"]
    assert (a["passage_topic"], a["est_time_s"], a["stem_form"], a["taxonomy_version"]) == ("literature", 90, "boundaries", 7)  # never overwritten
    assert a["difficulty_score"] is not None and a["tags"] == ["x"]  # None / missing filled
    n_calls, commits = len(calls), db.commits
    r = store.backfill_taxonomy(db=db, **kw)
    assert r["to_update"] == 0 and r["updated"] == 0 and db.commits == commits and len(calls) == n_calls  # no updates, no LLM call


def test_backfill_skips_classifier_when_no_llm_key_needed(tmp_path):
    db = _fdb()
    db.docs["a"].update(passage_topic="science", passage_genre="essay", distractor_types=["too_extreme"], tags=["t"], difficulty_score=2)
    db.docs["b"].update(math_topic="slope", context="pure_math", solve_steps=2, tags=["t"], difficulty_score=8)
    calls = []
    r = store.backfill_taxonomy(db=db, classify=_counting(calls), plan_out=tmp_path / "p.json")
    plan = json.loads((tmp_path / "p.json").read_text(encoding="utf-8"))["updates"]
    assert calls == [] and r["to_update"] == 2 and plan["a"]["stem_form"] == "word_meaning"  # single-form skill: set in code, LLM never asked


def test_backfill_failed_batch_falls_back_per_doc(monkeypatch, tmp_path):
    monkeypatch.setenv(store.WRITES_ENV, "1")
    ids = [f"d{i:04d}" for i in range(900)]
    db = _DB({i: {"section": "math", "difficulty": "easy", "skill": "Linear functions", "stem": "s", "answer_type": "grid_in", "correct_answer": "1"} for i in ids})
    db.gone.add("d0450")  # deleted meanwhile: its batch (400-799) raises NotFound
    msgs = []
    r = store.backfill_taxonomy(dry_run=False, db=db, classify=_cls, plan_out=tmp_path / "p.json", progress=msgs.append)
    assert r["updated"] == 899 and r["failed"] == 1 and r["failed_ids"] == ["d0450"] and db.commits == 2  # 900 docs -> 3 batches of <=400 (fake enforces it)
    assert "est_time_s" not in db.docs["d0450"] and all("est_time_s" in db.docs[i] for i in ids if i != "d0450")
    assert any("batch failed" in m for m in msgs)


def test_classify_survives_absurd_values(monkeypatch):
    junk = {"id": "q1", "passage_topic": "x" * 100000, "stem_form": {"a": 1}, "distractor_types": "y" * 50000, "tags": [None, 1e999, float("nan"), "z" * 9999],
            "difficulty_score": 1e999}
    junk2 = {"id": "q2", "math_topic": float("nan"), "context": [], "solve_steps": float("inf"), "tags": "t", "difficulty_score": float("nan")}
    monkeypatch.setattr(classify.llm, "generate_json", lambda *a, **k: {"items": [junk, junk2, "oops", 5, None, ["q1"]]})
    st = Counter()
    r = classify.classify_questions([rw(), mt()], stats=st, attempts=1)
    assert r["1"]["difficulty_score"] == 2 and r["2"]["solve_steps"] is None and r["2"]["difficulty_score"] == 6  # band-middle fallbacks
    monkeypatch.setattr(classify.llm, "generate_json", lambda *a, **k: {"items": "not a list"})
    assert classify.classify_questions([rw()], stats=st, attempts=1) == {} and st["batch_failed"] == 1  # unusable batch: left for the next run
    monkeypatch.setattr(classify, "_clean", lambda *a: 1 / 0)
    monkeypatch.setattr(classify.llm, "generate_json", lambda *a, **k: {"items": [{"id": "q1"}]})
    assert classify.classify_questions([rw()], stats=st, attempts=1) == {} and st["item_failed"] == 5


def test_backfill_survives_classifier_crash(tmp_path):
    def boom(*a, **k):
        raise RuntimeError("llm down")
    r = store.backfill_taxonomy(db=_fdb(), classify=boom, plan_out=tmp_path / "p.json", progress=lambda m: None)
    assert r["fallbacks"]["classifier_crashed"] == 1 and r["to_update"] == 2  # derived keys still planned


def test_single_form_skill_stem_form_from_code():
    q = {"skill": "Words in Context", "difficulty": "easy", "passage": "p"}
    assert classify._clean("rw", q, {"stem_form": "inference"}, Counter())["stem_form"] == "word_meaning"
    assert classify._clean("rw", {**q, "skill": "Command of Evidence"}, {"stem_form": "evidence_quantitative"}, Counter())["stem_form"] == "evidence_quantitative"


def test_field_docs_filled_by_expected_mapping():
    groups = {
        "pipeline": "id section module difficulty domain skill answer_type visual.svg session_id meta.blueprint_id meta.provider meta.model meta.created_at "
                    "meta.originality_score calibration",
        "generator": "passage stem options options.A options.B options.C options.D correct_answer explanation visual visual.spec",
        "derived": "tur reading_level visual_kind calculator est_time_s taxonomy_version",
        "classifier": "passage_topic passage_genre stem_form distractor_types math_topic context solve_steps difficulty_score tags"}
    groups["derived"] += " order_in_module"
    groups["remediator"] = "gap_subskills option_diagnostics common_wrong_answers remediation explanation_v2"
    want = {k: who for who, ks in groups.items() for k in ks.split()}
    assert {k: v["who"] for k, v in tx.FIELD_DOCS.items()} == want
    d = tx.FIELD_DOCS
    assert "60" in d["est_time_s"]["purpose"] and "Always true" in d["calculator"]["purpose"] and "RELATIVE RANK" in d["difficulty_score"]["purpose"]


def test_open_ended_fields_are_never_flagged():
    assert report.balance({"a": 20, "b": 1}, "ab", judge=False) == {"n": 21, "min_max": None, "entropy": 0.276, "flag": None}
    docs = [dict(section="rw", module=1, difficulty="easy", passage_topic=t, passage_genre="essay", distractor_types=["too_extreme"], stem_form="inference")
            for t in tx.PASSAGE_TOPICS * 3]
    r = report.build_report(docs)
    b = r["taxonomy"]["passage_genre"]["balance"]
    assert b["flag"] is None and b["min_max"] is None and b["entropy"] is not None
    assert not any(x.startswith(("passage_genre", "distractor_types")) for x in r["balance_flags"])
    assert "min/max" not in next(x for x in report.format_text(r).splitlines() if x.startswith("  passage_genre"))


def test_respread_even_inside_band_and_deterministic():
    rows = {f"m{i}": dict(difficulty="hard", section="math", difficulty_score=6, solve_steps=1 + i % 5, stem="s" * i) for i in range(30)}
    rows.update({f"r{i}": dict(difficulty="easy", section="rw", difficulty_score=1 + i % 3, reading_level=float(i), stem="x") for i in range(30)})  # already even
    ch = classify.respread(rows)
    assert ch == classify.respread(rows) and not any(i.startswith("r") for i in ch)
    new = Counter(ch.get(i, 6) for i in rows if i.startswith("m"))
    assert set(new) == {6, 7} and max(new.values()) - min(new.values()) <= 2
    order = sorted((i for i in rows if i.startswith("m")), key=lambda i: ch.get(i, 6))
    assert rows[order[0]]["solve_steps"] <= rows[order[-1]]["solve_steps"]  # harder proxy -> higher score
    assert classify.respread({"a": dict(difficulty="hard", section="math", difficulty_score=6, stem="s")}) == {}


def test_backfill_respreads_only_new_clustered_scores(tmp_path):
    db = _DB({f"d{i:02d}": {"section": "math", "difficulty": "hard", "skill": "Linear functions", "stem": "s" * i, "answer_type": "grid_in", "correct_answer": "1"}
              for i in range(20)})
    db.docs["d00"]["difficulty_score"] = 6  # existing value: never touched
    fixed = lambda qs, providers=None, stats=None: {q["id"]: {"math_topic": "slope", "context": "pure_math", "solve_steps": 2, "tags": ["x"], "difficulty_score": 6}  # noqa: E731
                                                    for q in qs}
    r = store.backfill_taxonomy(db=db, classify=fixed, plan_out=tmp_path / "p.json")
    assert set(r["difficulty_by_band"]["hard"]) == {6, 7} and r["fallbacks"]["difficulty_score:respread"] > 0
    assert "difficulty_score" not in json.loads((tmp_path / "p.json").read_text(encoding="utf-8"))["updates"]["d00"]


def test_read_stream_timeout_message():
    class DeadlineExceeded(Exception):
        pass

    class Q:
        def stream(self, timeout=None): raise DeadlineExceeded("x")

    with pytest.raises(TimeoutError, match="timed out after 20s"):
        store.read_stream(Q(), 20)
