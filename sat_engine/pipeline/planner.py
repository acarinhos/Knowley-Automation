"""Deterministic session plan: 54 R&W (27+27) and 44 Math (22+22) slots."""
from __future__ import annotations

import json
import random
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from ..config import MODULE_SIZE
from .. import taxonomy as tx
from ..schema import TAXONOMY

BLUEPRINTS_PATH = Path(__file__).resolve().parents[1] / "blueprints" / "blueprints.json"
DOMAIN_WEIGHTS = {
    "rw": {"Craft and Structure": 28, "Information and Ideas": 26, "Standard English Conventions": 26, "Expression of Ideas": 20},
    "math": {"Algebra": 35, "Advanced Math": 35, "Problem-Solving and Data Analysis": 15, "Geometry and Trigonometry": 15},
}
DIFF_WEIGHTS = {1: (45, 40, 15), 2: (15, 40, 45)}  # easy, medium, hard
DIFFS = ("easy", "medium", "hard")
VISUAL_FRACTION = 0.25
GRID_FRACTION = 0.25  # share of math items (non-visual) that are student-produced responses
NO_GRID_SKILLS = {"Evaluating statistical claims: observational studies and experiments", "Equivalent expressions"}
VISUAL_SKILLS = {"Linear functions", "Linear equations in two variables", "Systems of two linear equations in two variables",
                 "Nonlinear functions", "Two-variable data: models and scatterplots",
                 "One-variable data: distributions and measures of center and spread"}


TOPICS = (
    # science
    "coral reef bleaching", "CRISPR gene editing", "exoplanet detection", "volcanic island formation", "bee colony behavior",
    "battery chemistry", "gut microbiome research", "glacier retreat", "neutrino detectors", "plant root signaling",
    "bird migration tracking", "deep-sea hydrothermal vents",
    # history
    "the Silk Road trade networks", "the printing press in Europe", "Mali Empire scholarship", "the Erie Canal", "Meiji-era industrialization",
    "ancient Roman aqueducts", "the Harlem Renaissance", "Polynesian wayfinding",
    # arts and literature
    "a Baroque composer's workshop", "a muralist restoring a wall painting", "a poet translating verse", "jazz improvisation",
    "a novelist's village in the 1920s", "Kabuki costume design", "a documentary filmmaker in the field", "pottery glazing traditions",
    # social science
    "bilingual language acquisition", "urban commuting habits", "survey design in sociology", "children's play and development",
    "memory and sleep studies", "migration and remittances", "public library usage", "archaeological dating methods",
    # economics
    "a small bakery's pricing", "microloan cooperatives", "supply chains for coffee", "housing rent trends", "a farmers' market",
    "ticket pricing for a concert hall", "seasonal tourism economies", "recycling program costs",
    # technology
    "solar panel efficiency", "drone delivery pilots", "voice-recognition software", "a school robotics team", "3D-printed prosthetics",
    "satellite internet", "e-reader battery life", "traffic-signal optimization",
    # nature and everyday
    "mangrove restoration", "a mountain trail survey", "urban rooftop gardens", "desert tortoise habitats", "river otter recovery",
    "a community orchard", "a lighthouse keeper's journal", "monsoon rainfall patterns",
)  # 60 varied topics; assigned one per slot so questions in a session do not collapse onto the same settings


@dataclass
class Slot:
    index: int
    section: str
    module: int
    domain: str
    skill: str
    difficulty: str
    needs_visual: bool = False
    blueprint: dict = field(default_factory=dict)
    topic: str = ""
    numbers: tuple = ()
    target_key_letter: str = ""  # mcq only: letter the generator must give the correct option
    target_passage_topic: str = ""  # rw: balance targets chosen by the deficit selector (empty = no target)
    target_math_topic: str = ""
    target_context: str = ""
    target_difficulty_score: int = 0


