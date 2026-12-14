"""Difficulty recalibration from real student attempts (plan first, review, then apply; same safe pattern as migrate_v2).

Input (--attempts-in PATH): a JSON list or JSONL file. Each row is either
  raw attempt : {question_id, user_id, correct: bool, time_s: number}   (only a user's FIRST attempt per question counts)
  aggregate   : {question_id, n, correct_rate | n_correct, median_time_s}
Method (per (section, answer_type) pool; Math/RW and mcq/grid_in are calibrated and reported separately):
  1. questions with n < MIN_ATTEMPTS keep their score and are listed as 'insufficient data'.
  2. correct_rate shrunk toward the prior implied by the current score (prior_p = 0.95 - 0.12*(score-1), pseudo-count PRIOR_N);
     mcq: the 25% guessing floor is removed (p' = (p-.25)/.75). difficulty = 1 - p'.
  3. POOL-RELATIVE rank-based (not absolute: the pool's set of prior scores is only redistributed, so a pool whose prior scores are all equal, or a
     one-question pool, never moves, whatever the real pass rate is): calibrated questions sorted by difficulty get the sorted prior scores of the same pool (keeps the spread), then
     new = round(w*target + (1-w)*prior), w = n/(n+K); |new-old| <= MAX_STEP (2); clamp 1-7.
Writes only difficulty_score, difficulty (band always = tx.band_for(score)) and the `calibration` map; update-only; real writes need
dry_run=False (--save) AND env KNOWLEY_GENERATION_WRITES_ENABLED. The apply step skips stale entries (doc's score != plan prior_score)."""
from __future__ import annotations

import json
import statistics
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from . import taxonomy as tx
from . import store as _store
from .config import FIRESTORE_COLLECTION, get_env, is_truthy
from .store import PLAN_VERSION, WRITES_ENV, _check_collection, _commit_updates, _write_plan, read_stream

CAL_PLAN = Path(__file__).parent / "output" / "calibrate_plan.json"
CAL_KEYS = frozenset({"difficulty_score", "difficulty", "calibration"})
MIN_ATTEMPTS, K, PRIOR_N, MAX_STEP = 30, 30, 10, 2
GUESS = {"mcq": 0.25, "grid_in": 0.0}
_FIELDS = ["difficulty", "difficulty_score", "answer_type", "section"]
_isint = lambda y: isinstance(y, int) and not isinstance(y, bool)  # noqa: E731


def load_attempts(path) -> dict:
    """-> {qid: {n, correct, median_time_s}}; raw rows deduped per (question, user), aggregates summed."""
    txt = Path(path).read_text(encoding="utf-8").strip()
    rows = json.loads(txt) if txt.startswith("[") else [json.loads(x) for x in txt.splitlines() if x.strip()]
    agg, seen, skipped = defaultdict(lambda: {"n": 0, "correct": 0.0, "times": [], "med": []}), set(), sum(not isinstance(r, dict) for r in rows)
    # first attempt = earliest timestamp when present (ts / timestamp / created_at), else file order (stable sort keeps it)
    rows = sorted((r for r in rows if isinstance(r, dict)), key=lambda r: str(r.get("ts") or r.get("timestamp") or r.get("created_at") or ""))
    for r in rows:
        try:
            q = r["question_id"]
            if "n" in r:
                n = int(r["n"])
                c = r["n_correct"] if "n_correct" in r else r["correct_rate"] * n
                if not (q and n >= 0 and 0 <= c <= n):  # also rejects NaN
                    raise ValueError
                row = ("agg", n, c, r.get("median_time_s"))
            else:
                u = r["user_id"]
                if not (q and u) or not isinstance(r["correct"], bool):
                    raise ValueError
                t = r.get("time_s")
                row = ("raw", u, r["correct"], None if t is None else float(t))
        except (KeyError, ValueError, TypeError):
            skipped += 1
            continue
        a = agg[q]
        if row[0] == "agg":
            a["n"] += row[1]
            a["correct"] += row[2]
            if row[3] is not None:
                a["med"].append((row[3], row[1]))
        elif (q, row[1]) not in seen:
            seen.add((q, row[1]))
            a["n"] += 1
            a["correct"] += row[2]
            if row[3] is not None:
                a["times"].append(row[3])
    for a in agg.values():  # shortcut: several aggregate rows use the largest-n median, not an exact pooled median
        a["median_time_s"] = statistics.median(a["times"]) if a["times"] else (max(a["med"], key=lambda t: t[1])[0] if a["med"] else None)
    load_attempts.skipped = skipped  # malformed rows dropped by the last call
    return dict(agg)


def prior_p(score: int) -> float:
    return 0.95 - 0.12 * (score - 1)


def _difficulty(n, correct, score, atype) -> float:
    g = GUESS[atype]
    pri = g + (1 - g) * prior_p(score)
    p = (correct + PRIOR_N * pri) / (n + PRIOR_N)  # Beta shrinkage toward the prior
    return 1 - min(1.0, max(0.0, (p - g) / (1 - g)))


