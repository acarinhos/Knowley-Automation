"""`--backfill-remediation`: add ONLY the five remediation keys (+ taxonomy_version 2 -> 3 once complete) to existing docs.
Generation mode is read-only (select, LLM, plan file); `apply_remediation_plan` applies a reviewed plan with NO LLM. Add-only, update-only, collection locked."""
from __future__ import annotations

import json
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from pydantic import ValidationError

from . import remedy
from . import consistency
from . import taxonomy as tx
from .config import FIRESTORE_COLLECTION, get_env, is_truthy
from .schema import TUR, SATQuestion
from .store import WRITES_ENV, _check_collection, _commit_updates, _write_plan, get_db, read_stream

PLAN_FILE = Path(__file__).parent / "output" / "remediation_plan.json"
PLAN_VERSION, KIND = 1, "remediation"
KEYS = tx.REMEDIATION_FIELDS
ALLOWED = (*KEYS, "taxonomy_version")
_SELECT = ["section", "tur", "module", "difficulty", "domain", "skill", "passage", "stem", "options", "answer_type", "correct_answer", "explanation", "visual.spec",
           "passage_topic", "stem_form", "math_topic", "difficulty_score", "taxonomy_version", "meta.provider", "meta.model", *KEYS]  # meta.*: verify.exclusions() keeps judge != generator


def _required(v: dict) -> tuple[str, ...]:
    return ("gap_subskills", "remediation", "explanation_v2", "option_diagnostics" if v.get("answer_type") == "mcq" else "common_wrong_answers")


def missing_keys(v: dict) -> list[str]:
    return [k for k in _required(v) if v.get(k) is None]


def _question(i: str, v: dict) -> SATQuestion:
    return SATQuestion.model_validate({**v, "id": i})


def _version_update(v: dict, merged: dict) -> dict:
    """taxonomy_version 3 only for a v2 doc whose five required keys are all present after the update."""
    return {"taxonomy_version": tx.REMEDIATION_VERSION} if v.get("taxonomy_version") == tx.TAXONOMY_VERSION and all(merged.get(k) is not None for k in _required(v)) else {}


def _coverage(rows: dict) -> dict:
    out = {}
    for sec in TUR:
        r = [v for v in rows.values() if v.get("section") == sec]
        out[sec] = {"total": len(r), "with_remediation": sum(1 for v in r if not missing_keys(v))}
    return out


def _dists(plan: dict, rows: dict) -> dict:
    mt = Counter()
    for i, u in plan.items():
        sec = rows[i].get("section")
        d = u.get("option_diagnostics") or {}
        mt.update(f"{sec}:{x['mistake_type']}" for x in d.values() if not x["is_correct"])
        mt.update(f"{sec}:{x['mistake_type']}" for x in u.get("common_wrong_answers") or [])
    gs = Counter(g for u in plan.values() for g in u.get("gap_subskills") or [])
    return {"mistake_types": dict(mt.most_common()), "gap_subskills": dict(gs.most_common())}


def _obj(plan: dict, rows: dict, failures: list, c: dict) -> dict:
    after = {i: {**v, **plan.get(i, {})} for i, v in rows.items()}
    return {"plan_version": PLAN_VERSION, "kind": KIND, "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "summary": {"total": c["total"], "needed": c["needed"], "to_update": len(plan), "failed": len(failures),
                        "per_field": dict(Counter(k for u in plan.values() for k in u)),
                        "coverage_before": _coverage(rows), "coverage_after": _coverage(after),
                        "check_failed": c["check_failed"], "failures": failures, **_dists(plan, rows)}, "updates": plan}


