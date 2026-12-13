import collections

from ap_engine import llm
from ap_engine.pipeline import generator, planner, run_session, shuffle, verify

from .helpers import q
from .test_pipeline import raw

OK = {"options": {x: {"correct": x == "A"} for x in "ABCD"}}


def mk(i, **kw):
    return q(stem=f"Stem {i}?", options={"A": f"key {i}", "B": f"b{i}", "C": f"c{i}", "D": f"d{i}"}, **kw)


def test_shuffle_keeps_key_content_and_balances():
    qs = [mk(i) for i in range(40)]
    assert shuffle.shuffle_questions(qs, seed=3) == 40
    assert all(x.options[x.correct_answer] == f"key {i}" for i, x in enumerate(qs))
    assert all(sorted(x.options.values()) == sorted([f"key {i}", f"b{i}", f"c{i}", f"d{i}"]) for i, x in enumerate(qs))
    assert set(collections.Counter(x.correct_answer for x in qs).values()) == {10}
    again = [mk(i) for i in range(40)]
    shuffle.shuffle_questions(again, seed=3)
    assert [x.options for x in again] == [x.options for x in qs]  # deterministic


def test_balance_is_within_one_for_odd_sizes_and_remaps_explanation():
    qs = [mk(i, explanation="Option A is correct; Option B is wrong.") for i in range(7)]
    shuffle.shuffle_questions(qs, seed=1)
    c = collections.Counter(x.correct_answer for x in qs)
    assert max(c.values()) - min(c.get(k, 0) for k in "ABCD") <= 1
    for x in qs:
        assert f"Option {x.correct_answer} is correct" in x.explanation


def test_referential_option_not_shuffled():
    ref = q(options={"A": "red", "B": "blue", "C": "green", "D": "All of the above"}, correct_answer="D")
    ab = q(options={"A": "red", "B": "blue", "C": "A and B", "D": "none"}, correct_answer="C")
    assert not shuffle.shuffleable(ref) and not shuffle.shuffleable(ab)
    assert shuffle.shuffle_questions([ref, ab]) == 0 and ref.correct_answer == "D" and ab.options["C"] == "A and B"


def test_session_shuffles_after_verify(tmp_path, monkeypatch):
    n = {"i": 0}

    def fake(prompt, system=None, providers=None, exclude=(), **k):
        if "Evaluate EACH option" in prompt:
            return OK  # judge sees the pre-shuffle letters
        n["i"] += 1
        return raw(n["i"])
    monkeypatch.setattr(llm, "generate_json", fake)
    monkeypatch.setattr(llm, "last_used", lambda: {"provider": "groq", "model": "m"})
    r = run_session("ap_us_history", 4, seed=2, providers=["gemini"], workers=1, out_dir=tmp_path)
    assert len(r["accepted"]) == 4
    assert sorted(x.correct_answer for x in r["accepted"]) == ["A", "B", "C", "D"]
    assert all(x.options[x.correct_answer] == raw(1)["options"]["A"] or x.options[x.correct_answer] in {raw(i)["options"]["A"] for i in range(5)} for x in r["accepted"])


def test_long_key_rejected():
    assert verify.key_dominates({"A": "x" * 50, "B": "y" * 20, "C": "z" * 22, "D": "w" * 30}, "A")
    assert not verify.key_dominates({"A": "x" * 30, "B": "y" * 20, "C": "z" * 22, "D": "w" * 30}, "A")
    qq = q(options={"A": "a very long and detailed correct option text here", "B": "short b", "C": "short c", "D": "short d"})
    ok, why = verify.verify(qq, ["gemini"])
    assert not ok and "longest" in why


def test_unit_mismatch_rejected(monkeypatch):
    qq = generator.build_question(planner.plan_course("ap_us_history", 1)[0], raw(1))
    monkeypatch.setattr(llm, "generate_json", lambda *a, **k: {**OK, "unit": 9 if qq.unit != "unit_9_period_9_1980_present" else 1})
    ok, why = verify.verify(qq, ["gemini"])
    assert not ok and "unit" in why
    monkeypatch.setattr(llm, "generate_json", lambda *a, **k: OK)  # judge silent about unit -> tolerated
    assert verify.verify(qq, ["gemini"])[0]


def test_prompt_forbids_leaks():
    p = generator.build_prompt(planner.plan_course("ap_biology", 1)[0])
    assert "All of the above" in p and "similar length" in p and "strictly about unit" in p


