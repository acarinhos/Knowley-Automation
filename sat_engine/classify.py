"""LLM metadata classifier: assigns ONLY the classifier fields (taxonomy.CLASSIFIED); derived fields come from taxonomy.derive.
Unknown values are repaired (-> 'other' / None / band clamp) and counted in `stats`."""
from __future__ import annotations

import re
from collections import Counter
from typing import Optional

from pydantic import BaseModel

from . import llm
from . import taxonomy as tx

SYSTEM = "You label SAT questions with metadata. Answer with JSON only, using exactly the allowed values."


class _Batch(BaseModel):
    items: list[dict]


def _q(q) -> dict:
    return q.model_dump() if hasattr(q, "model_dump") else dict(q)


def _slug(v) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(v).strip().lower()).strip("_")[:40]


def _clean(sec: str, q: dict, raw: dict, stats: Counter) -> dict:
    """Validate one LLM item into the allowed fields for this question; counts every fallback."""
    out = {}

    def enum(key, allowed, other: Optional[str], v=None):
        v = _slug(raw.get(key) if v is None else v)
        if v in allowed:
            return v
        stats[f"{key}:fallback"] += 1
        return other

    rw, has_p = sec == "rw", bool(q.get("passage"))
    if rw:
        if has_p:
            out["passage_topic"] = enum("passage_topic", tx.PASSAGE_TOPICS, None)
            out["passage_genre"] = enum("passage_genre", tx.PASSAGE_GENRES, "other")
        out["stem_form"] = enum("stem_form", tx.STEM_FORMS, "other")
        if q.get("answer_type") == "mcq":
            v = raw.get("distractor_types")
            v = v if isinstance(v, list) else [v] if v else []
            got = list(dict.fromkeys(enum("distractor_types", tx.DISTRACTOR_TYPES, "other", x) for x in v))[:3]
            out["distractor_types"] = got or None
            stats["distractor_types:fallback"] += not got
    else:
        out["math_topic"] = enum("math_topic", tx.MATH_TOPICS.get(q.get("skill"), ()), None)
        out["context"] = enum("context", tx.CONTEXTS, None)
        try:
            n = int(raw.get("solve_steps"))
            lo, hi = tx.SOLVE_STEPS_RANGE
            out["solve_steps"] = min(hi, max(lo, n))
        except (TypeError, ValueError):
            out["solve_steps"] = None
            stats["solve_steps:fallback"] += 1
    t = raw.get("tags")
    t = [_slug(x) for x in t] if isinstance(t, list) else []
    out["tags"] = list(dict.fromkeys(x for x in t if x))[:tx.MAX_TAGS] or None
    lo, hi = tx.DIFFICULTY_BANDS[q["difficulty"]]
    try:
        s = int(raw.get("difficulty_score"))
        if not lo <= s <= hi:
            stats["difficulty_score:clamped"] += 1
        out["difficulty_score"] = min(hi, max(lo, s))
    except (TypeError, ValueError):
        stats["difficulty_score:fallback"] += 1
        out["difficulty_score"] = (lo + hi) // 2
    return out


def _prompt(items: list[tuple[str, dict]]) -> str:
    bands = ", ".join(f"{k} {a}-{b}" for k, (a, b) in tx.DIFFICULTY_BANDS.items())
    ex = lambda t: " | ".join(t)  # noqa: E731
    parts = [
        "Label each SAT question below. Return JSON {\"items\": [ ... ]} with exactly one object per question, each carrying its \"id\".",
        "Allowed values (use ONLY these exact strings):",
        f"- Reading/Writing (section rw): passage_topic: {ex(tx.PASSAGE_TOPICS)}; passage_genre: {ex(tx.PASSAGE_GENRES)}; "
        f"stem_form: {ex(tx.STEM_FORMS)}; distractor_types: list of the way each WRONG choice is wrong, from {ex(tx.DISTRACTOR_TYPES)}.",
        f"- Math (section math): math_topic: one of the topics listed per question; context: {ex(tx.CONTEXTS)}; solve_steps: integer {tx.SOLVE_STEPS_RANGE[0]}-{tx.SOLVE_STEPS_RANGE[1]}.",
        f"- Both: tags: up to {tx.MAX_TAGS} short lowercase snake_case English keywords; difficulty_score: integer 1-10 that fits the question's "
        f"stated difficulty band ({bands}); inside the band, higher = harder.",
        "Omit fields that do not apply to the question's section. Output nothing but the JSON.", ""]
    for i, q in items:
        a = [f"id: {i}", f"section: {q['section']}", f"skill: {q.get('skill')}", f"difficulty: {q['difficulty']}"]
        if q["section"] == "math":
            a.append("math_topic choices: " + ex(tx.MATH_TOPICS.get(q.get("skill"), ())))
        if q.get("passage"):
            a.append("passage: " + (q["passage"] or "")[:1500])
        a.append("stem: " + (q.get("stem") or "")[:600])
        if q.get("options"):
            a.append("options: " + "; ".join(f"{k}) {str(v)[:200]}" for k, v in q["options"].items()))
        a.append(f"correct: {q.get('correct_answer')}")
        parts.append("\n".join(a) + "\n---")
    return "\n".join(parts)


def classify_questions(questions, providers=None, batch: int = 8, stats: Optional[Counter] = None, attempts: int = 2) -> dict[str, dict]:
    """questions: SATQuestion objects or dicts (need id, section, difficulty, skill, passage, stem, options, correct_answer).
    Returns {id: fields}; ids the LLM never answered are simply absent. `stats` (Counter) collects fallback counts."""
    stats = stats if stats is not None else Counter()
    qs = {str(_q(x)["id"]): _q(x) for x in questions}
    key = {i: f"q{n}" for n, i in enumerate(qs, 1)}  # short keys: the LLM mangles 64-char hash ids
    back = {v: k for k, v in key.items()}
    res: dict[str, dict] = {}
    for _ in range(attempts):
        todo = [i for i in qs if i not in res]
        for s in range(0, len(todo), batch):
            ids = todo[s:s + batch]
            try:
                data = llm.generate_json(_prompt([(key[i], qs[i]) for i in ids]), system=SYSTEM, schema=_Batch, providers=providers)
            except Exception:  # noqa: BLE001  (all providers failed for this batch; retried on the next attempt)
                stats["batch_failed"] += 1
                continue
            for it in data["items"]:
                i = back.get(str(it.get("id", "")))
                if i in ids and i not in res:
                    res[i] = _clean(qs[i]["section"], qs[i], it, stats)
    stats["unclassified"] += len(qs) - len(res)
    return res
