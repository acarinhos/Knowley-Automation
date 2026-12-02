"""Taxonomy v2: official 1-7 scale, rank migration, order_in_module, field/option docs."""
import csv
import json
from collections import Counter

import pytest

from sat_engine import llm, migrate_v2 as mg, optionsdoc, store, taxonomy as tx
from sat_engine.__main__ import main
from sat_engine.pipeline import session
from sat_engine.pipeline.originality import OriginalityChecker
from tests.sat_engine.test_pipeline import FakeStore, fake_llm
from tests.sat_engine.test_taxonomy import _DB


def _docs(n_sessions=2, per=12):
    """Old (v1, 1-10) docs: per session, math module 1, mixed bands, clustered scores; plus an already-v2 doc and a doc outside any session."""
    d = {}
    for s in range(n_sessions):
        for i in range(per):
            band, sc = (("easy", 1 + i // 3 % 3), ("medium", 4 + i // 3 % 4), ("hard", 8 + i // 3 % 3))[i % 3]
            d[f"s{s}-{i:02d}"] = {"section": "math", "module": 1, "difficulty": band, "difficulty_score": sc, "taxonomy_version": 1, "session_id": f"sess{s}", "stem": "keep"}
    d["v2"] = {"section": "rw", "module": 1, "difficulty": "easy", "difficulty_score": 2, "taxonomy_version": 2, "session_id": "sess0", "order_in_module": 1}
    d["nosess"] = {"section": "rw", "module": 2, "difficulty": "hard", "difficulty_score": 9}  # no taxonomy_version, no session
    return d


def test_rank_respread_even_and_order_preserving():
    rows = {f"h{i}": ("hard", 8 + (i % 3 == 0) + (i % 3 == 1) * 2) for i in range(30)}
    rows.update({f"m{i}": ("medium", 4 + i % 4) for i in range(20)})
    rows.update({f"e{i}": ("easy", 1 + i % 3) for i in range(9)})
    new = tx.rank_respread(rows)
    for band, vals in (("hard", {6, 7}), ("medium", {4, 5}), ("easy", {1, 2, 3})):
        got = Counter(new[i] for i, (b, _) in rows.items() if b == band)
        assert set(got) == vals and max(got.values()) - min(got.values()) <= 1
        for a in rows:  # higher old score never gets a lower new score
            for b in rows:
                if rows[a][0] == rows[b][0] == band and rows[a][1] < rows[b][1]:
                    assert new[a] <= new[b]
    assert new == tx.rank_respread(dict(reversed(list(rows.items()))))  # deterministic


def test_v2_bands_and_single_doc_mapping():
    assert tx.DIFFICULTY_BANDS == {"easy": (1, 3), "medium": (4, 5), "hard": (6, 7)} and tx.TAXONOMY_VERSION == 2
    assert [tx.band_for(x) for x in range(1, 8)] == ["easy"] * 3 + ["medium"] * 2 + ["hard"] * 2 and tx.band_for(8) is None
    assert [tx.legacy_score(x, "hard") for x in (8, 9, 10)] == [6, 6, 7]


def test_assign_order_easiest_to_hardest_per_group():
    rows = {i: {"group": "g", "section": "rw", "module": 1, "difficulty": d, "difficulty_score": s}
            for i, (d, s) in enumerate([("hard", 7), ("easy", 2), ("medium", 5), ("easy", 1), ("hard", 6), ("medium", 4)])}
    rows["x"] = {"group": "g", "section": "math", "module": 1, "difficulty": "hard", "difficulty_score": 6}
    o = tx.assign_order(rows)
    assert [k for k, _ in sorted(o.items(), key=lambda kv: kv[1]) if k != "x"] == [3, 1, 5, 2, 4, 0] and o["x"] == 1


def test_migration_plan_dry_run_gate_and_keys(monkeypatch, tmp_path):
    monkeypatch.setenv(store.WRITES_ENV, "1")
    db = _DB(_docs())
    before = json.dumps(db.docs, sort_keys=True)
    r = mg.migrate_taxonomy_v2(db=db, plan_out=tmp_path / "p.json")
    assert json.dumps(db.docs, sort_keys=True) == before and not db.commits  # plan only
    assert r["total"] == 26 and r["skipped_v2"] == 1 and r["to_update"] == 25 and r["no_order"] == 1
    assert set(r["difficulty_by_band_after"]["hard"]) == {6, 7} and set(r["difficulty_by_band_before"]["hard"]) == {8, 9, 10}
    plan = json.loads((tmp_path / "p.json").read_text(encoding="utf-8"))
    assert "v2" not in plan["updates"] and all(set(u) <= mg.V2_KEYS for u in plan["updates"].values())
    assert set(plan["updates"]["nosess"]) == {"taxonomy_version", "difficulty_score"}  # no session -> no order
    assert r["order_in_module_ranges"] == {"math-m1": [1, 12]}
    # --plan-in without --save never writes, even with the env flag
    ri = mg.apply_v2_plan(tmp_path / "p.json", db=db)
    assert ri["dry_run"] and ri["to_update"] == 25 and not db.commits and json.dumps(db.docs, sort_keys=True) == before
    assert mg.apply_v2_plan(tmp_path / "p.json", dry_run=False, db=db, progress=lambda m: None)["updated"] == 25  # flag set: writes
    monkeypatch.delenv(store.WRITES_ENV)
    db2 = _DB(_docs())
    assert mg.apply_v2_plan(tmp_path / "p.json", dry_run=False, db=db2)["dry_run"] and not db2.commits  # no flag -> nothing


def test_migration_writes_only_three_keys_idempotent_and_ordered(monkeypatch, tmp_path):
    monkeypatch.setenv(store.WRITES_ENV, "1")
    docs = _docs()
    db = _DB(json.loads(json.dumps(docs)))
    mg.migrate_taxonomy_v2(db=db, plan_out=tmp_path / "p.json")
    r = mg.apply_v2_plan(tmp_path / "p.json", dry_run=False, db=db, progress=lambda m: None)
    assert r["updated"] == 25 and r["failed"] == 0 and db.commits == 1
    for k, d in db.docs.items():
        assert set(d) - set(docs[k]) <= mg.V2_KEYS and {x: v for x, v in d.items() if x not in mg.V2_KEYS} == {x: v for x, v in docs[k].items() if x not in mg.V2_KEYS}
        assert d["taxonomy_version"] == 2
        assert tx.band_for(d["difficulty_score"]) == d["difficulty"]
    assert db.docs["v2"] == docs["v2"]  # already v2: untouched
    for sid in ("sess0", "sess1"):  # sequence 1..12, easiest -> hardest
        ids = sorted((k for k, d in db.docs.items() if d.get("session_id") == sid and k != "v2"), key=lambda k: db.docs[k]["order_in_module"])
        assert [db.docs[k]["order_in_module"] for k in ids] == list(range(1, 13))
        key = [(list(tx.DIFFICULTY_BANDS).index(db.docs[k]["difficulty"]), db.docs[k]["difficulty_score"]) for k in ids]
        assert key == sorted(key)
    snap = json.dumps(db.docs, sort_keys=True)
    again = mg.migrate_taxonomy_v2(db=db, plan_out=tmp_path / "p2.json")  # idempotent: everything now v2
    assert again["to_update"] == 0 and again["skipped_v2"] == 26
    assert mg.apply_v2_plan(tmp_path / "p.json", dry_run=False, db=db, progress=lambda m: None)["updated"] == 0 and json.dumps(db.docs, sort_keys=True) == snap


def test_migration_refuses_foreign_keys_and_never_creates(monkeypatch, tmp_path):
    monkeypatch.setenv(store.WRITES_ENV, "1")
    db = _DB(_docs())

    def plan(ups, **kw):
        p = tmp_path / "x.json"
        p.write_text(json.dumps({"plan_version": 1, "kind": "taxonomy_v2_migration", "summary": {"to_update": len(ups)}, "updates": ups, **kw}), encoding="utf-8")
        return p

    for bad in ({"s0-00": {"taxonomy_version": 2, "stem": "x"}}, {"s0-00": {"difficulty": "hard"}}, {"s0-00": {"tags": ["a"]}}):
        with pytest.raises(ValueError, match="keys outside"):
            mg.apply_v2_plan(plan(bad), dry_run=False, db=db)
    with pytest.raises(ValueError):
        mg.apply_v2_plan(_nokind(tmp_path), db=db)
    r = mg.apply_v2_plan(plan({"ghost": {"taxonomy_version": 2}, "s0-00": {"difficulty_score": 7}}), dry_run=False, db=db, progress=lambda m: None)
    assert r["missing"] == 1 and r["invalid"] == {"difficulty_score": 1} and "ghost" not in db.docs  # 7 is outside the easy band: refused; never created


def _nokind(tmp_path):
    p = tmp_path / "nokind.json"
    p.write_text(json.dumps({"plan_version": 1, "summary": {"to_update": 0}, "updates": {}}), encoding="utf-8")
    return p


def test_migration_batches_and_per_doc_fallback(monkeypatch, tmp_path):
    monkeypatch.setenv(store.WRITES_ENV, "1")
    db = _DB({f"d{i:04d}": {"section": "math", "module": 1, "difficulty": "easy", "difficulty_score": 1 + i % 3, "session_id": f"s{i // 20}"} for i in range(900)})
    mg.migrate_taxonomy_v2(db=db, plan_out=tmp_path / "p.json")
    db.gone.add("d0450")
    r = mg.apply_v2_plan(tmp_path / "p.json", dry_run=False, db=db, progress=lambda m: None)
    assert r["updated"] == 899 and r["failed"] == 1 and db.commits == 2  # <=400 per batch, bad batch retried doc by doc


def test_cli_migrate_is_plan_only(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv(store.WRITES_ENV, "1")
    db = _DB(_docs())
    monkeypatch.setattr(store, "get_db", lambda: db)
    assert main(["--migrate-taxonomy-v2", "--plan-out", str(tmp_path / "p.json"), "--save"]) == 0  # --save alone (no --plan-in) still writes nothing
    assert "PLAN ONLY" in capsys.readouterr().out and not db.commits
    assert main(["--migrate-taxonomy-v2", "--plan-in", str(tmp_path / "p.json")]) == 0
    assert "DRY RUN" in capsys.readouterr().out and not db.commits
    assert main(["--migrate-taxonomy-v2", "--plan-in", str(tmp_path / "p.json"), "--save"]) == 0 and db.commits == 1


def test_session_orders_questions_within_module(monkeypatch, tmp_path):
    monkeypatch.setattr(llm, "generate_json", fake_llm())
    st = FakeStore()
    r = session.run_session(seed=3, limit=6, output_dir=tmp_path, blueprints=[], store=st, checker=OriginalityChecker(refs=[]))
    qs = list(json.loads(open(r["output"], encoding="utf-8").read()).values())
    assert qs and all(q["order_in_module"] for q in qs) and set(r["order_in_module"]) == {"rw-m1", "rw-m2", "math-m1", "math-m2"}
    for sec in ("rw", "math"):
        for m in (1, 2):
            g = sorted((q for q in qs if q["section"] == sec and q["module"] == m), key=lambda q: q["order_in_module"])
            assert [q["order_in_module"] for q in g] == list(range(1, len(g) + 1))
            k = [(list(tx.DIFFICULTY_BANDS).index(q["difficulty"]), q["difficulty_score"] or 0) for q in g]
            assert k == sorted(k)
    from sat_engine.schema import SATQuestion
    assert store.build_doc(SATQuestion.model_validate(qs[0]), "s")["order_in_module"] == qs[0]["order_in_module"]


def test_field_docs_official_column_and_options_doc(tmp_path):
    assert all(v["official"] in ("official", "official-scale", "ours") for v in tx.FIELD_DOCS.values())
    off = lambda k: tx.FIELD_DOCS[k]["official"]  # noqa: E731
    assert off("difficulty_score") == "official-scale" and off("order_in_module") == "official" and off("difficulty") == "official"
    assert all(off(k) == "ours" for k in ("math_topic", "stem_form", "distractor_types", "tags", "solve_steps", "context", "reading_level", "est_time_s", "visual_kind"))
    tx.fields_doc_files(tmp_path)
    rows = list(csv.reader((tmp_path / "SAT_DATA_FIELDS.csv").open(encoding="utf-8-sig")))
    assert rows[0][4] == "official" and len(rows) == len(tx.FIELD_DOCS) + 1 and all(r[4] for r in rows[1:])
    optionsdoc.options_doc_files(tmp_path)
    got = {(r[0], r[1]) for r in csv.reader((tmp_path / "SAT_CATEGORY_OPTIONS.csv").open(encoding="utf-8-sig"))}
    want = ({("passage_topic", x) for x in tx.PASSAGE_TOPICS} | {("passage_genre", x) for x in tx.PASSAGE_GENRES} | {("stem_form", x) for x in tx.STEM_FORMS}
            | {("distractor_types", x) for x in tx.DISTRACTOR_TYPES} | {("context", x) for x in tx.CONTEXTS} | {("visual_kind", x) for x in tx.VISUAL_KINDS}
            | {("difficulty", x) for x in tx.DIFFICULTY_BANDS} | {("difficulty_score", str(n)) for n in range(1, 8)}
            | {("solve_steps", str(n)) for n in range(tx.SOLVE_STEPS_RANGE[0], tx.SOLVE_STEPS_RANGE[1] + 1)}
            | {("math_topic", t) for ts in tx.MATH_TOPICS.values() for t in ts})
    from sat_engine.schema import TAXONOMY
    want |= {("domain", d) for s in TAXONOMY.values() for d in s} | {("skill", k) for s in TAXONOMY.values() for ks in s.values() for k in ks}
    assert want <= got
    new = {"math_subskill", "rw_technique", "rw_subskill", "mistake_type", "reading_suggestion"}  # remediation vocab: English meaning only
    assert all(r[4] and (r[5] or r[0] in new) for r in csv.reader((tmp_path / "SAT_CATEGORY_OPTIONS.csv").open(encoding="utf-8-sig")))  # EN (+ TR) meaning everywhere


def test_bad_score_docs_stay_v1_and_are_listed(tmp_path):
    d = _docs(1, 6)
    d["s0-00"]["difficulty_score"] = 9  # easy doc with a medium/hard old score: invalid for its band
    r = mg.migrate_taxonomy_v2(db=_DB(d), plan_out=tmp_path / "p.json")
    plan = json.loads((tmp_path / "p.json").read_text(encoding="utf-8"))
    assert "s0-00" not in plan["updates"] and r["bad_score"] == 1 and r["bad_score_ids"] == ["s0-00"]
    assert plan["summary"]["bad_score_ids"] == ["s0-00"] and "s0-01" in plan["updates"]


def test_save_warns_when_resumed_or_limited(monkeypatch, capsys):
    import sat_engine.__main__ as m

    rep = {"sections": {}, "failures": [], "ok": True, "session_id": "s", "store": {}, "resumed": False}
    monkeypatch.setattr(m, "run_session", lambda *a, **k: dict(rep))
    argv = ["--save", "--no-balance-with-existing"]
    main(argv)
    assert "order_in_module numbering" not in capsys.readouterr().out
    main(argv + ["--limit", "3"])
    assert "order_in_module numbering is final only after the whole session is saved in one run" in capsys.readouterr().out
    monkeypatch.setattr(m, "run_session", lambda *a, **k: {**rep, "resumed": True})
    main(argv)
    assert "WARNING: order_in_module" in capsys.readouterr().out