def test_numeric_and_short_options_not_flagged():
    assert not verify.key_dominates({"A": "12", "B": "3", "C": "4", "D": "5"}, "A")
    assert not verify.key_dominates({"A": "x=12.5", "B": "x=3", "C": "x=4", "D": "x=5"}, "A")
    assert verify.key_dominates({"A": "a long and detailed correct option", "B": "short b", "C": "short c", "D": "short d"}, "A")


def test_explanation_text_not_corrupted_and_ambiguous_not_shuffled():
    for ex in ("Vitamin D is essential; Plan B was bad.", "A. Smith wrote.\nB: wrong", "Choices A and B are wrong.", "Option A and B fail.", "A, B fail."):
        x = mk(1, explanation=ex)
        before = (dict(x.options), x.explanation)
        assert not shuffle.shuffleable(x) and shuffle.shuffle_questions([x]) == 0 and (x.options, x.explanation) == before
    ok = mk(1, explanation="A canal funded towns. Option A is correct because (B) fails; Option C and Option D too.")
    assert shuffle.shuffleable(ok)
    shuffle.shuffle_questions([ok])
    assert f"Option {ok.correct_answer} is correct" in ok.explanation


def test_bare_both_neither_options_not_shuffled():
    assert not shuffle.shuffleable(q(options={"A": "red", "B": "blue", "C": "green", "D": "Both"}))
    assert not shuffle.shuffleable(q(options={"A": "red", "B": "blue", "C": "green", "D": "Neither."}))


def test_unit_gate_flag_and_values(monkeypatch):
    from ap_engine import taxonomy as tx
    from ap_engine.blueprint.model import CourseBlueprint
    assert tx.course("ap_english_literature")["unit_gate"] is False and tx.course("ap_english_language")["unit_gate"] is False
    assert "unit_gate" not in tx.course("ap_psychology")
    assert tx.unit_label(tx.course("ap_english_language")["units"][0]) == "Unit 1"
    qq = generator.build_question(planner.plan_course("ap_us_history", 1)[0], raw(1))
    for bad in ("12", "1-2", "0", "abc"):
        monkeypatch.setattr(llm, "generate_json", lambda *a, _b=bad, **k: {**OK, "unit": _b})
        assert verify.verify(qq, ["gemini"])[0], bad
    lit = generator.build_question(planner.plan_course("ap_english_literature", 1)[0], raw(1))
    monkeypatch.setattr(llm, "generate_json", lambda *a, **k: {**OK, "unit": 99 if False else (1 if not lit.unit.startswith("unit_1_") else 2)})
    assert verify.verify(lit, ["gemini"])[0]  # gate disabled
    import copy
    d = copy.deepcopy(tx.load_course("ap_psychology"))
    d["weights_note"] = ""
    import pytest
    with pytest.raises(ValueError):
        CourseBlueprint.model_validate(d)


def test_stem_question_gate():
    good = ["Which of the following best explains the result?", "A researcher records scores (table above). What can be concluded?",
            "Identify the term that describes this.", "Complete the sentence: the process of ____ occurs in the nucleus.",
            "The data show a trend. Select the best interpretation.", "Evaluate the claim", "Participants rated pain after sleep loss. Most likely explanation:"]
    bad = ["A researcher randomly assigned 40 participants to two groups and measured reaction time after sleep loss. Results are in the table.",
           "Group A scored 12 and group B scored 9 on the test."]
    assert all(verify.has_question(s) for s in good) and not any(verify.has_question(s) for s in bad)
    ok, why = verify.verify(q(stem=bad[0], options={"A": "alpha", "B": "beta", "C": "gamma", "D": "delta"}), ["gemini"])
    assert not ok and "question or directive" in why


def test_key_longest_rate_and_warning(caplog):
    from ap_engine.pipeline.session import key_longest_rate
    qs = [q(options={"A": "very long correct text", "B": "b", "C": "c", "D": "d"}) for _ in range(6)] + [q() for _ in range(6)]
    r = key_longest_rate(qs)
    assert r["n"] == 12 and r["longest"] == 6 and r["rate"] == 0.5
    assert key_longest_rate([]) is None


def test_session_reports_key_longest(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "generate_json", lambda p, **k: OK if "Evaluate EACH option" in p else raw(1))
    monkeypatch.setattr(llm, "last_used", lambda: {"provider": "groq", "model": "m"})
    r = run_session("ap_us_history", 1, providers=["gemini"], workers=1, out_dir=tmp_path)
    assert r["key_longest"]["n"] == 1
