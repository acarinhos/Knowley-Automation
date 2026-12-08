"""Per (category, subcategory) memory of topics/entities already used, to keep the LLM from repeating them."""
import logging
import os
import re
import threading
from collections import OrderedDict
from typing import Any, Dict, Iterable, List, Optional, Tuple

from core.english_only import english_only_enabled
from core.question_ledger import DuplicateQuestionError, inflight_enabled, normalize
from core.text_quality import clean_topic_entity, looks_turkish


def _get(obj: Any, name: str) -> Any:
    return obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)


def topic_terms(q: Any) -> List[str]:
    entities, answers = topic_terms_split(q)
    return entities + answers


def topic_terms_split(q: Any) -> Tuple[List[str], List[str]]:
    """(entities, answers): entity/keyword terms vs the correct-answer option text (en, else tr, else first translation)."""
    entity = str(_get(q, "topic_entity") or "").strip()
    if len(entity) > MAX_TERM_LEN:
        entity = " ".join(entity.split()[:4])  # record() would silently drop an over-long term
    entity = clean_topic_entity(entity)  # schema echo / Turkish / junk -> None, falls through to the other sources
    if entity:
        answer = _answer_text(q)
        return [entity], ([answer] if answer and canon(answer) != canon(entity) else [])
    # visual: short form of the English image query (drops generic filler words anywhere)
    filler = {"of", "a", "an", "the", "labeled", "map", "photo", "photograph", "image", "picture", "diagram",
              "wikimedia", "commons", "illustration"}
    words = [w for w in str(_get(q, "question_image_search_query") or "").split() if w.casefold() not in filler]
    if words:
        return [" ".join(words[:3])], []
    translations = _get(q, "translations") or {}
    tr = _source_content(q)
    if tr is None:
        return [], []
    keyword, answer = (str(t or "").strip() for t in (_get(tr, "keyword"), _answer_text(q)))
    return [t for t in (keyword,) if t and not looks_turkish(t)], [t for t in (answer,) if t and not looks_turkish(t)]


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


_PAREN = re.compile(r"[(\[]([^)\]]*)[)\]]")
_NON_WORD = re.compile(r"[\W_]+")
_YEAR = re.compile(r"(?:1[5-9]|20)\d\d$")
_GENRE = frozenset("film movie tv series miniseries novel book song album play show franchise".split())


def _paren(match: "re.Match") -> str:
    """'(1927 film)' / '(1927)' is a Wikipedia-style qualifier of the SAME entity: dropped. Anything else
    ('(planet)', '(element)', bare '(film)') names a different entity and is kept as part of the key."""
    tokens = _NON_WORD.sub(" ", match.group(1).casefold()).split()
    if tokens and any(_YEAR.match(t) for t in tokens) and all(_YEAR.match(t) or t in _GENRE for t in tokens):
        return " "
    return f" {match.group(1)} "


def canon(text: Any) -> str:
    """Canonical topic key: accent-folded casefold ('Sao Paulo' == 'São Paulo'), year/genre qualifiers dropped
    ('Wings (1927 film)' == 'Wings') but other parentheses kept ('Mercury (planet)' != 'Mercury (element)'),
    leading the/a/an dropped unless a single short word would remain ('The Who' != 'Who'), punctuation = space.
    shortcut: no stemming/translation ('Islands' != 'Adalari'); non-English entities are not matched."""
    words = _NON_WORD.sub(" ", _PAREN.sub(_paren, normalize(text))).split()
    if len(words) > 1 and words[0] in ("the", "a", "an") and not (len(words) == 2 and len(words[1]) <= 3):
        words = words[1:]
    return " ".join(words)


def reject_recorded_enabled() -> bool:
    return os.getenv("TOPIC_REJECT_RECORDED", "1").strip().lower() not in ("0", "false", "no", "off")


def reject_answer_enabled() -> bool:
    """Opt-in (TOPIC_REJECT_ANSWER=1): a candidate whose ANSWER text matches any recorded/in-flight term is rejected too."""
    return os.getenv("TOPIC_REJECT_ANSWER", "0").strip().lower() in ("1", "true", "yes", "on")


