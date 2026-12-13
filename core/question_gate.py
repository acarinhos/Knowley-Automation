"""Quarantine gate: structural validation of a question document BEFORE it reaches a production collection.

`validate_question(doc, question_type) -> (ok, issues)`; `ok` is False when any SEVERE issue exists (the document must
be quarantined), SOFT issues are warnings only. Pure function: no Firestore, no network. Taxonomy truth = the sheet
algorithm snapshot (what generation actually uses) plus config/categories_config (CATEGORIES_META + aliases).
"""

from __future__ import annotations

import logging
import os
import re
import threading
from functools import lru_cache
from typing import Any, Dict, List, Mapping, NamedTuple, Optional, Set, Tuple

from core.text_quality import (
    answer_key_check_enabled, answer_key_mismatch, explanation_letter_mismatch, lang_leak_check_enabled, language_leaks,
)
from core.question_types import BLANK_MARKER, FILL_BLANK, MULTIPLE_CHOICE, QUESTION_TYPES, TRUE_FALSE

QUARANTINE_COLLECTION = "quarantine_questions"
SEVERE, SOFT = "severe", "soft"
DIFFICULTY_LABELS = ("Kolay", "Orta", "Zor")
# shortcut: placeholder list is conservative (real questions may legitimately mention "placeholder"); extend with evidence
_PLACEHOLDER = re.compile(r"_probe|lorem ipsum|(?-i:\bTODO\b|\bTBD\b)|\[placeholder\]|<(?:question|option|soru|se[cç]enek)[^>]*>", re.I)
_TEMPLATE_BRACES = re.compile(r"\{\{|\}\}")  # soft only: LaTeX / set notation uses braces legitimately
_TEXT_FIELDS = ("question", "explanation", "simplified_question")
_INTERNAL_FIELDS = {"distractor_trap_note"}


class Issue(NamedTuple):
    severity: str
    code: str
    detail: str

    def __str__(self) -> str:
        return f"{self.severity}:{self.code}: {self.detail}"


def quarantine_enabled() -> bool:
    return os.getenv("QUARANTINE_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")


