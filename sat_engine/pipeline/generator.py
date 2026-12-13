"""Generate one original SATQuestion from a slot's abstract blueprint."""
from __future__ import annotations

import json
import math
import re
import uuid

from pydantic import ValidationError

from .. import llm
from .. import taxonomy as tx
from ..schema import SATQuestion
from ..visuals import facts, parse_spec, render_svg
from .planner import TOPICS

SKILL_STEM_FORMS = tx.SKILL_STEM_FORMS
TOPIC_HELP = {"literature": "fiction, poetry or literary prose", "history_social_studies": "history, civics, economics, sociology, psychology, geography",
              "humanities": "arts, music, architecture, philosophy, linguistics, cultural criticism", "science": "natural, physical, life or earth science, technology"}
CONTEXT_HELP = {"pure_math": "abstract, no story", "science": "a science scenario", "social_science": "a social-studies scenario (survey, population, economics, history, civics)",
                "real_life": "a real-world scenario (money, travel, sports, cooking, work)"}

SYSTEM = ("You are a veteran College Board Digital SAT item writer. You write ORIGINAL practice questions in the exact "
          "style of the official Digital SAT. Use fresh topics and fresh numbers; every question must be ORIGINAL: never copy, reproduce or paraphrase real exam "
          "text. Exactly one option is correct and every other option is demonstrably wrong. Reply with a single JSON "
          "object only (no markdown, no prose).")

RW_STEMS = {
    "Words in Context": "Which choice completes the text with the most logical and precise word or phrase?",
    "Text Structure and Purpose": "Which choice best states the main purpose of the text? (or: best describes the overall structure of the text)",
    "Cross-Text Connections": ("put both texts in the passage as 'Text 1: ...' and 'Text 2: ...' separated by a blank line; stem: "
                               "'Based on the texts, how would the author of Text 2 most likely respond to the claim in Text 1?'"),
    "Central Ideas and Details": "Which choice best states the main idea of the text? (or a detail question: 'According to the text, what ...?')",
    "Command of Evidence": ("Which finding, if true, would most directly support (or weaken) the claim? Or, with data, 'Which choice most "
                            "effectively uses data from the table to complete the statement?' (put the table rows in the passage as plain text)"),
    "Inferences": "Which choice most logically completes the text?",
    "Boundaries": ("Which choice completes the text so that it conforms to the conventions of Standard English? "
                   "(options differ in punctuation: commas, semicolons, colons, dashes, periods)"),
    "Form, Structure, and Sense": ("Which choice completes the text so that it conforms to the conventions of Standard English? "
                                   "(options differ in verb form, agreement, pronoun case, modifier placement)"),
    "Rhetorical Synthesis": ("While researching a topic, a student has taken the following notes: (3-5 bullet points in the passage). "
                             "Stem: 'The student wants to ... Which choice most effectively uses relevant information from the notes to accomplish this goal?'"),
    "Transitions": "Which choice completes the text with the most logical transition?",
}

RW_RULES = (
    "R&W rules: ONE short self-contained passage of about 25-150 words (literature, science, history or social science; "
    "vary topics; use advanced, precise vocabulary). NEVER refer to line numbers, 'underlined' text, or 'as used in line X'; "
    "for blanks use '______' inside the passage. Use the official stem wording for this skill. Four plausible, "
    "grammatically parallel, similar-length options; each wrong option must fail for a specific reason that follows the "
    "distractor types given (e.g. too extreme, out of scope, partly true, reverses the relationship, near-synonym with wrong "
    "connotation). Calibrate difficulty: easy = one clear clue; medium = needs careful reading; hard = subtle inference and "
    "close distractors that a careless reader finds tempting. The explanation must say why the key is right AND why each "
    "wrong option is wrong (one clause each).")
MATH_RULES = (
    "Math rules: realistic SAT contexts, clean numbers; passage must be null and the full problem is in the stem. Exactly "
    "one correct answer; compute it carefully and double-check. Wrong options must be results of typical student "
    "errors (sign slip, wrong operation, forgetting a step). Calibrate: easy = 1 step; medium = 2-3 steps; hard = multi-step "
    "or abstract reasoning. For a student-produced response the answer must be a single number (integer, decimal or simple "
    "fraction like 7/2), never a range, expression or unit. The explanation must show the solution steps and, for MCQ, "
    "name the error behind each wrong option. For a student-produced response there are NO answer choices: never mention 'choices', 'options' or 'wrong answers' in the explanation, and use null (not a string) for passage and options.")
