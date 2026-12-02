import re

import pytest
from pydantic import ValidationError

from sat_engine import optionsdoc, store
from sat_engine import remediation as rm
from sat_engine import taxonomy as tx
from sat_engine.schema import TAXONOMY, SATQuestion

OPTS = {"A": "a", "B": "b", "C": "c", "D": "d"}


def rw(**kw):
    base = dict(id="1", section="rw", module=1, difficulty="easy", domain="Craft and Structure", skill="Words in Context", stem="Which word fits best?",
                passage="The sea was calm. The sailors rested.", answer_type="mcq", options=OPTS, correct_answer="B", explanation="e", passage_topic="literature")
    return SATQuestion(**{**base, **kw})


def mt(**kw):
    base = dict(id="2", section="math", module=1, difficulty="hard", domain="Algebra", skill="Linear functions", math_topic="slope", stem="What is the slope?",
                answer_type="grid_in", correct_answer="3", explanation="e")
    return SATQuestion(**{**base, **kw})


def diag(correct, mist, sub):
    return {k: ({"is_correct": True, "mistake_type": None, "why_tempting": "right", "gap_subskill": None, "fix": "keep"} if k == correct else
                {"is_correct": False, "mistake_type": mist, "why_tempting": "looks fine", "gap_subskill": sub, "fix": "reread"}) for k in "ABCD"}


def wrong(**kw):
    return {"is_correct": False, "mistake_type": "too_extreme", "why_tempting": "x", "gap_subskill": "use_surrounding_clues", "fix": "y", **kw}


D = diag("B", "too_extreme", "use_surrounding_clues")
REM = {"headline": "Practise context clues", "study_topics": ["Words in Context"], "techniques": ["use_surrounding_clues", "read slowly"],
       "practice_tip": "Predict first.", "reading_suggestions": {"areas": ["poetry"], "example_authors_works": ["Langston Hughes (poems)"]}}
GOOD_RW = dict(gap_subskills=["use_surrounding_clues"], option_diagnostics=diag("B", "word_connotation_confusion", "match_connotation_and_tone"),
               explanation_v2={"key_idea": "Use the clue.", "steps": ["Read", "Test"], "common_trap": "Wrong tone."}, remediation=REM)
CWA = {"value": "-3", "mistake_type": "sign_error", "why": "swapped points", "gap_subskill": "compute_slope_from_two_points"}
MREM = {"headline": "Slope from points", "study_topics": ["Linear functions"], "techniques": [], "practice_tip": "Label points.", "reading_suggestions": None}
GOOD_MATH = dict(gap_subskills=["compute_slope_from_two_points"], explanation_v2={"key_idea": "rise/run", "steps": ["a", "b"], "common_trap": "order"},
                 common_wrong_answers=[CWA], remediation=MREM)
EXPL = {"key_idea": "k", "steps": ["a", "b"], "common_trap": "t"}


def test_vocab_integrity():
    assert set(rm.MATH_SUBSKILLS) == set(tx.MATH_TOPICS)
    for s, ts in tx.MATH_TOPICS.items():
        assert set(rm.MATH_SUBSKILLS[s]) == set(ts)
        assert all(3 <= len(v) <= 5 for v in rm.MATH_SUBSKILLS[s].values())
    skills = [s for ds in TAXONOMY["rw"].values() for s in ds]
    assert set(rm.RW_TECHNIQUES) == set(skills) and all(3 <= len(v) <= 6 for v in rm.RW_TECHNIQUES.values())
    assert set(rm.RW_SUBSKILLS) == {"Boundaries", "Form, Structure, and Sense"}
    groups = [v for ts in rm.MATH_SUBSKILLS.values() for v in ts.values()] + list(rm.RW_TECHNIQUES.values()) + list(rm.RW_SUBSKILLS.values())
    ids = [v.id for vs in groups for v in vs]
    assert len(ids) == len(set(ids)) and all(rm.ID_RE.fullmatch(i) for i in ids)
    assert all(v.name and v.desc for vs in groups + list(rm.MISTAKE_TYPES.values()) for v in vs)
    assert {v.id for v in rm.MISTAKE_TYPES["math"]} >= {"arithmetic_slip", "sign_error", "guessed"} and len(rm.MISTAKE_TYPES["rw"]) == 12
    assert set(rm.READING_SUGGESTIONS) == set(tx.PASSAGE_TOPICS) and all(set(v) == {"areas", "example_authors_works", "techniques"} for v in rm.READING_SUGGESTIONS.values())
    assert not re.search(r"https?://|www\.", repr(rm.READING_SUGGESTIONS))


