"""Balance targets: planner deficit selector, generator metadata validation, target retry, resume, CLI flag. Mocks only."""
import hashlib
import json
from collections import Counter

import pytest

from sat_engine import __main__ as cli, llm, taxonomy as tx
from sat_engine.pipeline import generator, planner, session
from sat_engine.pipeline.originality import OriginalityChecker
from sat_engine.schema import SATQuestion
from tests.sat_engine.meta_helper import meta_for_prompt
from tests.sat_engine.test_pipeline import FakeStore, fake_llm, slot

# digest of the plan (everything except the new targets) produced by the planner BEFORE targets existed (seed 101, no blueprints)
OLD_PLAN_SHA = {("rw", "math"): "8474de7004acb8ab7aefb0dee8f7e6100bb7faa4bf50aac0bd7f97576f90015e",
                ("rw",): "426cbb129625f56fc85333718d6f1f2584b2cc33dd410e0d3355251f7eba3334"}


def _old_view(plan):
    return [(s.index, s.section, s.module, s.domain, s.skill, s.difficulty, s.needs_visual, s.blueprint.get("answer_type"), s.topic, s.numbers,
             s.target_key_letter) for s in plan]


def _targets(plan):
    return [(s.target_passage_topic, s.target_math_topic, s.target_context, s.target_difficulty_score) for s in plan]


def test_plan_without_targets_is_byte_identical_to_previous_version():
    for secs, sha in OLD_PLAN_SHA.items():
        assert hashlib.sha256(repr(_old_view(planner.build_plan(101, [], secs))).encode()).hexdigest() == sha


def test_targets_are_deterministic_and_do_not_move_the_plan():
    a, b = planner.build_plan(101, []), planner.build_plan(101, [])
    assert _targets(a) == _targets(b) and _old_view(a) == _old_view(b)
    assert _targets(a) != _targets(planner.build_plan(102, []))
    assert _old_view(planner.build_plan(101, [], existing_counts={"passage_topic": Counter(science=90)})) == _old_view(a)


def test_deficit_selector_balances_the_whole_session():
    p = planner.build_plan(101, [])
    rw, math_ = [s for s in p if s.section == "rw"], [s for s in p if s.section == "math"]
    assert len(rw) == 54 and sorted(Counter(s.target_passage_topic for s in rw).values()) == [13, 13, 14, 14]
    assert not any(s.target_math_topic or s.target_context for s in rw) and not any(s.target_passage_topic for s in math_)
    for sk, topics in tx.MATH_TOPICS.items():
        c = Counter(s.target_math_topic for s in math_ if s.skill == sk)
        if c:
            assert set(c) <= set(topics) and max(c.values()) - min(c.get(t, 0) for t in topics) <= 1, sk
    ctx = Counter(s.target_context for s in math_)
    assert 0.6 <= ctx["pure_math"] / len(math_) <= 0.8 and set(ctx) == set(tx.CONTEXTS) and all(v / len(math_) <= 0.2 for k, v in ctx.items() if k != "pure_math")
    for band, (lo, hi) in tx.DIFFICULTY_BANDS.items():
        c = Counter(s.target_difficulty_score for s in p if s.difficulty == band)
        assert set(c) == set(range(lo, hi + 1)) and max(c.values()) - min(c.values()) <= 1, band
    assert all(tx.band_for(s.target_difficulty_score) == s.difficulty for s in p)


def test_existing_counts_are_compensated():
    prior = planner.counts_from_docs([{"section": "rw", "passage_topic": "science", "difficulty_score": 5}] * 30
                                     + [{"section": "rw", "passage_topic": "history_social_studies"}] * 10
                                     + [{"section": "math", "skill": "Linear functions", "math_topic": "slope", "context": "pure_math"}] * 20)
    p = planner.build_plan(101, [], existing_counts=prior)
    first = [s.target_passage_topic for s in p if s.section == "rw"][:6]
    assert "science" not in first and {"literature", "humanities"} <= set(first)
    assert Counter(s.target_passage_topic for s in p if s.section == "rw")["science"] < 13
    lf = Counter(s.target_math_topic for s in p if s.skill == "Linear functions")
    assert lf["slope"] <= min(lf[t] for t in tx.MATH_TOPICS["Linear functions"] if t != "slope")
    assert all(s.target_difficulty_score != 5 for s in p[:5] if s.difficulty == "medium")  # 5 was over-represented in the baseline
    # skip_targets (resume) and target_limit (--limit) leave slots without target
    q = planner.build_plan(101, [], skip_targets={0, 1}, target_limit=3)
    assert not q[0].target_difficulty_score and q[2].target_difficulty_score
    assert sum(1 for s in q if s.section == "rw" and s.target_passage_topic) == 1 and sum(1 for s in q if s.section == "math" and s.target_context) == 3