def _norm(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().casefold()


@lru_cache(maxsize=1)
def _taxonomy() -> Tuple[Set[str], Set[str], Set[str]]:
    """(categories, subcategories, countries) accepted anywhere in the repo's config; empty sets if unreadable."""
    from config.categories_config import CATEGORIES_META, CATEGORY_ALIASES

    cats = set(CATEGORIES_META) | set(CATEGORY_ALIASES) | set(CATEGORY_ALIASES.values())
    subs = {s for meta in CATEGORIES_META.values() for s in meta.get("sub_categories", {})}
    countries: Set[str] = {"Global"}
    try:
        from core.sheet_algorithm import get_sheet_algorithm_repository

        repo = get_sheet_algorithm_repository()
        for cat in repo.categories():
            cats.add(cat)
            subs.update(r["subcategory"] for r in repo.subcategories(cat))
        countries.update(c["name"] for c in repo.countries())
    except Exception as exc:  # taxonomy source unavailable: skip membership checks rather than reject everything
        logging.warning("Sheet taksonomisi okunamadı, kategori üyelik kontrolü yalnızca config ile: %s", exc)
        countries = set()
    return cats, subs, countries


def clear_taxonomy_cache() -> None:
    """Reload the taxonomy after the sheet snapshot or config changed (long-running UI process)."""
    _taxonomy.cache_clear()


def _letters(question_type: str) -> str:
    return "AB" if question_type == TRUE_FALSE else "ABCD"


def validate_question(
    doc: Mapping[str, Any], question_type: Optional[str] = None, *, pre_translation: bool = False
) -> Tuple[bool, List[Issue]]:
    """pre_translation=True: cheap source-language check run before translation/image upload (skips the checks that
    only make sense on the final document: taxonomy, visual image, declared languages)."""
    qtype = question_type or doc.get("question_type") or MULTIPLE_CHOICE
    issues: List[Issue] = []

    def bad(code: str, detail: str) -> None:
        issues.append(Issue(SEVERE, code, str(detail)[:200]))

    def warn(code: str, detail: str) -> None:
        issues.append(Issue(SOFT, code, str(detail)[:200]))

    if qtype not in QUESTION_TYPES:
        bad("bad_question_type", f"question_type={qtype!r}")
        return False, issues
    if doc.get("question_type") not in (None, qtype):
        bad("bad_question_type", f"doc question_type={doc.get('question_type')!r} != expected {qtype!r}")
    letters = _letters(qtype)

    # --- correct answer ---
    answer, option = doc.get("correct_answer"), doc.get("correct_option")
    if answer not in tuple(letters):
        bad("bad_correct_answer", f"correct_answer={answer!r} not in {letters}")
    elif option not in (None, "") and option != answer:
        bad("bad_correct_answer", f"correct_answer={answer!r} != correct_option={option!r}")

    # --- taxonomy ---
    cats, subs, countries = _taxonomy()
    categories = doc.get("categories")
    if pre_translation:
        cats = subs = countries = set()
    elif not isinstance(categories, list) or not categories or not all(isinstance(c, str) and c.strip() for c in categories):
        bad("missing_category", f"categories={categories!r}")
    if pre_translation:
        pass
    elif cats:
        for c in categories:
            if c not in cats:
                bad("unknown_category", c)
    sub_categories = doc.get("sub_categories")
    if pre_translation:
        pass
    elif not isinstance(sub_categories, list) or not sub_categories:
        warn("missing_subcategory", f"sub_categories={sub_categories!r}")
    elif subs:
        for s in sub_categories:
            if s not in subs:
                warn("unknown_subcategory", s)
    scope = doc.get("scope") or "global"
    if scope not in ("global", "local"):
        bad("bad_scope", f"scope={scope!r}")
    country = doc.get("target_country")
    code = str(doc.get("target_country_code") or "").strip()
    if not pre_translation and scope == "local" and (not country or country == "Global" or code in ("", "GL")):
        bad("local_without_country", f"target_country={country!r} code={code!r}")
    if countries and country and country not in countries:
        warn("unknown_country", country)

    # --- difficulty ---
    if not pre_translation:  # generator repairs/clamps these after the source check
        for key in ("difficulty", "difficulty_local", "difficulty_global"):
            if doc.get(key) not in (None, *DIFFICULTY_LABELS):
                bad("bad_difficulty", f"{key}={doc.get(key)!r}")
        for key in ("difficulty_local_score", "difficulty_global_score"):
            value = doc.get(key)
            if value is not None and (isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 10):
                bad("bad_difficulty", f"{key}={value!r}")
        if not (doc.get("difficulty") or doc.get("difficulty_local") or doc.get("difficulty_profile")):
            warn("missing_difficulty", "no difficulty fields")

    # --- visual ---
    if not pre_translation and doc.get("is_visual_question") and not str(doc.get("question_image_url") or "").strip():
        bad("visual_without_image", "is_visual_question but no question_image_url")

    # --- translations ---
    translations = doc.get("translations")
    if not isinstance(translations, Mapping) or not translations:
        bad("missing_translations", "translations empty")
        return False, issues
    locales = {k: v for k, v in translations.items() if isinstance(v, Mapping)}
    if "en" not in locales and "tr" not in locales:
        bad("missing_translations", f"neither en nor tr present: {sorted(translations)[:5]}")
    declared = doc.get("supported_languages")
    if pre_translation:
        pass
    elif isinstance(declared, (list, tuple)):
        missing = [lang for lang in declared if lang not in locales]
        if missing:
            bad("missing_translations", f"declared languages without content: {missing[:6]}")
    elif declared is not None:
        warn("bad_supported_languages", repr(declared)[:80])
    source = "en" if "en" in locales else next(iter(locales), None)

    for lang, content in locales.items():
        severe_here = lang == source  # source-language defects always reject; others too, except cognate-prone ones
        options = content.get("options")
        if not isinstance(options, Mapping):
            bad("bad_options", f"{lang}: options missing")
            continue
        extra_keys = sorted(k for k in options if options.get(k) is not None and k not in letters)
        if set(letters) - set(options) or extra_keys:
            bad("bad_options", f"{lang}: keys {sorted(options)} for {qtype}")
        texts = {k: str(options.get(k) or "").strip() for k in letters}
        for k, text in texts.items():
            if not text:
                bad("empty_option", f"{lang}.{k}")
        if not str(content.get("question") or "").strip():
            bad("empty_question", lang)
        if lang == "en" and lang_leak_check_enabled() and (leaks := language_leaks(content)):
            # the trap note is internal (never shown to players); keyword may be shown, so it stays severe: a Turkish one alone must not cost the whole question
            (warn if set(leaks) <= _INTERNAL_FIELDS else bad)("language_leak", f"en content looks Turkish: {leaks}")
        if lang == source and qtype != TRUE_FALSE and answer_key_check_enabled() and (mismatch := answer_key_mismatch(content, str(answer))):
            bad("answer_key_mismatch", f"{lang}: {mismatch}")
        if lang == source and answer in letters and answer_key_check_enabled() and (wrong := explanation_letter_mismatch(content, str(answer))):
            bad("answer_letter_mismatch", f"{lang}: {wrong}")
        for fld in _TEXT_FIELDS:
            if _PLACEHOLDER.search(str(content.get(fld) or "")):
                bad("placeholder_residue", f"{lang}.{fld}")
            elif _TEMPLATE_BRACES.search(str(content.get(fld) or "")):
                warn("template_braces", f"{lang}.{fld}")
        for k, text in texts.items():
            if _PLACEHOLDER.search(text):
                bad("placeholder_residue", f"{lang}.options.{k}")
        seen: Dict[str, str] = {}
        for k, text in texts.items():
            if text and _norm(text) in seen:
                # cognates can legitimately collapse in other languages (translation_service already warns): soft there
                (bad if severe_here or qtype == TRUE_FALSE else warn)("duplicate_options", f"{lang}: {seen[_norm(text)]}/{k}={text[:40]!r}")
            seen.setdefault(_norm(text), k)
        if not str(content.get("explanation") or "").strip():
            warn("empty_explanation", lang)
        if qtype == FILL_BLANK and len(re.findall(r"_{3,}", str(content.get("question") or ""))) != 1:
            bad("bad_blank_marker", f"{lang}: need exactly one {BLANK_MARKER}")
        if qtype == TRUE_FALSE:
            fallback = content.get("binary_fallback")
            expected = answer == "A"
            if answer in ("A", "B") and isinstance(fallback, Mapping) and fallback.get("is_true") is not expected:
                bad("tf_inconsistent", f"{lang}: binary_fallback.is_true={fallback.get('is_true')!r} vs answer {answer}")
            elif not isinstance(fallback, Mapping):
                warn("tf_no_binary_fallback", lang)

    # --- soft consistency ---
    for key in ("duration_local", "duration_global", "duration_seconds"):
        value = doc.get(key)
        if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0):
            warn("bad_duration", f"{key}={value!r}")
    if doc.get("question_hash"):
        from database.db_manager import generate_question_hash

        seed = next((str(c.get("question")) for c in (locales.get("en"), locales.get("tr"), *locales.values()) if c and c.get("question")), "")
        if seed and generate_question_hash(seed) != doc["question_hash"]:
            warn("hash_mismatch", "question_hash != hash of source question")

    return not any(i.severity == SEVERE for i in issues), issues


