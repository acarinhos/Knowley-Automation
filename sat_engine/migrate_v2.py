"""taxonomy v1 -> v2 migration (1-10 -> official 1-7 difficulty_score, order_in_module).
This is the ONLY place allowed to overwrite difficulty_score / taxonomy_version on existing docs; update keys are restricted to V2_KEYS."""
from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from . import taxonomy as tx
from .config import FIRESTORE_COLLECTION, get_env, is_truthy
from .schema import TUR
from .store import PLAN_VERSION, WRITES_ENV, _check_collection, _commit_updates, _write_plan, read_stream
from . import store as _store

V2_PLAN = Path(__file__).parent / "output" / "migrate_v2_plan.json"
V2_KEYS = frozenset({"difficulty_score", "taxonomy_version", "order_in_module"})
_FIELDS = ["section", "module", "difficulty", "difficulty_score", "taxonomy_version", "session_id"]
_isint = lambda y: isinstance(y, int) and not isinstance(y, bool)  # noqa: E731
_done = lambda v: _isint(v.get("taxonomy_version")) and v["taxonomy_version"] >= 2  # noqa: E731


def _dist(rows) -> dict:
    rows = list(rows)
    return {b: dict(sorted(Counter(s for bb, s in rows if bb == b).items())) for b in tx.DIFFICULTY_BANDS}


def migrate_taxonomy_v2(db=None, plan_out=None) -> dict:
    """Read-only: plan the update for every doc with taxonomy_version < 2 (missing counts as old); v2 docs are skipped (idempotent).
    Scores: rank mapping per band over ALL docs together (tx.rank_respread); order_in_module per (session_id, section, module)."""
    _check_collection(FIRESTORE_COLLECTION)
    db = db or _store.get_db()
    docs = {}
    c = {"total": 0, "skipped_v2": 0, "skipped_other": 0, "no_score": 0, "bad_score": 0, "no_order": 0}
    for d in read_stream(db.collection(FIRESTORE_COLLECTION).select(_FIELDS)):
        v = d.to_dict() or {}
        c["total"] += 1
        if _done(v):
            c["skipped_v2"] += 1
        elif v.get("section") not in TUR or v.get("module") not in (1, 2) or v.get("difficulty") not in tx.DIFFICULTY_BANDS:
            c["skipped_other"] += 1
        else:
            docs[d.id] = v
    scored, bad = {}, []
    for i, v in docs.items():
        sc, (lo, hi) = v.get("difficulty_score"), tx.DIFFICULTY_BANDS_V1[v["difficulty"]]
        if sc is None:
            c["no_score"] += 1
        elif not _isint(sc) or not lo <= sc <= hi:
            c["bad_score"] += 1  # not a valid old score for its band: stays v1 (no taxonomy_version=2) so it is re-planned and reported
            bad.append(i)
        else:
            scored[i] = (v["difficulty"], sc)
    for i in bad:
        del docs[i]
    c["bad_score_ids"] = sorted(bad)
    new = tx.rank_respread(scored)
    order = tx.assign_order({i: {"group": v["session_id"], "section": v["section"], "module": v["module"], "difficulty": v["difficulty"],
                                 "difficulty_score": new.get(i)} for i, v in docs.items() if v.get("session_id")})
    plan = {}
    for i in sorted(docs):
        u = {"taxonomy_version": tx.TAXONOMY_VERSION}
        if i in new:
            u["difficulty_score"] = new[i]
        if i in order:
            u["order_in_module"] = order[i]
        else:
            c["no_order"] += 1
        plan[i] = u
    ranges: dict = {}
    for i, n in order.items():
        r = ranges.setdefault(f"{docs[i]['section']}-m{docs[i]['module']}", [n, n])
        r[0], r[1] = min(r[0], n), max(r[1], n)
    out = Path(plan_out) if plan_out else V2_PLAN
    c.update(to_update=len(plan), order_in_module_ranges=ranges, plan_file=str(out),
             difficulty_by_band_before=_dist((b, s) for b, s in scored.values()), difficulty_by_band_after=_dist((b, new[i]) for i, (b, _) in scored.items()))
    _write_plan(out, {"plan_version": PLAN_VERSION, "kind": "taxonomy_v2_migration", "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                      "summary": {k: v for k, v in c.items() if k != "plan_file"}, "updates": plan})
    return c


def _valid(k: str, x, v: dict) -> bool:
    if k == "taxonomy_version":
        return x == tx.TAXONOMY_VERSION
    if k == "order_in_module":
        return _isint(x) and tx.ORDER_RANGE[0] <= x <= tx.ORDER_RANGE[1]
    band = tx.DIFFICULTY_BANDS.get(v.get("difficulty"))
    return _isint(x) and band is not None and band[0] <= x <= band[1]  # difficulty_score: 1-7 scale, inside the doc's band


def apply_v2_plan(plan_in, dry_run: bool = True, db=None, progress=print) -> dict:
    """Apply a reviewed plan EXACTLY. Update keys must be a subset of V2_KEYS (anything else refuses the whole plan); update-only (never
    creates/deletes); docs already at taxonomy_version >= 2 or gone from Firestore are skipped. Real writes need dry_run=False AND the env flag."""
    _check_collection(FIRESTORE_COLLECTION)
    plan = json.loads(Path(plan_in).read_text(encoding="utf-8"))
    ups, summ = (plan.get("updates"), plan.get("summary")) if isinstance(plan, dict) else (None, None)
    if not isinstance(ups, dict) or not isinstance(summ, dict) or plan.get("plan_version") != PLAN_VERSION or plan.get("kind") != "taxonomy_v2_migration":
        raise ValueError("plan: need a taxonomy_v2_migration plan {summary, updates} (plan_version 1)")
    if summ.get("to_update") != len(ups):
        raise ValueError(f"plan: summary count {summ.get('to_update')} != len(updates) {len(ups)}")
    bad = sorted({k for u in ups.values() for k in (u if isinstance(u, dict) else {"<not a dict>": 0}) if k not in V2_KEYS})
    if bad:
        raise ValueError(f"plan: keys outside {sorted(V2_KEYS)}: {bad}")
    db = db or _store.get_db()
    cur = {d.id: (d.reference, d.to_dict() or {}) for d in read_stream(db.collection(FIRESTORE_COLLECTION).select(_FIELDS))}
    todo, keys, invalid, already = {}, Counter(), Counter(), 0
    missing = sorted(i for i in ups if i not in cur)
    for i, u in ups.items():
        if i not in cur:
            continue
        v = cur[i][1]
        if _done(v):
            already += 1
            continue
        upd = {}
        for k, x in u.items():
            if _valid(k, x, v):
                upd[k] = x
            else:
                invalid[k] += 1
        if upd:
            todo[i] = upd
            keys.update(upd.keys())
    c = {"plan_docs": len(ups), "to_update": len(todo), "keys": dict(keys), "missing": len(missing), "already_v2": already, "invalid": dict(invalid),
         "updated": 0, "failed": 0, "failed_ids": [], "dry_run": True}
    if dry_run or not is_truthy(get_env(WRITES_ENV)):
        return c
    c["dry_run"] = False
    _commit_updates(db, {i: cur[i][0] for i in todo}, todo, c, progress)
    return c
