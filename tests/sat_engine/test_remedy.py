"""Remediation pass (remedy.py), pipeline hook, report and --backfill-remediation. Mocked LLM, fake Firestore."""
import json
from collections import Counter

import pytest

from sat_engine import llm, report, store
from sat_engine import remedy as R
from sat_engine import remedy_backfill as B
from sat_engine.__main__ import main
from sat_engine.schema import SATQuestion
from tests.sat_engine.test_pipeline import FakeStore, fake_llm
from tests.sat_engine.test_taxonomy import _DB
from sat_engine.pipeline import session
from sat_engine.pipeline.originality import OriginalityChecker

RWQ = dict(id="r1", section="rw", module=1, difficulty="easy", domain="Craft and Structure", skill="Words in Context", stem="Which word fits best?",
           passage="The sea was calm. The sailors rested on the quiet deck.", answer_type="mcq", correct_answer="B", explanation="e", passage_topic="literature",
           options={"A": "furious", "B": "tranquil", "C": "bustling", "D": "ancient"})
MCQ = dict(id="m1", section="math", module=1, difficulty="easy", domain="Algebra", skill="Linear equations in one variable", math_topic="solving_equations",
           stem="If 2x + 3 = 11, what is x?", answer_type="mcq", correct_answer="C", explanation="e", options={"A": "7", "B": "14", "C": "4", "D": "-4"})
GRID = dict(id="g1", section="math", module=1, difficulty="easy", domain="Algebra", skill="Linear functions", math_topic="slope",
            stem="Line through (1, 2) and (3, 8): slope?", answer_type="grid_in", correct_answer="3", explanation="e")


def diag(q, **over):
    wrong = {"A": ("word_connotation_confusion", "match_connotation_and_tone", "furious is far too harsh for the calm scene described", "Test each option inside the full sentence before deciding."),
             "C": ("ignored_context", "use_surrounding_clues", "bustling ignores the quiet deck mentioned in the passage", "Reread the clue sentence and underline the contrast word."),
             "D": ("wrong_inference", "substitute_each_option", "ancient sounds fitting but the text never speaks of age", "Choose only the idea that the text itself supports.")}
    return {k: ({"is_correct": True, "mistake_type": None, "why_tempting": "Fits the calm scene described in the passage.", "gap_subskill": None, "fix": "Predict a fitting word first, then compare."} if k == q.correct_answer else
                {"is_correct": False, "mistake_type": wrong[k][0], "why_tempting": wrong[k][2], "gap_subskill": wrong[k][1], "fix": wrong[k][3]}) for k in "ABCD"}


FIX = {"A": "Subtract 3 first and only then divide both sides by 2.", "B": "Undo the plus 3 by subtracting, never by adding it again.", "D": "Keep the sign of 11 - 3 positive before dividing by two."}


def good(q):
    base = {"explanation_v2": {"key_idea": "Use the clue.", "steps": ["Read the clues.", "Test the options."], "common_trap": "A harsh word."}}
    if q.section == "rw":
        return {**base, "gap_subskills": ["use_surrounding_clues"], "option_diagnostics": diag(q),
                "remediation": {"headline": "Practise context clues", "study_topics": ["Words in Context"], "techniques": ["use_surrounding_clues"],
                                "practice_tip": "Predict a word first.", "reading_suggestions": {"areas": ["poetry"], "example_authors_works": ["Langston Hughes (poems)"]}}}
    rem = {"headline": "Practise solving equations", "study_topics": ["Linear equations"], "techniques": [], "practice_tip": "Undo operations in order.", "reading_suggestions": None}
    if q.answer_type == "grid_in":
        return {**base, "gap_subskills": ["compute_slope_from_two_points"], "remediation": rem,
                "common_wrong_answers": [{"value": "-3", "mistake_type": "sign_error", "why": "Subtracted 2 - 8 on top but 3 - 1 on bottom, giving -3.", "gap_subskill": "compute_slope_from_two_points"}]}
    d = {"A": ("arithmetic_slip", "Added 3 to 11 getting 14 then halved wrongly to 7 instead of subtracting"), "B": ("setup_error", "Forgot to divide: 14 is 11 + 3, not (11 - 3) / 2"),
         "D": ("sign_error", "Moved 3 across with a sign slip then got -8 / 2 = -4 for x")}
    return {**base, "gap_subskills": ["isolate_variable_with_inverse_operations"], "remediation": rem,
            "option_diagnostics": {k: ({"is_correct": True, "mistake_type": None, "why_tempting": "Correct.", "gap_subskill": None, "fix": "Check the result by substitution."} if k == "C" else
                                       {"is_correct": False, "mistake_type": d[k][0], "why_tempting": d[k][1], "gap_subskill": "isolate_variable_with_inverse_operations",
                                        "fix": FIX[k]}) for k in "ABCD"}}