EVIDENCE_RULE = (
    "Command of Evidence at this difficulty requires INFERENCE: the correct choice must paraphrase or logically entail the "
    "claim, never echo the passage's wording; the passage should supply evidence the student must interpret, and distractors "
    "should reuse passage words while failing to support (or while reversing) the claim.")

FIGURE_EXAMPLES = {
    "function_graph": {"kind": "function_graph", "curves": [{"type": "quadratic_vertex", "a": 1, "h": 2, "k": -4, "label": "f"}], "points": [{"x": 2, "y": -4, "label": "V"}], "x_label": "x", "y_label": "y"},
    "scatter_with_line": {"kind": "scatter_with_line", "points": [[1, 2], [2, 4.1], [3, 5.9], [4, 8.2]], "x_label": "Hours", "y_label": "Score"},
    "bar_chart": {"kind": "bar_chart", "categories": ["A", "B", "C"], "values": [3, 7, 5], "y_label": "Count"},
    "histogram": {"kind": "histogram", "bin_edges": [0, 10, 20, 30], "counts": [4, 9, 2]},
    "dot_plot": {"kind": "dot_plot", "values": [1, 2, 2, 3, 3, 3, 5]},
    "table": {"kind": "table", "columns": ["Year", "Sales"], "rows": [["2020", 15.5], ["2021", 20]]},
    "number_line": {"kind": "number_line", "min": -5, "max": 5, "points": [{"value": 1, "label": "a", "closed": False}], "intervals": [{"start": 2, "end": None, "start_closed": False}]},
    "coordinate_lines": {"kind": "coordinate_lines", "lines": [{"m": 1, "b": 1}, {"m": -1, "b": 5}]},
    "circle_sector": {"kind": "circle_sector", "radius": 6, "central_angle": 60},
    "triangle": {"kind": "geometry", "shape": "triangle", "sides": [5, 6, 7], "unknown": ["c"]},
    "right_triangle": {"kind": "geometry", "shape": "right_triangle", "a": 3, "b": 4, "hypotenuse": 5, "unknown": ["c"]},
    "circle": {"kind": "geometry", "shape": "circle", "radius": 5, "chord_length": 6},
    "rectangle": {"kind": "geometry", "shape": "rectangle", "width": 8, "height": 6, "diagonal": 10},
    "angles": {"kind": "geometry", "shape": "angles", "ray_angles": [0, 50, 180], "labels": [{"rays": [0, 1], "value": 50}, {"rays": [1, 2], "text": "x"}]},
    "parallel_lines": {"kind": "geometry", "shape": "parallel_lines", "transversal_angle": 65, "labels": [{"pos": 1, "value": 65}, {"pos": 6, "text": "x"}]},
}


def coerce_spec(spec):
    """LLMs often return the figure as a JSON string or wrapped as {"spec": {...}}."""
    if isinstance(spec, str):
        try:
            spec = json.loads(spec)
        except json.JSONDecodeError as e:
            raise ValueError(f"figure is not valid JSON: {e}") from e
    if isinstance(spec, list) and len(spec) == 1:
        return coerce_spec(spec[0])
    if isinstance(spec, dict) and "kind" not in spec and isinstance(spec.get("spec"), (dict, str)):
        return coerce_spec(spec["spec"])
    if not isinstance(spec, dict):
        raise ValueError("figure must be a JSON object (a dict, not a string/list) with a 'kind' field")
    return spec


CURVE_ALIASES = {"absolute_value": "absolute", "abs": "absolute", "absolute value": "absolute", "line": "linear",
                 "quadratic": "quadratic_vertex", "exp": "exponential"}


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _widen(spec: dict, key: str, vals) -> None:
    """Grow spec[key] = [lo, hi] (default [-10, 10]) so every value in vals is inside, with a margin of 1."""
    vals = [v for v in vals if _num(v)]
    r = spec.get(key, [-10, 10])
    if not vals or not (isinstance(r, list) and len(r) == 2 and all(map(_num, r))):
        return
    lo, hi = r
    spec[key] = [lo if min(vals) >= lo else math.floor(min(vals)) - 1, hi if max(vals) <= hi else math.ceil(max(vals)) + 1]