def test_counts_from_docs_adds_to_base_without_mutating_it():
    base = {"passage_topic": Counter(science=2)}
    out = planner.counts_from_docs([{"section": "rw", "passage_topic": "science"}, {"section": "math", "context": "real_life"}], base)
    assert out["passage_topic"]["science"] == 3 and out["context"]["real_life"] == 1 and base["passage_topic"]["science"] == 2


# ---------------------------------------------------------------- generator
def test_prompt_carries_targets_and_field_list():
    s = planner.build_plan(101, [])
    rw = generator.build_prompt(s[0])
    assert f"passage_topic = {s[0].target_passage_topic}" in rw and "distractor_types" in rw and '"tags"' in rw and "difficulty_score" in rw
    m = next(x for x in s if x.section == "math")
    mp = generator.build_prompt(m)
    assert f"math_topic = {m.target_math_topic}" in mp and f"context = {m.target_context}" in mp and "solve_steps" in mp
    assert "est_time_s" not in rw + mp and "taxonomy_version" not in rw + mp  # derived fields are never requested


def test_generated_metadata_is_validated_and_derived_fields_are_ignored(monkeypatch):
    base = fake_llm()
    monkeypatch.setattr(llm, "generate_json", lambda p, **k: {**base(p, **k), "est_time_s": 999, "taxonomy_version": 9, "calculator": False,
                                                              "visual_kind": "bar_chart", "reading_level": 99, "tur": "math"})
    q = generator.generate(slot("rw"))
    assert (q.est_time_s, q.taxonomy_version, q.visual_kind, q.tur) == (60, tx.TAXONOMY_VERSION, "none", "eng") and q.reading_level != 99
    assert q.stem_form == "word_meaning" and q.passage_topic == "science" and q.distractor_types == ["too_extreme", "partial_truth"]
    m = generator.generate(slot("math"))
    assert m.calculator is True and m.math_topic and m.context == "pure_math" and m.solve_steps == 2
    for bad in ({"passage_topic": "cooking"}, {"passage_topic": None}, {"difficulty_score": "hard"}, {"difficulty_score": float("inf")}):
        monkeypatch.setattr(llm, "generate_json", lambda p, bad=bad, **k: {**base(p, **k), **bad})
        with pytest.raises(ValueError, match=next(iter(bad))):
            generator.generate(slot("rw"))
    for bad in ({"math_topic": "slope"}, {"context": "weather"}):
        monkeypatch.setattr(llm, "generate_json", lambda p, bad=bad, **k: {**base(p, **k), **bad})
        with pytest.raises(ValueError, match=next(iter(bad))):
            generator.generate(slot("math"))


def test_soft_metadata_never_rejects_and_score_is_clamped(monkeypatch):
    base = fake_llm()
    monkeypatch.setattr(llm, "generate_json", lambda p, **k: {**base(p, **k), "passage_genre": "x", "distractor_types": [], "tags": [], "difficulty_score": 9})
    q = generator.generate(slot("rw"))  # soft: genre -> other, distractors/tags -> None; score 9 clamped into the easy band
    assert (q.passage_genre, q.distractor_types, q.tags) == ("other", None, None) and 1 <= q.difficulty_score <= 3  # old-scale 9 is not an easy score: planner target / midpoint, not the band edge
    monkeypatch.setattr(llm, "generate_json", lambda p, **k: {k_: v for k_, v in {**base(p, **k), "solve_steps": 12}.items() if k_ != "tags"})
    m = generator.generate(slot("math"))
    assert m.solve_steps is None and m.tags is None and m.math_topic and m.context  # required fields still enforced above


