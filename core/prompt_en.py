"""Compact, ALL-English generation prompt used only while TRANSLATION_ENGLISH_ONLY=1 (COMPACT_EN_PROMPT=0 turns it off).

Why: the multilingual prompt is Turkish (~17k chars, ~6.9k tokens on Groq/Cohere); in the 50-question pilot the models
answered in Turkish 109 times (language_leak) and 82% of generation responses were rejected. This template is English
end to end, ~1/3 the size, and asks the model for a FLAT, SHORT JSON (only what it must invent); the code fills every
plan-derived field (categories, scope, country, difficulty labels/meta/profile, ...) in `expand_compact_payload`, which
returns the same full payload shape the rest of the pipeline already validates. The multilingual prompt is untouched.
"""

from __future__ import annotations

import os
import re
from typing import Any, Dict, List, Optional

from config.categories_config import CATEGORIES_META
from core.english_only import english_only_enabled
from core.question_types import BLANK_MARKER, FILL_BLANK, MULTIPLE_CHOICE, QUESTION_TYPES, TRUE_FALSE

AVOID_MARK = "AVOID (already used):"
_FOCUS_MARK = "ODAK NOKTALARI & REHBER:"
_OFF = ("0", "false", "no", "off")


def compact_prompt_enabled() -> bool:
    return english_only_enabled() and os.getenv("COMPACT_EN_PROMPT", "1").strip().lower() not in _OFF


def max_output_tokens() -> int:
    """Output cap for the flat JSON (~350-450 tokens; Groq reasoning models also spend it): prompt + this must fit Groq's ~7-8k TPM."""
    try:
        return max(400, int(os.getenv("GEN_COMPACT_MAX_TOKENS", "") or 1300))
    except ValueError:
        return 1300


SYSTEM_PROMPT_EN = """You write ONE fair, iconic trivia question at a time (Who Wants to Be a Millionaire / Jeopardy / Trivial Pursuit level).
Write EVERY text field in English. Category names and guide notes you receive may be Turkish: they are topic hints only; never answer in Turkish.
Rules:
- Start from the basics of general culture: capitals, flags, best-known rivers/mountains, founders, basic formulas, legendary athletes, world-famous works. Even Hard (9-10) questions must be about things a general audience can recognize; no niche academic footnotes.
- Question stem: ONE sentence, max 20-25 words (150 characters). No paragraphs, filler, institution or medal names, law numbers or encyclopedic detail; ask the best-known defining feature.
- Never base a question on official documents (strategy paper, action plan, development report, law article, regulation, official gazette, ministry decision, budget, roadmap, circular).
- Self-check: would this be fair on a quiz show, or is it a government document? If the latter, discard it and ask about the topic's world-famous iconic side.
- Exactly 4 options (A-D) of similar form and length; exactly ONE is correct; the other three are plausible but clearly wrong.
- The explanation must agree with correct_answer; if it names a letter, it is that same letter.
Good: "Which river carries the most water and flows into the Atlantic Ocean?" (Amazon). Bad: "According to a national geographic institute's hydrology report, which river ...?"
Return ONLY one valid JSON object that follows the given schema. No markdown."""

_LEVEL_EN = {"Kolay": "Easy", "Orta": "Medium", "Zor": "Hard"}
_DIFFICULTY_RULE = (
    "Difficulty = how many people in the target audience know it: Easy 1-4 (everyone knows), "
    "Medium 5-8 (widely known, beyond the basics), Hard 9-10 (needs real interest, still general-knowledge)."
)

_TYPE_RULES = {
    MULTIPLE_CHOICE: "",
    FILL_BLANK: (
        f"TYPE fill_blank: `question` is ONE sentence with EXACTLY ONE blank written as {BLANK_MARKER} (five underscores) in the place of the answer; "
        "`simplified_question` keeps the same blank. Exactly 4 options (A-D), each a word or short phrase that fits the blank grammatically; ONLY one is factually right. "
        "The sentence must be understandable and must not give the answer away."
    ),
}


def _clean(text: Any) -> str:
    return " ".join(str(text or "").split())