def load_blueprints(path: Path = BLUEPRINTS_PATH) -> list[dict]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return [b for b in data if isinstance(b, dict)] if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _apportion(total: int, weights: list[float]) -> list[int]:
    """Largest-remainder rounding so the counts sum exactly to total."""
    s = sum(weights)
    raw = [total * w / s for w in weights]
    out = [int(r) for r in raw]
    for i in sorted(range(len(raw)), key=lambda i: raw[i] - out[i], reverse=True)[: total - sum(out)]:
        out[i] += 1
    return out


def _synthetic(section: str, domain: str, skill: str, difficulty: str, visual: bool) -> dict:
    return {"id": f"synthetic-{section}-{skill}".lower().replace(" ", "-"), "section": section, "domain": domain,
            "skill": skill, "difficulty": difficulty, "answer_type": "mcq", "passage_genre": None,
            "stem_pattern": None, "reasoning_steps": [], "distractor_types": [], "needs_visual": visual,
            "visual_kind": None, "source_tag": "synthetic", "page": None}


def _pick_blueprint(pool, rng, section, domain, skill, diff, visual):
    c = [b for b in pool if b.get("section") == section and b.get("domain") == domain and b.get("skill") == skill]
    if not c:
        return _synthetic(section, domain, skill, diff, visual)
    # prefer matching difficulty and visual need; fall back to any blueprint of the skill
    for pred in (lambda b: b.get("difficulty") == diff and bool(b.get("needs_visual")) == visual,
                 lambda b: bool(b.get("needs_visual")) == visual, lambda b: True):
        m = [b for b in c if pred(b)]
        if m:
            return dict(rng.choice(m))


CONTEXT_SHARES = {"pure_math": 0.35, "real_life": 0.30, "science": 0.20, "social_science": 0.15}
PURE_MATH_CAP = 0.50


def counts_from_docs(docs, base: dict | None = None) -> dict:
    """Prior distribution {passage_topic, context, math_topic{skill}, difficulty_score} from question dicts (Firestore docs or session
    file), added on top of `base` (same shape; not modified)."""
    base = base or {}
    out = {"passage_topic": Counter(base.get("passage_topic") or ()), "context": Counter(base.get("context") or ()),
           "math_topic": {k: Counter(v) for k, v in (base.get("math_topic") or {}).items()},
           "difficulty_score": Counter(base.get("difficulty_score") or ())}
    for d in docs:
        sc = d.get("difficulty_score")
        if isinstance(sc, int) and not isinstance(sc, bool):
            out["difficulty_score"][sc] += 1
        if d.get("section") == "rw" and d.get("passage_topic"):
            out["passage_topic"][d["passage_topic"]] += 1
        if d.get("section") == "math":
            if d.get("context"):
                out["context"][d["context"]] += 1
            if d.get("math_topic") and d.get("skill"):
                out["math_topic"].setdefault(d["skill"], Counter())[d["math_topic"]] += 1
    return out


class _Deficit:
    """Pick the key with the largest shortfall versus its target share (ties: seeded random); prior counts count as already placed."""

    def __init__(self, rng, prior=None):
        self.rng, self.n = rng, Counter(prior or {})

    def pick(self, shares: dict):
        keys = list(shares)
        self.rng.shuffle(keys)
        total = sum(self.n[k] for k in keys) + 1
        k = max(keys, key=lambda k: shares[k] / sum(shares.values()) * total - self.n[k])
        self.n[k] += 1
        return k


