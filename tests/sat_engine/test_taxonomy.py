import json
from collections import Counter

import pytest
from pydantic import ValidationError

from sat_engine import classify, report, store
from sat_engine import taxonomy as tx
from sat_engine.__main__ import main
from sat_engine.schema import TAXONOMY, SATQuestion

OPTS = {"A": "a", "B": "b", "C": "c", "D": "d"}


def rw(**kw):
    base = dict(id="1", section="rw", module=1, difficulty="easy", domain="Craft and Structure", skill="Words in Context", stem="Which word fits best?",
                passage="The sea was calm. The sailors rested after the long voyage.", answer_type="mcq", options=OPTS, correct_answer="B", explanation="e")
    return SATQuestion(**{**base, **kw})


def mt(**kw):
    base = dict(id="2", section="math", module=1, difficulty="hard", domain="Algebra", skill="Linear functions", stem="What is the slope?",
                answer_type="grid_in", correct_answer="3", explanation="e")
    return SATQuestion(**{**base, **kw})


def test_derived_autofill_and_old_doc_loads():
    q = rw()
    assert (q.est_time_s, q.taxonomy_version, q.visual_kind, q.tur) == (60, 2, "none", "eng")
    assert q.reading_level is not None and q.calculator is None and q.passage_topic is None
    m = mt(visual={"spec": {"kind": "geometry", "shape": "triangle"}, "svg": "<svg/>"})
    assert (m.visual_kind, m.calculator, m.reading_level) == ("geometry", True, None)
    assert rw(passage=None).reading_level is None
    old = {k: v for k, v in q.model_dump().items() if k not in tx.NEW_FIELDS}
    assert SATQuestion.model_validate(old).est_time_s == 60
    v1 = {**q.model_dump(), "taxonomy_version": 1, "difficulty": "hard", "difficulty_score": 10}  # old 1-10 doc still loads, normalised to the 1-7 scale
    n = SATQuestion.model_validate(v1)
    assert (n.difficulty_score, n.taxonomy_version) == (7, 2)
    assert [SATQuestion.model_validate({**v1, "difficulty": b, "difficulty_score": x}).difficulty_score for b, x in
            (("easy", 2), ("medium", 4), ("medium", 7), ("hard", 8))] == [2, 4, 5, 6]


def test_doc_id_unchanged_by_new_fields():
    a, b = rw(), rw(passage_topic="science", tags=["x"])
    assert store.doc_id(a) == store.doc_id(b)


def test_validators():
    assert rw(passage_topic="science", stem_form="inference", distractor_types=["too_extreme", "other"]).passage_topic == "science"
    assert mt(math_topic="slope", context="real_life", solve_steps=3, difficulty_score=7).math_topic == "slope"
    for bad in (dict(passage_topic="cooking"), dict(est_time_s=0), dict(est_time_s=601), dict(est_time_s="x"), dict(tags=list("abcdefg")),
                dict(tags=["Bad Tag"]), dict(difficulty_score=4), dict(difficulty_score=11),
                dict(math_topic="slope"), dict(context="real_life"), dict(solve_steps=2)):  # last 3: math fields on rw
        with pytest.raises(ValidationError):
            rw(**bad)
    for bad in (dict(passage_topic="science"), dict(stem_form="inference"), dict(distractor_types=["other"]), dict(math_topic="nope"),
                dict(solve_steps=9), dict(difficulty_score=3)):
        with pytest.raises(ValidationError):
            mt(**bad)
    assert rw(est_time_s=600).est_time_s == 600


def test_difficulty_bands():
    for d, ok, bad in (("easy", 3, 4), ("medium", 4, 6), ("hard", 6, 5)):
        assert rw(difficulty=d, difficulty_score=ok).difficulty_score == ok
        with pytest.raises(ValidationError):
            rw(difficulty=d, difficulty_score=bad)


def test_math_topics_cover_taxonomy():
    skills = {s for v in TAXONOMY["math"].values() for s in v}
    assert set(tx.MATH_TOPICS) == skills and all(2 <= len(t) <= 5 for t in tx.MATH_TOPICS.values())


def test_reading_level_deterministic():
    easy, hard = tx.reading_level("The cat sat. The dog ran."), tx.reading_level("Epistemological considerations notwithstanding, institutional arrangements proliferate.")
    assert easy < hard and tx.reading_level("") is None


def test_field_docs_cover_every_stored_key():
    q = rw(visual={"spec": {"kind": "table"}, "svg": "x"})
    doc = store.build_doc(q, "s")
    keys = set(doc) - {"meta", "options", "visual"} | {f"meta.{k}" for k in doc["meta"]} | {f"options.{k}" for k in "ABCD"} | {"options", "visual", "visual.spec", "visual.svg"}
    assert not keys - set(tx.FIELD_DOCS), keys - set(tx.FIELD_DOCS)
    assert set(SATQuestion.model_fields) - {"meta"} <= set(tx.FIELD_DOCS)
    assert mt(visual_kind="pie").visual_kind == "none"  # derived: always recomputed
    assert all(v["who"] in ("generator", "derived", "classifier", "pipeline", "remediator") and v["tr"] for v in tx.FIELD_DOCS.values())