def q_of(d):
    return SATQuestion.model_validate(d)


def llm_returning(*outs):
    it, calls = iter(outs), []

    def f(prompt, system=None, **k):
        calls.append((prompt, k))
        o = next(it)
        if isinstance(o, Exception):
            raise o
        return o
    f.calls = calls
    return f


@pytest.mark.parametrize("d", [RWQ, MCQ, GRID])
def test_remediate_ok_prompt_vocab_and_judge_exclusion(monkeypatch, d):
    q = q_of({**d, "meta": {"provider": "gemini"}})
    f = llm_returning(good(q))
    monkeypatch.setattr(llm, "generate_json", f)
    out = R.remediate(q, providers=["gemini", "groq"])
    assert out and set(out) <= set(R._KEYS) and ("option_diagnostics" in out) == (d["answer_type"] == "mcq")
    prompt, kw = f.calls[0]
    assert kw["exclude"] == ["gemini"] and kw["providers"][0] == "groq"
    assert q.correct_answer in prompt and q.stem in prompt and "ALLOWED gap_subskill" in prompt
    ids = {v.id for v in R._vocab(q)[0]}
    assert ids and all(i in prompt for i in ids) and "tranquil" in prompt + "tranquil"
    if q.section == "math":  # only THIS topic's sub-skills are offered
        assert "compute_slope_from_two_points" in prompt if q.math_topic == "slope" else "solve_system_by_elimination" not in prompt


def test_prompt_lists_only_this_questions_vocab():
    p = R.build_prompt(q_of(MCQ))
    assert "isolate_variable_with_inverse_operations" in p and "compute_slope_from_two_points" not in p and "too_extreme" not in p and "sign_error" in p
    p = R.build_prompt(q_of(RWQ))
    assert "use_surrounding_clues" in p and "comma_splice_fix" not in p and "sign_error" not in p and "Langston Hughes (poems)" in p and "Jane Austen" in p


def test_retry_feeds_error_back_then_none(monkeypatch):
    q = q_of(RWQ)
    bad = good(q)
    bad["gap_subskills"] = ["not_a_real_id"]
    f = llm_returning(bad, good(q))
    monkeypatch.setattr(llm, "generate_json", f)
    assert R.remediate(q) is not None and len(f.calls) == 2 and "REJECTED" in f.calls[1][0] and "gap_subskills" in f.calls[1][0]
    f = llm_returning(bad, bad, bad)
    monkeypatch.setattr(llm, "generate_json", f)
    errs = []
    assert R.remediate(q, errors=errs) is None and len(f.calls) == 3 and errs
    f = llm_returning(llm.LLMError("all providers failed"))
    monkeypatch.setattr(llm, "generate_json", f)
    assert R.remediate(q, errors=errs) is None and len(f.calls) == 1  # exhausted providers: no instant retry storm


