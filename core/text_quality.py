"""Cheap local quality heuristics (no network, no LLM): answer-key consistency, language leakage, schema-echo entities.

All are heuristics: they only ever REJECT for regeneration (a false positive costs one retry, never data).
Env switches (default on): ANSWER_KEY_CHECK, LANG_LEAK_CHECK.
"""

from __future__ import annotations

import os
import re
from typing import Any, List, Mapping, Optional

from core.question_ledger import normalize

_OFF = ("0", "false", "no", "off")
_TOKEN = re.compile(r"\w+")
_EN_STOP = frozenset(
    "the and for with that this from are was were has have had not but its their his her you your into than then "
    "also which what who whom whose when where why how one all any can may use used".split()
)
_TR_STOP = frozenset(
    "ve bir bu şu için ile olan olarak değil daha çok gibi ama veya kadar sonra önce hangi hangisi yani olduğu bunun "
    "ise çünkü ancak tarafından nedir nerede kimdir vardır yoktur".split()
)
_STRONG_TR = set("ğışİĞŞ")
_WEAK_TR = set("çöüÇÖÜ")
_ECHO = re.compile(r"\d\s*-\s*\d|\bkelime|\.\.\.|\be\.g\.|\bör\.|\bglobal\s*,|\bwords\b|[<>{}\[\]]", re.I)


def _enabled(name: str) -> bool:
    return os.getenv(name, "1").strip().lower() not in _OFF


def answer_key_check_enabled() -> bool:
    return _enabled("ANSWER_KEY_CHECK")


def lang_leak_check_enabled() -> bool:
    return _enabled("LANG_LEAK_CHECK")


def _tokens(text: Any) -> List[str]:
    return [t for t in _TOKEN.findall(normalize(text)) if (len(t) >= 3 or t.isdigit()) and t not in _EN_STOP]


def looks_turkish(text: Any) -> bool:
    raw = str(text or "")
    words = [w for w in _TOKEN.findall(raw.casefold())]
    if not words:
        return False
    stop = sum(w in _TR_STOP for w in words)
    score = 2 * sum(c in _STRONG_TR for c in raw) + sum(c in _WEAK_TR for c in raw)
    if len(words) <= 6:  # keyword / entity / short hint
        return stop >= 1 or score >= 4
    return stop >= 2 or (stop >= 1 and score >= 2) or score >= 6


def clean_topic_entity(value: Any) -> Optional[str]:
    """The entity if it looks like a real 1-4 word English name, else None (schema echo, too long, Turkish...)."""
    text = " ".join(str(value or "").split())
    if len(text) < 3 or len(text) > 40 or len(text.split()) > 5 or text.count(",") >= 2:
        return None
    if _ECHO.search(text) or looks_turkish(text):
        return None
    return text


_LEAK_FIELDS = ("question", "explanation", "hint", "keyword", "distractor_trap_note", "simplified_question")


def language_leaks(content: Mapping[str, Any]) -> List[str]:
    """Names of English-content fields that look Turkish."""
    found = [f for f in _LEAK_FIELDS if looks_turkish(content.get(f))]
    fallback = content.get("binary_fallback")
    if isinstance(fallback, Mapping) and looks_turkish(fallback.get("statement")):
        found.append("binary_fallback.statement")
    return found


_LETTER_CLAIM = re.compile(
    r"\b(?i:correct\s+(?:answer|option|choice)\s+is|the\s+answer\s+is|answer\s*:|correct\s*:)\s*(?i:option\s+|choice\s+)?\(?([A-D])\)?"
    r"(?=\s*(?:[.,;:!)\]]|$)|\s+(?:is|because|since|as)\b|\s+[-–—])"
)


def explanation_letter_mismatch(content: Mapping[str, Any], correct_letter: str) -> Optional[str]:
    """'The correct answer is A' in the explanation/hint while the key says B (pilot question 32)."""
    options = content.get("options")
    option_texts = [str(v) for v in options.values()] if isinstance(options, Mapping) else []
    for field in ("explanation", "hint"):
        for match in _LETTER_CLAIM.finditer(str(content.get(field) or "")):
            letter = match.group(1)
            # "The answer is C" may be vitamin C / grade A: unsure -> do not reject when an option text contains that bare letter
            if letter != correct_letter and not any(re.search(rf"\b{letter}\b", t) for t in option_texts):
                return f"{field} names option {match.group(1)} but the key is {correct_letter}"
    return None


def _hit(token: str, explanation: set) -> bool:
    return token in explanation or (len(token) >= 5 and any(e.startswith(token[:5]) for e in explanation))


def answer_key_mismatch(content: Mapping[str, Any], correct_letter: str) -> Optional[str]:
    """The explanation never mentions the marked answer's distinctive words but clearly names another option's."""
    options = content.get("options")
    if not isinstance(options, Mapping) or correct_letter not in options:
        return None
    explanation = set(_tokens(content.get("explanation")))
    if not explanation:
        return None
    toks = {k: set(_tokens(v)) for k, v in options.items() if v}
    if correct_letter not in toks:
        return None

    def distinctive(letter: str) -> set:
        return toks[letter] - set().union(*(t for k, t in toks.items() if k != letter))

    own = distinctive(correct_letter)
    if not own or any(_hit(t, explanation) for t in own):
        return None
    for letter in toks:
        if letter == correct_letter:
            continue
        other = distinctive(letter)
        if other and sum(_hit(t, explanation) for t in other) >= max(1, (len(other) + 1) // 2):
            return f"marked {correct_letter} but the explanation supports {letter}"
    return None