def test_old_scale_score_is_mapped_not_clamped(monkeypatch):
    base = fake_llm()
    s = slot("rw")
    for sc, want in ((8, 6), (9, 6), (10, 7)):
        s.difficulty = "hard"
        monkeypatch.setattr(llm, "generate_json", lambda p, sc=sc, **k: {**base(p, **k), "difficulty_score": sc})
        assert generator.generate(s).difficulty_score == want  # legacy rank mapping 8-10 -> 6-7 (not clamped to 7)
    assert "1-7 official scale: easy 1-3, medium 4-5, hard 6-7" in generator.build_prompt(s)


def _run(tmp_path, **kw):
    kw = {"sections": ("rw",), "seed": 3, "limit": 2, "output_dir": tmp_path, "blueprints": [], "store": FakeStore(),
          "checker": OriginalityChecker(refs=[]), "workers": 1, "remediation": False, **kw}
    return session.run_session(**kw)


def test_invalid_metadata_is_fed_back_into_the_retry(monkeypatch, tmp_path):
    base, prompts = fake_llm(), []

    def f(prompt, **k):
        d = base(prompt, **k)
        if "Evaluate EACH" not in prompt:
            prompts.append(prompt)
            if "Previous attempt rejected" not in prompt:
                d["passage_topic"] = "cooking"
        return d
    monkeypatch.setattr(llm, "generate_json", f)
    r = _run(tmp_path, limit=1)
    assert r["ok"] and "Previous attempt rejected: ValueError: passage_topic 'cooking'" in prompts[1]


def _counting(base, calls, **forced):
    def f(prompt, **k):
        d = base(prompt, **k)
        if "Evaluate EACH" not in prompt and "Solve." not in prompt:
            calls.append(prompt)
            d.update(forced)
        return d
    return f