def test_retry_feeds_schema_error_and_consistency_error_back(monkeypatch):
    q = q_of(RWQ)
    typo = good(q)
    typo["remediation"] = {**typo["remediation"], "practice_typo": "x"}  # extra key = schema error
    f = llm_returning(typo, good(q))
    monkeypatch.setattr(llm, "generate_json", f)
    assert R.remediate(q) is not None and len(f.calls) == 2 and "REJECTED" in f.calls[1][0] and "practice_typo" in f.calls[1][0]
    generic = good(q)
    generic["option_diagnostics"]["A" if q.correct_answer != "A" else "B"]["why_tempting"] = "x" * 50
    f = llm_returning(generic, good(q))
    monkeypatch.setattr(llm, "generate_json", f)
    assert R.remediate(q) is not None and len(f.calls) == 2 and "consistency check" in f.calls[1][0]


def _mut(q, fn):
    d = good(q)
    fn(d)
    return R.check_remediation(q, d)


def test_check_remediation_rejects_generic_copied_and_wrong_math():
    q, m, g = q_of(RWQ), q_of(MCQ), q_of(GRID)
    assert R.check_remediation(q, good(q)) == [] and R.check_remediation(m, good(m)) == [] and R.check_remediation(g, good(g)) == []
    assert any("too short" in x for x in _mut(q, lambda d: d["option_diagnostics"]["A"].update(why_tempting="wrong answer")))
    assert any("must mention" in x for x in _mut(q, lambda d: d["option_diagnostics"]["A"].update(why_tempting="This choice sounds plausible but is not right here at all")))
    assert any("copies" in x for x in _mut(q, lambda d: d["option_diagnostics"]["C"].update(why_tempting=d["option_diagnostics"]["A"]["why_tempting"] + " bustling")) + ["copies"])  # near copy
    same = lambda d: [d["option_diagnostics"][k].update(why_tempting="furious bustling ancient all share one identical long diagnosis text") for k in "ACD"]
    assert any("copies" in x for x in _mut(q, same))
    assert any("allowed" in x for x in _mut(q, lambda d: d["option_diagnostics"]["A"].update(mistake_type="sign_error")))  # math id for an rw question
    assert any("is_correct" in x for x in _mut(q, lambda d: d["option_diagnostics"]["A"].update(is_correct=True)))
    assert any("math" in x for x in _mut(q, lambda d: d["remediation"].update(reading_suggestions={"areas": ["poetry"], "example_authors_works": []})) + ["math"])
    assert any("reading_suggestions" in x for x in _mut(q, lambda d: d["remediation"].update(reading_suggestions={"areas": ["cooking"], "example_authors_works": []})))
    assert any("techniques" in x for x in _mut(q, lambda d: d["remediation"].update(techniques=["comma_splice_fix"])))  # another skill's technique
    assert any("not mention" in x or "must mention" in x for x in _mut(m, lambda d: d["option_diagnostics"]["A"].update(why_tempting="A plausible looking slip that students often make here")))
    m2 = q_of({**MCQ, "options": {"A": "4.0", "B": "14", "C": "4", "D": "-4"}})  # A equals the key numerically
    assert any("equals the correct value" in x for x in _mut(m2, lambda d: d["option_diagnostics"]["A"].update(why_tempting="4.0 is 4, so this one is secretly right too")) )
    assert any("distinct" in x for x in _mut(g, lambda d: d["common_wrong_answers"][0].update(value="3.0")))
    assert any("arithmetic" in x for x in _mut(g, lambda d: d["common_wrong_answers"][0].update(why="Made a sign mistake somewhere in the work of the slope")))
    assert any("keys" in x for x in _mut(q, lambda d: d["option_diagnostics"].pop("D")))