def backfill_remediation(dry_run: bool = True, db=None, limit: Optional[int] = None, ids: Optional[list] = None, plan_out=None, providers=None,
                         remediate=None, force_plan_overwrite: bool = False, workers: int = 6, retry_rounds: int = 2, backoff_s: float = 60, progress=print) -> dict:
    """Read-only on Firestore. One remediation LLM call per doc missing any of the five keys; writes only the plan file.
    Docs failing validation/consistency are listed under `failures` (not planned). LLM-exhaustion failures are retried `retry_rounds` times after `backoff_s`."""
    _check_collection(FIRESTORE_COLLECTION)
    if not dry_run:
        raise ValueError("backfill-remediation never writes while generating: review the plan, then use --plan-in PLAN --save")
    db = db or get_db()
    rows = {}
    for d in read_stream(db.collection(FIRESTORE_COLLECTION).select(_SELECT)):
        v = d.to_dict() or {}
        if v.get("section") in TUR and (not ids or d.id in ids):
            rows[d.id] = v
    todo = [i for i in sorted(rows) if missing_keys(rows[i])][:limit]
    remediate = remediate or remedy.remediate
    plan, failures, lock = {}, {}, threading.Lock()
    c = {"total": len(rows), "needed": len(todo), "check_failed": 0}
    out = Path(plan_out) if plan_out else PLAN_FILE
    if out.exists() and not force_plan_overwrite:  # never clobber a reviewed plan
        out = out.with_name(f"{out.stem}.{datetime.now().strftime('%Y%m%d_%H%M%S')}{out.suffix}")
        progress(f"remediation backfill: plan file exists, writing {out} instead (use --force-plan-overwrite to replace)")

    def one(i):
        v, errs, st = rows[i], [], {}
        try:
            q = _question(i, v)
            data = remediate(q, providers, errors=errs, stats=st)
            if data is None:
                raise ValueError(errs[0] if errs else "remediation failed")
            upd = {k: x for k, x in data.items() if k in KEYS and v.get(k) is None}  # add-only: existing values stay
            merged = {**v, **upd}
            upd.update(_version_update(v, merged))
            res = (i, upd, None)
        except (ValidationError, ValueError, KeyError, TypeError) as e:
            res = (i, None, f"{type(e).__name__}: {str(e)[:300]}")
        with lock:
            c["check_failed"] += st.get("check_failed", 0)
            if res[1] is not None:
                plan[i] = res[1]
                failures.pop(i, None)
            else:
                failures[i] = res[2]
            n = len(plan) + len(failures)
            if n % 20 == 0:
                progress(f"remediation backfill: {len(plan)} ok, {len(failures)} failed of {len(todo)}")
                _write_plan(out, _obj(dict(plan), rows, [{"id": k, "reason": r} for k, r in failures.items()], c))

    pending = todo
    for rnd in range(retry_rounds + 1):
        with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            list(ex.map(one, pending))
        pending = [i for i in pending if i in failures and "LLMError" in failures[i]]
        if not pending or rnd == retry_rounds:
            break
        progress(f"remediation backfill: {len(pending)} docs hit exhausted providers; waiting {backoff_s:.0f}s (round {rnd + 1}/{retry_rounds})")
        time.sleep(backoff_s)
    plan = dict(sorted(plan.items()))
    fl = [{"id": k, "reason": r} for k, r in sorted(failures.items())]
    obj = _obj(plan, rows, fl, c)
    _write_plan(out, obj)
    return {"dry_run": True, "plan_file": str(out), "updated": 0, **{k: obj["summary"][k] for k in ("total", "needed", "to_update", "failed", "per_field", "coverage_before",
                                                                                                    "coverage_after", "check_failed", "mistake_types", "gap_subskills")}, "failures": fl}