def test_target_mismatch_regenerates_once_then_keeps_valid_value(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(llm, "generate_json", _counting(fake_llm(), calls, passage_topic="science"))
    assert planner.build_plan(3, [], ("rw",), target_limit=1)[0].target_passage_topic != "science"
    r = _run(tmp_path, limit=1)
    assert r["ok"] and len(calls) == 2 and "you wrote 'science'" in calls[1] and "you wrote" not in calls[0]  # exactly one regeneration
    q = SATQuestion.model_validate(next(iter(json.loads(open(r["output"], encoding="utf-8").read()).values())))
    assert q.passage_topic == "science"  # still valid: accepted as written
    assert r["balance"]["passage_topic"] == {"science": 1}


def test_matching_targets_need_no_regeneration(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(llm, "generate_json", _counting(fake_llm(), calls))
    r = _run(tmp_path, limit=4)
    assert r["ok"] and len(calls) == 4
    stored = json.loads(open(r["output"], encoding="utf-8").read())
    plan = planner.build_plan(3, [], ("rw",), target_limit=4)
    assert {i: SATQuestion.model_validate(d).passage_topic for i, d in stored.items()} == {str(s.index): s.target_passage_topic for s in plan[:4]}


def test_run_session_reports_balance_with_report_thresholds(monkeypatch, tmp_path):
    monkeypatch.setattr(llm, "generate_json", fake_llm())
    r = _run(tmp_path, sections=("rw", "math"), limit=10)
    assert set(r["balance"]) == set(session.BALANCE_FIELDS) and sum(r["balance"]["passage_topic"].values()) == 10
    assert all(f.split()[0].rstrip(":") in session.BALANCE_FIELDS for f in r["balance_flags"])
    txt = session.format_balance(r["balance"], r["balance_flags"])
    assert "balance:" in txt and "passage_topic" in txt and "balance flags:" in txt


def test_existing_counts_reach_the_session_plan(monkeypatch, tmp_path):
    seen = []
    base = fake_llm()
    monkeypatch.setattr(llm, "generate_json", lambda p, **k: (seen.append(p) if "Evaluate EACH" not in p else None) or base(p, **k))
    prior = planner.counts_from_docs([{"section": "rw", "passage_topic": "science"}] * 40 + [{"section": "rw", "passage_topic": "history_social_studies"}] * 40)
    _run(tmp_path, limit=2, existing_counts=prior)
    assert "science)" not in seen[0] + seen[1] and "history_social_studies (" not in seen[0] + seen[1]


# ---------------------------------------------------------------- resume
def test_resume_keeps_old_items_without_new_fields(monkeypatch, tmp_path):
    monkeypatch.setattr(llm, "generate_json", fake_llm())
    r = _run(tmp_path, limit=2)
    old = json.loads(open(r["output"], encoding="utf-8").read())
    new_keys = set(tx.CLASSIFIED) | {"reading_level", "est_time_s", "taxonomy_version", "calculator", "visual_kind"}
    legacy = {i: {k: v for k, v in d.items() if k not in new_keys} for i, d in old.items()}  # pre-taxonomy session file
    open(r["output"], "w", encoding="utf-8").write(json.dumps(legacy))
    calls = []
    monkeypatch.setattr(llm, "generate_json", lambda *a, **k: calls.append(1))
    r2 = _run(tmp_path, limit=2, checker=OriginalityChecker(refs=[]))
    assert r2["ok"] and not calls and r2["sections"]["rw"]["accepted"] == 2  # old items accepted, nothing regenerated
    monkeypatch.setattr(llm, "generate_json", fake_llm())
    r3 = _run(tmp_path, limit=3, checker=OriginalityChecker(refs=[]))
    after = json.loads(open(r3["output"], encoding="utf-8").read())
    assert r3["ok"] and len(after) == 3 and after["2"]["passage_topic"] and after["0"]["passage_topic"] is None
    assert {k: after[k] for k in ("0", "1")}["0"]["stem"] == legacy["0"]["stem"]


# ---------------------------------------------------------------- baseline + CLI
def test_firestore_baseline_failure_is_a_warning_and_empty(monkeypatch, capsys):
    def boom(fields, timeout=None):
        raise RuntimeError("no credentials")
    monkeypatch.setattr(session.report_mod, "fetch_docs", boom)
    assert session.existing_counts() == {}
    assert capsys.readouterr().out.count("\n") == 1
    seen = {}
    monkeypatch.setattr(session.report_mod, "fetch_docs", lambda fields, timeout=None: seen.setdefault("f", fields) and seen.setdefault("t", timeout) and [{"section": "rw", "passage_topic": "science"}])
    assert session.existing_counts()["passage_topic"] == Counter(science=1)
    assert "stem" not in seen["f"] and "passage_topic" in seen["f"]  # projected: only the needed fields
    assert seen["t"] <= 20  # a bad network must not stall the generation start


@pytest.mark.parametrize("argv,want", [([], True), (["--balance-with-existing"], True), (["--no-balance-with-existing"], False)])
def test_cli_balance_with_existing_flag(monkeypatch, tmp_path, argv, want):
    got, reads = {}, []
    monkeypatch.setattr(cli, "run_session", lambda secs, seed, limit, **kw: got.update(kw) or {"sections": {}, "failures": [], "ok": True, "session_id": "s", "store": "x"})
    monkeypatch.setattr(cli, "existing_counts", lambda: reads.append(1) or {"context": Counter(real_life=1)})
    monkeypatch.setattr(cli, "OUTPUT_DIR", tmp_path)
    assert cli.main(["--seed", "1", *argv]) == 0
    assert bool(reads) is want and (got["existing_counts"] is not None) is want


class _Q:
    def __init__(self, **d):
        self.d = d

    def model_dump(self):
        return self.d


def _math_qs(n):
    return [_Q(section="math", context="pure_math") for _ in range(n)]


def test_balance_without_existing_is_session_only():
    counts, flags = session.balance_summary(_math_qs(41))
    assert counts["context"] == {"pure_math": 41} and any("context pure_math outside" in x and "41/41" in x for x in flags)
    assert session.balance_summary(_math_qs(41), None) == (counts, flags) == session.balance_summary(_math_qs(41), {})
    assert "this session only" not in session.format_balance(counts, flags)


def test_balance_judges_combined_distribution_with_existing():
    ex = {"context": Counter(pure_math=50, science=25, real_life=25)}
    counts, flags = session.balance_summary(_math_qs(40), ex)  # 90/140 = 64%: inside 60-80% (session-only would be 100%)
    assert counts["context"]["pure_math"] == 90 and not any("pure_math outside" in x for x in flags)
    # 9001-like: bank 38/109 pure_math + 41 new pure_math -> 79/150 (53%), judged combined
    ex = {"context": Counter(pure_math=38, science=40, real_life=31)}
    counts, flags = session.balance_summary(_math_qs(41), ex)
    assert counts["context"]["pure_math"] == 79 and any("pure_math outside" in x and "79/150" in x for x in flags)
    txt = session.format_balance(counts, flags, session.balance_summary(_math_qs(41))[0])
    assert "existing + this session" in txt and "this session only" in txt