def test_descriptions_nonempty_and_unique():
    groups = [v for ts in rm.MATH_SUBSKILLS.values() for v in ts.values()] + list(rm.RW_TECHNIQUES.values()) + list(rm.RW_SUBSKILLS.values())
    ds = [v.desc.strip().lower() for vs in groups for v in vs]
    assert all(len(d) > 12 for d in ds) and len(ds) == len(set(ds))
    for vs in rm.MISTAKE_TYPES.values():
        assert len({v.desc for v in vs}) == len(vs)
    d = {v.id: v.desc for vs in groups for v in vs}
    assert "second differences" in d["recognize_quadratic_pattern"] and "constant" in d["recognize_quadratic_pattern"]
    assert "share a denominator" in d["add_rational_expressions_with_common_denominator"] and "numerators" in d["add_rational_expressions_with_common_denominator"]


def test_spec_json_examples_validate():
    import json
    from pathlib import Path
    from sat_engine import remedy
    txt = (Path(remedy.__file__).parent / "docs" / "SAT_REMEDIATION_SPEC.md").read_text(encoding="utf-8")
    ex = [json.loads(b) for b in re.findall(r"```json\n(.*?)\n```", txt, re.S)]
    assert len(ex) == 2 and "areas[<=4]" in txt and "example_authors_works[<=6]" in txt and "may differ from `gap_subskills`" in txt
    base = {"module": 1, "difficulty": "easy", "explanation": "e", "stem": "s"}
    drop = lambda e: {k: v for k, v in e.items() if k != "taxonomy_version"}  # noqa: E731
    g = SATQuestion.model_validate({**base, "id": "g", "domain": "Algebra", **drop(ex[0])})
    r = SATQuestion.model_validate({**base, "id": "r", "domain": "Craft and Structure", "passage": "p " * 20, "options": {"A": "furious", "B": "tranquil", "C": "bustling", "D": "ancient"}, **drop(ex[1])})
    assert g.common_wrong_answers and r.option_diagnostics["B"].is_correct
    from sat_engine import remedy as R2
    assert not R2._language_problems(ex) and R2.check_remediation(g, {k: ex[0][k] for k in R2._KEYS if k in ex[0]}) == []


def test_good_data_accepted_and_version_bumped():
    q, m = rw(**GOOD_RW), mt(**GOOD_MATH)
    assert q.taxonomy_version == 3 and m.taxonomy_version == 3
    assert rw().taxonomy_version == 2 and mt().taxonomy_version == 2
    d = store.build_doc(q, "s")
    assert set(tx.REMEDIATION_FIELDS) <= set(d) and d["option_diagnostics"]["A"]["mistake_type"] == "word_connotation_confusion"
    assert SATQuestion.model_validate(d).taxonomy_version == 3


def test_old_docs_still_load():
    old = {k: v for k, v in rw().model_dump().items() if k not in tx.REMEDIATION_FIELDS}
    assert SATQuestion.model_validate(old).option_diagnostics is None
    v1 = {**old, "taxonomy_version": 1, "difficulty": "hard", "difficulty_score": 10}
    assert SATQuestion.model_validate(v1).taxonomy_version == 2
    assert SATQuestion.model_validate({**v1, **GOOD_RW}).taxonomy_version == 3
    assert SATQuestion.model_validate({**old, "taxonomy_version": 2}).taxonomy_version == 2


