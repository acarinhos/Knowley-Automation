"""Per (category, subcategory) memory of topics/entities already used, to keep the LLM from repeating them."""
import logging
import os
import re
import threading
from collections import OrderedDict
from typing import Any, Dict, Iterable, List, Optional, Tuple

from core.question_ledger import DuplicateQuestionError, inflight_enabled, normalize
from core.text_quality import clean_topic_entity, looks_turkish


def _get(obj: Any, name: str) -> Any:
    return obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)


def topic_terms(q: Any) -> List[str]:
    """keyword + correct-answer option text from the en (else tr, else first) translation; works on models and dicts."""
    entity = str(_get(q, "topic_entity") or "").strip()
    if len(entity) > MAX_TERM_LEN:
        entity = " ".join(entity.split()[:4])  # record() would silently drop an over-long term
    entity = clean_topic_entity(entity)  # schema echo / Turkish / junk -> None, falls through to the other sources
    if entity:
        answer = _answer_text(q)
        return [entity] + ([answer] if answer and answer.casefold() != entity.casefold() else [])
    # visual: short form of the English image query (drops generic filler words anywhere)
    filler = {"of", "a", "an", "the", "labeled", "map", "photo", "photograph", "image", "picture", "diagram",
              "wikimedia", "commons", "illustration"}
    words = [w for w in str(_get(q, "question_image_search_query") or "").split() if w.casefold() not in filler]
    if words:
        return [" ".join(words[:3])]
    translations = _get(q, "translations") or {}
    tr = _source_content(q)
    if tr is None:
        return []
    return [str(t).strip() for t in (_get(tr, "keyword"), _answer_text(q)) if t and str(t).strip() and not looks_turkish(t)]


def _source_content(q: Any) -> Any:
    translations = _get(q, "translations") or {}
    return next(
        (translations[k] for k in ("en", "tr") if translations.get(k)),
        next(iter(translations.values()), None),
    )


def _answer_text(q: Any) -> Optional[str]:
    tr = _source_content(q)
    if tr is None:
        return None
    options = _get(tr, "options") or {}
    letter = _get(q, "correct_answer") or _get(q, "correct_option")
    if _get(q, "question_type") == "true_false":
        letter = None  # the "answer" is just True/False
    answer = options.get(letter) if isinstance(options, dict) else _get(options, str(letter or ""))
    answer = str(answer or "").strip()
    return answer if answer and not looks_turkish(answer) else None


_PAREN = re.compile(r"[(\[][^)\]]*[)\]]")
_NON_WORD = re.compile(r"[\W_]+")


def canon(text: Any) -> str:
    """Canonical topic key: accent-folded casefold, '(1927 film)' dropped, leading the/a/an dropped, punctuation = space.
    shortcut: no stemming/translation ('Islands' != 'Adalari'); non-English entities are handled by falling back to the answer text."""
    folded = normalize(text)
    words = _NON_WORD.sub(" ", _PAREN.sub(" ", folded)).split() or _NON_WORD.sub(" ", folded).split()
    if len(words) > 1 and words[0] in ("the", "a", "an"):
        words = words[1:]
    return " ".join(words)


def reject_recorded_enabled() -> bool:
    return os.getenv("TOPIC_REJECT_RECORDED", "1").strip().lower() not in ("0", "false", "no", "off")


def candidate_terms(q: Any) -> List[str]:
    """Topic keys a candidate claims: its cleaned entity (if any) and its correct-answer text (English only)."""
    entity = clean_topic_entity(_get(q, "topic_entity"))
    answer = _answer_text(q)
    return [t for t in (entity, answer) if t]


def _valid_term(display: str) -> bool:
    return 3 <= len(display) <= MAX_TERM_LEN and not display.replace(".", "").replace(",", "").isdigit()


def _int_env(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, default)))
    except ValueError:
        return default


MAX_TERM_LEN = 40
MAX_TERMS_PER_KEY = 200  # memory cap per (cat, sub); oldest evicted first
SEED_TIMEOUT_S = 10.0