def merge_plans(paths, plan_out) -> dict:
    """Union of the updates of several plans (later file wins per doc id); summary recomputed (counts, per_field, failures dropped for merged ids)."""
    objs = [json.loads(Path(p).read_text(encoding="utf-8")) for p in paths]
    if any(not isinstance(o, dict) or o.get("kind") != KIND or not isinstance(o.get("updates"), dict) for o in objs):
        raise ValueError("merge-plans: every input must be a remediation plan")
    if len({o.get("plan_version") for o in objs}) != 1 or objs[0]["plan_version"] != PLAN_VERSION:
        raise ValueError("merge-plans: mismatched plan_version")
    ups = {}
    for o in objs:
        ups.update(o["updates"])
    ups = dict(sorted(ups.items()))
    fails = {f["id"]: f for o in objs for f in o["summary"].get("failures", []) if f["id"] not in ups}
    last = objs[-1]["summary"]
    summ = {"total": last.get("total"), "needed": last.get("needed"), "to_update": len(ups), "failed": len(fails),
            "per_field": dict(Counter(k for u in ups.values() for k in u)), "failures": list(fails.values()), "merged_from": [str(p) for p in paths]}
    out = {"plan_version": PLAN_VERSION, "kind": KIND, "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "summary": summ, "updates": ups}
    _write_plan(Path(plan_out), out)
    return summ


def apply_remediation_plan(plan_in, dry_run: bool = True, db=None, progress=print) -> dict:
    """Apply a reviewed plan exactly: NO LLM. Per doc only keys missing/None on the doc are written, and the doc's merged remediation set must pass the schema and
    `check_remediation`; otherwise the whole doc is skipped as invalid. taxonomy_version is raised 2 -> 3 only for a complete v2 doc. Never creates/deletes."""
    _check_collection(FIRESTORE_COLLECTION)
    plan = json.loads(Path(plan_in).read_text(encoding="utf-8"))
    ups, summ = (plan.get("updates"), plan.get("summary")) if isinstance(plan, dict) else (None, None)
    if not isinstance(ups, dict) or not isinstance(summ, dict) or plan.get("plan_version") != PLAN_VERSION or plan.get("kind") != KIND:
        raise ValueError("plan: need a remediation plan {plan_version 1, kind 'remediation', summary, updates}")
    if summ.get("to_update") != len(ups):
        raise ValueError(f"plan: summary count {summ.get('to_update')} != len(updates) {len(ups)}")
    bad = sorted({k for u in ups.values() for k in (u if isinstance(u, dict) else {"<not a dict>": 0}) if k not in ALLOWED})
    if bad:
        raise ValueError(f"plan: keys outside the allowed set {list(ALLOWED)}: {bad}")
    db = db or get_db()
    cur = {d.id: (d.reference, d.to_dict() or {}) for d in read_stream(db.collection(FIRESTORE_COLLECTION).select(_SELECT))}
    todo, keys, invalid, letter_refs = {}, Counter(), [], 0
    missing = sorted(i for i in ups if i not in cur)
    for i, u in ups.items():
        if i not in cur:
            continue
        v = cur[i][1]
        upd = {k: x for k, x in u.items() if k in KEYS and x is not None and v.get(k) is None}  # never overwrite
        if not upd:
            continue
        merged = {k: (v.get(k) if v.get(k) is not None else upd.get(k)) for k in KEYS}
        try:
            q = _question(i, v)
            data = {k: x for k, x in merged.items() if x is not None}
            if consistency.letter_refs(data):
                letter_refs += 1
            consistency.assert_consistent(remedy._validated(q, data), letters=False)  # schema (extra keys forbidden, vocab ids, A-D keys, one correct option) + letter-free texts
            if (p := remedy.check_remediation(q, data, strict_letters=False)):
                raise ValueError("; ".join(p[:2]))
        except (ValidationError, ValueError, KeyError, TypeError) as e:
            invalid.append({"id": i, "reason": f"{type(e).__name__}: {str(e)[:160]}"})
            continue
        upd.update(_version_update(v, {**v, **upd}))
        todo[i] = upd
        keys.update(upd.keys())
    c = {"plan_docs": len(ups), "to_update": len(todo), "keys": dict(keys), "missing": len(missing), "missing_ids": missing, "invalid": len(invalid), "letter_refs": letter_refs, "invalid_docs": invalid,
         "unchanged": len(ups) - len(missing) - len(todo) - len(invalid), "updated": 0, "failed": 0, "failed_ids": [], "dry_run": True}
    if dry_run or not is_truthy(get_env(WRITES_ENV)):
        return c
    c["dry_run"] = False
    _commit_updates(db, {i: cur[i][0] for i in todo}, todo, c, progress, label="remediation backfill")
    return c
