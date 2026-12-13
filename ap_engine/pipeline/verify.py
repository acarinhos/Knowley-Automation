"""Independent solver check. verify() returns (ok, reason)."""
from __future__ import annotations

import re

from .. import llm
from .. import taxonomy as tx
from ..config import KEY_LEN_MIN_CHARS, KEY_LEN_MIN_GAP, KEY_LEN_RATIO

SYSTEM = "You are an expert AP teacher. Solve the question from scratch, without assuming any answer. Reply with JSON only."


def judge_providers(q, providers=None):
    """Preference order only; the HARD generator exclusion is `exclusions(q)` passed to llm."""
    base = list(providers or llm.default_order())
    others = [p for p in base if p != q.meta.provider]
    return others + [p for p in base if p == q.meta.provider] if others else base


def exclusions(q) -> list[str]:
    return [q.meta.provider] if q.meta.provider else []


def key_dominates(options, key, ratio=KEY_LEN_RATIO) -> bool:
    """True when the key is the strictly longest option and > `ratio` x the mean length of the other options: a giveaway."""
    if not options or key not in options:
        return False
    k = len(options[key].strip())
    rest = [len(v.strip()) for a, v in options.items() if a != key]
    mean = sum(rest) / len(rest) if rest else k
    return k >= KEY_LEN_MIN_CHARS and k > max(rest) and k > ratio * mean and k - mean >= KEY_LEN_MIN_GAP


ASK = re.compile(r"\?|____|\b(?:which|what|how|why|who|when|where|identify|select|choose|determine|predict|explain|describe|complete|calculate|find|evaluate|"
                 r"infer|conclude|most likely|best|according to|of the following)\b", re.I)


def has_question(stem: str) -> bool:
    """Cheap check that the stem ends with an actual question/directive (looks at the last sentence only)."""
    s = (stem or "").strip()
    last = re.split(r"(?<=[.!:])\s+|\n+", s)[-1] if s else ""
    return s.endswith("?") or bool(ASK.search(last))


def _body(q) -> str:
    s = f"Course: {q.course}\n" + (f"Stimulus ({q.stimulus_type}): {q.stimulus}\n" if q.stimulus else "") + f"Question: {q.stem}\n"
    return s + "".join(f"{k}. {v}\n" for k, v in q.options.items())


def verify(q, providers=None) -> tuple[bool, str]:
    try:  # schema re-validation
        type(q).model_validate(q.model_dump())
    except ValueError as e:
        return False, f"schema: {str(e)[:100]}"
    if not has_question(q.stem):
        return False, "stem has no question or directive: end the stem with an explicit question or instruction (for example 'Which of the following ...?')"
    if key_dominates(q.options, q.correct_answer):  # cheap check before any LLM call
        return False, f"key is the longest option and over {KEY_LEN_RATIO}x the mean of the others: make every distractor as long, specific and detailed as the key"
    bp = tx.course(q.course)
    units = "; ".join(f"{u['number']}={tx.unit_label(u)}" for u in bp["units"])
    j = llm.generate_json(_body(q) + 'Evaluate EACH option independently: is it a correct answer on its own? '
                          'JSON: {"options": {"A": {"correct": true, "reason": "..."}, "B": {...}, "C": {...}, "D": {...}}, "unit": <number of the AP unit this question mainly tests>}\nUnits: ' + units,
                          system=SYSTEM, providers=judge_providers(q, providers), exclude=exclusions(q))
    ev = {str(k).strip().upper(): v for k, v in (j.get("options") if isinstance(j.get("options"), dict) else {}).items() if isinstance(v, dict)}
    if sorted(ev) != ["A", "B", "C", "D"]:
        return False, "judge did not evaluate every option"
    ok = [k for k, v in ev.items() if str(v.get("correct")).strip().lower() in ("true", "yes")]
    if ok != [q.correct_answer]:
        return False, "solver disagrees with key" if len(ok) == 1 else "not exactly one correct option"
    raw_u = str(j.get("unit", "")).strip()  # missing/garbled/range/out-of-range unit is tolerated; only a clear different unit is a mismatch
    got = re.fullmatch(r"(?:unit\s*)?(\d+)", raw_u, re.I)
    want = next(u["number"] for u in bp["units"] if u["id"] == q.unit)
    if bp.get("unit_gate", True) and got and 1 <= int(got.group(1)) <= len(bp["units"]) and int(got.group(1)) != want:
        return False, f"question content belongs to unit {got.group(1)}, not the required unit {want}: write strictly about the given unit and skill"
    return True, ""
