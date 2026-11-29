"""Optional one-call LLM check that the marked answer is right and consistent with the explanation (QUESTION_VERIFY=1).

Default OFF (extra LLM call per question). Provider order comes from QUESTION_VERIFY_PROVIDERS (default
gemini,groq,cohere,nvidia: strongest API first; claude is NEVER used unless listed, to protect the subscription limit).
Any verifier failure (limit, outage, bad JSON) skips the check with a warning; only an explicit verdict can reject.
QUESTION_VERIFY_STRICT=1 (default) also rejects "uncertain".
"""

from __future__ import annotations

import logging
import os
from typing import Any, Mapping, Optional

logger = logging.getLogger("AnswerVerifier")
DEFAULT_PROVIDERS = "gemini,groq,cohere,nvidia"
SYSTEM = "You are a strict trivia fact-checker. Reply with one short JSON object only."


class AnswerRejected(ValueError):
    """Verifier judged the marked answer wrong/uncertain/inconsistent."""


def verify_enabled() -> bool:
    return os.getenv("QUESTION_VERIFY", "0").strip().lower() in ("1", "true", "yes", "on")


def _prompt(content: Mapping[str, Any], letter: str) -> str:
    options = content.get("options") or {}
    lines = "\n".join(f"{k}. {v}" for k, v in options.items() if v)
    return (
        "Check this trivia question.\n"
        f"Question: {content.get('question')}\n{lines}\n"
        f"Marked correct answer: {letter}\nExplanation: {content.get('explanation')}\n\n"
        "Is the marked answer factually correct, the only correct option, and consistent with the explanation? "
        'Reply JSON: {"verdict": "correct" | "incorrect" | "uncertain", "reason": "<max 20 words>"}'
    )


def verify_answer(manager: Any, content: Mapping[str, Any], letter: str) -> Optional[str]:
    """Raises AnswerRejected on an explicit bad verdict; returns the verdict string, or None when the check was skipped."""
    providers = [p for p in os.getenv("QUESTION_VERIFY_PROVIDERS", DEFAULT_PROVIDERS).split(",") if p.strip()]
    try:
        data = manager.generate_trivia(SYSTEM, _prompt(content, letter), max_output_tokens=200, providers=providers, fast=True)  # fast: skips recently slow providers, caps API timeouts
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
