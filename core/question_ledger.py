"""Duplicate ledger + similarity gate: rejects near-duplicate questions right after generation (before translation).

Fingerprint = normalized source-language question + correct answer text. Similarity = token-set Jaccard, guarded by
the question's number/operator signature (12+7 vs 12-7 vs 13+7 are never "similar") and answer-token overlap.
Thresholds: MCQ 0.8; true/false, fill-blank and numeric questions 0.9 (short statements / one-word swaps are distinct).
Same-answer rules (Y2): same correct answer + question content-token Jaccard > DEDUP_SAME_ANSWER_THRESHOLD
(default 0.6, strict: a one-token swap such as "world"/"Europe" scores exactly 0.6 and stays distinct) is a duplicate; and at most
DEDUP_MAX_SAME_ANSWER (default 6, 0 = off; numeric answers exempt) entries may share one correct answer within a (category, subcategory).
Index = token -> entry postings (rare tokens only), so a check is ~ms at 20k entries.
Persistence = append-only JSONL (local only; Firestore is read, never written here).
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Tuple

logger = logging.getLogger("QuestionLedger")

DEFAULT_THRESHOLD = 0.8
DEFAULT_STRICT_THRESHOLD = 0.9
DEFAULT_SYNC_TIMEOUT_S = 60.0
DEFAULT_SAME_ANSWER_THRESHOLD = 0.6
DEFAULT_MAX_SAME_ANSWER = 6
DEFAULT_REREAD_S = 30.0
_QSTOP = frozenset("which what who whom whose where when how is are was were the a an of in to by for and as on at from "
                   "with that this it its be known did does do called name".split())
RESYNC_INTERVAL_S = 60.0
MCQ, TRUE_FALSE, FILL_BLANK = "multiple_choice", "true_false", "fill_blank"
STRICT_TYPES = (TRUE_FALSE, FILL_BLANK)
QTYPE_BY_COLLECTION = {"tfquestions": TRUE_FALSE, "fsquestions": FILL_BLANK}
DEFAULT_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "question_ledger.jsonl")
SCAN_COLLECTIONS = ("questions", "tfquestions", "fsquestions")
_SELECT = ["translations.en.question", "translations.en.options", "correct_answer", "correct_option", "question_type", "created_at",
           "categories", "sub_categories"]
_TOKEN_RE = re.compile(r"\w+")
_SIG_RE = re.compile(r"\d+(?:[.,]\d+)?|[+×÷*/=<>^%√−]|(?<=[\d)])\s*-\s*(?=[\d(])")
_EXTRA_FOLD = str.maketrans({"ı": "i", "ø": "o", "đ": "d", "ł": "l"})


class DuplicateQuestionError(Exception):
    def __init__(self, similar_id: str, score: float, text: str = ""):
        super().__init__(f"duplicate_rejected (benzer: {similar_id}, skor {score:.2f})")
        self.similar_id, self.score, self.text = similar_id, score, text


def _env_float(name: str, default: float, lo: float = 0.0, hi: float = 1.0) -> float:
    try:
        return min(hi, max(lo, float(os.getenv(name, default))))
    except ValueError:
        return default


def threshold_from_env() -> float:
    return _env_float("DEDUP_SIMILARITY_THRESHOLD", DEFAULT_THRESHOLD)


def strict_threshold_from_env() -> float:
    return _env_float("DEDUP_SIMILARITY_THRESHOLD_STRICT", DEFAULT_STRICT_THRESHOLD)


def sync_timeout_from_env() -> float:
    return _env_float("DEDUP_SYNC_TIMEOUT_S", DEFAULT_SYNC_TIMEOUT_S, 1.0, 3600.0)


def same_answer_threshold_from_env() -> float:
    return _env_float("DEDUP_SAME_ANSWER_THRESHOLD", DEFAULT_SAME_ANSWER_THRESHOLD)


def max_same_answer_from_env() -> int:
    try:
        return max(0, int(os.getenv("DEDUP_MAX_SAME_ANSWER", DEFAULT_MAX_SAME_ANSWER)))
    except ValueError:
        return DEFAULT_MAX_SAME_ANSWER


def reread_interval_from_env() -> float:
    return _env_float("DEDUP_REREAD_S", DEFAULT_REREAD_S, 0.0, 86400.0)


def inflight_enabled() -> bool:
    return os.getenv("TOPIC_INFLIGHT_RESERVE", "1").strip().lower() not in ("0", "false", "no", "off")


def dedup_enabled() -> bool:
    return os.getenv("DEDUP_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")


def normalize(text: Any) -> str:
    text = unicodedata.normalize("NFKD", str(text or "")).casefold().translate(_EXTRA_FOLD)
    return "".join(c for c in text if not unicodedata.combining(c))


class Fingerprint:
    __slots__ = ("lang", "tokens", "answer", "sig", "text", "qtype", "scope")

    def __init__(self, question: Any, answer: Any, lang: str, qtype: str = MCQ, scope: Optional[Tuple[str, str]] = None):
        qn = normalize(question)
        an = "" if qtype == TRUE_FALSE else normalize(answer)  # True/False carries no information
        self.lang, self.qtype = lang, qtype
        self.answer = frozenset(_TOKEN_RE.findall(an))
        self.tokens: FrozenSet[str] = frozenset(_TOKEN_RE.findall(qn)) | frozenset("a:" + t for t in self.answer)
        # sorted multiset: "7+12" == "12+7", but "12-7" keeps its own operator
        self.sig = tuple(sorted(m.replace(" ", "").replace(",", ".") for m in _SIG_RE.findall(qn)))
        self.text = str(question or "")[:160]
        self.scope = scope  # (category, subcategory) casefolded; None = unknown (legacy rows)

    def content_tokens(self) -> FrozenSet[str]:
        return frozenset(t for t in self.tokens if not t.startswith("a:") and t not in _QSTOP)

    def answer_key(self) -> str:
        return " ".join(sorted(self.answer))


def scope_of(category: Any, subcategory: Any) -> Optional[Tuple[str, str]]:
    cat, sub = str(category or "").strip().casefold(), str(subcategory or "").strip().casefold()
    return (cat, sub) if cat or sub else None


def fingerprint_of(q: Any, lang: Optional[str] = None, default_qtype: str = MCQ) -> Optional[Fingerprint]:
    """From a GeneratedQuestion / Firestore dict. lang=None picks en, else the first language present."""
    get = (lambda o, k: o.get(k)) if isinstance(q, dict) else (lambda o, k: getattr(o, k, None))
    translations = get(q, "translations") or {}
    lang = lang if lang in translations else ("en" if "en" in translations else next(iter(translations), None))
    if not lang:
        return None
    question = get(translations[lang], "question")
    if not question:
        return None
    options = get(translations[lang], "options") or {}
    letter = str(get(q, "correct_answer") or get(q, "correct_option") or "").strip().upper()
    answer = options.get(letter) if isinstance(options, dict) else get(options, letter)
    cats, subs = get(q, "categories") or [], get(q, "sub_categories") or []
    scope = scope_of(cats[0] if cats else None, subs[0] if subs else None)
    return Fingerprint(question, answer, lang, str(get(q, "question_type") or default_qtype), scope)


class QuestionLedger:
    def __init__(self, path: Optional[str] = None, threshold: Optional[float] = None, strict_threshold: Optional[float] = None):
        self.path = path  # None = in-memory only (mock modes)
        self.threshold = threshold_from_env() if threshold is None else threshold
        self.strict_threshold = strict_threshold_from_env() if strict_threshold is None else strict_threshold
        self._lock = threading.Lock()
        self._entries: List[Optional[Tuple[str, Fingerprint, bool]]] = []  # (id, fp, pending); None = released
        self._by_id: Dict[str, int] = {}
        self._postings: Dict[str, List[int]] = {}
        self._pending: Dict[int, int] = {}
        self._by_answer: Dict[str, List[int]] = {}
        self.same_answer_threshold = same_answer_threshold_from_env()
        self.max_same_answer = max_same_answer_from_env()
        self._read_pos = 0
        self._last_reread = time.monotonic()
        self._next_token = 0
        self._fh = None
        self._closed = False
        self._deadline: Optional[float] = None
        self.synced: Dict[str, str] = {}
        self.sync_ok = False
        self.last_sync_attempt: Optional[float] = None
        self._sync_thread: Optional[threading.Thread] = None
        self.skipped_rows = 0
        try:
            self._load()
        except Exception as exc:  # a damaged local file must never take the ledger (or production) down
            logger.warning("ledger yüklenirken beklenmeyen hata, devam ediliyor: %s", exc)

    def __len__(self) -> int:
        return len(self._by_id) + len(self._pending)

    def threshold_for(self, fp: Fingerprint) -> float:
        if fp.qtype in STRICT_TYPES or fp.sig:
            return max(self.threshold, self.strict_threshold)
        return self.threshold

    # --- index ---
    def _add(self, doc_id: str, fp: Fingerprint, pending: bool = False) -> int:
        idx = len(self._entries)
        self._entries.append((doc_id, fp, pending))
        for t in fp.tokens:
            self._postings.setdefault(t, []).append(idx)
        if fp.answer and fp.qtype != TRUE_FALSE:
            self._by_answer.setdefault(fp.answer_key(), []).append(idx)
        return idx

    def _best(self, fp: Fingerprint, threshold: float) -> Tuple[Optional[str], float]:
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
            if entry is None:
                continue
            other = entry[1]
            if other.lang != fp.lang or other.qtype != fp.qtype or other.sig != fp.sig:
                continue
            m = len(other.tokens)
            if not n or not m:
                continue
            inter = len(fp.tokens & other.tokens)
            if fp.answer and other.answer and fp.answer.isdisjoint(other.answer):
                continue
            if fp.answer and fp.answer == other.answer and fp.qtype != TRUE_FALSE and len(fp.sig) < 2:  # 2+ numbers = arithmetic template: a swapped noun is a new question
                a, b = fp.content_tokens(), other.content_tokens()
                if len(a | b) >= 2 and len(a & b) / len(a | b) > self.same_answer_threshold:
                    return entry[0], len(a & b) / len(a | b)  # same answer + largely the same question
            if inter != min(n, m) and min(n, m) / max(n, m) < threshold:  # containment (one side extends the other) skips the size ratio
                continue
            score = inter / (n + m - inter)
            # one-sided difference = paraphrase/extension; both sides having own tokens = a swapped entity ("in the world"
            # vs "in Europe"), which needs the strict threshold
            needed = threshold if inter == min(n, m) else max(threshold, self.strict_threshold)
            if score >= needed and score > best:
                best_id, best = entry[0], score
        return best_id, best

    # --- public API ---
    def check_and_reserve(self, fp: Fingerprint) -> int:
        """Atomic: raises DuplicateQuestionError if similar (committed or reserved), else returns a reservation token."""
        threshold = self.threshold_for(fp)
        with self._lock:
            self._reread_locked()
            sim_id, score = self._best(fp, threshold)
            if sim_id is not None:
                raise DuplicateQuestionError(sim_id, score, fp.text)
            self._check_answer_cap(fp)
            self._next_token += 1
            token = self._next_token
            self._pending[token] = self._add(f"reserved:{token}", fp, True)
            return token

    def _check_answer_cap(self, fp: Fingerprint) -> None:
        """Too many entries already share this correct answer in the same (category, subcategory)."""
        if not self.max_same_answer or not fp.answer or fp.qtype == TRUE_FALSE or all(t.isdigit() for t in fp.answer):
            return
        same = [i for i in self._by_answer.get(fp.answer_key(), ())
                if self._entries[i] is not None and (fp.scope is None or self._entries[i][1].scope in (None, fp.scope))]
        if len(same) >= self.max_same_answer:
            raise DuplicateQuestionError(
                self._entries[same[0]][0], 1.0,
                f"herhangi bir soru (doğru cevabı '{fp.answer_key()}' olan; bu cevap bu alt kategoride {len(same)} kez kullanıldı)",
            )

    def release(self, token: int) -> None:
        with self._lock:
            idx = self._pending.pop(token, None)
            if idx is not None:
                fp = self._entries[idx][1]
                self._entries[idx] = None
                bucket = self._by_answer.get(fp.answer_key()) if fp.answer else None
                if bucket and idx in bucket:  # released reservations must not accumulate
                    bucket.remove(idx)
                    if not bucket:
                        del self._by_answer[fp.answer_key()]

    def _row(self, doc_id: str, collection: str, fp: Fingerprint) -> Dict[str, Any]:
        return {"i": doc_id, "c": collection, "l": fp.lang, "k": fp.qtype, "q": sorted(fp.tokens),
                "a": sorted(fp.answer), "s": fp.sig, "t": fp.text, "g": list(fp.scope) if fp.scope else None}

    def commit(self, token: int, doc_id: str, collection: str = "questions") -> None:
        with self._lock:
            idx = self._pending.pop(token, None)
            if idx is None:
                return
            fp = self._entries[idx][1]
            self._entries[idx] = (doc_id, fp, False)
            self._by_id[doc_id] = idx
            self._append(self._row(doc_id, collection, fp))

    def add_doc(self, collection: str, doc_id: str, data: Dict[str, Any]) -> bool:
        """Record an existing Firestore doc (idempotent by id)."""
        fp = fingerprint_of(data, default_qtype=QTYPE_BY_COLLECTION.get(collection, MCQ))
        if fp is None:
            return False
        with self._lock:
            if doc_id in self._by_id:
                return False
            self._by_id[doc_id] = self._add(doc_id, fp)
            self._append(self._row(doc_id, collection, fp))
        return True

    # --- persistence ---
    def _open(self):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        needs_newline = False
        if os.path.exists(self.path) and os.path.getsize(self.path) > 0:
            with open(self.path, "rb") as probe:
                probe.seek(-1, os.SEEK_END)
                needs_newline = probe.read(1) != b"\n"  # truncated last line must not swallow the next record
        fh = open(self.path, "a", encoding="utf-8")
        try:
            if needs_newline:
                fh.write("\n")
        except BaseException:
            fh.close()
            raise
        self._fh = fh

    def _append(self, row: Dict[str, Any]) -> None:
        if not self.path or self._closed:  # a late background add_doc must not reopen (leak) a closed ledger
            return
        try:
            if self._fh is None:
                self._open()
            self._fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            self._fh.flush()
        except (OSError, ValueError) as exc:
            logger.warning("ledger yazılamadı (%s); oturum içi devam ediliyor", exc)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            if self._fh is not None:
                try:
                    self._fh.close()
                except OSError:
                    pass
                self._fh = None

    def _ingest(self, line: str) -> None:
        row = json.loads(line)
        if not isinstance(row, dict):
            raise ValueError("not an object")
        if "meta" in row:
            self.synced = {str(k): str(v) for k, v in dict(row["meta"].get("synced") or {}).items()}
        elif row.get("i") and row["i"] not in self._by_id:
            qtype = str(row.get("k") or QTYPE_BY_COLLECTION.get(str(row.get("c") or ""), MCQ))  # rows written before "k" existed
            scope = row.get("g")
            fp = Fingerprint("", "", str(row.get("l") or "en"), qtype, tuple(str(x) for x in scope) if scope and len(scope) == 2 else None)
            fp.tokens = frozenset(str(x) for x in row.get("q") or ())
            fp.answer = frozenset(str(x) for x in row.get("a") or ())
            fp.sig = tuple(sorted(str(x) for x in row.get("s") or ()))
            fp.text = str(row.get("t") or "")
            self._by_id[str(row["i"])] = self._add(str(row["i"]), fp)

    def _load(self) -> None:
        if not self.path or not os.path.exists(self.path):
            return
        try:
            self._read_pos = os.path.getsize(self.path)  # rows appended while loading are re-read (idempotent) later
            with open(self.path, "r", encoding="utf-8-sig", errors="replace") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    try:
                        self._ingest(line)
                    except (ValueError, TypeError, AttributeError):
                        self.skipped_rows += 1
        except OSError as exc:
            logger.warning("ledger okunamadı (%s); boş başlanıyor", exc)
        if self.skipped_rows:
            logger.warning("ledger: %d bozuk satır atlandı (%s)", self.skipped_rows, self.path)

    def _reread_locked(self) -> None:
        """Pick up rows another process appended since the last read (every DEDUP_REREAD_S; 0 = off). Caller holds the lock."""
        interval = reread_interval_from_env()
        if not self.path or not interval or time.monotonic() - self._last_reread < interval:
            return
        self._last_reread = time.monotonic()
        try:
            if os.path.getsize(self.path) <= self._read_pos:
                return
            with open(self.path, "rb") as fh:
                fh.seek(self._read_pos)
                chunk = fh.read()
            complete = chunk[: chunk.rfind(b"\n") + 1]  # a half-written last line waits for the next pass
            self._read_pos += len(complete)
            for raw in complete.decode("utf-8", errors="replace").splitlines():
                if raw.strip():
                    try:
                        self._ingest(raw)
                    except (ValueError, TypeError, AttributeError):
                        self.skipped_rows += 1
        except OSError as exc:
            logger.warning("ledger yeniden okunamadı: %s", exc)

    # --- Firestore sync (read-only) ---
    def sync_from_firestore(self, db: Any, timeout: Optional[float] = None) -> bool:
        """One scan: `questions` is fed by OptionBalancer's own scan (no second pass); typed collections are incremental.
        Never raises. This call returns within `timeout` (DEDUP_SYNC_TIMEOUT_S, default 60s) and the run continues with
        whatever the ledger has; the sync thread keeps going and records its own result when it finishes.
        LIMIT: OptionBalancer's scan holds OptionBalancer._lock while it streams `questions` and cannot be interrupted, so
        anything else calling OptionBalancer.get_instance (e.g. the first save) still waits for that scan, timeout or not.
        Returns True only when every collection was read."""
        if self._sync_thread is not None and self._sync_thread.is_alive():
            return False  # a previous (timed-out) sync is still running in the background
        timeout = sync_timeout_from_env() if timeout is None else timeout
        self.last_sync_attempt = time.monotonic()
        self._deadline = self.last_sync_attempt + timeout
        result = [False]

        def run() -> None:
            try:
                result[0] = self.sync_ok = self._sync(db)  # a late finish still records its own result
            except Exception as exc:
                logger.warning("ledger Firestore'dan doldurulamadı, yerel/oturum ledger ile devam: %s", exc)

        thread = threading.Thread(target=run, name="ledger-sync", daemon=True)
        self._sync_thread = thread
        thread.start()
        thread.join(timeout)
        if thread.is_alive():
            logger.warning("ledger senkronu %.0fs'yi aştı; yerel/oturum ledger ile devam (arka planda sürüyor)", timeout)
            return False
        self.sync_ok = result[0]
        return self.sync_ok

    def _sync(self, db: Any) -> bool:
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
        ok = True
        for collection in SCAN_COLLECTIONS:
            if collection == "questions" and fed[0]:
                continue
            if self._scan(db, collection, self.synced.get(collection)):
                done[collection] = started
            else:
                ok = False
        if done:  # no deadline check: whatever was read is real, so the next retry need not re-read it
            self.synced.update(done)
            with self._lock:
                self._append({"meta": {"synced": self.synced}})
        logger.info("ledger hazır: %d kayıt", len(self))
        return ok

    def _scan(self, db: Any, collection: str, since: Optional[str]) -> bool:
        try:
            query = db.collection(collection)
            if since:
                query = query.where("created_at", ">", datetime.fromisoformat(since))
            for doc in query.select(_SELECT).stream(timeout=120):
                if time.monotonic() > (self._deadline or float("inf")):
                    # typed collections only: the since-based retry is incremental, so stopping here loses nothing
                    logger.warning("ledger '%s' taraması süre sınırında kesildi", collection)
                    return False
                self.add_doc(collection, doc.id, doc.to_dict() or {})
            return True
        except Exception as exc:
            logger.warning("ledger '%s' taranamadı: %s", collection, exc)
            return False


class DedupGate:
    """Per-item handle: check() after generation, commit()/release() after the save outcome is known."""

    def __init__(self, ledger: QuestionLedger, on_reject: Optional[Callable[[DuplicateQuestionError], None]] = None,
                 scope: Optional[Tuple[Any, Any]] = None, topic_tracker: Any = None):
        self.ledger, self.on_reject, self._token = ledger, on_reject, None
        self.topic_tracker, self._raw_scope, self._topic_token, self._topic_entity = topic_tracker, scope, None, None
        self._topic_answers: list = []
        self.scope = scope_of(*scope) if scope else None  # the TARGET (category, subcategory): the candidate's own may be rewritten later

    def check(self, candidate: Any, language: str) -> None:
        self.release()
        fp = fingerprint_of(candidate, language)
        if fp is None:
            return
        if self.scope:
            fp.scope = self.scope
        try:
            self._token = self.ledger.check_and_reserve(fp)
            if self.topic_tracker is not None and self._raw_scope:
                from core.topic_diversity import candidate_terms, reject_recorded_enabled
                entity, answer = candidate_terms(candidate)
                if entity and (inflight_enabled() or reject_recorded_enabled()):
                    self._topic_token = self.topic_tracker.reserve(*self._raw_scope, entity, *([answer] if answer else []))
                    self._topic_entity, self._topic_answers = [entity], [answer] if answer else []
        except DuplicateQuestionError as err:
            self.release()
            logger.warning("%s: %s", err, err.text)
            if self.on_reject:
                self.on_reject(err)
            raise

    def commit(self, doc_id: str, collection: str) -> None:
        if self._token is not None:
            self.ledger.commit(self._token, doc_id, collection)
            self._token = None
        if self._topic_token is not None:  # recorded first so the entity is never unprotected in between
            self.topic_tracker.record(*self._raw_scope, self._topic_entity + self._topic_answers, answers=self._topic_answers)
            self.topic_tracker.release(self._topic_token)
            self._topic_token = None

    def release(self) -> None:
        if self._token is not None:
            self.ledger.release(self._token)
            self._token = None
        if self._topic_token is not None:
            self.topic_tracker.release(self._topic_token)
            self._topic_token = None


_shared: Optional[QuestionLedger] = None
_shared_lock = threading.Lock()


def _reset_shared() -> None:
    """Test helper: drop (and close) the process-wide ledger."""
    global _shared
    with _shared_lock:
        if _shared is not None:
            _shared.close()
        _shared = None


def get_ledger(db: Any = None, persist: bool = False) -> QuestionLedger:
    """persist=True: process-wide ledger backed by the local file (DEDUP_LEDGER_PATH is honoured per call).
    A failed/timed-out sync is retried on a later call, at most every RESYNC_INTERVAL_S. Otherwise a fresh in-memory one."""
    global _shared
    if not persist:
        return QuestionLedger(path=None)
    path = os.getenv("DEDUP_LEDGER_PATH") or DEFAULT_PATH
    with _shared_lock:
        if _shared is None or _shared.path != path:
            if _shared is not None:
                _shared.close()
            _shared = QuestionLedger(path=path)
        if db is not None and not _shared.sync_ok and (
            _shared.last_sync_attempt is None or time.monotonic() - _shared.last_sync_attempt >= RESYNC_INTERVAL_S
        ):
            _shared.sync_from_firestore(db)
        return _shared