def digest_context(algorithm_context: Optional[str], limit: Optional[int] = None) -> str:
    """Keep only what steers the topic: the sheet focus/guide lines (capped) and the avoid-list. Drops sheet name, algorithm
    version, credit weights, pool text (pure noise for the model; ~100-200 tokens)."""
    text = str(algorithm_context or "").strip()
    if not text:
        return ""
    try:
        limit = limit or max(200, int(os.getenv("COMPACT_CONTEXT_CHARS", "") or 700))
    except ValueError:
        limit = 700
    avoid = ""
    for mark in (AVOID_MARK, "Bu alt kategoride daha önce"):
        idx = text.find(mark)
        if idx != -1:
            text, avoid = text[:idx], text[idx:]
            break
    focus = text.split(_FOCUS_MARK, 1)[1] if _FOCUS_MARK in text else ""
    focus = _clean(focus.replace("\n- ", " | "))
    if len(focus) > limit:
        focus = focus[:limit].rsplit(" ", 1)[0] + "..."
    out = f"Topic guide (hints, may be Turkish; do not write Turkish): {focus.lstrip('| ').strip()}\n" if focus else ""
    return out + (_clean(avoid) + "\n" if avoid.strip() else "")


def build_prompt_en(
    primary_category: str,
    target_subcategory: Optional[str] = None,
    secondary_category: Optional[str] = None,
    target_country: Optional[str] = None,
    target_country_code: Optional[str] = None,
    target_country_credit: Optional[int] = None,
    scope: Optional[str] = "global",
    is_global_eligible: bool = True,
    base_difficulty: Optional[str] = None,
    target_score: Optional[int] = None,
    languages: Optional[List[str]] = None,  # accepted for build_prompt parity; output is always English
    algorithm_context: Optional[str] = None,
    visual_question: bool = False,
    target_global_difficulty: Optional[str] = None,
    target_global_score: Optional[int] = None,
    question_type: str = MULTIPLE_CHOICE,
    true_false_answer: Optional[bool] = None,
) -> str:
    if question_type not in QUESTION_TYPES:
        raise ValueError(f"Bilinmeyen soru tipi: {question_type}")
    from core.difficulty_balancer import DifficultyBalancer

    diff = DifficultyBalancer.normalize_level(base_difficulty) if base_difficulty else "Orta"
    if target_score is None:
        target_score = DifficultyBalancer.validate_and_clamp_score(diff)
    country = target_country or "Global"
    is_local = bool(scope and scope.lower() == "local")
    tf = question_type == TRUE_FALSE
    noun = {MULTIPLE_CHOICE: "multiple-choice question", TRUE_FALSE: "true/false statement", FILL_BLANK: "fill-in-the-blank question"}[question_type]

    if target_subcategory:
        sub_line = f"Sub-category (REQUIRED, stay strictly inside it): {target_subcategory}"
    else:
        subs = list(CATEGORIES_META.get(primary_category, {}).get("sub_categories", {}))
        sub_line = "Sub-category: free choice" + (f" among: {', '.join(subs)}" if subs else "")
    cat_line = f"Category: {primary_category}" + (f" + {secondary_category} (blend both)" if secondary_category else "")
    scope_line = (
        f"Scope: LOCAL for {country}: its own history, culture and internal affairs." if is_local
        else "Scope: GLOBAL: known to a worldwide general audience."
        + (f" Focus country {country}: only its universal achievements and global impact." if country != "Global" else "")
    )
    parts = [
        f"Create ONE {noun} in English.",
        cat_line, sub_line, scope_line,
        f"Target difficulty: {_LEVEL_EN.get(diff, diff)} ({target_score}/10) for " + (f"{country}'s audience. " if country != "Global" else "a worldwide audience. ") + _DIFFICULTY_RULE,
    ]
    if is_global_eligible and not (target_global_difficulty and target_global_score is not None):
        parts.append("Also rate `difficulty_global_score` (1-10) for a worldwide audience.")
    if visual_question:
        parts.append(
            "VISUAL: the question must be answerable only by looking at a famous, widely recognizable image (person, landmark, artwork, animal, object); "
            "never abstract concepts, formulas or text-heavy documents. The stem says \"In this image...\" and never names the answer. "
            "`question_image_search_query`: short English Wikimedia Commons query starting with the answer's exact English name (e.g. \"Michael Jackson photograph\"). "
            "`question_image_alt_text`: English description of visible features that does not name the answer."
        )
    rule = _TYPE_RULES.get(question_type, "")
    if tf:
        if true_false_answer is None:
            verdict, answer_rule = "about half the time true and half false", 'Set `correct_answer` to "A" (true) or "B" (false); `binary_fallback.is_true` matches it.'
        else:
            letter = "A" if true_false_answer else "B"
            verdict = "TRUE" if true_false_answer else "FALSE"
            answer_rule = f'Set `correct_answer` = "{letter}"; `binary_fallback.is_true` = {str(true_false_answer).lower()}.'
        rule = (
            'TYPE true_false: `question` is ONE statement (not a question), e.g. "Jupiter is the largest planet in the solar system." '
            '`options` has ONLY "A": "True" and "B": "False" (no C/D); `clarified_options` the same two keys. '
            f"The statement must be {verdict}; a false statement is a plausible true fact with exactly one detail wrong; no clue words like always/never. "
            f"`binary_fallback.statement` repeats the statement. {answer_rule} Both distractor indices and both order fields are null."
        )
    if rule:
        parts.append(rule)
    ctx = digest_context(algorithm_context)
    if ctx:
        parts.append(ctx.rstrip("\n"))

    opts = '{"A": "...", "B": "..."}' if tf else '{"A": "...", "B": "...", "C": "...", "D": "..."}'
    keys = [
        '"question": "stem, max 25 words, English"',
        f'"options": {opts}',
        '"correct_answer": "' + ("A|B" if tf else "A|B|C|D") + '"',
        '"explanation": "1-2 sentences"',
        '"hint": "short clue that does not reveal the answer"',
        '"keyword": "key phrase from the stem"',
        '"distractor_trap_note": "why the strongest wrong option is wrong"',
        '"weakest_distractor_index": ' + ("null" if tf else "1"),
        '"strongest_distractor_index": ' + ("null" if tf else "2"),
        '"option_difficulty_order": ' + ("null" if tf else "[0, 1, 2, 3]"),
        '"logical_order": null',
        '"topic_entity": "main entity, 1-4 words"',
        '"simplified_question": "same fact, simpler wording"',
        f'"clarified_options": {opts}',
        '"binary_fallback": {"statement": "one true/false statement", "is_true": true}',
    ]
    if is_global_eligible and not (target_global_difficulty and target_global_score is not None):
        keys.append('"difficulty_global_score": 5')
    if not target_subcategory:
        keys.append('"sub_categories": ["sub-category name"]')
    if visual_question:
        keys += ['"question_image_search_query": "Answer Name photograph"', '"question_image_alt_text": "visible features only"']
    parts.append("JSON schema (flat; use exactly these keys; plan fields such as category, scope and difficulty labels are added by the system):\n{\n  " + ",\n  ".join(keys) + "\n}")
    if not tf:
        parts.append(
            "Field notes: distractor indices are 0-based (A=0..D=3), both point to WRONG options and differ from each other. "
            "option_difficulty_order lists A-D indices from easiest to hardest to recognize (null if unreliable). "
            "logical_order: a 0-3 permutation only if the options have a natural chronological/numeric order, else null. "
            "topic_entity: the ONE main proper noun or concept of the question (English, no commas or explanations), even if the answer is something else. "
            "clarified_options: the same A-D keys with clearer wording; never change the answer or add hints."
        )
    return "\n".join(parts) + "\n"


