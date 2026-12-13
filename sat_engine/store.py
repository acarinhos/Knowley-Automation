"""Firestore writer restricted to the `generated_sat_questions` collection."""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

from .config import ENV_DIR, FIRESTORE_COLLECTION, get_env, is_truthy
from . import consistency
from . import taxonomy as tx
from .schema import TUR, SATQuestion
from .taxonomy import NEW_FIELDS

WRITES_ENV = "KNOWLEY_GENERATION_WRITES_ENABLED"


def _check_collection(name: str) -> str:
    if name != FIRESTORE_COLLECTION or name == "questions":
        raise ValueError(f"only collection {FIRESTORE_COLLECTION!r} may be used, got {name!r}")
    return name


def doc_id(q: SATQuestion) -> str:
    norm = lambda s: re.sub(r"\s+", " ", (s or "").strip().lower())  # noqa: E731
    return hashlib.sha256(f"{norm(q.stem)}\n{norm(q.passage)}".encode()).hexdigest()


def build_doc(q: SATQuestion, session_id: str) -> dict:
    """The exact Firestore document written for a question (shared with --save-plan)."""
    if consistency.problems(q):  # never write inconsistent feedback: drop the remediation on a copy (taxonomy_version 2)
        q = consistency.drop_remediation(q.model_copy(deep=True))
    return {**q.model_dump(), "session_id": session_id}


def get_db():
    import firebase_admin
    from firebase_admin import credentials, firestore

    if not firebase_admin._apps:
        p = Path(get_env("FIREBASE_CREDENTIALS_PATH") or "").expanduser()
        if not p.is_absolute():
            p = ENV_DIR / p
        firebase_admin.initialize_app(credentials.Certificate(str(p)))
    return firestore.client()


def read_stream(query, timeout: float = 120):
    """query.stream() with a deadline; a slow/dead network raises a clear TimeoutError instead of hanging."""
    try:
        return list(query.stream(timeout=timeout))
    except Exception as e:  # noqa: BLE001
        if type(e).__name__ in ("DeadlineExceeded", "RetryError") or isinstance(e, TimeoutError):
            raise TimeoutError(f"Firestore read timed out after {timeout:g}s ({type(e).__name__}); check the network") from e
        raise


def save_questions(questions: Iterable[SATQuestion], dry_run: bool = True, session_id: Optional[str] = None,
                   collection: str = FIRESTORE_COLLECTION, db=None) -> dict:
    """Write questions (idempotent by content hash). Real writes need dry_run=False AND the env flag."""
    _check_collection(collection)
    questions = list(questions)
    session_id = session_id or uuid.uuid4().hex
    counts = {"total": len(questions), "written": 0, "skipped": 0, "dry_run": True, "session_id": session_id}
    if (n := sum(1 for q in questions if consistency.problems(q))):
        counts["remediation_dropped"] = n  # build_doc drops it
    if dry_run or not is_truthy(get_env(WRITES_ENV)):
        counts["skipped"] = len(questions)
        return counts
    counts["dry_run"] = False
    db = db or get_db()
    col = db.collection(collection)
    for q in questions:
        ref = col.document(doc_id(q))
        if ref.get().exists:
            counts["skipped"] += 1
            continue
        ref.set(build_doc(q, session_id))
        counts["written"] += 1
    return counts


def backfill_tur(dry_run: bool = True, db=None) -> dict:
    """Set top-level `tur` (from `section`) on existing docs where it is missing/wrong. Updates ONLY that field; never creates/deletes.
    Real writes need dry_run=False AND the env flag. Idempotent."""
    _check_collection(FIRESTORE_COLLECTION)
    db = db or get_db()
    col = db.collection(FIRESTORE_COLLECTION)
    c = {"total": 0, "ok": 0, "to_update": 0, "unknown_section": 0, "updated": 0, "dry_run": True}
    todo = []
    for d in read_stream(col.select(["section", "tur"])):
        v = d.to_dict() or {}
        c["total"] += 1
        want = TUR.get(v.get("section"))
        if want is None:
            c["unknown_section"] += 1
        elif v.get("tur") == want:
            c["ok"] += 1
        else:
            todo.append((d.reference, want))
    c["to_update"] = len(todo)
    if dry_run or not is_truthy(get_env(WRITES_ENV)):
        return c
    c["dry_run"] = False
    for i in range(0, len(todo), 400):
        batch = db.batch()
        for ref, want in todo[i:i + 400]:
            batch.update(ref, {"tur": want})
        batch.commit()
        c["updated"] += len(todo[i:i + 400])
    return c


TAXONOMY_PLAN = Path(__file__).parent / "output" / "taxonomy_backfill_plan.json"
PLAN_VERSION = 1
_BF_FIELDS = ["section", "tur", "module", "difficulty", "domain", "skill", "passage", "stem", "options", "answer_type", "correct_answer", "visual.spec.kind", *NEW_FIELDS]


