import collections

import pytest

from ap_engine import llm, store, taxonomy as tx
from ap_engine.pipeline import generator, planner, run_session, verify


@pytest.mark.parametrize("slug", tx.COURSE_SLUGS)
def test_plan(slug):
    s = planner.plan_course(slug, 40, seed=1)
    assert len(s) == 40 and [x.index for x in s] == list(range(1, 41)) and s == planner.plan_course(slug, 40, seed=1)
    assert set(x.stimulus_type for x in s) <= set(tx.course(slug)["stimulus_mix"])
    assert all(x.skill in tx.unit_skills(slug, x.unit) and tx.band_for(x.difficulty_score) == x.difficulty for x in s)
    order = [tx.DIFFICULTIES.index(x.difficulty) for x in s]
    assert order == sorted(order)  # easiest -> hardest
    calc, pol = sum(x.calculator_allowed for x in s), tx.course(slug)["calculator"]["policy"]
    assert (calc == 0) if pol == "never" else (calc == 40) if pol == "always" else 0 < calc < 40


def test_plan_follows_weights():
    c = collections.Counter(x.unit for x in planner.plan_course("ap_calculus_ab", 100))
    assert all(c[u["id"]] == u["weight"] for u in tx.course("ap_calculus_ab")["units"])  # 100 slots == blueprint weights


def test_prompt_demands_originality():
    p = generator.build_prompt(planner.plan_course("ap_biology", 3)[0])
    assert "original" in p.lower() and "NEVER copy" in generator.SYSTEM and "College Board" in generator.SYSTEM


BANK = [  # fully distinct scenarios so the similarity gate lets them all through
    ("Canal tolls on the Erie waterway funded upstate towns.", "Which factor funded upstate towns?", ["Canal tolls", "Pirate gold", "Papal grants", "Lunar tides"]),
    ("Whaling captains from Nantucket sold lamp oil across the Atlantic.", "What product did captains sell abroad?", ["Lamp oil", "Silk", "Granite", "Tobacco"]),
    ("Iroquois delegates exchanged wampum belts to confirm treaty promises.", "Why were belts exchanged?", ["To confirm promises", "To pay taxes", "To mark graves", "To bait fish"]),
    ("Boston merchants refused imported tea after Parliament raised duties.", "Which action protested duties?", ["Refusing tea", "Burning forests", "Printing maps", "Hiring sailors"]),
    ("Georgia planters expanded cotton acreage once ginning became mechanical.", "What encouraged acreage growth?", ["Mechanical ginning", "Cheaper steel", "Falling rainfall", "Railroad strikes"]),
]


def raw(n):
    t, stem, o = BANK[n % len(BANK)]
    return {"stimulus": t, "stem": stem, "options": dict(zip("ABCD", o)), "correct_answer": "A", "explanation": "Option A is right.", "distractor_types": ["partial_truth"],
            "tags": ["Trade Routes"]}


def test_session_mocked_llm_and_dry_run(tmp_path, monkeypatch):
    calls = {"n": 0}

    def fake(prompt, system=None, providers=None, exclude=(), **k):
        if "Evaluate EACH option" in prompt:
            return {"options": {x: {"correct": x == "A"} for x in "ABCD"}}
        calls["n"] += 1
        return raw(calls["n"])
    monkeypatch.setattr(llm, "generate_json", fake)
    monkeypatch.setattr(llm, "last_used", lambda: {"provider": "groq", "model": "m"})
    r = run_session("ap_us_history", 4, seed=2, providers=["gemini"], workers=1, out_dir=tmp_path)
    assert len(r["accepted"]) == 4 and not r["rejected"], r["rejected"]
    assert r["saved"]["dry_run"] and r["saved"]["written"] == 0
    assert r["saved"]["collection"] == "ap_questions"
    assert all(x.exam == "AP" and x.meta.provider == "groq" and x.tags == ["trade_routes"] and x.meta.originality_score is not None for x in r["accepted"])
    assert (tmp_path / f"{r['session_id']}.json").is_file()


def test_session_rejects_near_duplicate(tmp_path, monkeypatch):
    def fake(prompt, system=None, providers=None, exclude=(), **k):
        return {"options": {x: {"correct": x == "A"} for x in "ABCD"}} if "Evaluate EACH option" in prompt else raw(1)  # always the same question
    monkeypatch.setattr(llm, "generate_json", fake)
    monkeypatch.setattr(llm, "last_used", lambda: {"provider": "groq", "model": "m"})
    r = run_session("ap_us_history", 2, providers=["gemini"], workers=1, out_dir=tmp_path)
    assert len(r["accepted"]) == 1 and len(r["rejected"]) == 1


def test_verify_rejects_wrong_key(monkeypatch):
    q = generator.build_question(planner.plan_course("ap_us_history", 1)[0], raw(1))
    monkeypatch.setattr(llm, "generate_json", lambda *a, **k: {"options": {x: {"correct": x == "C"} for x in "ABCD"}})
    assert verify.verify(q, ["gemini"]) == (False, "solver disagrees with key")
    monkeypatch.setattr(llm, "generate_json", lambda *a, **k: {"options": {x: {"correct": True} for x in "ABCD"}})
    assert verify.verify(q, ["gemini"])[1] == "not exactly one correct option"


@pytest.mark.expects_block
def test_real_http_blocked_by_safety_net():
    import requests
    with pytest.raises(RuntimeError):
        requests.get("https://example.com")