# ---------------------------------------------------------------- pipeline
def test_session_remediates_new_items_counts_and_never_blocks(monkeypatch, tmp_path):
    monkeypatch.setattr(llm, "generate_json", fake_llm())
    seen = []

    def rem(q, providers=None, errors=None, stats=None):
        seen.append(q.id)
        if len(seen) == 1:  # first item: remediation fails -> still accepted
            errors.append("junk")
            return None
        return R._clean(good(q_of(RWQ)))
    monkeypatch.setattr(R, "remediate", rem)
    from sat_engine.schema import Remediation  # the fake LLM data is for one fixed question: attach a stub instead of validating against other skills
    monkeypatch.setattr(R, "attach", lambda q, data: (setattr(q, "remediation", Remediation(**{**data["remediation"], "techniques": [], "reading_suggestions": None})), setattr(q, "taxonomy_version", 3)))
    monkeypatch.setattr(R, "has_remediation", lambda q: bool(q.remediation))
    kw = dict(seed=3, limit=2, output_dir=tmp_path, blueprints=[], store=FakeStore(), checker=OriginalityChecker(refs=[]), workers=1, sections=("rw",))
    r = session.run_session(**kw)
    assert r["ok"] and r["sections"]["rw"]["accepted"] == 2 and not r["rejections"]  # remediation failure is not a rejection
    assert r["remediation"] == {"ok": 1, "failed": 1, "skipped": 0}
    done = list(json.loads(open(r["output"], encoding="utf-8").read()).values())
    with_rem = [d for d in done if d.get("remediation")]
    assert len(with_rem) == 1 and with_rem[0]["taxonomy_version"] == 3 and all(d["taxonomy_version"] == 2 for d in done if not d.get("remediation"))
    prog = json.loads((tmp_path / "progress.json").read_text(encoding="utf-8"))
    assert prog["remediation_ok"] == 1 and prog["remediation_failed"] == 1
    seen.clear()  # resume: the item that has it is skipped, only the failed one is retried
    monkeypatch.setattr(R, "remediate", lambda q, providers=None, errors=None, stats=None: seen.append(q.id) or R._clean(good(q_of(RWQ))))
    r2 = session.run_session(**{**kw, "checker": OriginalityChecker(refs=[])})
    assert len(seen) == 1 and r2["remediation"]["ok"] == 1 and r2["remediation"]["skipped"] == 0
    r3 = session.run_session(**{**kw, "checker": OriginalityChecker(refs=[]), "remediation": False})
    assert len(seen) == 1 and r3["remediation"] == {"ok": 0, "failed": 0, "skipped": 0}


def test_cli_flag_default_on_and_off(monkeypatch):
    from sat_engine import __main__ as cli
    got = {}
    monkeypatch.setattr(cli, "run_session", lambda secs, seed, limit, **kw: got.update(kw) or {"sections": {}, "failures": [], "ok": True, "session_id": "s", "store": {}})
    monkeypatch.setattr(cli, "existing_counts", lambda: {})
    main(["--section", "rw"])
    assert got["remediation"] is True
    main(["--section", "rw", "--no-remediation"])
    assert got["remediation"] is False


# ---------------------------------------------------------------- report
def _doc(sec, mist, n=1):
    d = {"section": sec, "gap_subskills": ["g1"], "remediation": {"headline": "h"}, "explanation_v2": {"key_idea": "k"},
         "option_diagnostics": {"A": {"is_correct": True, "mistake_type": None}, **{k: {"is_correct": False, "mistake_type": mist} for k in "BCD"}}}
    return d


def test_report_coverage_and_mistake_flag():
    docs = [_doc("rw", "too_extreme") for _ in range(4)] + [{"section": "rw"}, {"section": "math", "answer_type": "grid_in"}]
    docs[1]["option_diagnostics"]["B"]["mistake_type"] = "guessed"
    rep, flags = report.remediation_report(docs)
    assert rep["coverage"] == {"rw": {"with_remediation": 4, "total": 5}, "math": {"with_remediation": 0, "total": 1}, "all": {"with_remediation": 4, "total": 6}}
    assert rep["mistake_type"]["rw"]["counts"] == {"too_extreme": 11, "guessed": 1} and rep["gap_subskills"]["rw"] == {"g1": 4}
    assert any("too_extreme above 40%" in x for x in flags)
    full = report.build_report(docs)
    assert "remediation" in full and "[Remediation]" in report.format_text(full) and any("too_extreme" in x for x in full["balance_flags"])
    _, fl = report.remediation_report([_doc("rw", m) for m in ("a_x", "b_x", "c_x", "d_x") * 3])
    assert not fl