def test_fields_doc_files(tmp_path):
    paths = tx.fields_doc_files(tmp_path)
    assert all(p.exists() for p in paths) and "est_time_s" in paths[1].read_text(encoding="utf-8-sig")


# ---------------------------------------------------------------- classifier (mocked llm)
def _items(keys, **over):
    return {"items": [{"id": k, **over} for k in keys]}


def test_classify_repairs_and_falls_back(monkeypatch):
    calls = []

    def fake(prompt, system=None, schema=None, providers=None, **k):
        calls.append(prompt)
        return {"items": [
            {"id": "q1", "passage_topic": "Science", "passage_genre": "weird", "stem_form": "inference", "distractor_types": ["too_extreme", "zzz", "too_extreme"],
             "tags": ["Sea Voyage", "calm", "sea voyage"], "difficulty_score": 9},
            {"id": "q2", "math_topic": "slope", "context": "alien", "solve_steps": "20", "tags": "oops", "difficulty_score": 2},
            {"id": "ghost", "stem_form": "main_idea"}]}

    monkeypatch.setattr(classify.llm, "generate_json", fake)
    st = Counter()
    r = classify.classify_questions([rw(), mt()], stats=st, attempts=1)
    assert r["1"] == {"passage_topic": "science", "passage_genre": "other", "stem_form": "word_meaning", "distractor_types": ["too_extreme", "other"],
                      "tags": ["sea_voyage", "calm"], "difficulty_score": 3}  # easy band: 9 clamped to 3
    assert r["2"]["math_topic"] == "slope" and r["2"]["context"] is None and r["2"]["solve_steps"] == 8 and r["2"]["tags"] is None
    assert r["2"]["difficulty_score"] == 6 and "rw" not in json.dumps(r["2"]) and "passage_topic" not in r["2"]
    assert st["passage_genre:fallback"] == 1 and st["difficulty_score:clamped"] == 2 and len(calls) == 1
    assert "q1" in calls[0] and "easy 1-3" in calls[0]
    for k, v in {**r["1"], **r["2"]}.items():
        assert k in tx.CLASSIFIED


def test_classify_retries_missing_and_survives_failure(monkeypatch):
    seq = iter([RuntimeError("down"), {"items": [{"id": "q1", "stem_form": "inference", "difficulty_score": 2}]}])

    def fake(*a, **k):
        v = next(seq)
        if isinstance(v, Exception):
            raise v
        return v

    monkeypatch.setattr(classify.llm, "generate_json", fake)
    st = Counter()
    assert set(classify.classify_questions([rw()], stats=st)) == {"1"} and st["batch_failed"] == 1


# ---------------------------------------------------------------- backfill with a fake db
class NotFound(Exception):
    pass


class _Ref:
    def __init__(self, db, k): self.db, self.id = db, k

    def update(self, data):  # like Firestore: NotFound for a missing doc, never creates
        if self.id in self.db.gone or self.id not in self.db.docs:
            raise NotFound(self.id)
        self.db.docs[self.id].update(data)


class _Snap:
    def __init__(self, db, k): self.db, self.id, self.reference = db, k, _Ref(db, k)
    def to_dict(self): return dict(self.db.docs[self.id])


class _Batch:
    def __init__(self, db): self.db, self.ops = db, []
    def update(self, ref, data): self.ops.append((ref.id, data))

    def commit(self):
        assert len(self.ops) <= 400, "Firestore batch limit"
        if any(k in self.db.gone or k not in self.db.docs for k, _ in self.ops):
            raise NotFound("batch")  # atomic: nothing written
        for k, d in self.ops:
            self.db.docs[k].update(d)
        self.db.commits += 1


class _DB:
    def __init__(self, docs): self.docs, self.commits, self.selected, self.gone = docs, 0, None, set()
    def collection(self, n): assert n == "generated_sat_questions"; return self
    def select(self, f): self.selected = f; return self
    def stream(self, timeout=None): return [_Snap(self, k) for k in sorted(self.docs)]
    def batch(self): return _Batch(self)


def _fdb():
    return _DB({"a": {"section": "rw", "difficulty": "easy", "skill": "Words in Context", "stem": "s", "passage": "The sea. It is calm.", "options": OPTS,
                      "answer_type": "mcq", "correct_answer": "A", "weird_unknown": 1},
                "b": {"section": "math", "difficulty": "hard", "skill": "Linear functions", "stem": "t", "answer_type": "grid_in", "correct_answer": "2",
                      "visual": {"spec": {"kind": "function_graph"}}},
                "c": {"stem": "no section"}})