def _fix_curve(c: dict) -> None:
    """Rename legacy/alias keys when the strict key is absent; the numbers (hence the drawn curve) are unchanged."""
    t = c.get("type")
    if t == "exponential":
        for old in ("b", "growth_factor"):
            if "base" not in c and old in c:
                c["base"] = c.pop(old)
    elif t == "linear":
        for old, new in (("slope", "m"), ("intercept", "b"), ("y_intercept", "b")):
            if new not in c and old in c:
                c[new] = c.pop(old)
    elif t == "quadratic_standard" and "b" not in c and {"h", "k"} <= c.keys() and "c" not in c:
        c["type"] = "quadratic_vertex"  # vertex-form numbers under the wrong type tag
    elif t == "quadratic_vertex" and {"b", "c"} <= c.keys() and not {"h", "k"} & c.keys():
        c["type"] = "quadratic_standard"


def normalize_spec(spec: dict) -> dict:
    """Repair harmless LLM slips: curve-type aliases, ranges that miss marked points / intersections / intercepts."""
    spec = json.loads(json.dumps(spec))  # private copy
    k = spec.get("kind")
    if k == "coordinate_lines":  # one line is a function graph; a bare dict is a one-item list
        ln = spec["lines"] if "lines" in spec else spec.pop("line", None)
        ln = [ln] if isinstance(ln, dict) else ln
        if isinstance(ln, list) and len(ln) == 1 and isinstance(ln[0], dict):
            spec = {**{x: v for x, v in spec.items() if x not in ("lines", "show_intersection")}, "kind": "function_graph",
                    "curves": [{"type": "linear", **ln[0]}]}
            k = "function_graph"
        elif ln is not None:
            spec["lines"] = ln
    for c in spec.get("curves") or []:
        if isinstance(c, dict):
            if c.get("type") in CURVE_ALIASES:
                c["type"] = CURVE_ALIASES[c["type"]]
            _fix_curve(c)
    if k == "function_graph":
        pts = [p for p in spec.get("points") or [] if isinstance(p, dict)]
        xs, ys = [p.get("x") for p in pts], [p.get("y") for p in pts]
        for c in spec.get("curves") or []:
            if isinstance(c, dict) and spec.get("show_intercepts") and c.get("type") == "linear" and _num(c.get("m")) and _num(c.get("b")):
                ys.append(c["b"])
                xs += [-c["b"] / c["m"]] if c["m"] else []
            if isinstance(c, dict) and spec.get("show_intercepts") and c.get("type") == "quadratic_vertex" and all(map(_num, (c.get("a"), c.get("h"), c.get("k")))):
                ys.append(c["a"] * c["h"] ** 2 + c["k"])
        _widen(spec, "x_range", xs), _widen(spec, "y_range", ys)
    elif k == "coordinate_lines":
        ln = [x for x in spec.get("lines") or [] if isinstance(x, dict)]
        if len(ln) >= 2 and all(_num(ln[i].get(f)) for i in (0, 1) for f in ("m", "b")) and ln[0]["m"] != ln[1]["m"]:
            x = (ln[1]["b"] - ln[0]["b"]) / (ln[0]["m"] - ln[1]["m"])
            _widen(spec, "x_range", [x]), _widen(spec, "y_range", [ln[0]["m"] * x + ln[0]["b"]])
    elif k == "scatter_with_line":
        pts = [p for p in spec.get("points") or [] if isinstance(p, list) and len(p) == 2]
        if spec.get("x_range"):
            _widen(spec, "x_range", [p[0] for p in pts])
        if spec.get("y_range"):
            _widen(spec, "y_range", [p[1] for p in pts])
    return spec


def _numbers(o):
    if isinstance(o, bool):
        return
    if isinstance(o, (int, float)):
        yield float(o)
    elif isinstance(o, dict):
        for v in o.values():
            yield from _numbers(v)
    elif isinstance(o, (list, tuple)):
        for v in o:
            yield from _numbers(v)


