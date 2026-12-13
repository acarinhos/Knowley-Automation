"""Deterministic answer-key balancing for AP MCQs (models put the key first). Runs AFTER verify, on accepted questions only."""
from __future__ import annotations

import hashlib
import random
import re

# Options pointing at other options ("All of the above", "A and B", "Both A and C"): moving them would change the meaning.
REFERENTIAL = re.compile(r"\b(?:all|none|both|neither)\b[^.]{0,12}\b(?:of\s+)?(?:the\s+)?(?:above|these|them)\b|\b(?:both|neither)\s+[A-D]\b|\b[A-D]\s*(?:,|and|or|&)\s*[A-D]\b|\b[A-D]\s+only\b|\bnone of the\b",
                         re.I)
# Letter mentions in the explanation that must follow the move: "Option B", "(C)", "A is correct", line-start "B:".
EXPL_LETTER = re.compile(r"(?i:\b(?:option|choice|answer)s?\s+)\(?([A-D])\b|\(([A-D])\)|(?m:^)([A-D])(?=[:.)])|\b([A-D])(?= (?:is|are|was|were) )")


def shuffleable(q) -> bool:
    return not any(REFERENTIAL.search(v) for v in q.options.values())


def _rng(seed, q) -> random.Random:
    return random.Random(int(hashlib.sha256(f"{seed}|{q.stem}|{q.stimulus or ''}".encode()).hexdigest()[:12], 16))


def _remap(text: str, m: dict) -> str:
    def sub(mt):
        i = next(i for i in (1, 2, 3, 4) if mt.group(i))
        s, e = mt.span(i)
        return mt.group(0)[:s - mt.start()] + m.get(mt.group(i), mt.group(i)) + mt.group(0)[e - mt.start():]
    return EXPL_LETTER.sub(sub, text or "")


def shuffle_questions(qs, seed=0) -> int:
    """Move each key to a balanced target letter (counts within +-1 over the set, fixed questions counted). Returns number moved."""
    counts = dict.fromkeys("ABCD", 0)
    mov = []
    for q in qs:
        (mov if shuffleable(q) else []).append(q)
        if not shuffleable(q):
            counts[q.correct_answer] += 1
    for q in mov:
        r = _rng(seed, q)
        low = min(counts.values())
        target = r.choice([k for k, v in counts.items() if v == low])
        counts[target] += 1
        key_text = q.options[q.correct_answer]
        others = [v for k, v in q.options.items() if k != q.correct_answer]
        r.shuffle(others)
        it = iter(others)
        new = {k: (key_text if k == target else next(it)) for k in "ABCD"}
        old_of = {}  # old letter -> new letter
        pool = {}
        for k, v in q.options.items():
            pool.setdefault(v, []).append(k)
        for k, v in new.items():
            old_of[pool[v].pop(0)] = k
        q.explanation = _remap(q.explanation, old_of)
        q.options, q.correct_answer = new, target
    return len(mov)
