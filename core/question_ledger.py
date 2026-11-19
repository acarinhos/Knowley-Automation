"""Duplicate ledger + similarity gate: rejects near-duplicate questions right after generation (before translation).

Fingerprint = normalized source-language question + correct answer text. Similarity = token-set Jaccard, guarded by
the question's number/operator signature (12+7 vs 12-7 vs 13+7 are never "similar") and answer-token overlap.
Index = token -> entry postings (rare tokens only), so a check is ~ms at 20k entries.
Persistence = append-only JSONL (local only; Firestore is read, never written here).
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Tuple

logger = logging.getLogger("QuestionLedger")

DEFAULT_THRESHOLD = 0.8
DEFAULT_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "question_ledger.jsonl")
SCAN_COLLECTIONS = ("questions", "tfquestions", "fsquestions")
_SELECT = ["translations.en.question", "translations.en.options", "correct_answer", "correct_option", "created_at"]
_TOKEN_RE = re.compile(r"\w+")
_SIG_RE = re.compile(r"\d+(?:[.,]\d+)?|[+×÷*/=<>^%√−]|(?<=[\d)])\s*-\s*(?=[\d(])")
_EXTRA_FOLD = str.maketrans({"ı": "i", "ø": "o", "đ": "d", "ł": "l"})


class DuplicateQuestionError(Exception):
    def __init__(self, similar_id: str, score: float, text: str = ""):
        super().__init__(f"duplicate_rejected (benzer: {similar_id}, skor {score:.2f})")
        self.similar_id, self.score, self.text = similar_id, score, text


def threshold_from_env() -> float:
    try:
        return min(1.0, max(0.0, float(os.getenv("DEDUP_SIMILARITY_THRESHOLD", DEFAULT_THRESHOLD))))
    except ValueError:
        return DEFAULT_THRESHOLD


def dedup_enabled() -> bool:
    return os.getenv("DEDUP_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")


def normalize(text: Any) -> str:
    text = unicodedata.normalize("NFKD", str(text or "")).casefold().translate(_EXTRA_FOLD)
    return "".join(c for c in text if not unicodedata.combining(c))


class Fingerprint:
    __slots__ = ("lang", "tokens", "answer", "sig", "text")

    def __init__(self, question: Any, answer: Any, lang: str):
        qn, an = normalize(question), normalize(answer)
        self.lang = lang
        self.answer = frozenset(_TOKEN_RE.findall(an))
        self.tokens: FrozenSet[str] = frozenset(_TOKEN_RE.findall(qn)) | frozenset("a:" + t for t in self.answer)
        self.sig = tuple(m.replace(" ", "").replace(",", ".") for m in _SIG_RE.findall(qn))
        self.text = str(question or "")[:160]


def fingerprint_of(q: Any, lang: Optional[str] = None) -> Optional[Fingerprint]:
    """From a GeneratedQuestion / Firestore dict. lang=None picks en, else the first language present."""
    get = (lambda o, k: o.get(k)) if isinstance(q, dict) else (lambda o, k: getattr(o, k, None))
    translations = get(q, "translations") or {}
    lang = lang if lang in translations else ("en" if "en" in translations else next(iter(translations), None))
    if not lang:
        return None
    content = translations[lang]
    question = get(content, "question")
    if not question:
        return None
    options = get(content, "options") or {}
    letter = str(get(q, "correct_answer") or get(q, "correct_option") or "").strip().upper()
    answer = options.get(letter) if isinstance(options, dict) else get(options, letter)
    return Fingerprint(question, answer, lang)


class QuestionLedger:
    def __init__(self, path: Optional[str] = None, threshold: Optional[float] = None):
        self.path = path  # None = in-memory only (mock modes)
        self.threshold = threshold_from_env() if threshold is None else threshold
        self._lock = threading.Lock()
        self._entries: List[Optional[Tuple[str, Fingerprint, bool]]] = []  # (id, fp, pending); None = released
        self._by_id: Dict[str, int] = {}
        self._postings: Dict[str, List[int]] = {}
        self._pending: Dict[int, int] = {}
        self._next_token = 0
        self.synced: Dict[str, str] = {}
        self._buf: Optional[List[str]] = None  # set while syncing: one file write instead of 20k opens
        self._load()

    def __len__(self) -> int:
        return len(self._by_id) + len(self._pending)

    # --- index ---
    def _add(self, doc_id: str, fp: Fingerprint, pending: bool = False) -> int:
        idx = len(self._entries)
        self._entries.append((doc_id, fp, pending))
        for t in fp.tokens:
            self._postings.setdefault(t, []).append(idx)
        return idx

    def _best(self, fp: Fingerprint) -> Tuple[Optional[str], float]:
        cap = max(100, len(self._entries) // 20)  # skip stopword-like tokens; a true match shares rarer ones too
        counts: Dict[int, int] = {}
        lists = [p for p in (self._postings.get(t) for t in fp.tokens) if p]
        rare = [p for p in lists if len(p) <= cap] or lists
        for plist in rare:
            for i in plist:
                counts[i] = counts.get(i, 0) + 1
        n, best_id, best = len(fp.tokens), None, 0.0
        for i in counts:
            entry = self._entries[i]
            if entry is None or entry[1].lang != fp.lang:
                continue
            other = entry[1]
            m = len(other.tokens)
            if not n or not m or min(n, m) / max(n, m) < self.threshold or other.sig != fp.sig:
                continue
            if fp.answer and other.answer and fp.answer.isdisjoint(other.answer):
                continue
            score = len(fp.tokens & other.tokens) / len(fp.tokens | other.tokens)
            if score > best:
                best_id, best = entry[0], score
        return best_id, best

    # --- public API ---
    def check_and_reserve(self, fp: Fingerprint) -> int:
        """Atomic: raises DuplicateQuestionError if similar (committed or reserved), else returns a reservation token."""
        with self._lock:
            sim_id, score = self._best(fp)
            if sim_id is not None and score >= self.threshold:
                raise DuplicateQuestionError(sim_id, score, fp.text)
            self._next_token += 1
            token = self._next_token
            self._pending[token] = self._add(f"reserved:{token}", fp, True)
            return token

    def release(self, token: int) -> None:
        with self._lock:
            idx = self._pending.pop(token, None)
            if idx is not None:
                self._entries[idx] = None

    def commit(self, token: int, doc_id: str, collection: str = "questions") -> None:
        with self._lock:
            idx = self._pending.pop(token, None)
            if idx is None:
                return
            fp = self._entries[idx][1]
            self._entries[idx] = (doc_id, fp, False)
            self._by_id[doc_id] = idx
            self._append({"i": doc_id, "c": collection, "l": fp.lang, "q": sorted(fp.tokens), "a": sorted(fp.answer), "s": fp.sig, "t": fp.text})

    def add_doc(self, collection: str, doc_id: str, data: Dict[str, Any]) -> bool:
        """Record an existing Firestore doc (idempotent by id)."""
        fp = fingerprint_of(data)
        if fp is None:
            return False
        with self._lock:
            if doc_id in self._by_id:
                return False
            self._by_id[doc_id] = self._add(doc_id, fp)
            self._append({"i": doc_id, "c": collection, "l": fp.lang, "q": sorted(fp.tokens), "a": sorted(fp.answer), "s": fp.sig, "t": fp.text})
        return True

    # --- persistence ---
    def _append(self, row: Dict[str, Any]) -> None:
        if not self.path:
            return
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError as exc:
            logger.warning("ledger yazılamadı (%s); oturum içi devam ediliyor", exc)

    def _load(self) -> None:
        if not self.path or not os.path.exists(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                for line in fh:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if "meta" in row:
                        self.synced = dict(row["meta"].get("synced") or {})
                    elif row.get("i") and row["i"] not in self._by_id:
                        fp = Fingerprint("", "", row.get("l") or "en")
                        fp.tokens, fp.answer = frozenset(row.get("q") or ()), frozenset(row.get("a") or ())
                        fp.sig, fp.text = tuple(row.get("s") or ()), row.get("t") or ""
                        self._by_id[row["i"]] = self._add(row["i"], fp)
        except OSError as exc:
            logger.warning("ledger okunamadı (%s); boş başlanıyor", exc)

    # --- Firestore sync (read-only) ---
    def sync_from_firestore(self, db: Any) -> None:
        """One scan: `questions` is fed by OptionBalancer's own scan (no second pass); typed collections are incremental.
        Never raises: on failure the ledger keeps whatever is local and the run continues."""
        self._buf = []
        try:
            from core.option_balancer import OptionBalancer

            started = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
            fed = [0]

            def listener(doc_id: str, data: Dict[str, Any]) -> None:
                fed[0] += 1
                self.add_doc("questions", doc_id, data)

            OptionBalancer.doc_listeners.append(listener)
            try:
                OptionBalancer.get_instance(db=db)
            finally:
                OptionBalancer.doc_listeners.remove(listener)
            done = {"questions": started} if fed[0] else {}
            for collection in SCAN_COLLECTIONS:
                if collection == "questions" and fed[0]:
                    continue
                if self._scan(db, collection, self.synced.get(collection)):
                    done[collection] = started
            if done:
                self.synced.update(done)
                self._append({"meta": {"synced": self.synced}})
            logger.info("ledger hazır: %d kayıt", len(self))
        except Exception as exc:
            logger.warning("ledger Firestore'dan doldurulamadı, yerel/oturum ledger ile devam: %s", exc)
        finally:
            with self._lock:
                buf, self._buf = self._buf, None
            if buf and self.path:
                self._write(buf)

    def _scan(self, db: Any, collection: str, since: Optional[str]) -> bool:
        try:
            query = db.collection(collection)
            if since:
                query = query.where("created_at", ">", datetime.fromisoformat(since))
            for doc in query.select(_SELECT).stream(timeout=120):
                self.add_doc(collection, doc.id, doc.to_dict() or {})
            return True
        except Exception as exc:
            logger.warning("ledger '%s' taranamadı: %s", collection, exc)
            return False


class DedupGate:
    """Per-item handle: check() after generation, commit()/release() after the save outcome is known."""

    def __init__(self, ledger: QuestionLedger, on_reject: Optional[Callable[[DuplicateQuestionError], None]] = None):
        self.ledger, self.on_reject, self._token = ledger, on_reject, None

    def check(self, candidate: Any, language: str) -> None:
        self.release()
        fp = fingerprint_of(candidate, language)
        if fp is None:
            return
        try:
            self._token = self.ledger.check_and_reserve(fp)
        except DuplicateQuestionError as err:
            logger.warning("%s: %s", err, err.text)
            if self.on_reject:
                self.on_reject(err)
            raise

    def commit(self, doc_id: str, collection: str) -> None:
        if self._token is not None:
            self.ledger.commit(self._token, doc_id, collection)
            self._token = None

    def release(self) -> None:
        if self._token is not None:
            self.ledger.release(self._token)
            self._token = None


_shared: Optional[QuestionLedger] = None
_shared_lock = threading.Lock()


def get_ledger(db: Any = None, persist: bool = False) -> QuestionLedger:
    """persist=True: process-wide ledger backed by the local file, synced once. Otherwise a fresh in-memory one."""
    global _shared
    if not persist:
        return QuestionLedger(path=None)
    with _shared_lock:
        if _shared is None:
            _shared = QuestionLedger(path=os.getenv("DEDUP_LEDGER_PATH") or DEFAULT_PATH)
            if db is not None:
                _shared.sync_from_firestore(db)
        return _shared
