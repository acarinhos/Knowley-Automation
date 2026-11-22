"""Firestore writer restricted to the `generated_sat_questions` collection."""
from __future__ import annotations

import hashlib
import re
import uuid
from pathlib import Path
from typing import Iterable, Optional

from .config import ENV_DIR, FIRESTORE_COLLECTION, get_env, is_truthy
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


def save_questions(questions: Iterable[SATQuestion], dry_run: bool = True, session_id: Optional[str] = None,
                   collection: str = FIRESTORE_COLLECTION, db=None) -> dict:
    """Write questions (idempotent by content hash). Real writes need dry_run=False AND the env flag."""
    _check_collection(collection)
    questions = list(questions)
    session_id = session_id or uuid.uuid4().hex
    counts = {"total": len(questions), "written": 0, "skipped": 0, "dry_run": True, "session_id": session_id}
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
    for d in col.select(["section", "tur"]).stream():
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
_BF_FIELDS = ["section", "tur", "module", "difficulty", "domain", "skill", "passage", "stem", "options", "answer_type", "correct_answer", "visual.spec.kind", *NEW_FIELDS]


def backfill_taxonomy(dry_run: bool = True, db=None, limit: Optional[int] = None, ids: Optional[list] = None, plan_out=None,
                      providers=None, classify=None, progress=print) -> dict:
    """Add ONLY the new metadata keys to existing docs. Read-only select; derived fields by code, the rest via the LLM classifier.
    Updates (never creates/deletes, never touches other fields, skips docs whose values already match) need dry_run=False AND the env flag."""
    import json
    from collections import Counter

    from . import classify as _cls

    _check_collection(FIRESTORE_COLLECTION)
    db = db or get_db()
    docs = []
    for d in db.collection(FIRESTORE_COLLECTION).select(_BF_FIELDS).stream():
        v = d.to_dict() or {}
        if v.get("section") in TUR and (not ids or d.id in ids):
            docs.append((d, v))
    docs = sorted(docs, key=lambda x: x[0].id)[:limit]
    stats = Counter()
    todo = [(d, v) for d, v in docs if v.get("difficulty_score") is None or v.get("tags") is None]  # not yet classified
    cls = (classify or _cls.classify_questions)(
        [{**v, "id": d.id} for d, v in todo], providers=providers, stats=stats)
    plan, final = {}, {}
    for d, v in docs:
        want = {**tx.derive(v), **cls.get(d.id, {})}
        want["visual_kind"] = tx.visual_kind_of(v.get("visual"))
        upd = {k: x for k, x in want.items() if k in NEW_FIELDS and x is not None and v.get(k) != x}
        if upd:
            plan[d.id] = upd
        final[d.id] = {**v, **upd}
    out = Path(plan_out) if plan_out else TAXONOMY_PLAN
    out.parent.mkdir(parents=True, exist_ok=True)
    dist = {k: dict(Counter(str(x) for r in final.values() for x in (r.get(k) if isinstance(r.get(k), list) else [r.get(k)]) if x is not None))
            for k in NEW_FIELDS if k not in ("reading_level", "tags")}
    c = {"total": len(docs), "classified_now": len(cls), "unclassified": stats["unclassified"], "to_update": len(plan), "unchanged": len(docs) - len(plan),
         "updated": 0, "dry_run": True, "fallbacks": dict(stats), "distribution": dist, "plan_file": str(out),
         "sample": [{"id": i[:8], "section": final[i]["section"], "skill": final[i].get("skill"), **u} for i, u in list(plan.items())[:10]]}
    out.write_text(json.dumps({"summary": {k: c[k] for k in ("total", "to_update", "fallbacks", "distribution")}, "updates": plan}, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    if dry_run or not is_truthy(get_env(WRITES_ENV)):
        return c
    c["dry_run"] = False
    refs = {d.id: d.reference for d, _ in docs}
    items = list(plan.items())
    for i in range(0, len(items), 400):
        batch = db.batch()
        for k, u in items[i:i + 400]:
            batch.update(refs[k], u)  # taxonomy backfill: new keys only
        batch.commit()
        c["updated"] += len(items[i:i + 400])
        progress(f"taxonomy backfill: {c['updated']}/{len(items)} written")
    return c
