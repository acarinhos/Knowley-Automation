"""Option permutation vs remediation consistency: the key-letter balancer must never leave option_diagnostics pointing at the wrong letter."""
import ast
import json
import re
from pathlib import Path

import pytest

from sat_engine import consistency, llm, store
from sat_engine import remedy as R
from sat_engine.pipeline import balance, session
from sat_engine.pipeline.originality import OriginalityChecker
from sat_engine.schema import SATQuestion
from tests.sat_engine.test_pipeline import FakeStore, fake_llm
from tests.sat_engine.test_remedy import MCQ, RWQ, GRID, good, q_of

ROOT = Path(__file__).resolve().parents[2] / "sat_engine"


def math_q(letters=False):
    q = q_of(MCQ)  # key C
    data = good(q)
    if letters:
        data["option_diagnostics"]["A"]["fix"] = "Choose Option B only after checking the arithmetic once more."
    R.attach(q, R._clean(data))
    return q


def test_permute_remaps_everything_and_stays_consistent():
    q = math_q()
    assert balance._apply(q, "A")  # key C -> A, others keep order
    assert q.correct_answer == "A" and q.options["A"] == "4"
    assert [k for k, v in q.option_diagnostics.items() if v.is_correct] == ["A"]
    consistency.assert_consistent(q)
    SATQuestion.model_validate(q.model_dump())  # still schema-valid
    assert q.option_diagnostics["B"].why_tempting.startswith("Added 3")  # entry travelled with its option (old A -> B)


def test_permute_rewrites_legacy_letter_references():
    q = math_q(letters=True)
    old = q.option_diagnostics["A"].fix  # "Option B ..." refers to old B
    assert "Option B" in old
    assert balance._apply(q, "A")  # old B -> new C
    assert "Option C" in q.option_diagnostics["B"].fix  # that entry moved A -> B and its reference followed


def test_unremappable_text_leaves_question_untouched():
    q = math_q()
    q.explanation_v2.steps[0] = "Compare with the letter X then pick Q."  # no letters: fine
    before = q.model_dump()
    assert balance.permute_options(q, {"A": "B", "B": "A", "C": "C", "D": "D"})
    q2 = math_q()
    q2.explanation = "Weird B text that mentions B alone as a bare thing and B."  # bare residual letters -> refuse
    snap = q2.model_dump()
    assert not balance.permute_options(q2, {"A": "B", "B": "A", "C": "C", "D": "D"}) and q2.model_dump() == snap


def test_old_bug_reproduced_without_helper_is_caught_by_guard():
    q = math_q()
    k = q.correct_answer
    q.options = {a: q.options[o] for a, o in zip("ABCD", "BCDA")}  # naive permutation
    q.correct_answer = "A" if k != "A" else "B"  # key moved, diagnostics not
    assert consistency.problems(q)
    with pytest.raises(consistency.InconsistentQuestion):
        consistency.assert_consistent(q)
    c = {}
    assert not consistency.enforce(q, c) and c == {"dropped_inconsistent": 1}
    assert q.option_diagnostics is None and q.remediation is None and q.taxonomy_version == 2


def test_guard_rules_grid_and_letters():
    g = q_of(GRID)
    R.attach(g, R._clean(good(g)))
    assert not consistency.problems(g)
    d = g.model_dump()
    d["option_diagnostics"] = {"A": {"is_correct": True}}
    assert any("grid_in" in p for p in consistency.problems(d))
    q = math_q(letters=True)
    assert any("letter references" in p for p in consistency.problems(q))
    assert not consistency.problems(q, letters=False)  # legacy docs: only the key/diagnostic mismatch counts


@pytest.mark.parametrize("txt", ["Option B is tempting", "choice C ignores", "the (A) slip", "answer A is wrong", "both A and B", "(D)", "B) is wrong"])
def test_letter_regex_hits(txt):
    assert consistency.LETTER_REF.search(txt)


@pytest.mark.parametrize("txt", ["A tranquil word fits", "Point A to point B", "choose the best answer", "Subtract 3 first"])
def test_letter_regex_no_false_positive(txt):
    assert not consistency.LETTER_REF.search(txt)


def test_check_remediation_rejects_letters_and_prompt_has_rule():
    q = q_of(MCQ)
    data = good(q)
    assert not [p for p in R.check_remediation(q, R._clean(data)) if "letters" in p]
    data["option_diagnostics"]["A"]["fix"] = "Subtract 3 first, then pick Option B instead of this one."
    assert any("option letters" in p for p in R.check_remediation(q, R._clean(data)))
    assert "LETTER RULE" in R.build_prompt(q)


