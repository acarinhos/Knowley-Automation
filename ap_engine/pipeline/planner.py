"""Deterministic session plan: n MCQ slots for one course, spread by unit weight, difficulty mix, stimulus mix and calculator rule."""
from __future__ import annotations

import random
from dataclasses import dataclass

from .. import taxonomy as tx


@dataclass
class Slot:
    index: int
    course: str
    unit: str
    skill: str
    difficulty: str
    difficulty_score: int
    stimulus_type: str
    calculator_allowed: bool
    cognitive_level: str


def allocate(total: int, weights: dict) -> dict:
    """Largest-remainder split of `total` by weights (any positive numbers); ties broken by key order."""
    s = sum(weights.values())
    raw = {k: total * w / s for k, w in weights.items()}
    out = {k: int(v) for k, v in raw.items()}
    for k in sorted(raw, key=lambda k: -(raw[k] - out[k]))[:total - sum(out.values())]:
        out[k] += 1
    return out


def _spread(total: int, weights: dict, rnd: random.Random) -> list:
    """List of `total` keys matching the weights exactly, shuffled."""
    xs = [k for k, n in allocate(total, weights).items() for _ in range(n)]
    rnd.shuffle(xs)
    return xs


def deficit_weights(weights: dict, have: dict, n: int) -> dict:
    """Weights for the next n slots so that existing + new questions approach the blueprint shares (never negative)."""
    total = sum(have.get(k, 0) for k in weights) + n
    s = sum(weights.values())
    need = {k: max(0.0, total * w / s - have.get(k, 0)) for k, w in weights.items()}
    return need if sum(need.values()) > 0 else dict(weights)


def plan_course(course: str, n: int, seed: int = 0, existing: dict | None = None) -> list[Slot]:
    """`existing` = {"unit": {unit_id: count}, "skill": {skill_id: count}} of questions already stored: slots fill coverage gaps first."""
    bp = tx.course(course)
    rnd = random.Random(f"{course}:{seed}")
    ex_u, ex_s = (existing or {}).get("unit", {}), dict((existing or {}).get("skill", {}))
    w = {u["id"]: u["weight"] for u in bp["units"]}
    per_unit = allocate(n, deficit_weights(w, ex_u, n) if existing else w)
    units = [u for u in bp["units"] for _ in range(per_unit[u["id"]])]
    diffs = _spread(n, tx.DIFFICULTY_MIX, rnd)
    stims = _spread(n, bp["stimulus_mix"], rnd)
    c = bp["calculator"]
    calc = _spread(n, {True: c["allowed_share"], False: 1 - c["allowed_share"]}, rnd) if c["policy"] == "mixed" else [c["policy"] == "always"] * n
    turn: dict = {}
    slots = []
    for i, u in enumerate(units):
        if existing:  # least-covered skill of the unit first
            sk = min(u["skills"], key=lambda k: (ex_s.get(k, 0), rnd.random()))
            ex_s[sk] = ex_s.get(sk, 0) + 1
        else:
            t = turn.get(u["id"], rnd.randrange(len(u["skills"])))  # per-unit round robin over the unit's skills
            turn[u["id"]] = t + 1
            sk = u["skills"][t % len(u["skills"])]
        d = diffs[i]
        lo, hi = tx.DIFFICULTY_BANDS[d]
        slots.append(Slot(0, course, u["id"], sk, d, lo + (i % (hi - lo + 1)), stims[i], calc[i],
                          rnd.choice(tx.COGNITIVE_BY_DIFFICULTY[d])))
    slots.sort(key=lambda s: (tx.DIFFICULTIES.index(s.difficulty), s.difficulty_score, s.unit))  # easiest -> hardest = order_in_set
    for k, s in enumerate(slots, 1):
        s.index = k
    return slots