def candidate_terms(q: Any) -> Tuple[Optional[str], Optional[str]]:
    """(cleaned topic entity or None, English correct-answer text or None)."""
    entity, answer = clean_topic_entity(_get(q, "topic_entity")), _answer_text(q)
    if entity and answer and canon(answer) == canon(entity):
        logging.info("cevap konuyla aynı (%s): yalnızca kayıt, ret yok", entity)
        answer = None
    return entity, answer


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

    def record(self, cat: str, sub: str, terms: Iterable[str], answers: Iterable[str] = ()) -> None:
        """`answers` are terms that came from an answer option: kept for the avoid list but never hard-rejected on."""
        key = self._key(cat, sub)
        soft = {canon(a) for a in answers}
        with self._lock:
            for term in terms:
                display = " ".join(str(term).split())
                norm = canon(display)
                if not _valid_term(display) or not norm:
                    continue
                bucket = self._terms.setdefault(key, OrderedDict())
                entry = bucket.setdefault(norm, [0, display, False])  # count, display, seen as an entity
                entry[0] += 1
                entry[2] = entry[2] or norm not in soft
                bucket.move_to_end(norm)
                while len(bucket) > MAX_TERMS_PER_KEY:
                    bucket.popitem(last=False)

    def record_question(self, cat: str, sub: str, q: Any) -> None:
        entities, answers = topic_terms_split(q)
        self.record(cat, sub, entities + answers, answers=answers)

    def reserve(self, cat: str, sub: str, entity: Optional[str], *answers: str) -> int:
        """Atomically claim the entity (and answer texts, for the avoid list) while its question is generated/saved.
        Hard rejects (DuplicateQuestionError): the ENTITY is held by another in-flight item (TOPIC_INFLIGHT_RESERVE) or was
        already recorded as an entity (TOPIC_REJECT_RECORDED, default on). Answer texts are only checked with
        TOPIC_REJECT_ANSWER=1 (then against every recorded/in-flight term)."""
        key = self._key(cat, sub)

        def clean(items: Iterable[Any]) -> Dict[str, str]:
            out: Dict[str, str] = {}
            for term in items:
                display = " ".join(str(term or "").split())
                if _valid_term(display) and canon(display):
                    out.setdefault(canon(display), display)
            return out

        ents = clean([entity])
        ans = {n: d for n, d in clean(answers).items() if n not in ents}  # answer == own entity: not a separate claim
        check_held, check_rec, check_ans = inflight_enabled(), reject_recorded_enabled(), reject_answer_enabled()
        with self._lock:
            held, recorded = self._inflight.setdefault(key, {}), self._terms.get(key, {})
            for norm, display in ents.items():
                if (check_held and norm in held) or (check_rec and norm in recorded and (recorded[norm][2] or check_ans)):
                    raise DuplicateQuestionError(f"topic:{norm}", 1.0, f"konusu '{display}' olan herhangi bir soru")
            if check_ans:
                for norm, display in ans.items():
                    if (check_held and norm in held) or (check_rec and norm in recorded):
                        raise DuplicateQuestionError(f"topic:{norm}", 1.0, f"cevabı '{display}' olan herhangi bir soru")
            claimed = {**ents, **(ans if check_ans else {})}
            self._next_token += 1
            for norm in claimed:
                held[norm] = self._next_token
            self._display[self._next_token] = (key, list(claimed), list(ents.values()) or list(ans.values()))
            return self._next_token

    def release(self, token: int) -> None:
        with self._lock:
            info = self._display.pop(token, None)
            if info:
                held = self._inflight.get(info[0], {})
                for norm in info[1]:
                    if held.get(norm) == token:
                        held.pop(norm)

    def recent(self, cat: str, sub: str, limit: int = 40) -> List[str]:
        key = self._key(cat, sub)
        with self._lock:
            bucket = self._terms.get(key, {})
            newest_first = list(reversed(bucket.values()))
            inflight = [self._display[t][2][0] for t in dict.fromkeys(self._inflight.get(key, {}).values()) if t in self._display and self._display[t][2]]
        newest_first.sort(key=lambda e: -e[0])  # stable: ties stay newest-first
        merged = inflight + [e[1] for e in newest_first if e[1] not in inflight]  # in-flight first: other jobs are on it right now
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
                            self.record_question(cat, sub, data)
                    self._seeded.add(seed_key)
                except Exception as exc:
                    logging.warning("topic diversity seed failed for %s/%s (%s): %s", cat, sub, collection, exc)


def avoid_line(tracker: TopicDiversityTracker, cat: str, sub: str) -> str:
    topics = tracker.recent(cat, sub, limit=_int_env("TOPIC_AVOID_LIMIT", 40))  # prompt-size cap (Groq TPM): ~40 short terms
    if not topics:
        return ""
    if english_only_enabled():  # English-only mode: all-English prompt (core/prompt_en.py digests this line)
        return (
            f"\nAVOID (already used): {', '.join(topics)}. Do not repeat these entities, even from a different angle or with a different answer; "
            "pick a different, less known but general-knowledge topic/entity from the broad scope of the sub-category."
        )
    return (
        f"\nBu alt kategoride daha önce işlenen konular/varlıklar: {', '.join(topics)}. "
        "Bunları TEKRAR ETME; alt kategorinin geniş kapsamı içinden farklı, daha az bilinen ama genel kültüre uygun "
        "bir konu/varlık seç. Aynı varlık hakkında, soru açısı veya cevabı farklı olsa bile yeni soru üretme."
    )