class QuarantineResult:
    """Falsy return value of a save that was diverted to quarantine (callers treat it like 'not saved')."""

    def __init__(self, issues: List[Issue], written: bool, collection: str = QUARANTINE_COLLECTION) -> None:
        self.issues, self.written, self.collection = issues, written, collection

    def __bool__(self) -> bool:
        return False

    @property
    def reason(self) -> str:
        return "; ".join(str(i) for i in self.issues if i.severity == SEVERE)[:500]


# Memory-only count for write-off/mock runs (bounded so a long run cannot grow it forever)
_memory: List[Dict[str, Any]] = []
_memory_lock = threading.Lock()


def record_in_memory(doc: Mapping[str, Any], issues: List[Issue]) -> None:
    with _memory_lock:
        _memory.append({"hash_seed": str((doc.get("categories") or [""])[0]), "issues": [str(i) for i in issues]})
        del _memory[:-200]


def memory_count() -> int:
    with _memory_lock:
        return len(_memory)


def check_in_memory(doc: Mapping[str, Any], question_type: Optional[str]) -> Optional[QuarantineResult]:
    """Write-off modes: validate, count in memory only. None = passes."""
    if not quarantine_enabled():
        return None
    ok, issues = validate_question(doc, question_type)
    if ok:
        return None
    record_in_memory(doc, issues)
    return QuarantineResult(issues, written=False, collection="memory")


def write_quarantine(db: Any, doc: Dict[str, Any], doc_id: str, question_type: str, original_collection: str, issues: List[Issue]) -> QuarantineResult:
    """Best-effort write. NEVER raises and NEVER touches a production collection."""
    result = QuarantineResult(issues, written=False)
    try:
        from firebase_admin import firestore

        payload = dict(doc)
        payload.update(
            _quarantine_reason=result.reason,
            _quarantine_errors=[str(i) for i in issues],
            _quarantined_at=firestore.SERVER_TIMESTAMP,
            _original_collection=original_collection,
            _question_type=question_type,
        )
        db.collection(QUARANTINE_COLLECTION).document(doc_id).set(payload)
        result.written = True
    except Exception as exc:
        logging.error("Karantina yazımı başarısız (soru üretim koleksiyonuna YAZILMADI): %s", exc)
        record_in_memory(doc, issues)
    return result


def gate_or_quarantine(
    db: Any, doc: Dict[str, Any], doc_id: str, question_type: Optional[str], original_collection: str
) -> Optional[QuarantineResult]:
    """Shared pre-write gate. None = the document may be written to its production collection."""
    if not quarantine_enabled():
        return None
    qtype = question_type or MULTIPLE_CHOICE
    ok, issues = validate_question(doc, qtype)
    for issue in issues:
        if issue.severity != SEVERE:
            logging.info("Soru kapısı uyarısı: %s", issue)
    if ok:
        return None
    result = write_quarantine(db, doc, doc_id, qtype, original_collection, issues)
    logging.warning("Soru karantinaya alındı (%s): %s", "yazıldı" if result.written else "YAZILAMADI", result.reason)
    return result
