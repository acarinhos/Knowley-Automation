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


def plan_course(course: str, n: int, seed: int = 0) -> list[Slot]:
    bp = tx.course(course)
    rnd = random.Random(f"{course}:{seed}")
    per_unit = allocate(n, {u["id"]: u["weight"] for u in bp["units"]})
    units = [u for u in bp["units"] for _ in range(per_unit[u["id"]])]
    diffs = _spread(n, tx.DIFFICULTY_MIX, rnd)
    stims = _spread(n, bp["stimulus_mix"], rnd)
    c = bp["calculator"]
    calc = _spread(n, {True: c["allowed_share"], False: 1 - c["allowed_share"]}, rnd) if c["policy"] == "mixed" else [c["policy"] == "always"] * n
    turn: dict = {}
    slots = []
    for i, u in enumerate(units):
        t = turn.get(u["id"], rnd.randrange(len(u["skills"])))  # per-unit round robin over the unit's skills
        turn[u["id"]] = t + 1
        d = diffs[i]
        lo, hi = tx.DIFFICULTY_BANDS[d]
        slots.append(Slot(0, course, u["id"], u["skills"][t % len(u["skills"])], d, lo + (i % (hi - lo + 1)), stims[i], calc[i],
                          rnd.choice(tx.COGNITIVE_BY_DIFFICULTY[d])))
    slots.sort(key=lambda s: (tx.DIFFICULTIES.index(s.difficulty), s.difficulty_score, s.unit))  # easiest -> hardest = order_in_set
    for k, s in enumerate(slots, 1):
        s.index = k
    return slots