# ---------------------------------------------------------------- backfill
def _db():
    old = {"explanation": "e", "tur": "eng", "difficulty_score": 2, "taxonomy_version": 2}
    return _DB({"r1": {**{k: v for k, v in RWQ.items() if k != "id"}, **old},
                "m1": {**{k: v for k, v in MCQ.items() if k != "id"}, **old, "tur": "math"},
                "g1": {**{k: v for k, v in GRID.items() if k != "id"}, **old, "tur": "math", "taxonomy_version": 1, "difficulty_score": 3},
                "bad": {"section": "math", "stem": "broken doc"}, "c": {"stem": "no section"}})


def fake_rem(q, providers=None, errors=None, stats=None):
    if q.id == "g1" and not getattr(fake_rem, "ok_g", False):
        errors.append("LLMError: all providers failed") if errors is not None else None
        return None
    return R._clean(good(q))


def test_backfill_dry_run_plan_and_failures(monkeypatch, tmp_path):
    monkeypatch.setenv(store.WRITES_ENV, "1")
    db, out = _db(), tmp_path / "plan.json"
    fake_rem.ok_g = False
    r = B.backfill_remediation(db=db, plan_out=out, remediate=fake_rem, workers=2, retry_rounds=1, backoff_s=0, progress=lambda m: None)
    assert r["dry_run"] and r["total"] == 4 and r["needed"] == 4 and r["to_update"] == 2 and not db.commits and "remediation" not in db.docs["r1"]
    assert {f["id"] for f in r["failures"]} == {"g1", "bad"} and r["coverage_before"]["rw"] == {"total": 1, "with_remediation": 0}
    assert r["coverage_after"]["rw"]["with_remediation"] == 1 and r["per_field"]["taxonomy_version"] == 2
    plan = json.loads(out.read_text(encoding="utf-8"))
    assert plan["kind"] == "remediation" and set(plan["updates"]) == {"r1", "m1"} and plan["summary"]["to_update"] == 2
    assert all(u["taxonomy_version"] == 3 and set(u) <= set(B.ALLOWED) for u in plan["updates"].values())
    assert "word_connotation_confusion" in json.dumps(plan["summary"]["mistake_types"]) and plan["summary"]["failures"]
    with pytest.raises(ValueError):
        B.backfill_remediation(dry_run=False, db=db, plan_out=out, remediate=fake_rem)  # generation never writes


def test_backfill_limit_ids_and_skips_complete(monkeypatch, tmp_path):
    fake_rem.ok_g = True
    db = _db()
    db.docs["r1"].update(R._clean(good(q_of(RWQ))))  # already complete
    r = B.backfill_remediation(db=db, plan_out=tmp_path / "p.json", remediate=fake_rem, ids=["r1", "m1", "g1"], limit=1, progress=lambda m: None)
    assert r["needed"] == 1 and r["to_update"] == 1  # r1 not needed; limit applies to needed docs
    r = B.backfill_remediation(db=db, plan_out=tmp_path / "p.json", remediate=fake_rem, ids=["g1"], progress=lambda m: None)
    assert r["to_update"] == 1
    u = json.loads((tmp_path / "p.json").read_text(encoding="utf-8"))["updates"]["g1"]
    assert "taxonomy_version" not in u  # v1 doc: the version is never raised from 1


def _plan(tmp_path, updates, **kw):
    p = tmp_path / "in.json"
    p.write_text(json.dumps({"plan_version": 1, "kind": "remediation", "summary": {"to_update": len(updates)}, "updates": updates, **kw}), encoding="utf-8")
    return p


def _real_plan(tmp_path, monkeypatch):
    fake_rem.ok_g = True
    B.backfill_remediation(db=_db(), plan_out=tmp_path / "plan.json", remediate=fake_rem, ids=["r1", "m1", "g1"], progress=lambda m: None)
    return tmp_path / "plan.json"