@pytest.mark.parametrize("make,extra", [
    (rw, {"gap_subskills": ["nope"]}), (rw, {"gap_subskills": ["compute_slope_from_two_points"]}), (rw, {"gap_subskills": []}),
    (rw, {"gap_subskills": ["use_surrounding_clues", "use_surrounding_clues"]}),
    (mt, {"gap_subskills": ["use_surrounding_clues"]}), (mt, {"gap_subskills": ["slope_sign_and_steepness", "find_y_intercept_from_equation"]}),
    (rw, {"option_diagnostics": diag("A", "too_extreme", "use_surrounding_clues")}),  # is_correct != correct_answer
    (rw, {"option_diagnostics": diag("B", "sign_error", "use_surrounding_clues")}),  # math mistake type in rw
    (rw, {"option_diagnostics": diag("B", "too_extreme", "unknown_sub")}),
    (rw, {"option_diagnostics": {k: v for k, v in D.items() if k != "D"}}),
    (rw, {"option_diagnostics": {**D, "A": {"is_correct": True, "mistake_type": None, "why_tempting": "x", "gap_subskill": None, "fix": "y"}}}),  # two correct
    (rw, {"option_diagnostics": {**D, "B": {"is_correct": True, "mistake_type": "too_extreme", "why_tempting": "x", "gap_subskill": None, "fix": "y"}}}),
    (rw, {"option_diagnostics": {**D, "A": wrong(why_tempting="x" * 221)}}), (rw, {"option_diagnostics": {**D, "A": wrong(why_tempting=" ")}}),
    (rw, {"option_diagnostics": {**D, "A": wrong(fix="y" * 221)}}),
    (mt, {"option_diagnostics": diag("B", "sign_error", "slope_sign_and_steepness")}),  # grid_in
    (mt, {"common_wrong_answers": [{**CWA, "value": "3"}]}),  # equals the key
    (mt, {"common_wrong_answers": [{**CWA, "value": "x"}]}), (mt, {"common_wrong_answers": [{**CWA, "gap_subskill": "nope"}]}),
    (mt, {"common_wrong_answers": [{**CWA, "value": str(i)} for i in range(4)]}),
    (rw, {"common_wrong_answers": [{**CWA, "mistake_type": "too_extreme", "gap_subskill": "use_surrounding_clues"}]}),  # mcq
    (rw, {"remediation": {**REM, "headline": "h" * 121}}), (rw, {"remediation": {**REM, "practice_tip": ""}}), (rw, {"remediation": {**REM, "practice_tip": "p" * 251}}),
    (rw, {"remediation": {**REM, "study_topics": []}}), (rw, {"remediation": {**REM, "techniques": ["a b"] * 5}}),
    (rw, {"remediation": {**REM, "techniques": ["not_a_real_id"]}}),
    (rw, {"remediation": {**REM, "reading_suggestions": {"areas": ["poetry"], "example_authors_works": ["Somebody Else"]}}}),
    (rw, {"passage_topic": "science", "remediation": REM}),  # poetry belongs to literature, not science
    (mt, {"remediation": {**MREM, "reading_suggestions": {"areas": [], "example_authors_works": []}}}),
    (rw, {"explanation_v2": {**EXPL, "steps": ["only one"]}}), (rw, {"explanation_v2": {**EXPL, "key_idea": "k" * 201}}),
    (rw, {"explanation_v2": {**EXPL, "steps": ["a"] * 7}}), (rw, {"explanation_v2": {**EXPL, "x": 1}}), (rw, {"explanation_v2": {**EXPL, "common_trap": ""}}),
])
def test_validators_reject(make, extra):
    with pytest.raises(ValidationError):
        make(**extra)


def test_field_docs_and_options_doc_cover_vocab():
    assert set(tx.REMEDIATION_FIELDS) <= set(tx.FIELD_DOCS) and set(tx.REMEDIATION_FIELDS) <= set(tx.NEW_FIELDS)
    assert all(tx.FIELD_DOCS[k]["who"] == "remediator" and tx.FIELD_DOCS[k]["official"] == "ours" and "backfill" in tx.FIELD_DOCS[k]["purpose"] for k in tx.REMEDIATION_FIELDS)
    got = {(r[0], r[1]) for r in optionsdoc.rows()}
    assert {("mistake_type", v.id) for vs in rm.MISTAKE_TYPES.values() for v in vs} <= got
    assert {("rw_technique", v.id) for vs in rm.RW_TECHNIQUES.values() for v in vs} <= got
    assert {("math_subskill", v.id) for d in rm.MATH_SUBSKILLS.values() for vs in d.values() for v in vs} <= got
    assert ("reading_suggestion", "Jane Austen (Pride and Prejudice)") in got