def _keyword_fallback(topic: Any, options: Any, answer: Any) -> Optional[str]:
    """topic_entity as keyword, unless it IS the correct option (would give the answer away); else None -> normal retry path."""
    from core.topic_diversity import canon

    if not isinstance(topic, str) or not topic.strip():
        return None
    correct = options.get(answer) if isinstance(options, dict) else None
    return None if correct and canon(correct) == canon(topic) else topic


def _int_or_none(value: Any) -> Optional[int]:
    try:
        return None if isinstance(value, bool) else int(float(value))
    except (TypeError, ValueError):
        return None


def expand_compact_payload(
    data: Dict[str, Any],
    *,
    primary_category: str,
    secondary_category: Optional[str],
    target_subcategory: Optional[str],
    scope: str,
    country: Optional[str],
    country_code: str,
    credit: Optional[int],
    global_eligible: bool,
    target_diff: str,
    target_score: int,
    target_global_difficulty: Optional[str],
    target_global_score: Optional[int],
    question_type: str,
    true_false_answer: Optional[bool],
    visual: bool,
    version: str,
) -> Dict[str, Any]:
    """Flat model JSON -> the full payload shape (translations.en + plan fields). Anything not flat is returned unchanged."""
    if not isinstance(data, dict) or "translations" in data or "question" not in data:
        return data
    from core.difficulty_balancer import DifficultyBalancer

    tf = question_type == TRUE_FALSE
    country_name = country or "Global"
    code = country_code or "GL"
    options = data.get("options")
    clarified = data.get("clarified_options")
    if tf:  # padded by the pipeline later; the model may add C/D out of habit
        options = {k: v for k, v in options.items() if k in ("A", "B")} if isinstance(options, dict) else options
        clarified = {k: v for k, v in clarified.items() if k in ("A", "B")} if isinstance(clarified, dict) else clarified
    topic = data.get("topic_entity")
    answer = next((m.group(1) for k in ("correct_answer", "correct_option", "answer", "correct") for m in [re.fullmatch(
        r"\W*(?:(?:OPTION|CHOICE|ANSWER)\s+)?([A-D])\W*", str(data.get(k) or "").strip().upper())] if m), data.get("correct_answer"))
    if tf and true_false_answer is not None:
        answer = "A" if true_false_answer else "B"
    fallback = data.get("binary_fallback")
    if tf and isinstance(fallback, dict) and answer in ("A", "B"):
        fallback = {**fallback, "is_true": answer == "A"}
    content = {
        "question": data.get("question"), "options": options, "explanation": data.get("explanation"),
        "hint": data.get("hint"), "keyword": data.get("keyword") or _keyword_fallback(topic, options, answer),
        "distractor_trap_note": data.get("distractor_trap_note"), "binary_fallback": fallback,
        "simplified_question": data.get("simplified_question"), "clarified_options": clarified,
    }
    content = {k: v for k, v in content.items() if v is not None}

    local_level, local_score = target_diff, target_score
    global_level = global_score = None
    if global_eligible:
        if target_global_difficulty and target_global_score is not None:
            global_level, global_score = target_global_difficulty, target_global_score
        else:
            global_score = _int_or_none(data.get("difficulty_global_score")) or 6
            global_level = DifficultyBalancer.score_to_level(global_score)
            global_score = max(1, min(10, global_score))
    subs = [target_subcategory] if target_subcategory else [s for s in (data.get("sub_categories") or []) if isinstance(s, str)][:1]
    full: Dict[str, Any] = {
        "categories": [primary_category] + ([secondary_category] if secondary_category and secondary_category != primary_category else []),
        "sub_categories": subs,
        "question_image_url": None,
        "is_visual_question": bool(visual),
        "question_image_search_query": data.get("question_image_search_query") if visual else None,
        "question_image_alt_text": data.get("question_image_alt_text") if visual else None,
        "is_combo": secondary_category is not None,
        "scope": scope,
        "target_country": country_name,
        "target_country_code": code,
        "target_country_credit": credit if credit is not None else 10,
        "is_global_eligible": bool(global_eligible),
        "countries": [code],
        "version": version,
        "difficulty_local": local_level,
        "difficulty_local_score": local_score,
        "difficulty_global": global_level,
        "difficulty_global_score": global_score,
        "difficulty_meta": {
            "local": {"level": local_level, "score": local_score, "context_country": country_name},
            "global": {"level": global_level, "score": global_score} if global_level else None,
        },
        "difficulty_profile": {
            "local": {"label": local_level, "score": local_score},
            "global": {"label": global_level, "score": global_score} if global_level else None,
        },
        "question_type": question_type,
        "correct_answer": answer,
        "weakest_distractor_index": None if tf else data.get("weakest_distractor_index"),
        "strongest_distractor_index": None if tf else data.get("strongest_distractor_index"),
        "hint": content.get("hint"),
        "distractor_trap_note": content.get("distractor_trap_note"),
        "keyword": content.get("keyword"),
        "topic_entity": topic,
        "logical_order": None if tf else data.get("logical_order"),
        "option_difficulty_order": None if tf else data.get("option_difficulty_order"),
        "binary_fallback": fallback,
        "base_points": 100,
        "difficulty": global_level if scope == "global" and global_level else local_level,
        "community_distribution": None,
        "supported_languages": ["en"],
        "translations": {"en": content},
    }
    for key in ("_provider", "_quota"):
        if key in data:
            full[key] = data[key]
    return full


def feedback_line(error: Any) -> str:
    """Retry hint appended to the prompt after a rejected attempt (English: the prompt language must not flip back to Turkish)."""
    text = _clean(error)
    if "language_leak" in text or "Turkish" in text:
        return "\n\nPREVIOUS ATTEMPT REJECTED: it contained Turkish text. Write every field strictly in English."
    return "\n\nPREVIOUS ATTEMPT REJECTED (" + re.sub(r"[^\x20-\x7e]", "?", text)[:160] + "). Fix this and return the complete JSON."
