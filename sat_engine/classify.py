"""LLM metadata classifier: assigns ONLY the classifier fields (taxonomy.CLASSIFIED); derived fields come from taxonomy.derive.
Unknown values are repaired (-> 'other' / None / band clamp) and counted in `stats`."""
from __future__ import annotations

import hashlib
import re
from collections import Counter, defaultdict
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
        forms = tx.SKILL_STEM_FORMS.get(q.get("skill"), ())
        out["stem_form"] = forms[0] if len(forms) == 1 else enum("stem_form", forms or tx.STEM_FORMS, "other")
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
        except (TypeError, ValueError, OverflowError):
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
    except (TypeError, ValueError, OverflowError):
        stats["difficulty_score:fallback"] += 1
        out["difficulty_score"] = (lo + hi) // 2
    return out


def needed(v: dict) -> list[str]:
    """Classifier keys this doc still lacks (missing or None) and that apply to it; nothing for a fully labelled doc (=> no LLM call)."""
    if v.get("section") == "rw":
        keys = ["passage_topic", "passage_genre"] if v.get("passage") else []
        if len(tx.SKILL_STEM_FORMS.get(v.get("skill"), ())) != 1:
            keys.append("stem_form")
        keys += ["distractor_types"] if v.get("answer_type") == "mcq" else []
    else:
        keys = ["math_topic", "context", "solve_steps"]
    return [k for k in keys + ["tags", "difficulty_score"] if v.get(k) is None]


def _h(i: str) -> str:
    return hashlib.sha256(i.encode()).hexdigest()


def respread(rows: dict[str, dict], threshold: float = 0.6) -> dict[str, int]:
    """Plan-time fix for clustered difficulty_score. rows: {id: {difficulty, section, difficulty_score, solve_steps, reading_level, stem}}
    (only docs whose score is newly assigned). Per band, if ONE value covers > `threshold` of the docs, the band's scores are re-spread evenly over
    the band by rank of a computable proxy (math: solve_steps, stem length; rw: reading_level, stem length; ties by a stable hash of id).
    The score is therefore a relative rank inside its band. Returns {id: new_score} for the changed docs."""
    out: dict[str, int] = {}
    for band, (lo, hi) in tx.DIFFICULTY_BANDS.items():
        ids = [i for i, r in rows.items() if r["difficulty"] == band]
        if len(ids) < 2 or max(Counter(rows[i]["difficulty_score"] for i in ids).values()) / len(ids) <= threshold:
            continue
        groups = defaultdict(list)
        for i in ids:
            groups[rows[i]["section"]].append(i)
        for g in groups.values():
            key = lambda i: ((rows[i].get("solve_steps") if rows[i]["section"] == "math" else rows[i].get("reading_level")) or 0,  # noqa: E731
                             len(rows[i].get("stem") or ""), _h(i))
            g.sort(key=key)
            for rank, i in enumerate(g):
                new = lo + rank * (hi - lo + 1) // len(g)
                if new != rows[i]["difficulty_score"]:
                    out[i] = new
    return out


def _prompt(items: list[tuple[str, dict]]) -> str:
    bands = ", ".join(f"{k} {a}-{b}" for k, (a, b) in tx.DIFFICULTY_BANDS.items())
    ex = lambda t: " | ".join(t)  # noqa: E731
    parts = [
        "Label each SAT question below. Return JSON {\"items\": [ ... ]} with exactly one object per question, each carrying its \"id\".",
        "Allowed values (use ONLY these exact strings):",
        f"- Reading/Writing (section rw): passage_topic: {ex(tx.PASSAGE_TOPICS)}; passage_genre: {ex(tx.PASSAGE_GENRES)}; "
        f"stem_form: {ex(tx.STEM_FORMS)}; distractor_types: list of the way each WRONG choice is wrong, from {ex(tx.DISTRACTOR_TYPES)}.",
        f"- Math (section math): math_topic: one of the topics listed per question; context: {ex(tx.CONTEXTS)} (pure_math = no story; science = a science scenario; social_science = a social-studies scenario; real_life = a real-world scenario); solve_steps: integer {tx.SOLVE_STEPS_RANGE[0]}-{tx.SOLVE_STEPS_RANGE[1]}.",
        f"- Both: tags: up to {tx.MAX_TAGS} short lowercase snake_case English keywords; difficulty_score: integer 1-7 (the official College Board score-report scale) that fits the question's "
        f"stated difficulty band ({bands}); inside the band, higher = harder.",
        "difficulty_score rubric: easy 1-3 = single step or recall, obvious distractors (1 trivial, 3 needs a little care); "
        "medium 4-5 = 2-3 steps or moderate inference (4 simple two-step, 5 demanding with a trap); "
        "hard 6-7 = multi-step, subtle distractors, easy to slip (6 hard, 7 hardest SAT level). "
        "Use the FULL range of the band: judge each question on its own, do not give most questions the same score.",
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
                items = data["items"]
                assert isinstance(items, list)
            except Exception:  # noqa: BLE001  (all providers failed / unusable reply; those docs stay for the next attempt/run)
                stats["batch_failed"] += 1
                continue
            for it in items:
                try:
                    i = back.get(str(it.get("id", "")))
                    if i in ids and i not in res:
                        res[i] = _clean(qs[i]["section"], qs[i], it, stats)
                except Exception:  # noqa: BLE001  (non-dict item, absurd value ...: leave the doc unclassified)
                    stats["item_failed"] += 1
    stats["unclassified"] += len(qs) - len(res)
    return res
