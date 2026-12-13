"""Cross-session dedupe: new questions vs what already exists (Firestore `ap_questions` via store, plus local session outputs)."""
from __future__ import annotations

import json
import logging
from pathlib import Path

from .. import store
from ..config import OUTPUT_DIR
from ..schema import APQuestion
from . import similarity

log = logging.getLogger("ap_engine.dedupe")


def local_questions(course: str | None = None, out_dir=None, skip_session: str | None = None) -> list[dict]:
    """Questions from ap_engine/output/*.json session files (dicts, same shape as Firestore docs)."""
    out, bad_files, bad_items = [], 0, 0
    for f in sorted(Path(out_dir or OUTPUT_DIR).glob("*.json")):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            bad_files += 1
            continue
        qs = d.get("questions") if isinstance(d, dict) else None
        if not isinstance(qs, list):
            bad_files += 1
            continue
        if d.get("session_id") == skip_session:
            continue
        good = [x for x in qs if isinstance(x, dict)]
        bad_items += len(qs) - len(good)
        out += [x for x in good if course in (None, x.get("course"))]
    if bad_files or bad_items:
        log.warning("local sessions: skipped %d unreadable/malformed file(s) and %d malformed question item(s)", bad_files, bad_items)
    return out


def load_existing(course: str, db=None, remote: bool = False, out_dir=None, skip_session: str | None = None, strict: bool = False) -> dict:
    """{doc_id: APQuestion} of existing questions of `course`. remote=True also reads Firestore (read-only) through the store.
    A Firestore failure is logged and ignored unless strict (real --save runs must not dedupe blindly)."""
    docs = local_questions(course, out_dir, skip_session)
    if remote:
        try:
            docs += store.load_existing(course, db=db)
        except Exception as e:  # noqa: BLE001
            if strict:
                raise
            log.warning("Firestore dedupe read failed (%s): continuing with local sessions only", type(e).__name__)
    out, skipped = {}, 0
    for d in docs:
        try:
            q = APQuestion.model_validate({k: v for k, v in d.items() if k != "session_id"})
        except Exception:  # noqa: BLE001  (legacy/odd doc: cannot be compared, skip)
            skipped += 1
            continue
        out[store.doc_id(q)] = q
    if skipped:
        log.warning("dedupe: skipped %d existing document(s) that do not match the AP schema", skipped)
    return out


def counts(existing: dict) -> dict:
    """Planner input: {"unit": {id: n}, "skill": {id: n}}."""
    c = {"unit": {}, "skill": {}}
    for q in existing.values():
        c["unit"][q.unit] = c["unit"].get(q.unit, 0) + 1
        c["skill"][q.skill] = c["skill"].get(q.skill, 0) + 1
    return c


def check(q: APQuestion, existing: dict) -> tuple[bool, str]:
    """(duplicate?, reason): identical content hash, or same scenario by tf-idf similarity."""
    if store.doc_id(q) in existing:
        return True, "identical to a stored question (content hash)"
    if existing:
        hit, cos, other, _ = similarity.check_candidate(q, existing)
        if hit:
            return True, f"same scenario as a stored question (cosine {cos:.2f}): use a different topic, source and numbers"
    return False, ""