class TopicDiversityTracker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seed_lock = threading.Lock()  # separate: a slow DB seed must not block record()/recent()
        self._terms: Dict[Tuple[str, str], "OrderedDict[str, list]"] = {}  # norm -> [count, display]; order = recency
        self._seeded: set = set()
        self._inflight: Dict[Tuple[str, str], Dict[str, int]] = {}  # key -> norm entity -> reservation token
        self._display: Dict[int, Tuple[Tuple[str, str], List[str], List[str]]] = {}  # token -> (key, norm, display)
        self._next_token = 0

    @staticmethod
    def _key(cat: str, sub: str) -> Tuple[str, str]:
        return (str(cat or "").strip().casefold(), str(sub or "").strip().casefold())

    def record(self, cat: str, sub: str, terms: Iterable[str]) -> None:
        key = self._key(cat, sub)
        with self._lock:
            for term in terms:
                display = " ".join(str(term).split())
                norm = canon(display)
                if not _valid_term(display) or not norm:
                    continue
                bucket = self._terms.setdefault(key, OrderedDict())
                entry = bucket.setdefault(norm, [0, display])
                entry[0] += 1
                bucket.move_to_end(norm)
                while len(bucket) > MAX_TERMS_PER_KEY:
                    bucket.popitem(last=False)

    def reserve(self, cat: str, sub: str, entity: str, *more: str) -> int:
        """Atomically claim the entity (and extra terms, e.g. the answer text) while the question is generated/saved.
        Raises DuplicateQuestionError when another in-flight item holds any of them (TOPIC_INFLIGHT_RESERVE) or it was
        already recorded (TOPIC_REJECT_RECORDED, default on)."""
        key = self._key(cat, sub)
        terms: Dict[str, str] = {}
        for term in (entity, *more):
            display = " ".join(str(term or "").split())
            norm = canon(display)
            if norm and (term is entity or _valid_term(display)):
                terms.setdefault(norm, display)
        check_held, check_rec = inflight_enabled(), reject_recorded_enabled()
        with self._lock:
            held, recorded = self._inflight.setdefault(key, {}), self._terms.get(key, {})
            for norm, display in terms.items():
                if (check_held and norm in held) or (check_rec and norm in recorded):
                    raise DuplicateQuestionError(f"topic:{norm}", 1.0, f"konusu/cevabı '{display}' olan herhangi bir soru")
            self._next_token += 1
            for norm in terms:
                held[norm] = self._next_token
            self._display[self._next_token] = (key, list(terms), list(terms.values()))
            return self._next_token

    def release(self, token: int) -> None:
        with self._lock:
            info = self._display.pop(token, None)
            if info:
                held = self._inflight.get(info[0], {})
                for norm in info[1]:
                    if held.get(norm) == token:
                        held.pop(norm)

    def reserved_terms(self, token: int) -> List[str]:
        with self._lock:
            info = self._display.get(token)
            return list(info[2]) if info else []

    def recent(self, cat: str, sub: str, limit: int = 40) -> List[str]:
        key = self._key(cat, sub)
        with self._lock:
            bucket = self._terms.get(key, {})
            newest_first = list(reversed(bucket.values()))
            inflight = [self._display[t][2][0] for t in dict.fromkeys(self._inflight.get(key, {}).values()) if t in self._display and self._display[t][2]]
        newest_first.sort(key=lambda e: -e[0])  # stable: ties stay newest-first
        merged = inflight + [d for _, d in newest_first if d not in inflight]  # in-flight first: other jobs are on it right now
        return merged[:limit]

    def seed_from_db(self, db: Any, cat: str, sub: str, limit: Optional[int] = None, question_type: Any = None) -> None:
        """Lazy, once per (cat, sub) after a successful query; failures are logged and retried next call. Never raises."""
        from core.question_types import QUESTIONS_COLLECTION, collection_for

        limit = limit or _int_env("TOPIC_SEED_LIMIT", 200)

        key = self._key(cat, sub)
        typed = collection_for(question_type)
        collections = list(dict.fromkeys([QUESTIONS_COLLECTION, typed]))  # typed questions also avoid the legacy pool
        with self._seed_lock:
            for collection in collections:
                seed_key = (key, collection)  # per collection: a success is never re-read/re-counted; a failure is retried
                if seed_key in self._seeded:
                    continue
                try:
                    # shortcut: unordered (no composite index needed), so "last N" is any N; upgrade with order_by created_at + index.
                    docs = db.collection(collection).where("sub_categories", "array_contains", sub).limit(limit).stream(timeout=SEED_TIMEOUT_S)
                    rows = [doc.to_dict() or {} for doc in docs]
                    rows.sort(key=lambda d: str(d.get("created_at") or ""))  # oldest first: the newest end up most recent
                    for data in rows:
                        if cat in (data.get("categories") or [cat]):
                            self.record(cat, sub, topic_terms(data))
                    self._seeded.add(seed_key)
                except Exception as exc:
                    logging.warning("topic diversity seed failed for %s/%s (%s): %s", cat, sub, collection, exc)


def avoid_line(tracker: TopicDiversityTracker, cat: str, sub: str) -> str:
    topics = tracker.recent(cat, sub, limit=_int_env("TOPIC_AVOID_LIMIT", 40))  # prompt-size cap (Groq TPM): ~40 short terms
    if not topics:
        return ""
    return (
        f"\nBu alt kategoride daha önce işlenen konular/varlıklar: {', '.join(topics)}. "
        "Bunları TEKRAR ETME; alt kategorinin geniş kapsamı içinden farklı, daha az bilinen ama genel kültüre uygun "
        "bir konu/varlık seç. Aynı varlık hakkında, soru açısı veya cevabı farklı olsa bile yeni soru üretme."
    )