def plan_calibration(attempts: dict, docs: dict, min_attempts: int = MIN_ATTEMPTS, k: float = K, now: str | None = None) -> dict:
    """Pure: attempts {qid: {n, correct, median_time_s}}, docs {qid: {difficulty_score, answer_type}} -> plan dict."""
    now = now or datetime.now(timezone.utc).isoformat(timespec="seconds")
    pools, insufficient, unknown = defaultdict(list), [], []
    for q, a in sorted(attempts.items()):
        d = docs.get(q)
        if not d or not _isint(d.get("difficulty_score")) or d.get("answer_type") not in GUESS or tx.band_for(d["difficulty_score"]) is None:
            unknown.append(q)
        elif a["n"] < min_attempts:
            insufficient.append(q)
        else:
            pools[(d.get("section"), d["answer_type"])].append(q)
    updates, details = {}, []
    summ = {"insufficient_data": sorted(insufficient), "unknown_or_unscored": sorted(unknown), "by_type": {}}
    for (section, atype), ids in pools.items():
        dif = {q: _difficulty(attempts[q]["n"], attempts[q]["correct"], docs[q]["difficulty_score"], atype) for q in ids}
        order = sorted(ids, key=lambda q: (dif[q], q))
        targets = sorted(docs[q]["difficulty_score"] for q in ids)  # k-th easiest gets the k-th smallest prior score
        s = {"calibrated": len(ids), "up": 0, "down": 0, "same": 0, "band_changes": 0}
        for q, tgt in zip(order, targets):
            a, old = attempts[q], docs[q]["difficulty_score"]
            w = a["n"] / (a["n"] + k)
            new = min(7, max(1, round(w * tgt + (1 - w) * old)))
            new = min(old + MAX_STEP, max(old - MAX_STEP, new))
            rate = round(a["correct"] / a["n"], 4)
            band = tx.band_for(new)
            s["up" if new > old else "down" if new < old else "same"] += 1
            s["band_changes"] += band != tx.band_for(old)
            updates[q] = {"difficulty_score": new, "difficulty": band,
                          "calibration": {"n_attempts": a["n"], "correct_rate": rate, "median_time_s": a.get("median_time_s"), "prior_score": old,
                                          "method": f"beta_shrink_rank_v1:{atype}", "calibrated_at": now}}
            details.append({"id": q, "section": section, "answer_type": atype, "old": old, "new": new, "n": a["n"], "correct_rate": rate})
        summ["by_type"]["/".join(filter(None, (section, atype)))] = s
    summ.update(to_update=len(updates), min_attempts=min_attempts, k=k)
    return {"plan_version": PLAN_VERSION, "kind": "difficulty_calibration", "created_at": now, "summary": summ, "updates": updates, "details": details}


def recalibrate_difficulty(attempts_in, plan_out=None, db=None, min_attempts: int = MIN_ATTEMPTS) -> dict:
    """Read-only (Firestore read + plan file); never writes docs."""
    _check_collection(FIRESTORE_COLLECTION)
    db = db or _store.get_db()
    attempts = load_attempts(attempts_in)
    docs = {d.id: d.to_dict() or {} for d in read_stream(db.collection(FIRESTORE_COLLECTION).select(_FIELDS))}
    plan = plan_calibration(attempts, docs, min_attempts)
    out = Path(plan_out) if plan_out else CAL_PLAN
    _write_plan(out, plan)
    return {**plan["summary"], "plan_file": str(out)}


def apply_calibration_plan(plan_in, dry_run: bool = True, db=None, progress=print) -> dict:
    """Apply a reviewed plan EXACTLY (keys restricted to CAL_KEYS, update-only, stale/inconsistent entries skipped)."""
    _check_collection(FIRESTORE_COLLECTION)
    plan = json.loads(Path(plan_in).read_text(encoding="utf-8"))
    ups, summ = (plan.get("updates"), plan.get("summary")) if isinstance(plan, dict) else (None, None)
    if not isinstance(ups, dict) or not isinstance(summ, dict) or plan.get("plan_version") != PLAN_VERSION or plan.get("kind") != "difficulty_calibration":
        raise ValueError("plan: need a difficulty_calibration plan {summary, updates} (plan_version 1)")
    if summ.get("to_update") != len(ups):
        raise ValueError(f"plan: summary count {summ.get('to_update')} != len(updates) {len(ups)}")
    bad = sorted({k for u in ups.values() for k in (u if isinstance(u, dict) else {"<not a dict>": 0}) if k not in CAL_KEYS})
    if bad:
        raise ValueError(f"plan: keys outside {sorted(CAL_KEYS)}: {bad}")
    db = db or _store.get_db()
    cur = {d.id: (d.reference, d.to_dict() or {}) for d in read_stream(db.collection(FIRESTORE_COLLECTION).select(_FIELDS))}
    todo, invalid, stale = {}, 0, 0
    missing = sorted(i for i in ups if i not in cur)
    for i, u in ups.items():
        if i not in cur:
            continue
        sc, cal = u.get("difficulty_score"), u.get("calibration")
        if not (_isint(sc) and 1 <= sc <= 7 and u.get("difficulty") == tx.band_for(sc) and set(u) == CAL_KEYS and isinstance(cal, dict)
                and _isint(cal.get("prior_score")) and abs(sc - cal["prior_score"]) <= MAX_STEP):
            invalid += 1
        elif cur[i][1].get("difficulty_score") != cal["prior_score"]:
            stale += 1  # doc changed since the plan was made
        else:
            todo[i] = u
    c = {"plan_docs": len(ups), "to_update": len(todo), "missing": len(missing), "invalid": invalid, "stale": stale, "updated": 0, "failed": 0,
         "failed_ids": [], "dry_run": True}
    if dry_run or not is_truthy(get_env(WRITES_ENV)):
        return c
    c["dry_run"] = False
    _commit_updates(db, {i: cur[i][0] for i in todo}, todo, c, progress, "calibration")
    return c
