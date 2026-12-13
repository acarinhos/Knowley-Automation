"""Generate one ORIGINAL APQuestion from a slot. The prompt forbids copying College Board material."""
from __future__ import annotations

import uuid

from .. import llm
from .. import taxonomy as tx
from ..schema import APQuestion
from .planner import Slot

SYSTEM = ("You are an experienced AP exam item writer. You write ORIGINAL practice multiple-choice questions in the style and difficulty of the "
          "AP exam for the given course. Every question, passage, source, data set and scenario must be your own creation: NEVER copy, reproduce, "
          "closely paraphrase or recall real College Board / AP exam questions, released exams, practice questions or textbook items, and never quote "
          "copyrighted text. Exactly one option is correct and every other option is demonstrably wrong. Reply with a single JSON object only "
          "(no markdown, no prose).")

STIMULUS_HELP = {
    "none": "No stimulus: stimulus must be null; the stem is self-contained.",
    "text_passage": "stimulus = a short ORIGINAL passage (60-200 words) written by you for this question.",
    "primary_source": ("stimulus = a short ORIGINAL excerpt written in the style of a period document (speech, letter, law, pamphlet, diary, report), "
                       "40-150 words, with a generic attribution line such as a merchant's letter, 1790. Do not quote or closely paraphrase real "
                       "documents or real named authors."),
    "data_table": "stimulus = an ORIGINAL data table as plain text rows (header row, then rows separated by newlines, cells separated by ' | ').",
    "graph_chart": "stimulus = a precise text description of an ORIGINAL graph or chart: type, axis labels and units, and the data points or trend needed to answer.",
    "diagram": "stimulus = a precise text description of an ORIGINAL diagram: labelled parts, arrows, quantities and relations needed to answer.",
    "image_described": "stimulus = a precise text description of an ORIGINAL map, cartoon, photograph or artwork (what is shown, labels, caption) needed to answer.",
    "code_snippet": "stimulus = a short ORIGINAL code snippet as plain text.",
    "equation_set": "stimulus = the ORIGINAL equation(s), function(s) or expression(s) in plain text (for example f(x) = 3x^2 - 2x) needed to answer.",
}
LEVEL_HELP = {"recall": "tests direct knowledge of a concept, term or fact", "application": "applies a concept or procedure to a new situation",
              "analysis": "requires multi-step reasoning, comparison, evaluation or interpreting evidence"}
DIFF_HELP = {"easy": "one clear step or fact; distractors are plainly off", "medium": "needs careful reasoning; distractors are tempting",
             "hard": "multi-step or subtle; distractors reflect real misconceptions and are close to the key"}


def build_prompt(slot: Slot, feedback: str = "") -> str:
    bp = tx.course(slot.course)
    unit = next(u for u in bp["units"] if u["id"] == slot.unit)
    skill = next(s for s in bp["skills"] if s["id"] == slot.skill)
    calc = "A calculator IS allowed, but the item must not depend on a specific calculator." if slot.calculator_allowed else "NO calculator: numbers must be workable by hand."
    return "\n".join([
        "Write 1 original AP multiple-choice question.",
        f"Course: {bp['name']}. Unit: {tx.unit_label(unit)} (unit {unit['number']}). Skill/practice category: {skill['name']}.",
        f"Difficulty: {slot.difficulty} ({DIFF_HELP[slot.difficulty]}). Cognitive level: {slot.cognitive_level} ({LEVEL_HELP[slot.cognitive_level]}).",
        f"Stimulus type: {slot.stimulus_type}. {STIMULUS_HELP[slot.stimulus_type]}", calc,
        f"The question MUST be strictly about unit {unit['number']} ({tx.unit_label(unit)}) and the skill above; never drift into the topic of another unit.",
        "The stem MUST end with an explicit question or instruction (data/tables may sit in the stimulus or the stem, but the question sentence comes last). "
        "Exactly 4 options A-D, one correct. The correct option and the wrong options MUST have similar length (within about 20%) and the same level of detail; "
        "models tend to make the key the longest option: deliberately avoid that, write the key slightly shorter than or equal to the distractors and give every distractor the same detail level as the key; never make the key the longest or most detailed. Never use 'All of the above', 'None of the above', 'Both A and B' or any option that refers to another option. "
        "In the explanation refer to options only as 'Option X' (never 'A and B' lists or bare letters), because options are reordered afterwards. The explanation must say why the key is right and why each other option is wrong.",
        f"distractor_types: 1-3 of {', '.join(tx.DISTRACTOR_TYPES)}. tags: up to {tx.MAX_TAGS} short snake_case English keywords. English only.",
        'JSON: {"stimulus": "text or null", "stem": "...", "options": {"A": "...", "B": "...", "C": "...", "D": "..."}, "correct_answer": "A", '
        '"explanation": "...", "distractor_types": ["..."], "tags": ["..."]}',
        *([f"Previous attempt was rejected: {feedback}. Fix that."] if feedback else [])])


def build_question(slot: Slot, raw: dict, session_id: str = "s", provider: str | None = None, model: str | None = None) -> APQuestion:
    """Combine the LLM's content with the plan slot's labels (labels always come from code, never from the LLM)."""
    d = {k: raw.get(k) for k in ("stimulus", "stem", "options", "correct_answer", "explanation", "distractor_types", "tags")}
    d["distractor_types"] = [x for x in (d["distractor_types"] or []) if x in tx.DISTRACTOR_TYPES][:3] or None
    tags = [t.strip().lower().replace(" ", "_").replace("-", "_") for t in (d["tags"] or []) if isinstance(t, str) and t.strip()]
    d["tags"] = tags[:tx.MAX_TAGS] or None
    d.update(id=f"{session_id}-{slot.index}", course=slot.course, unit=slot.unit, skill=slot.skill, question_type="mcq", stimulus_type=slot.stimulus_type,
             difficulty=slot.difficulty, difficulty_score=slot.difficulty_score, cognitive_level=slot.cognitive_level,
             calculator_allowed=slot.calculator_allowed, order_in_set=slot.index, meta={"provider": provider, "model": model})
    if slot.stimulus_type == "none":
        d["stimulus"] = None
    return APQuestion.model_validate(d)


def generate(slot: Slot, session_id: str | None = None, providers=None, feedback: str = "") -> APQuestion:
    raw = llm.generate_json(build_prompt(slot, feedback), system=SYSTEM, providers=providers)
    if not isinstance(raw, dict):
        raise ValueError("LLM did not return a JSON object")
    used = llm.last_used()
    return build_question(slot, raw, session_id or uuid.uuid4().hex[:8], used.get("provider"), used.get("model"))