def _assign_targets(slots: list[Slot], seed: int, prior: dict | None, skip, limit) -> None:
    prior = prior or {}
    rng = random.Random(f"targets-{seed}")  # own stream: the skill/difficulty/module plan must not change
    topic = _Deficit(rng, prior.get("passage_topic"))
    ctx = _Deficit(rng, prior.get("context"))
    score = _Deficit(rng, prior.get("difficulty_score"))
    mt = {sk: _Deficit(rng, (prior.get("math_topic") or {}).get(sk)) for sk in tx.MATH_TOPICS}
    seen: Counter = Counter()
    for s in slots:
        seen[s.section] += 1
        if s.index in skip or (limit is not None and seen[s.section] > limit):
            continue
        lo, hi = tx.DIFFICULTY_BANDS[s.difficulty]
        s.target_difficulty_score = score.pick({v: 1 for v in range(lo, hi + 1)})
        if s.section == "rw":
            s.target_passage_topic = topic.pick({t: 1 for t in tx.PASSAGE_TOPICS})
            continue
        shares = dict(CONTEXT_SHARES)
        tot = sum(ctx.n[k] for k in shares) + 1
        if (ctx.n["pure_math"] + 1) / tot > PURE_MATH_CAP:
            del shares["pure_math"]
        s.target_context = ctx.pick(shares)
        if s.skill in mt:
            s.target_math_topic = mt[s.skill].pick({t: 1 for t in tx.MATH_TOPICS[s.skill]})


def build_plan(seed: int = 0, blueprints: list[dict] | None = None, sections=("rw", "math"), existing_counts: dict | None = None,
               skip_targets=frozenset(), target_limit: int | None = None) -> list[Slot]:
    """existing_counts (see counts_from_docs) = what already exists; skip_targets = slot indices that are already filled;
    target_limit = only the first N slots per section get balance targets (a --limit run)."""
    rng = random.Random(seed)
    pool = load_blueprints() if blueprints is None else blueprints
    slots: list[Slot] = []
    for section in sections:
        sec_slots = []
        for module in (1, 2):
            n = MODULE_SIZE[section]
            doms = list(DOMAIN_WEIGHTS[section])
            diffs = [d for d, c in zip(DIFFS, _apportion(n, list(DIFF_WEIGHTS[module]))) for _ in range(c)]
            rng.shuffle(diffs)
            pairs = []
            for dom, c in zip(doms, _apportion(n, list(DOMAIN_WEIGHTS[section].values()))):
                skills = TAXONOMY[section][dom]
                pairs += [(dom, skills[(i + rng.randrange(len(skills))) % len(skills)]) for i in range(c)]
            rng.shuffle(pairs)
            sec_slots += [Slot(0, section, module, d, s, df) for (d, s), df in zip(pairs, diffs)]
        if section == "math":
            want = round(VISUAL_FRACTION * len(sec_slots))
            cand = [s for s in sec_slots if s.domain == "Geometry and Trigonometry" or s.skill in VISUAL_SKILLS]
            rng.shuffle(cand)
            for s in cand[:want]:
                s.needs_visual = True
        for s in sec_slots:
            s.blueprint = _pick_blueprint(pool, rng, s.section, s.domain, s.skill, s.difficulty, s.needs_visual)
        if section == "math":
            cand = [s for s in sec_slots if not s.needs_visual and s.skill not in NO_GRID_SKILLS]
            rng.shuffle(cand)
            for s in cand[: round(GRID_FRACTION * len(sec_slots))]:
                s.blueprint["answer_type"] = "grid_in"
        slots += sec_slots
    tr = random.Random(f"topics-{seed}")  # separate stream: adding topics must not change the skill/difficulty plan
    for sec in sections:
        order = []
        for s in (x for x in slots if x.section == sec):
            if not order:
                order = tr.sample(TOPICS, len(TOPICS))
            s.topic = order.pop()
            s.numbers = tuple(tr.sample(range(2, 98), 3))
    kr = random.Random(f"keys-{seed}")  # separate stream again; shuffled cycle = uniform and balanced per section
    for sec in sections:
        mcq = [s for s in slots if s.section == sec and s.blueprint.get("answer_type") != "grid_in"]
        letters = list("ABCD" * (len(mcq) // 4 + 1))[: len(mcq)]
        kr.shuffle(letters)
        for s, a in zip(mcq, letters):
            s.target_key_letter = a
    for i, s in enumerate(slots):
        s.index = i
    _assign_targets(slots, seed, existing_counts, set(skip_targets), target_limit)
    return slots