def check_facts(claimed, spec: dict) -> None:
    """Every figure value the question relies on must exist among the computed facts.

    figure_values may be omitted (the answer then does not depend on values read off the figure)."""
    if not claimed:
        return
    fx = facts(spec)
    known = list(_numbers(fx))
    if not isinstance(claimed, dict):
        raise ValueError("figure_values must be an object of numbers (or omitted)")
    for k, v in claimed.items():
        try:
            ok = any(abs(float(v) - n) <= 1e-3 * max(1, abs(n)) for n in known)
        except (TypeError, ValueError):
            ok = False
        if not ok:
            raise ValueError(f"figure value {k}={v} not supported by figure facts. The figure's computed facts are: "
                             f"{json.dumps(fx, separators=(',', ':'))[:500]}. Use only numbers from these facts, or omit figure_values "
                             "if the answer does not depend on values read off the figure")


def build_prompt(slot) -> str:
    bp = slot.blueprint
    mcq = bp.get("answer_type", "mcq") != "grid_in"
    rw = slot.section == "rw"
    shape = {
        "passage": "string (25-150 words, self-contained)" if rw else "null",
        "stem": "string",
        "options": "{A,B,C,D} strings" if mcq else "null (student-produced response)",
        "correct_answer": "letter A-D" if mcq else "a single number or fraction like 7/2",
        "explanation": "string"}
    lo, hi = tx.DIFFICULTY_BANDS[slot.difficulty]
    shape["tags"] = f"list of 1-{tx.MAX_TAGS} short lowercase snake_case English keywords"
    shape["difficulty_score"] = f"integer {lo}-{hi} (1-7 official scale: easy 1-3, medium 4-5, hard 6-7)" + (f"; aim for {slot.target_difficulty_score}" if slot.target_difficulty_score else "")
    if rw:
        shape["passage_topic"] = " | ".join(tx.PASSAGE_TOPICS)
        shape["passage_genre"] = " | ".join(tx.PASSAGE_GENRES)
        sf = SKILL_STEM_FORMS.get(slot.skill, ())
        if len(sf) > 1:
            shape["stem_form"] = " | ".join(sf)
        shape["distractor_types"] = f"list of 1-3 ways the WRONG options are wrong, from: {' | '.join(tx.DISTRACTOR_TYPES)}"
    else:
        shape["math_topic"] = " | ".join(tx.MATH_TOPICS.get(slot.skill, ()))
        shape["context"] = " | ".join(tx.CONTEXTS)
        shape["solve_steps"] = f"integer {tx.SOLVE_STEPS_RANGE[0]}-{tx.SOLVE_STEPS_RANGE[1]} (number of solution steps)"
    targets = []
    if slot.target_passage_topic:
        targets.append(f"passage_topic = {slot.target_passage_topic} ({TOPIC_HELP[slot.target_passage_topic]})")
    if slot.target_math_topic:
        targets.append(f"math_topic = {slot.target_math_topic}")
    if slot.target_context:
        targets.append(f"context = {slot.target_context} ({CONTEXT_HELP[slot.target_context]})")
    if slot.target_difficulty_score:
        targets.append(f"difficulty_score = {slot.target_difficulty_score}")
    meta_rule = ("\nRequired metadata: output the extra JSON fields exactly as listed in the shape, English only, using ONLY the listed values."
                 + (" The question MUST match these targets: " + "; ".join(targets) + "." if targets else ""))
    extra = ""
    if slot.needs_visual:
        shape["figure"] = "a JSON OBJECT (not a string) figure spec"
        shape["figure_values"] = ("object of numbers read off the figure that the answer relies on (omit or {} if the answer does not depend on read-off values); each must be a number the figure spec determines exactly (given, intercept, vertex, sum, difference, min, max, total), never an estimate")
        kinds = [bp["visual_kind"]] if bp.get("visual_kind") in FIGURE_EXAMPLES else list(FIGURE_EXAMPLES)
        extra = ("\nThe stem must refer to the figure (e.g. 'The graph shown...'). Valid figure kinds with a compact example each; "
                 "pick the one that fits and copy its exact field names: "
                 + "; ".join(f"{k}: {json.dumps(FIGURE_EXAMPLES[k], separators=(',', ':'))}" for k in kinds))
    rules = RW_RULES + f"\nOfficial stem for this skill: {RW_STEMS.get(slot.skill, '')}" if rw else MATH_RULES
    if rw and slot.skill == "Command of Evidence" and slot.difficulty in ("medium", "hard"):
        rules += "\n" + EVIDENCE_RULE
    if rw and slot.skill in ("Boundaries", "Form, Structure, and Sense"):
        rules += ("\nConventions: exactly one option is grammatical; each of the three others must violate one named rule "
                  "(subject-verb agreement, tense consistency, parallelism, punctuation, pronoun case, modifier placement). "
                  "Check every distractor really is ungrammatical in context (e.g. do not offer two acceptable verb forms).")
    if slot.needs_visual:
        extra += ("\nFigure rules: scatter_with_line needs at least 3 (ideally 6-10) points; function curve types are exactly "
                  "linear {m,b}, quadratic_vertex {a,h,k}, quadratic_standard {a,b,c}, exponential {a,base,c} (y=a*base^x+c; the field is 'base', not 'b'), "
                  "absolute {a,h,k}; coordinate_lines needs 2-3 lines (for one line use function_graph); every marked point must lie inside x_range/y_range.")
    if mcq:
        rules += ("\nOption balance: all four options must match in length, specificity, structure and grammatical form "
                  "(each within +-15% of the correct option's length); the correct option must NOT be the longest or most detailed.")
        if slot.target_key_letter:
            rules += (f" Put the correct answer at letter {slot.target_key_letter}: correct_answer must be \"{slot.target_key_letter}\", "
                      "and the explanation refers to the options by their actual letters.")
    setting = ""
    fixed = slot.target_passage_topic or slot.target_context
    if slot.topic and slot.target_context != "pure_math":
        setting = (f"\nSetting/topic for this item ({'optional hint, ignore it if it does not fit the required metadata' if fixed else 'use it'}, stay original): {slot.topic}."
                   + (f" Number seeds to build on (vary freely): {', '.join(map(str, slot.numbers))}." if slot.section == "math" and slot.numbers else ""))
    return (f"Section: {slot.section}; domain: {slot.domain}; skill: {slot.skill}; difficulty: {slot.difficulty}; module {slot.module}.\n"
            f"Abstract pattern (do not copy any source wording): stem pattern={bp.get('stem_pattern')}; "
            f"passage genre={bp.get('passage_genre')}; reasoning steps={bp.get('reasoning_steps')}; "
            f"distractor types={bp.get('distractor_types')}; answer type={'mcq' if mcq else 'grid_in'}.\n"
            f"{rules}{meta_rule}{extra}{setting}\n"
            f"Write a brand-new question on a new topic with new numbers. JSON shape: {json.dumps(shape)}")