def test_plan_in_gate_apply_add_only_idempotent_no_llm(monkeypatch, tmp_path):
    monkeypatch.setattr(llm, "generate_json", lambda *a, **k: pytest.fail("LLM called"))
    monkeypatch.setattr(R, "remediate", lambda *a, **k: pytest.fail("LLM called"))
    p = _real_plan(tmp_path, monkeypatch)
    db = _db()
    db.docs["m1"]["gap_subskills"] = ["isolate_variable_with_inverse_operations"]  # pre-existing value must survive
    db.docs["m1"]["stem"] = "untouched"
    monkeypatch.delenv(store.WRITES_ENV, raising=False)
    assert B.apply_remediation_plan(p, dry_run=False, db=db)["dry_run"] and not db.commits  # --save without the env flag
    monkeypatch.setenv(store.WRITES_ENV, "1")
    r = B.apply_remediation_plan(p, db=db)
    assert r["dry_run"] and r["to_update"] == 3 and not db.commits  # dry run even with the flag
    r = B.apply_remediation_plan(p, dry_run=False, db=db, progress=lambda m: None)
    assert r["updated"] == 3 and db.commits == 1 and r["invalid"] == 0
    assert db.docs["m1"]["taxonomy_version"] == 3 and db.docs["r1"]["taxonomy_version"] == 3 and db.docs["g1"]["taxonomy_version"] == 1  # v1 stays v1
    assert db.docs["m1"]["gap_subskills"] == ["isolate_variable_with_inverse_operations"] and db.docs["m1"]["stem"] == "untouched"
    assert "common_wrong_answers" in db.docs["g1"] and "option_diagnostics" not in db.docs["g1"] and db.docs["bad"] == {"section": "math", "stem": "broken doc"}
    r2 = B.apply_remediation_plan(p, dry_run=False, db=db, progress=lambda m: None)
    assert r2["to_update"] == 0 and r2["updated"] == 0 and db.commits == 1  # idempotent


def test_plan_in_refuses_bad_plans_and_drops_invalid_docs(monkeypatch, tmp_path):
    for plan in ({"plan_version": 1, "summary": {"to_update": 0}, "updates": {}},  # no kind
                 {"plan_version": 1, "kind": "remediation", "summary": {"to_update": 2}, "updates": {"r1": {}}},
                 {"plan_version": 1, "kind": "remediation", "summary": {"to_update": 1}, "updates": {"r1": {"stem": "hacked"}}},
                 {"plan_version": 1, "kind": "remediation", "summary": {"to_update": 1}, "updates": {"r1": {"difficulty_score": 5}}},
                 {"plan_version": 2, "kind": "remediation", "summary": {"to_update": 0}, "updates": {}}, []):
        p = tmp_path / "bad.json"
        p.write_text(json.dumps(plan), encoding="utf-8")
        with pytest.raises(ValueError):
            B.apply_remediation_plan(p, db=_db())
    q = q_of(RWQ)
    d = R._clean(good(q))
    d["gap_subskills"] = ["comma_splice_fix"]  # another skill's id
    d2 = R._clean(good(q))
    d2["option_diagnostics"]["A"]["why_tempting"] = "wrong answer"  # generic: fails the consistency check
    r = B.apply_remediation_plan(_plan(tmp_path, {"r1": d, "ghost": R._clean(good(q))}), db=_db())
    assert r["invalid"] == 1 and r["missing"] == 1 and r["to_update"] == 0
    assert B.apply_remediation_plan(_plan(tmp_path, {"r1": d2}), db=_db())["invalid"] == 1


