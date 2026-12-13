"""Orchestrates planner -> generator -> verify -> originality -> similarity -> optional store, for one course."""
from __future__ import annotations

import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .. import store
from ..config import KEY_LONGEST_MIN_N, KEY_LONGEST_WARN, OUTPUT_DIR
from . import dedupe, generator, originality, planner, shuffle, similarity, verify

log = logging.getLogger("ap_engine.pipeline")
MAX_TRIES = 3


def key_longest_rate(qs) -> dict | None:
    """Share of questions whose key is the strictly longest option (random expectation ~25%); visibility only."""
    n = sum(1 for q in qs if q.options)
    if not n:
        return None
    k = sum(1 for q in qs if len(q.options[q.correct_answer].strip()) > max(len(v.strip()) for a, v in q.options.items() if a != q.correct_answer))
    return {"n": n, "longest": k, "rate": round(k / n, 3)}


def run_session(course: str, n: int, seed: int = 0, providers=None, workers: int = 4, save: bool = False, out_dir=None,
                session_id: str | None = None, db=None, dedupe_remote: bool | None = None) -> dict:
    """Generate n questions for `course`. Returns {session_id, accepted: [APQuestion], rejected: [..], saved: store counts, file}.
    Nothing is written to Firestore unless save=True (and the AP_GENERATION_WRITES_ENABLED env flag is set)."""
    sid = session_id or f"ap-{course}-s{seed}"
    if save and db is None:  # fail before any LLM work, with a clear reason
        from ..config import WRITES_ENV, get_env, is_truthy
        miss = [m for m, bad in ((f"env {WRITES_ENV}=1 (real writes are disabled)", not is_truthy(get_env(WRITES_ENV))),
                                 ("env FIREBASE_CREDENTIALS_PATH (Firestore credentials)", not get_env("FIREBASE_CREDENTIALS_PATH"))) if bad]
        if miss:
            raise SystemExit("--save needs: " + "; ".join(miss) + ". Use --dry-run to generate without Firestore.")
    # existing questions (local sessions always; Firestore read-only when saving or dedupe_remote=True): dedupe + gap-first planning
    existing = dedupe.load_existing(course, db=db, remote=save if dedupe_remote is None else dedupe_remote, out_dir=out_dir, skip_session=sid, strict=save)
    slots = planner.plan_course(course, n, seed, dedupe.counts(existing) if existing else None)
    checker, lock = originality.OriginalityChecker(), threading.Lock()
    accepted, rejected = {}, []

    def work(slot):
        feedback = ""
        for _ in range(MAX_TRIES):
            try:
                q = generator.generate(slot, sid, providers, feedback)
                ok, why = verify.verify(q, providers)
                if not ok:
                    feedback = why
                    continue
                dup, why = dedupe.check(q, existing)
                if dup:
                    feedback = why
                    continue
                with lock:  # originality + similarity see only ACCEPTED questions, so check-and-add is atomic
                    ok_o, score = checker.check(q)
                    if not ok_o:
                        feedback = "too close to an existing question or reference text: " + checker.explain(q)
                        continue
                    hit, cos, other, _ = similarity.check_candidate(q, accepted)
                    if hit:
                        feedback = f"same scenario as question {other} (cosine {cos:.2f}): use a different topic, source and numbers"
                        continue
                    q.meta.originality_score = score
                    checker.add(q)
                    accepted[slot.index] = q
                return
            except Exception as e:  # noqa: BLE001  (LLM/parse/schema failure: retry with the reason)
                feedback = f"{type(e).__name__}: {str(e)[:300]}"
        rejected.append({"slot": slot.index, "unit": slot.unit, "skill": slot.skill, "reason": feedback})

    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        list(ex.map(work, slots))
    qs = [accepted[k] for k in sorted(accepted)]
    shuffle.shuffle_questions(qs, seed)  # after verify (which uses the model's letter); balances key letters across the set
    longest = key_longest_rate(qs)
    if longest is not None and longest["rate"] > KEY_LONGEST_WARN and longest["n"] >= KEY_LONGEST_MIN_N:
        log.warning("key is the longest option in %.0f%% of %d accepted questions (random ~25%%)", 100 * longest["rate"], longest["n"])
    out = Path(out_dir or OUTPUT_DIR)
    out.mkdir(parents=True, exist_ok=True)
    f = out / f"{sid}.json"
    f.write_text(json.dumps({"session_id": sid, "course": course, "questions": [q.model_dump() for q in qs], "rejected": rejected, "key_longest": longest}, ensure_ascii=False, indent=1),
                 encoding="utf-8")
    saved = store.save_questions(qs, dry_run=not save, session_id=sid, db=db)
    return {"session_id": sid, "accepted": qs, "rejected": rejected, "saved": saved, "file": str(f), "key_longest": longest}