def _enum(d: dict, key: str, allowed) -> str:
    v = re.sub(r"[^a-z0-9]+", "_", str(d.get(key) or "").strip().lower()).strip("_")
    if v not in allowed:
        raise ValueError(f"{key} {d.get(key)!r} is missing or not allowed; use exactly one of: {', '.join(allowed)}")
    return v


def _int_in(d: dict, key: str, lo: int, hi: int) -> int:
    try:
        n = int(d.get(key))
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{key} must be an integer {lo}-{hi}") from None
    if not lo <= n <= hi:
        raise ValueError(f"{key} {n} must be an integer {lo}-{hi}")
    return n


def _soft(fn, *a, default=None):
    """Optional metadata: a missing/invalid value becomes `default` (the backfill classifier fills it later); never rejects the question."""
    try:
        return fn(*a)
    except ValueError:
        return default


def meta_fields(slot, d: dict) -> dict:
    """Validate the model-assigned metadata of a NEW question (derived fields are never read from the model).
    REQUIRED (they drive balance): passage_topic, math_topic, context. SOFT (missing -> None / 'other', no rejection): tags, distractor_types,
    solve_steps, passage_genre. difficulty_score is clamped into the band of the slot's difficulty."""
    out = {}
    if slot.section == "rw":
        out["passage_topic"] = _enum(d, "passage_topic", tx.PASSAGE_TOPICS)
        out["passage_genre"] = _soft(_enum, d, "passage_genre", tx.PASSAGE_GENRES, default="other")
        sf = SKILL_STEM_FORMS.get(slot.skill, tx.STEM_FORMS)
        out["stem_form"] = sf[0] if len(sf) == 1 else _enum(d, "stem_form", sf)
        dt = d.get("distractor_types")
        dt = dt if isinstance(dt, list) else [dt] if dt else []
        got = list(dict.fromkeys(x for x in (_soft(_enum, {"distractor_types": x}, "distractor_types", tx.DISTRACTOR_TYPES) for x in dt) if x))[:3]
        out["distractor_types"] = got or None
    else:
        out["math_topic"] = _enum(d, "math_topic", tx.MATH_TOPICS.get(slot.skill, ()))
        out["context"] = _enum(d, "context", tx.CONTEXTS)
        out["solve_steps"] = _soft(_int_in, d, "solve_steps", *tx.SOLVE_STEPS_RANGE)
    tags = d.get("tags")
    tags = [re.sub(r"[^a-z0-9]+", "_", str(x).strip().lower()).strip("_")[:40] for x in tags] if isinstance(tags, list) else []
    out["tags"] = list(dict.fromkeys(t for t in tags if t))[:tx.MAX_TAGS] or None
    lo, hi = tx.DIFFICULTY_BANDS[slot.difficulty]
    n = _int_in(d, "difficulty_score", 1, 10)  # tolerant parse: a model may still answer on the old 1-10 scale
    if n > tx.DIFFICULTY_BANDS["hard"][1]:  # 8-10 is the old scale: map by legacy rank logic, else fall back to the planner target (never clamp to the band edge)
        m = tx.legacy_score(n, slot.difficulty)
        n = m if lo <= m <= hi else (slot.target_difficulty_score or (lo + hi) // 2)
    out["difficulty_score"] = min(hi, max(lo, n))
    return out


def target_mismatch(slot, q) -> str:
    """Feedback text when the produced passage_topic / math_topic / context differ from the slot targets, else ''."""
    bad = [f"{f} must be {t!r} (you wrote {getattr(q, f)!r})" for f, t in (("passage_topic", slot.target_passage_topic),
           ("math_topic", slot.target_math_topic), ("context", slot.target_context)) if t and getattr(q, f) != t]
    return "; ".join(bad) + ". Rewrite the question so that it truly matches the required metadata" if bad else ""


def generate(slot, providers=None, qid: str | None = None, feedback: str | None = None) -> SATQuestion:
    prompt = build_prompt(slot) + (f"\nPrevious attempt rejected: {feedback}. Fix this." if feedback else "")
    if feedback and "too similar" in feedback:  # steer away from the rejected topic instead of re-rolling the same one
        prompt += ("\nChoose a completely different topic, scenario and sentence structure; suggested topic: "
                   f"{TOPICS[(slot.index * 7 + len(feedback)) % len(TOPICS)]}.")
    d = llm.generate_json(prompt, system=SYSTEM, providers=providers)
    visual = None
    if slot.needs_visual:
        spec = normalize_spec(coerce_spec(d.get("figure")))
        try:
            parse_spec(spec)
        except ValidationError as e:  # compact message: the default one is a wall of union names
            raise ValueError("invalid figure spec: " + "; ".join(
                f"{'.'.join(map(str, x['loc'][1:]))}: {x['msg']}" for x in e.errors()[:4])) from e
        check_facts(d.get("figure_values"), spec)
        visual = {"spec": spec, "svg": render_svg(spec)}
    ans = str(d.get("correct_answer", "")).strip()
    return SATQuestion(
        id=qid or uuid.uuid4().hex, section=slot.section, module=slot.module, difficulty=slot.difficulty,
        domain=slot.domain, skill=slot.skill, passage=d.get("passage"), stem=d.get("stem", ""),
        answer_type="grid_in" if slot.blueprint.get("answer_type") == "grid_in" else "mcq",
        options=d["options"] if isinstance(d.get("options"), dict) and d["options"] else None, correct_answer=ans.upper() if len(ans) == 1 else ans,
        explanation=d.get("explanation", ""), visual=visual, **meta_fields(slot, d),
        meta={"blueprint_id": slot.blueprint.get("id"), **llm.last_used()})