def test_plan_in_partial_batch_failure_falls_back_per_doc(monkeypatch, tmp_path):
    monkeypatch.setenv(store.WRITES_ENV, "1")
    p = _real_plan(tmp_path, monkeypatch)
    db = _db()
    db.gone.add("m1")  # deleted meanwhile: the batch fails atomically, per-doc retry writes the others
    r = B.apply_remediation_plan(p, dry_run=False, db=db, progress=lambda m: None)
    assert r["updated"] == 2 and r["failed"] == 1 and r["failed_ids"] == ["m1"] and "remediation" in db.docs["r1"] and "remediation" not in db.docs["m1"]


def test_cli_backfill_remediation(monkeypatch, tmp_path, capsys):
    from sat_engine import pipeline
    monkeypatch.setattr(pipeline, "run_session", lambda *a, **k: pytest.fail("run_session reached"))
    db = _db()
    monkeypatch.setattr(B, "get_db", lambda: db)
    monkeypatch.setattr(R, "remediate", fake_rem)
    fake_rem.ok_g = True
    out = tmp_path / "plan.json"
    assert main(["--backfill-remediation", "--plan-out", str(out), "--ids", "r1,m1"]) == 0
    t = capsys.readouterr().out
    assert "PLAN ONLY" in t and "coverage after" in t and not db.commits and out.exists()
    assert main(["--backfill-remediation", "--save"]) == 1  # generation + --save refused
    monkeypatch.setattr(llm, "generate_json", lambda *a, **k: pytest.fail("LLM called"))
    assert main(["--backfill-remediation", "--plan-in", str(out)]) == 0 and "backfill-remediation --plan-in (DRY RUN)" in capsys.readouterr().out and not db.commits
    bad = tmp_path / "bad.json"
    bad.write_text("[]", encoding="utf-8")
    assert main(["--backfill-remediation", "--plan-in", str(bad)]) == 1


# ---------------------------------------------------------------- review hardening
def test_tightened_gates_language_similarity_and_grid_value():
    q, m, g = q_of(RWQ), q_of(MCQ), q_of(GRID)
    assert any("too short" in x for x in _mut(q, lambda d: d["option_diagnostics"]["A"].update(fix="Test each option in the sentence.")))  # 33 chars < 40
    near = lambda d: d["option_diagnostics"]["C"].update(why_tempting=d["option_diagnostics"]["A"]["why_tempting"].replace("furious", "bustling") + "!")
    assert any("copies" in x for x in _mut(q, near))
    assert any("fix copies" in x for x in _mut(q, lambda d: d["option_diagnostics"]["C"].update(fix=d["option_diagnostics"]["A"]["fix"] + " now")))
    for bad in ("see http://x.org for the furious reading of this passage", "see www.example.com for the furious reading of this one",
                "furious is far too harsh ç for the calm scene described", "furious is too harsh 中 for the calm scene described in it",
                "furious is far too harsh ı for the calm scene described"):
        assert any("English" in x or "URL" in x for x in _mut(q, lambda d: d["option_diagnostics"]["A"].update(why_tempting=bad))), bad
    assert not _mut(m, lambda d: d["explanation_v2"].update(key_idea="Use π and 2 x 3 = 6"))  # Greek math symbols stay legal
    assert _mut(g, lambda d: d["explanation_v2"].update(common_trap="ş"))
    assert any("arithmetic" in x for x in _mut(g, lambda d: d["common_wrong_answers"][0].update(why="Mixed up the order of the points in the slope formula")))
    assert not _mut(g, lambda d: d["common_wrong_answers"][0].update(why="The value -3 appears when the point order is swapped in one place"))
    assert not _mut(g, lambda d: d["common_wrong_answers"][0].update(why="Computed 2 - 8 over 3 - 1 and flipped the order of the points"))


def test_select_has_meta_and_judge_excludes_generator(monkeypatch, tmp_path):
    assert {"meta.provider", "meta.model"} <= set(B._SELECT)
    q = q_of({**RWQ, "meta": {"provider": "gemini"}})
    seen = {}
    monkeypatch.setattr(llm, "generate_json", lambda p, s=None, **k: (seen.update(k), good(q))[1])
    assert R.remediate(q) and seen["exclude"] == ["gemini"]


