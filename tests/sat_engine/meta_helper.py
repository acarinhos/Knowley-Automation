"""Mock-LLM helper: the metadata a well-behaved generator model returns for a build_prompt() prompt (targets honoured when present)."""
import re

from sat_engine import taxonomy as tx


def meta_for_prompt(prompt: str, **override) -> dict:
    g = lambda pat, default=None: (m[1] if (m := re.search(pat, prompt)) else default)  # noqa: E731
    sec, skill, diff = g(r"Section: (\w+);"), g(r"skill: ([^;]+);"), g(r"difficulty: (\w+);", "easy")
    lo, hi = tx.DIFFICULTY_BANDS[diff]
    d = {"tags": ["mock_tag"], "difficulty_score": int(g(r"difficulty_score = (\d+)", lo)) if lo <= int(g(r"difficulty_score = (\d+)", lo)) <= hi else lo}
    if sec == "rw":
        d.update(passage_topic=g(r"passage_topic = (\w+)", "science"), passage_genre="essay", distractor_types=["too_extreme", "partial_truth"],
                 stem_form="evidence_textual")
    else:
        d.update(math_topic=g(r"math_topic = (\w+)", (tx.MATH_TOPICS.get(skill) or ("x",))[0]), context=g(r"context = (\w+)", "pure_math"), solve_steps=2)
    return {**d, **override}
