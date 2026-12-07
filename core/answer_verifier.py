"""Optional one-call LLM check that the marked answer is right and consistent with the explanation (QUESTION_VERIFY=1).

Default OFF (extra LLM call per question). Provider order comes from QUESTION_VERIFY_PROVIDERS (default
gemini,groq,nvidia,cohere: cohere last, its monthly request cap is the scarcest; the generating provider is moved to the end; claude is NEVER used unless listed, to protect the subscription limit).
Any verifier failure (limit, outage, bad JSON) skips the check with a warning; only an explicit verdict can reject.
QUESTION_VERIFY_STRICT=1 (default) also rejects "uncertain".
"""

from __future__ import annotations

import logging
import os
from typing import Any, Mapping, Optional

logger = logging.getLogger("AnswerVerifier")
DEFAULT_PROVIDERS = "gemini,groq,nvidia,cohere"  # cohere last: ~1000 requests/month
SYSTEM = "You are a strict trivia fact-checker. Reply with one short JSON object only."


class AnswerRejected(ValueError):
    """Verifier judged the marked answer wrong/uncertain/inconsistent."""


def verify_enabled() -> bool:
    return os.getenv("QUESTION_VERIFY", "0").strip().lower() in ("1", "true", "yes", "on")


def _prompt(content: Mapping[str, Any], letter: str) -> str:
    options = content.get("options") or {}
    lines = "\n".join(f"{k}. {v}" for k, v in options.items() if v)
    explanation = str(content.get("explanation") or "")[:240]  # the first sentences carry the claim; keeps the call ~150 tokens
    return (
        f"Trivia check.\nQ: {content.get('question')}\n{lines}\nMarked answer: {letter}\nExplanation: {explanation}\n"
        "Is the marked answer factually correct, the ONLY correct option, and consistent with the explanation? "
        'Reply JSON only: {"verdict": "correct"|"incorrect"|"uncertain", "reason": "<=12 words"}'
    )


def _max_tokens() -> int:
    try:
        return max(80, int(os.getenv("QUESTION_VERIFY_MAX_TOKENS", "") or 160))
    except ValueError:
        return 160


def _providers(generated_by: Optional[str]) -> list:
    """Configured order, but the provider that just generated the question goes last: an independent second opinion, and no
    second hit on the same free-tier quota (Groq TPM / Cohere monthly requests) within the same minute."""
    providers = [p.strip().casefold() for p in os.getenv("QUESTION_VERIFY_PROVIDERS", DEFAULT_PROVIDERS).split(",") if p.strip()]
    own = str(generated_by or "").strip().casefold()
    return [p for p in providers if p != own] + [p for p in providers if p == own]


def verify_answer(manager: Any, content: Mapping[str, Any], letter: str, generated_by: Optional[str] = None) -> Optional[str]:
    """Raises AnswerRejected on an explicit bad verdict; returns the verdict string, or None when the check was skipped."""
    try:
        data = manager.generate_trivia(SYSTEM, _prompt(content, letter), max_output_tokens=_max_tokens(), providers=_providers(generated_by), fast=True)  # fast: skips recently slow providers, caps API timeouts
    except Exception as exc:  # limit / outage / no provider: never stop production for the verifier
        logger.warning("Doğrulayıcı atlandı (%s): %s", type(exc).__name__, str(exc)[:120])
        return None
    verdict = str(data.get("verdict") or "").strip().casefold()
    if verdict == "correct":
        return verdict
    strict = os.getenv("QUESTION_VERIFY_STRICT", "1").strip().lower() not in ("0", "false", "no", "off")
    if verdict == "incorrect" or (verdict == "uncertain" and strict):
        raise AnswerRejected(f"Doğrulayıcı reddetti ({verdict}): {str(data.get('reason') or '')[:120]}")
    logger.warning("Doğrulayıcı geçersiz yanıt verdi, atlandı: %r", verdict[:30])
    return None