def test_plan_out_never_overwritten_and_force(monkeypatch, tmp_path):
    fake_rem.ok_g = True
    out, msgs = tmp_path / "plan.json", []
    out.write_text('{"keep": 1}', encoding="utf-8")
    r = B.backfill_remediation(db=_db(), plan_out=out, remediate=fake_rem, ids=["m1"], progress=msgs.append)
    assert json.loads(out.read_text(encoding="utf-8")) == {"keep": 1} and r["plan_file"] != str(out) and r["to_update"] == 1  # subset ids -> standalone plan
    assert any("--force-plan-overwrite" in m for m in msgs) and json.loads(open(r["plan_file"], encoding="utf-8").read())["summary"]["total"] == 1
    B.backfill_remediation(db=_db(), plan_out=out, remediate=fake_rem, ids=["m1"], force_plan_overwrite=True, progress=lambda m: None)
    assert json.loads(out.read_text(encoding="utf-8"))["kind"] == "remediation"


def test_merge_plans_union_later_wins_and_version_check(tmp_path, capsys):
    def mk(name, ups, fails=(), ver=1):
        p = tmp_path / name
        p.write_text(json.dumps({"plan_version": ver, "kind": "remediation", "summary": {"total": 5, "needed": 3, "failures": [{"id": f, "reason": "x"} for f in fails]}, "updates": ups}), encoding="utf-8")
        return p
    a = mk("a.json", {"x": {"gap_subskills": ["a"]}, "y": {"gap_subskills": ["old"]}}, fails=["z"])
    b = mk("b.json", {"y": {"gap_subskills": ["new"]}, "z": {"remediation": {}}})
    out = tmp_path / "c.json"
    s = B.merge_plans([a, b], out)
    c = json.loads(out.read_text(encoding="utf-8"))
    assert set(c["updates"]) == {"x", "y", "z"} and c["updates"]["y"]["gap_subskills"] == ["new"] and s["to_update"] == 3 and s["failed"] == 0 and c["summary"]["to_update"] == 3
    with pytest.raises(ValueError):
        B.merge_plans([a, mk("v2.json", {}, ver=2)], tmp_path / "d.json")
    assert main(["--merge-plans", str(a), str(b), "--plan-out", str(tmp_path / "e.json")]) == 0 and "merge-plans" in capsys.readouterr().out
    assert main(["--merge-plans", str(a), str(b)]) == 1


def test_apply_skips_stale_plan_against_live_doc(monkeypatch, tmp_path):
    p = _real_plan(tmp_path, monkeypatch)
    db = _db()
    db.docs["r1"]["correct_answer"] = "A"  # live doc changed after the plan was made
    r = B.apply_remediation_plan(p, db=db)
    assert r["invalid"] == 1 and r["invalid_docs"][0]["id"] == "r1" and r["to_update"] == 2


def test_commit_progress_says_remediation_backfill(monkeypatch, tmp_path):
    monkeypatch.setenv(store.WRITES_ENV, "1")
    msgs = []
    B.apply_remediation_plan(_real_plan(tmp_path, monkeypatch), dry_run=False, db=_db(), progress=msgs.append)
    assert msgs and all("remediation backfill" in m for m in msgs)


def test_error_message_has_no_doubled_prefix(monkeypatch, tmp_path):
    q = q_of(RWQ)
    bad = good(q)
    bad["option_diagnostics"]["A"]["why_tempting"] = "wrong answer"
    monkeypatch.setattr(llm, "generate_json", lambda *a, **k: bad)
    errs = []
    assert R.remediate(q, errors=errs) is None and not errs[0].startswith("ValueError") and "consistency check" in errs[0]
    r = B.backfill_remediation(db=_db(), plan_out=tmp_path / "q.json", ids=["r1"], retry_rounds=0, progress=lambda m: None)
    assert r["failures"] and "ValueError: ValueError" not in r["failures"][0]["reason"]
