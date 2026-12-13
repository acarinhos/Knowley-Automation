"""Firestore writer restricted to the AP collection (config.FIRESTORE_COLLECTION). Never touches SAT collections."""
from __future__ import annotations

import hashlib
import re
import uuid
from pathlib import Path
from typing import Iterable, Optional

from .config import ENV_DIR, FIRESTORE_COLLECTION, FORBIDDEN_COLLECTIONS, WRITES_ENV, get_env, is_truthy
from .schema import APQuestion


def _check_collection(name: str) -> str:
    if name != FIRESTORE_COLLECTION or name in FORBIDDEN_COLLECTIONS:
        raise ValueError(f"only collection {FIRESTORE_COLLECTION!r} may be used, got {name!r}")
    return name


def doc_id(q: APQuestion) -> str:
    norm = lambda s: re.sub(r"\s+", " ", (s or "").strip().lower())  # noqa: E731
    return hashlib.sha256(f"{q.course}\n{norm(q.stem)}\n{norm(q.stimulus)}".encode()).hexdigest()


def build_doc(q: APQuestion, session_id: str) -> dict:
    """The exact Firestore document written for a question."""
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


def save_questions(questions: Iterable[APQuestion], dry_run: bool = True, session_id: Optional[str] = None,
                   collection: str = FIRESTORE_COLLECTION, db=None) -> dict:
    """Write questions (idempotent by content hash). Real writes need dry_run=False AND the AP_GENERATION_WRITES_ENABLED env flag."""
    _check_collection(collection)
    questions = list(questions)
    session_id = session_id or uuid.uuid4().hex
    counts = {"total": len(questions), "written": 0, "skipped": 0, "dry_run": True, "session_id": session_id, "collection": collection}
    if dry_run or not is_truthy(get_env(WRITES_ENV)):
        counts["skipped"] = len(questions)
        return counts
    counts["dry_run"] = False
    col = (db or get_db()).collection(collection)
    for q in questions:
        ref = col.document(doc_id(q))
        if ref.get().exists:
            counts["skipped"] += 1
            continue
        ref.set(build_doc(q, session_id))
        counts["written"] += 1
    return counts


def load_existing(course: str | None = None, db=None, collection: str = FIRESTORE_COLLECTION) -> list[dict]:
    """READ-ONLY: documents of the AP collection (optionally one course). Raises if Firestore is unreachable."""
    _check_collection(collection)
    col = (db or get_db()).collection(collection)
    if course:
        col = col.where("course", "==", course)
    return [d.to_dict() for d in col.stream()]