def test_build_doc_drops_inconsistent_remediation_and_counts():
    q = math_q()
    q.correct_answer = "A"  # inconsistent on purpose
    doc = store.build_doc(q, "s")
    assert doc["option_diagnostics"] is None and doc["taxonomy_version"] == 2
    assert q.option_diagnostics is not None  # input untouched (copy)
    c = store.save_questions([q], dry_run=True)
    assert c["remediation_dropped"] == 1


def test_session_remediates_after_balancing_and_output_is_consistent(monkeypatch, tmp_path):
    monkeypatch.setattr(llm, "generate_json", fake_llm())
    monkeypatch.setattr(llm, "claude_ready", lambda: False)  # host-independent
    order = []
    real_bp = balance.balance_positions
    monkeypatch.setattr(balance, "balance_positions", lambda *a, **k: (order.append("balance"), real_bp(*a, **k))[1])

    from sat_engine import remediation as rmv
    from sat_engine.schema import ExplanationV2, OptionDiag

    def rem(q, providers=None, errors=None, stats=None):
        order.append("remedy")
        sub = (rmv.RW_TECHNIQUES.get(q.skill, []) + rmv.RW_SUBSKILLS.get(q.skill, []))[0].id
        mt = rmv.MISTAKE_TYPES["rw"][0].id
        od = {k: ({"is_correct": True, "mistake_type": None, "why_tempting": "right", "gap_subskill": None, "fix": "ok"} if k == q.correct_answer else
                  {"is_correct": False, "mistake_type": mt, "why_tempting": "x" * 45, "gap_subskill": sub, "fix": "y" * 45}) for k in "ABCD"}
        return {"option_diagnostics": od, "explanation_v2": {"key_idea": "Use the text.", "steps": ["Read it.", "Test it."], "common_trap": "A trap."}}
    monkeypatch.setattr(R, "remediate", rem)

    def attach(q, data):
        q.option_diagnostics = {k: OptionDiag(**v) for k, v in data["option_diagnostics"].items()}
        q.explanation_v2 = ExplanationV2(**data["explanation_v2"])
    monkeypatch.setattr(R, "attach", attach)
    monkeypatch.setattr(R, "has_remediation", lambda q: bool(q.option_diagnostics and q.explanation_v2))
    kw = dict(seed=5, limit=4, output_dir=tmp_path, blueprints=[], store=FakeStore(), checker=OriginalityChecker(refs=[]), workers=1, sections=("rw",))
    r = session.run_session(**kw)
    assert order.index("balance") < order.index("remedy")  # remediation is the LAST content step
    docs = json.loads(Path(r["output"]).read_text(encoding="utf-8")).values()
    assert docs and all(not consistency.problems(d, letters=False) for d in docs if d["answer_type"] == "mcq")
    # resume: an item that already carries diagnostics is skipped, but is consistency-checked first
    st = json.loads(Path(r["output"]).read_text(encoding="utf-8"))
    first = sorted(st)[0]
    st[first]["explanation_v2"] = {"key_idea": "Pick Option B here.", "steps": ["Read it.", "Test it."], "common_trap": "A trap."}  # legacy letter reference
    Path(r["output"]).write_text(json.dumps(st), encoding="utf-8")
    order.clear()
    r2 = session.run_session(**{**kw, "checker": OriginalityChecker(refs=[])})
    assert r2["remediation"].get("dropped_inconsistent", 0) == 0 and r2["remediation"]["letter_refs"] >= 1 and "remedy" not in order  # reported, kept as is
    assert consistency.letter_refs(json.loads(Path(r["output"]).read_text(encoding="utf-8"))[first])


def test_only_allowed_sites_assign_options_or_key():
    """AST scan: option order may only change inside balance.permute_options; text-only edits live in clean.py/generator/schema."""
    allowed = {("pipeline/balance.py", "permute_options"), ("pipeline/balance.py", "rewrite_distractors"), ("pipeline/clean.py", "clean_question"),
               ("pipeline/generator.py", "_build")}
    found = set()
    for f in ROOT.rglob("*.py"):
        rel = f.relative_to(ROOT).as_posix()
        if rel.startswith("output/") or "__pycache__" in rel:
            continue
        tree = ast.parse(f.read_text(encoding="utf-8"))
        for fn in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
            for n in ast.walk(fn):
                tg = n.targets if isinstance(n, ast.Assign) else [n.target] if isinstance(n, (ast.AugAssign, ast.AnnAssign)) else []
                for t in tg:
                    x = t.value if isinstance(t, ast.Subscript) else t  # q.options = ... / q.options[k] = ...
                    if isinstance(x, ast.Attribute) and x.attr in ("options", "correct_answer") and not (isinstance(x.value, ast.Name) and x.value.id == "self"):
                        found.add((rel, fn.name))
    unknown = {(r, n) for r, n in found if (r, n) not in allowed and not r.startswith("schema")}
    assert not unknown, f"new code assigns .options/.correct_answer outside the allowed sites: {sorted(unknown)}"
