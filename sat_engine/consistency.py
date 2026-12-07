"""Invariants between an mcq question's key/options and its remediation data. Dict- or model-based, no LLM, no I/O.
Remediation texts must be LETTER-FREE (diagnostics are keyed by letter in the data structure only) so any later reordering of options stays safe."""
from __future__ import annotations

import logging
import re

from . import taxonomy as tx

log = logging.getLogger("sat_engine.consistency")
FIELDS = tx.REMEDIATION_FIELDS
# 'Option B', 'choice C', 'answer A', 'letter D', 'both A', '(A)', 'B)'
LETTER_REF = re.compile(r"\b(?:[Oo]ptions?|[Cc]hoices?|[Aa]nswers?|[Dd]istractors?|[Ll]etters?|[Kk]ey|[Bb]oth)\s+\(?[A-D]\b(?!\w)|\([A-D]\)|(?<![\w(])[A-D]\)(?=\s|$)")
TEXT_KEYS = ("why_tempting", "fix", "why", "headline", "study_topics", "practice_tip", "key_idea", "steps", "common_trap")  # free-text leaves of the remediation fields
DROPPED = "remediation dropped: inconsistent"
STATS: dict = {}  # process-wide drops outside a session report (e.g. balance.rewrite_distractors)


class InconsistentQuestion(ValueError):
    pass


def texts(d: dict):
    """Every free-text string inside the remediation fields of doc `d`."""
    def walk(x, on=False):
        if isinstance(x, str):
            if on:
                yield x
        elif isinstance(x, dict):
            for k, v in x.items():
                yield from walk(v, on or k in TEXT_KEYS)
        elif isinstance(x, (list, tuple)):
            for v in x:
                yield from walk(v, on)
    for f in FIELDS:
        if f != "gap_subskills" and d.get(f) is not None:
            yield from walk(d[f])


def letter_refs(d: dict) -> list[str]:
    return [m.group() for t in texts(d) for m in LETTER_REF.finditer(t)]


def problems(q, letters: bool = True) -> list[str]:
    """Consistency problems of the remediation data of `q` (model or dict); [] = consistent. letters=False skips the letter-free text rule (old docs)."""
    d = q if isinstance(q, dict) else q.model_dump()
    p, od = [], d.get("option_diagnostics")
    if od is not None:
        if d.get("answer_type") != "grid_in":
            opts = d.get("options") or {}
            if opts and set(od) != set(opts):
                p.append("option_diagnostics keys differ from option letters")
            flags = sorted(k for k, v in od.items() if (v.get("is_correct") if isinstance(v, dict) else getattr(v, "is_correct", False)))
            if d.get("correct_answer") is not None and flags != [d["correct_answer"]]:
                p.append(f"option_diagnostics marks {flags} correct but correct_answer is {d.get('correct_answer')}")
        else:
            p.append("grid_in has option_diagnostics")
    if letters and (refs := letter_refs(d)):
        p.append(f"letter references in remediation texts: {refs[:3]}")
    return p


def assert_consistent(q, letters: bool = True) -> None:
    if (p := problems(q, letters)):
        raise InconsistentQuestion("; ".join(p))


def drop_remediation(q):
    """In place: remediation fields -> None, taxonomy_version back to 2 (a doc without remediation)."""
    for f in FIELDS:
        setattr(q, f, None)
    q.taxonomy_version = tx.TAXONOMY_VERSION
    return q


def enforce(q, counter: dict | None = None) -> bool:
    """True when q is consistent. Otherwise drop its remediation (never keep or write inconsistent feedback), count and warn; returns False.
    Letter references (old docs) are only counted as `letter_refs`, never a reason to drop."""
    if counter is not None and letter_refs(q if isinstance(q, dict) else q.model_dump()):
        counter["letter_refs"] = counter.get("letter_refs", 0) + 1
    if not (p := problems(q, letters=False)):
        return True
    drop_remediation(q)
    if counter is not None:
        counter["dropped_inconsistent"] = counter.get("dropped_inconsistent", 0) + 1
    log.warning("%s (%s): %s", DROPPED, getattr(q, "id", "?"), p[0][:160])
    return False