def _cls(qs, providers=None, stats=None):
    return {q["id"]: ({"passage_topic": "science", "stem_form": "inference", "tags": ["x"], "difficulty_score": 2} if q["section"] == "rw"
                      else {"math_topic": "slope", "context": "pure_math", "solve_steps": 2, "tags": ["y"], "difficulty_score": 7}) for q in qs}


def test_backfill_dry_run_writes_nothing(monkeypatch, tmp_path):
    monkeypatch.setenv(store.WRITES_ENV, "1")
    db = _fdb()
    r = store.backfill_taxonomy(db=db, classify=_cls, plan_out=tmp_path / "p.json")
    assert r["dry_run"] and r["total"] == 2 and r["to_update"] == 2 and not db.commits and "est_time_s" not in db.docs["a"]
    plan = json.loads((tmp_path / "p.json").read_text(encoding="utf-8"))["updates"]
    assert plan["b"]["visual_kind"] == "function_graph" and plan["b"]["calculator"] is True and "tur" not in plan["a"]
    assert "visual.spec.kind" in db.selected and "passage" in db.selected


def test_backfill_gate_and_only_new_keys_and_idempotent(monkeypatch, tmp_path):
    kw = dict(classify=_cls, plan_out=tmp_path / "p.json", progress=lambda m: None)
    monkeypatch.delenv(store.WRITES_ENV, raising=False)
    db = _fdb()
    assert store.backfill_taxonomy(dry_run=False, db=db, **kw)["dry_run"] and not db.commits  # no flag -> nothing
    monkeypatch.setenv(store.WRITES_ENV, "true")
    r = store.backfill_taxonomy(dry_run=False, db=db, **kw)
    assert r["updated"] == 2 and db.commits == 1
    assert set(db.docs["a"]) - {"section", "difficulty", "skill", "stem", "passage", "options", "answer_type", "correct_answer", "weird_unknown"} <= set(tx.NEW_FIELDS)
    assert db.docs["a"]["weird_unknown"] == 1 and db.docs["a"]["stem"] == "s" and db.docs["c"] == {"stem": "no section"}
    assert db.docs["a"]["stem_form"] == "word_meaning" and db.docs["b"]["difficulty_score"] == 7
    r2 = store.backfill_taxonomy(dry_run=False, db=db, **kw)
    assert r2["to_update"] == 0 and r2["updated"] == 0 and db.commits == 1


def test_backfill_ids_limit_and_cli(monkeypatch, tmp_path, capsys):
    db = _fdb()
    assert store.backfill_taxonomy(db=db, ids=["b"], classify=_cls, plan_out=tmp_path / "p.json")["total"] == 1
    assert store.backfill_taxonomy(db=db, limit=1, classify=_cls, plan_out=tmp_path / "p.json")["total"] == 1
    from sat_engine import pipeline
    monkeypatch.setattr(pipeline, "run_session", lambda *a, **k: pytest.fail("run_session reached"))
    monkeypatch.setattr(store, "get_db", lambda: db)
    monkeypatch.setattr(classify, "classify_questions", _cls)
    assert main(["--backfill-taxonomy", "--plan-out", str(tmp_path / "q.json")]) == 0
    assert "backfill-taxonomy (DRY RUN)" in capsys.readouterr().out and not db.commits


# ---------------------------------------------------------------- report
def test_report_distributions_and_flags():
    docs = [dict(section="rw", module=1, difficulty="easy", skill="Words in Context", passage_topic="science", stem_form="inference",
                 distractor_types=["too_extreme"], difficulty_score=2) for _ in range(10)]
    docs += [dict(section="math", module=2, difficulty="hard", skill="Linear functions", math_topic="slope", context="pure_math", difficulty_score=3)
             for _ in range(10)] + [dict(section="rw", module=1, difficulty="easy")]
    r = report.build_report(docs)
    t = r["taxonomy"]
    assert t["passage_topic"]["counts"] == {"science": 10} and t["passage_topic"]["missing"] == 1 and t["math_topic"]["applies"] == 10
    fl = "\n".join(r["balance_flags"])
    for needle in ("passage_topic literature below", "stem_form inference above", "context pure_math outside", "math_topic slope above", "outside the difficulty band",
                   "module 1 difficulty bands unbalanced"):
        assert needle in fl, needle
    assert t["passage_topic"]["balance"]["flag"] and "DENGE UYARILARI" in report.format_text(r)


def test_balance_math():
    b = report.balance({"a": 5, "b": 5, "c": 5, "d": 5}, "abcd")
    assert b["entropy"] == 1.0 and b["min_max"] == 1.0 and b["flag"] is False
    assert report.balance({"a": 3}, "abcd")["flag"] is None  # too small to judge
    assert report.balance({"a": 20, "b": 1}, "ab")["flag"] is True