def backfill_taxonomy(dry_run: bool = True, db=None, limit: Optional[int] = None, ids: Optional[list] = None, plan_out=None,
                      providers=None, classify=None, progress=print) -> dict:
    """Add ONLY the new metadata keys to existing docs. Read-only select; derived fields by code, the rest via the LLM classifier.
    Updates (never creates/deletes, never touches other fields, skips docs whose values already match) need dry_run=False AND the env flag."""
    from collections import Counter

    from . import classify as _cls

    _check_collection(FIRESTORE_COLLECTION)
    db = db or get_db()
    docs = []
    for d in read_stream(db.collection(FIRESTORE_COLLECTION).select(_BF_FIELDS)):
        v = d.to_dict() or {}
        if v.get("section") in TUR and (not ids or d.id in ids):
            docs.append((d, v))
    docs = sorted(docs, key=lambda x: x[0].id)[:limit]
    stats = Counter()
    todo = [(d, v) for d, v in docs if _cls.needed(v)]  # fully labelled docs never reach the LLM
    try:
        cls = (classify or _cls.classify_questions)([{**v, "id": d.id} for d, v in todo], providers=providers, stats=stats) if todo else {}
    except Exception as e:  # noqa: BLE001  (classifier crashed: plan only the derived keys; those docs are retried on the next run)
        progress(f"classifier failed ({type(e).__name__}: {str(e)[:120]}); continuing without LLM labels")
        stats["classifier_crashed"] += 1
        cls = {}
    plan, final = {}, {}
    for d, v in docs:
        forms = tx.SKILL_STEM_FORMS.get(v.get("skill"), ())
        code = {"stem_form": forms[0]} if v.get("section") == "rw" and len(forms) == 1 else {}  # single-form skills: set in code, never asked
        want = {**tx.derive(v), **cls.get(d.id, {}), **code}
        want["visual_kind"] = tx.visual_kind_of(v.get("visual"))
        upd = {k: x for k, x in want.items() if k in NEW_FIELDS and x is not None and (k not in v or v[k] is None)}  # never overwrite a value
        if upd:
            plan[d.id] = upd
        final[d.id] = {**v, **upd}
    rows = {i: {**final[i], "id": i} for i, u in plan.items() if "difficulty_score" in u and final[i].get("difficulty") in tx.DIFFICULTY_BANDS}
    for i, sc in _cls.respread(rows).items():
        plan[i]["difficulty_score"] = final[i]["difficulty_score"] = sc
        stats["difficulty_score:respread"] += 1
    out = Path(plan_out) if plan_out else TAXONOMY_PLAN
    dist = {k: dict(Counter(str(x) for r in final.values() for x in (r.get(k) if isinstance(r.get(k), list) else [r.get(k)]) if x is not None))
            for k in NEW_FIELDS if k not in ("reading_level", "tags", *tx.STRUCTURED_FIELDS)}
    c = {"total": len(docs), "classified_now": len(cls), "unclassified": stats["unclassified"], "to_update": len(plan), "unchanged": len(docs) - len(plan),
         "updated": 0, "failed": 0, "failed_ids": [], "dry_run": True, "fallbacks": dict(stats), "distribution": dist, "plan_file": str(out),
         "difficulty_by_band": {b: dict(sorted(Counter(r["difficulty_score"] for r in final.values() if r.get("difficulty") == b and r.get("difficulty_score") is not None).items()))
                                for b in tx.DIFFICULTY_BANDS},
         "sample": [{"id": i[:8], "section": final[i]["section"], "skill": final[i].get("skill"), **u} for i, u in list(plan.items())[:10]]}
    _write_plan(out, {"plan_version": PLAN_VERSION, "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                      "summary": {k: c[k] for k in ("total", "to_update", "fallbacks", "distribution", "difficulty_by_band")}, "updates": plan})
    if dry_run or not is_truthy(get_env(WRITES_ENV)):
        return c
    c["dry_run"] = False
    _commit_updates(db, {d.id: d.reference for d, _ in docs}, plan, c, progress)
    return c


def _write_plan(out: Path, obj: dict) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(out)  # atomic: a crash never leaves a half-written plan


def _commit_updates(db, refs: dict, plan: dict, c: dict, progress, label: str = "taxonomy backfill") -> None:
    items = list(plan.items())
    for i in range(0, len(items), 400):
        chunk = items[i:i + 400]
        try:
            batch = db.batch()
            for k, u in chunk:
                batch.update(refs[k], u)  # taxonomy backfill: new keys only; update() never creates a doc
            batch.commit()
            c["updated"] += len(chunk)
        except Exception as e:  # noqa: BLE001  (a batch is atomic: nothing of it was written -> retry doc by doc so one bad doc costs one doc)
            progress(f"{label}: batch failed ({type(e).__name__}); retrying its {len(chunk)} docs one by one")
            for k, u in chunk:
                try:
                    refs[k].update(u)
                    c["updated"] += 1
                except Exception:  # noqa: BLE001  (e.g. NotFound: deleted meanwhile)
                    c["failed"] += 1
                    c["failed_ids"].append(k)
        progress(f"{label}: {c['updated']}/{len(items)} written, {c['failed']} failed")


def _valid(k: str, x, v: dict) -> bool:
    """Is plan value `x` for key `k` acceptable for doc `v`? Same rules as the classifier/derive path; no LLM, no classifier import."""
    isint = lambda y: isinstance(y, int) and not isinstance(y, bool)  # noqa: E731
    if k in tx.DERIVED:
        return x == tx.derive(v).get(k)  # computed in code: must equal what code derives for this doc
    if k == "passage_topic": return x in tx.PASSAGE_TOPICS
    if k == "passage_genre": return x in tx.PASSAGE_GENRES
    if k == "stem_form": return x == "other" or x in (tx.SKILL_STEM_FORMS.get(v.get("skill")) or tx.STEM_FORMS)  # "other" = the classifier's own fallback
    if k == "distractor_types": return isinstance(x, list) and 1 <= len(x) <= 3 and all(y in tx.DISTRACTOR_TYPES for y in x)
    if k == "math_topic": return x in tx.MATH_TOPICS.get(v.get("skill"), ())
    if k == "context": return x in tx.CONTEXTS
    if k == "solve_steps": return isint(x) and tx.SOLVE_STEPS_RANGE[0] <= x <= tx.SOLVE_STEPS_RANGE[1]
    if k == "tags": return isinstance(x, list) and 1 <= len(x) <= tx.MAX_TAGS and all(isinstance(y, str) and y for y in x)
    if k == "difficulty_score":
        band = tx.DIFFICULTY_BANDS.get(v.get("difficulty"))
        return isint(x) and band is not None and band[0] <= x <= band[1]
    return False


def apply_taxonomy_plan(plan_in, dry_run: bool = True, db=None, progress=print) -> dict:
    """Apply a reviewed plan file EXACTLY: no LLM, no classifier. Per doc only keys missing/None on the doc and valid for it are written;
    docs gone from Firestore are skipped (never created). Real writes need dry_run=False AND the env flag."""
    from collections import Counter

    _check_collection(FIRESTORE_COLLECTION)
    plan = json.loads(Path(plan_in).read_text(encoding="utf-8"))
    ups, summ = (plan.get("updates"), plan.get("summary")) if isinstance(plan, dict) else (None, None)
    if not isinstance(ups, dict) or not isinstance(summ, dict) or plan.get("plan_version", PLAN_VERSION) != PLAN_VERSION:
        raise ValueError("plan: need {summary, updates} (plan_version 1)")
    want_n = summ.get("to_update", summ.get("total"))  # `total` counts all scanned docs, `to_update` the planned ones
    if want_n != len(ups):
        raise ValueError(f"plan: summary count {want_n} != len(updates) {len(ups)}")
    bad = sorted({k for u in ups.values() for k in (u if isinstance(u, dict) else {"<not a dict>": 0}) if k not in NEW_FIELDS})
    if bad:
        raise ValueError(f"plan: keys outside the allowed new-key set: {bad}")
    db = db or get_db()
    cur = {d.id: (d.reference, d.to_dict() or {}) for d in read_stream(db.collection(FIRESTORE_COLLECTION).select(_BF_FIELDS))}
    todo, keys, invalid = {}, Counter(), Counter()
    missing = sorted(i for i in ups if i not in cur)
    for i, u in ups.items():
        if i not in cur:
            continue
        v = cur[i][1]
        upd = {}
        for k, x in u.items():
            if v.get(k) is not None or x is None:
                continue  # never overwrite
            if _valid(k, x, v):
                upd[k] = x
            else:
                invalid[k] += 1
        if upd:
            todo[i] = upd
            keys.update(upd.keys())
    c = {"plan_docs": len(ups), "to_update": len(todo), "keys": dict(keys), "missing": len(missing), "missing_ids": missing, "invalid": dict(invalid),
         "unchanged": len(ups) - len(missing) - len(todo), "updated": 0, "failed": 0, "failed_ids": [], "dry_run": True}
    if dry_run or not is_truthy(get_env(WRITES_ENV)):
        return c
    c["dry_run"] = False
    _commit_updates(db, {i: cur[i][0] for i in todo}, todo, c, progress)
    return c
