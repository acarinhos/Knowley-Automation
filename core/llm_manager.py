"""Güncel LLM sağlayıcıları, fallback ve gözlemlenebilir kota durumu."""

from __future__ import annotations

import json
import random
import logging
import functools
import glob
import os
import shutil
import subprocess
import tempfile
import threading
import time
import re
from collections import deque
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import cohere
from core import keep_awake
from core.english_only import english_only_enabled
from core.stage_timing import stage
import requests
from dotenv import load_dotenv
from google import genai
from google.genai import types
from groq import Groq


env_path = Path(__file__).resolve().parent.parent / ".env"
load_dotenv(dotenv_path=env_path)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("LLMManager")
# SDK'nin başarılı her HTTP isteğini terminale yazması panel logunu gereksiz
# kalabalıklaştırıyor. Hatalar ve uyarılar görünmeye devam eder.
logging.getLogger("httpx").setLevel(logging.WARNING)


def _loads_json_loose(raw: str) -> Any:
    """Lenient parse of ONE top-level JSON object, for every provider: BOM, code fences (any case, anywhere),
    prose before the first '{', trailing commas, stray closing braces and trailing prose. Rejects truncation
    (never falls back to an inner object), top-level arrays and a second JSON value right after the first."""
    clean = raw.lstrip("\ufeff").strip()
    fenced = re.search(r"```[A-Za-z]*[ \t]*\r?\n?(.*?)(?:```|\Z)", clean, re.S)
    if fenced:
        clean = fenced.group(1).strip()
    start = clean.find("{")
    if start < 0 or clean.startswith("["):
        raise json.JSONDecodeError("JSON nesnesi bekleniyordu", clean, 0)
    payload = clean[start:]
    decoder = json.JSONDecoder()
    try:
        data, end = decoder.raw_decode(payload)
    except json.JSONDecodeError:
        payload = _remove_trailing_json_commas(payload)
        data, end = decoder.raw_decode(payload)  # still invalid -> JSONDecodeError
    if payload[end:].lstrip(" \t\r\n}`,").startswith(("{", "[")):
        raise json.JSONDecodeError("JSON nesnesinden sonra ikinci değer var", clean, start + end)
    return data


def _remove_trailing_json_commas(source: str) -> str:
    """Remove commas immediately before a JSON object/array closer.

    Model responses occasionally add a trailing comma. Scan string boundaries
    so comma-like text inside a translated string is preserved exactly.
    """
    result: list[str] = []
    in_string = False
    escaped = False
    index = 0
    while index < len(source):
        char = source[index]
        if in_string:
            result.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
            result.append(char)
        elif char == ",":
            lookahead = index + 1
            while lookahead < len(source) and source[lookahead].isspace():
                lookahead += 1
            if lookahead >= len(source) or source[lookahead] not in "]}":
                result.append(char)
        else:
            result.append(char)
        index += 1
    return "".join(result)


class AllProvidersCoolingDown(RuntimeError):
    """No provider can be called now without repeating a known failure."""

    def __init__(
        self,
        retry_after: int,
        details: str,
        *,
        quota_limited: bool = False,
        retryable: bool = True,
        provider_errors: Optional[Dict[str, str]] = None,
        limit_reset_at: Optional[float] = None,
    ):
        self.limit_reset_at = limit_reset_at  # wall-clock epoch when every remaining provider is only waiting on a usage limit
        self.provider_errors = dict(provider_errors or {})  # provider -> redacted summary (<=300 chars)
        self.retry_after = max(1, int(retry_after))
        self.quota_limited = quota_limited
        # A quota error is not automatically worth retrying now: daily/monthly
        # exhaustion must be reported without treating the default 30s as a reset.
        self.retryable = bool(retryable)
        super().__init__(
            f"Tüm LLM sağlayıcıları geçici olarak kullanılamıyor; "
            f"en erken {self.retry_after}s sonra yeniden deneyin. {details}"
        )


_BILLING_MARKERS = (
    "prepayment credits are depleted", "credits are depleted", "insufficient credits", "insufficient_credits",
    "payment required", "credit balance is too low",
)


def _is_billing_error(error: Optional[BaseException]) -> bool:
    """Billing failure = HTTP 402, or an explicit depleted-credit phrase on a 402/403/status-less error.

    Never from a billing URL or word in a 413/429/400/503 body (Groq's "Upgrade to Dev Tier ... /settings/billing").
    """
    for _ in range(6):
        if error is None:
            return False
        if getattr(error, "billing_failure", None) is not None:
            return bool(error.billing_failure)
        status = getattr(error, "status_code", None)
        if status is None:
            status = getattr(error, "code", None)
        if status is None:
            status = getattr(getattr(error, "response", None), "status_code", None)
        text = str(error).casefold()
        if status == 402:
            return True
        if status is None and re.match(r"\s*(?:error code:\s*|http\s*)?402\b", text):
            return True
        if status in (None, 402, 403) and any(marker in text for marker in _BILLING_MARKERS):
            return True
        error = getattr(error, "original_error", None) or error.__cause__
    return False


def billing_disabled_reason(provider: str) -> str:
    where = "AI Studio'dan" if provider == "gemini" else "sağlayıcı panelinden"
    return f"fatura/kredi tükendi (HTTP 402) — {where} kredi yükleyin"


class ProviderCallError(RuntimeError):
    """Sanitized provider failure that retains retry and HTTP status metadata."""

    def __init__(self, provider: str, original: Exception) -> None:
        self.original_error = original
        self.response = getattr(original, "response", None)
        headers = getattr(self.response, "headers", {}) or {}
        status = getattr(original, "status_code", None)
        if status is None:
            status = getattr(self.response, "status_code", None)
        if status is None:
            match = re.search(r"\b(401|402|403|408|413|425|429|500|502|503|504)\b", str(original))
            status = int(match.group(1)) if match else None
        self.status_code = status
        text = str(original).casefold()
        raw_retry_after = (
            getattr(original, "retry_after", None)
            or headers.get("retry-after")
            or headers.get("x-ratelimit-reset-requests")
            or headers.get("x-ratelimit-reset-tokens")
        )
        self.retry_after = None
        if raw_retry_after is not None:
            try:
                self.retry_after = max(1, int(float(raw_retry_after)))
            except (TypeError, ValueError):
                duration_parts = re.findall(r"(\d+(?:\.\d+)?)(h|m|s)", str(raw_retry_after).casefold())
                if duration_parts:
                    self.retry_after = max(
                        1,
                        int(sum(float(value) * {"h": 3600, "m": 60, "s": 1}[unit] for value, unit in duration_parts)),
                    )
        self.billing_failure = _is_billing_error(original)
        if self.billing_failure:
            status = self.status_code = 402
        self.quota_limited = not self.billing_failure and (status == 429 or "resource_exhausted" in text or "quota" in text)
        # Per-minute limits (e.g. Groq TPM, "try again in 17s") are short cooldowns, never daily exhaustion.
        short_window = bool(
            re.search(r"\b(?:tpm|rpm)\b|perminute|(?:/|\bper\b)\s*(?:minute|second)\b|try again in \d+(?:\.\d+)?s\b", text)
        )
        # Genuine daily/monthly markers win over the short-window veto.
        self.quota_exhausted = (
            status == 429 and not self.billing_failure
            and bool(re.search(r"\b(?:per day|per month|daily|monthly|rpd|tpd)\b|perday|permonth|(?:/|\bper\b)\s*(?:day|month)\b", text))
        )
        if self.retry_after is None and status == 429:
            hint = re.search(r"try again in (?:(\d+)m)?(?:(\d+(?:\.\d+)?)s)?(?!\w)", text)
            if hint and (hint.group(1) or hint.group(2)):
                self.retry_after = max(1, int(int(hint.group(1) or 0) * 60 + float(hint.group(2) or 0) + 0.5))
        # A per-minute style 429 (or any 429 with a short retry hint) only needs a short cooldown.
        self.short_window = status == 429 and not self.quota_exhausted and (
            short_window or (self.retry_after is not None and self.retry_after <= 120)
        )
        self.retryable = not self.billing_failure and (
            self.quota_limited
            or status in (408, 425, 500, 502, 503, 504)
            or isinstance(original, requests.Timeout)
        )
        status_text = f"HTTP {status}" if status else type(original).__name__
        super().__init__(f"{provider} provider request failed ({status_text}).")


class _GeminiQuotaGuard:
    """Conservative, persistent client-side pacing for free-tier backfills.

    Gemini does not expose remaining project quota in normal generate-content
    responses. This guard therefore caps our own requests and token estimates;
    API 429 responses remain authoritative and add a model-specific cooldown.
    """

    def __init__(self, models: List[str]):
        self.models = list(dict.fromkeys(models))
        self.rpm = max(1, _int_env("GEMINI_RPM", 8) or 8)
        self.tpm = max(1, _int_env("GEMINI_TPM", 200_000) or 200_000)
        self.rpd = max(1, _int_env("GEMINI_RPD", 450) or 450)
        ledger = os.getenv("GEMINI_QUOTA_LEDGER_PATH", "").strip()
        project_ledger = Path(__file__).resolve().parent.parent / ".gemini_quota_ledger.json"
        if ledger:
            self.path = Path(ledger)
            self._migration_sources: list[Path] = []
        elif os.getenv("LOCALAPPDATA"):
            # Keep the frequently replaced file outside OneDrive/project sync.
            self.path = Path(os.environ["LOCALAPPDATA"]) / "Knowley" / "gemini_quota_ledger.json"
            self._migration_sources = [
                project_ledger.with_suffix(project_ledger.suffix + ".tmp"),
                project_ledger,
            ]
        else:
            self.path = project_ledger
            self._migration_sources = [project_ledger.with_suffix(project_ledger.suffix + ".tmp")]
        self.lock = threading.Lock()
        self.last_model_index = -1
        self._persistence_warning_emitted = False
        self.state: Dict[str, Dict[str, Any]] = {model: {"requests": [], "tokens": [], "day": "", "daily": 0, "cooldown_until": 0.0} for model in self.models}
        self._load()

    @classmethod
    def _pacific_datetime(cls, timestamp: Optional[float] = None) -> datetime:
        utc_now = datetime.fromtimestamp(timestamp or time.time(), timezone.utc)
        year = utc_now.year
        march_first = date(year, 3, 1)
        november_first = date(year, 11, 1)
        second_sunday_march = 1 + ((6 - march_first.weekday()) % 7) + 7
        first_sunday_november = 1 + ((6 - november_first.weekday()) % 7)
        dst_start_utc = datetime(year, 3, second_sunday_march, 10, tzinfo=timezone.utc)
        dst_end_utc = datetime(year, 11, first_sunday_november, 9, tzinfo=timezone.utc)
        offset = -7 if dst_start_utc <= utc_now < dst_end_utc else -8
        return utc_now.astimezone(timezone(timedelta(hours=offset)))

    @classmethod
    def _day_key(cls, timestamp: Optional[float] = None) -> str:
        return cls._pacific_datetime(timestamp).date().isoformat()

    def _load(self) -> None:
        def modified_at(candidate: Path) -> float:
            try:
                return candidate.stat().st_mtime
            except OSError:
                return 0.0

        candidates = [self.path, *self._migration_sources]
        candidates = sorted(
            (candidate for candidate in candidates if candidate.exists()),
            key=modified_at,
            reverse=True,
        )
        stored = None
        for candidate in candidates:
            try:
                parsed = json.loads(candidate.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    stored = parsed
                    break
            except (OSError, ValueError, TypeError):
                continue
        if stored is None:
            return
        today = self._day_key()
        for model in self.models:
            old = stored.get(model, {}) if isinstance(stored, dict) else {}
            if not isinstance(old, dict):
                continue
            self.state[model] = {
                "requests": [float(v) for v in old.get("requests", []) if _is_number(v)],
                "tokens": [[float(row[0]), int(row[1])] for row in old.get("tokens", []) if isinstance(row, list) and len(row) == 2 and _is_number(row[0]) and _is_number(row[1])],
                "day": str(old.get("day") or ""),
                "daily": int(old.get("daily", 0)) if old.get("day") == today else 0,
                "cooldown_until": float(old.get("cooldown_until", 0.0)),
            }

    def _save(self) -> None:
        """Persist pacing state when possible without blocking Gemini calls.

        The project commonly lives in a OneDrive-synced directory. Sync locks can
        make atomic replacement raise PermissionError; quota accounting still
        works in memory and the provider remains responsible for its hard limits.
        """
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(self.path.suffix + ".tmp")
            temporary.write_text(json.dumps(self.state, separators=(",", ":")), encoding="utf-8")
            temporary.replace(self.path)
        except OSError as exc:
            if not self._persistence_warning_emitted:
                logger.warning(
                    "Gemini local quota ledger could not be saved (%s); continuing with in-memory pacing.",
                    type(exc).__name__,
                )
                self._persistence_warning_emitted = True

    def reserve(self, prompt_tokens: int) -> tuple[str, int]:
        now = time.time()
        today = self._day_key(now)
        with self.lock:
            waits: list[int] = []
            count = len(self.models)
            for offset in range(count):
                index = (self.last_model_index + 1 + offset) % count
                model = self.models[index]
                state = self.state[model]
                if state["day"] != today:
                    state["day"], state["daily"] = today, 0
                state["requests"] = [stamp for stamp in state["requests"] if now - stamp < 60]
                state["tokens"] = [row for row in state["tokens"] if now - row[0] < 60]
                wait_for = max(0, int(float(state["cooldown_until"]) - now))
                if len(state["requests"]) >= self.rpm:
                    wait_for = max(wait_for, int(60 - (now - state["requests"][0])) + 1)
                if int(state["daily"]) >= self.rpd:
                    now_pacific = self._pacific_datetime(now)
                    next_day = now_pacific.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
                    wait_for = max(wait_for, int((next_day - now_pacific).total_seconds()))
                used_tokens = sum(row[1] for row in state["tokens"])
                if used_tokens + prompt_tokens > self.tpm:
                    earliest = state["tokens"][0][0] if state["tokens"] else now
                    wait_for = max(wait_for, int(60 - (now - earliest)) + 1)
                if wait_for > 0:
                    waits.append(wait_for)
                    continue
                state["requests"].append(now)
                state["tokens"].append([now, max(1, int(prompt_tokens))])
                state["daily"] = int(state["daily"]) + 1
                self.last_model_index = index
                self._save()
                return model, 0
            self._save()
            return "", max(1, min(waits) if waits else 60)

    def fail(self, model: str, error: Exception, timeout_cooldown: Optional[int] = None) -> int:
        text = str(error).lower()
        status = getattr(error, "status_code", None)
        if status is None:
            status = getattr(getattr(error, "response", None), "status_code", None)
        retry_match = re.search(r"(?:retry(?:-|_|\s+after|\s+in)?|retrydelay)\D{0,24}(\d+(?:\.\d+)?)", text)
        if timeout_cooldown is not None and _is_timeout_error(error):
            delay = timeout_cooldown  # bounded translation call timed out: short transient cooldown
        elif retry_match:
            delay = max(2, min(86_400, int(float(retry_match.group(1))) + 1))
        elif status == 429 or "429" in text or "resource_exhausted" in text or "quota" in text:
            if any(marker in text for marker in ("perday", "per_day", "requests_per_day", "per day", "daily limit")):
                now_local = self._pacific_datetime()
                next_day = now_local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
                delay = max(60, int((next_day - now_local).total_seconds()))
            else:
                delay = 60
        elif status == 404 or "not found" in text or "not supported" in text:
            delay = 86_400
        else:
            delay = 30
        with self.lock:
            self.state[model]["cooldown_until"] = max(float(self.state[model]["cooldown_until"]), time.time() + delay)
            self._save()
        return delay

    def succeed(self, model: str, actual_prompt_tokens: Optional[int] = None) -> None:
        with self.lock:
            self.state[model]["cooldown_until"] = 0.0
            if actual_prompt_tokens and self.state[model]["tokens"]:
                self.state[model]["tokens"][-1][1] = max(1, int(actual_prompt_tokens))
            self._save()


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _csv_env(name: str, defaults: List[str]) -> List[str]:
    raw = os.getenv(name)
    if not raw:
        return list(defaults)
    values = [item.strip() for item in raw.split(",") if item.strip()]
    return values or list(defaults)


def _env_flag(name: str, default: bool) -> bool:
    return os.getenv(name, "1" if default else "0").strip().lower() not in ("0", "false", "no", "off")


def _int_env(name: str, default: Optional[int]) -> Optional[int]:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _float_env(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, "") or default)
    except ValueError:
        return default
    return value if value > 0 else default


def _groq_reasoning_effort(model_name: str) -> Optional[str]:
    """GROQ_REASONING_EFFORT (low|medium|high; empty = off). Default: low in English-only mode, unset otherwise. gpt-oss only."""
    raw = os.getenv("GROQ_REASONING_EFFORT")
    value = ("low" if english_only_enabled() else "") if raw is None else raw.strip().casefold()
    return value if value in ("low", "medium", "high") and "gpt-oss" in model_name.casefold() else None


def _caused_by_timeout(error: Optional[BaseException]) -> bool:
    """Timeout by real exception type/cause chain (or an explicit flag), never by wrapper message text."""
    for _ in range(6):
        if error is None:
            return False
        if getattr(error, "timed_out", False):
            return True
        if not isinstance(error, (AllProvidersCoolingDown, ProviderCallError)) and _is_timeout_error(error):
            return True
        error = getattr(error, "original_error", None) or error.__cause__
    return False


def _translation_gemini_timeout() -> float:
    """Env TRANSLATION_GEMINI_TIMEOUT_SECONDS (default 15), floored at 10s: Gemini rejects shorter deadlines."""
    return max(10.0, _float_env("TRANSLATION_GEMINI_TIMEOUT_SECONDS", 15.0))


def _is_timeout_error(error: Exception) -> bool:
    """True for client/server deadline errors; the remaining models of that provider are skipped."""
    text = str(error).casefold()
    return (
        isinstance(error, (requests.Timeout, TimeoutError))
        or "timeout" in type(error).__name__.casefold()
        or "timed out" in text
        or "timeout" in text
        or "deadline_exceeded" in text
    )


def _is_connection_error(error: Optional[BaseException]) -> bool:
    for _ in range(6):
        if error is None:
            return False
        text = str(error).casefold()
        if isinstance(error, (requests.ConnectionError, ConnectionError)) or any(
                marker in text for marker in ("connection error", "connecterror", "name resolution", "getaddrinfo",
                                              "network is unreachable", "connection reset", "connection aborted")):
            return True
        error = getattr(error, "original_error", None) or error.__cause__
    return False


# --- Claude Code CLI provider (optional, never auto-selected) -------------------------------------------------
_CLAUDE_ENV_KEEP = {"PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "APPDATA", "LOCALAPPDATA",
                    "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "HOME", "USERPROFILE", "HOMEDRIVE",
                    "HOMEPATH", "USERNAME", "USERDOMAIN", "TEMP", "TMP", "LANG", "LC_ALL", "XDG_CONFIG_HOME", "TERM"}


def _valid_claude_model(name: str, env_name: str = "CLAUDE_MODELS") -> bool:
    ok = bool(re.match(r"^[A-Za-z0-9][\w.\-:/]*$", name))
    if not ok:
        logger.warning("%s içinde geçersiz model adı yok sayıldı: %r", env_name, name)
    return ok


# Translation-only models that failed (retired / rejected flag): skipped process-wide until the retry time passes.
_BAD_TRANSLATION_MODELS: Dict[str, float] = {}
_WARNED_TRANSLATION_MODELS: set = set()
_TRANSLATION_MODEL_FAILS: Dict[str, int] = {}  # consecutive generic failures per translation model
_BAD_TRANSLATION_LOCK = threading.Lock()
_MODEL_SPECIFIC_ERROR_RE = re.compile(
    r"not found|invalid model|unknown (?:option|model)|unrecognized (?:option|argument)|--effort|may not exist|does not exist"
    r"|issue with the selected model", re.I)


def claude_cmd() -> Optional[str]:
    """Claude Code CLI: CLAUDE_CLI_CMD, PATH, else the newest desktop-app install under APPDATA/Claude/claude-code."""
    return os.getenv("CLAUDE_CLI_CMD") or shutil.which("claude") or _discover_claude()


@functools.lru_cache(maxsize=None)
def _discover_claude() -> Optional[str]:
    # Trust assumption: these dirs are user-writable and the newest mtime wins; anyone who can write there can already run code as the user.
    roots = [os.path.join(os.environ.get("APPDATA", ""), "Claude", "claude-code")]
    roots += glob.glob(os.path.join(os.environ.get("LOCALAPPDATA", ""), "Claude-Data", "*", "claude-code"))
    found = [os.path.join(d, f) for root in roots for d, _, fs in os.walk(root) for f in fs if f in ("claude.exe", "claude")]
    return max(found, key=os.path.getmtime) if found else None


_CLAUDE_LOGIN_REASON = "Claude CLI'ye giriş yapılmamış — terminalde `claude auth login` çalıştırın"
_CLAUDE_LOGIN_RE = re.compile(
    r"^\s*(?:error:\s*)?(?:not logged in\b|invalid api key\b[^\n]*/login)[^\n]*$", re.I | re.M)
_CLAUDE_LIMIT_RE = re.compile(  # real forms: "You've hit your 5-hour limit · resets 7:40pm", "... your limit · resets 3pm"
    r"^\s*(?:error:\s*)?(?:claude (?:ai )?)?(?:usage limit reached|you'?ve hit your (?:[\w-]+ )?limit"
    r"|(?:[\w-]+ ){1,3}limit reached|rate limit (?:reached|exceeded))[^\n]*$", re.I | re.M)


def _classify_claude_output(text: str, whole: bool = False) -> Optional[str]:
    """Reason for the CLI's OWN error lines (line-anchored); whole=True (exit 0) requires the entire text to be one such line."""
    if whole and ("\n" in text.strip() or len(text) > 300):
        return None
    if _CLAUDE_LOGIN_RE.search(text):
        return _CLAUDE_LOGIN_REASON
    if _CLAUDE_LIMIT_RE.search(text):
        reset = re.search(r"resets?(?: at)?\s+([^.\n]{1,50})", text, re.I)  # keeps a trailing "(Europe/Istanbul)"
        epoch = re.search(r"limit reached\|(\d{10})\b", text, re.I)  # old form: "Claude AI usage limit reached|1700000000"
        when = reset.group(1).strip() if reset else f"epoch {epoch.group(1)}" if epoch else ""
        return CLAUDE_LIMIT_REASON + (f" (sıfırlanma: {when})" if when else "")
    return None


CLAUDE_LIMIT_REASON = "Claude abonelik kullanım limiti doldu"
_MONTHS = {m: i + 1 for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"))}
_WEEKDAYS = {d: i for i, d in enumerate(("mon", "tue", "wed", "thu", "fri", "sat", "sun"))}
_RESET_TIME_RE = re.compile(r"(?<![\d:])(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\b|(?<![\d:])([01]?\d|2[0-3]):([0-5]\d)\b", re.I)
_RESET_DATE_RE = re.compile(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})\b", re.I)
_RESET_WEEKDAY_RE = re.compile(r"\b(mon|tue|wed|thu|fri|sat|sun)[a-z]*\b", re.I)
_RESET_TZ_RE = re.compile(r"\(([A-Za-z][A-Za-z0-9_+\-]*(?:/[A-Za-z0-9_+\-]+)*)\)")


def parse_limit_reset(text: str, now: Optional[float] = None) -> Optional[float]:
    """Epoch of the next reset named in "... resets 3pm", "resets 3:30pm (Europe/Istanbul)", "resets Nov 20, 2pm",
    "resets Mon 9am", "resets 15:00"; None when it cannot be read or is implausible (> 8 days away).

    Without a "(Zone)" the machine's local zone is used; a named zone that cannot be resolved gives None.
    """
    from zoneinfo import ZoneInfo
    now = time.time() if now is None else now
    stamp = re.search(r"(?:limit reached\||\bepoch\s+)(\d{10})\b", text or "", re.I)
    if stamp:
        return float(stamp.group(1)) if 0 < float(stamp.group(1)) - now <= 8 * 86400 else None
    match = re.search(r"resets?(?: at)?\s+(.*)", text or "", re.I | re.S)
    body = match.group(1) if match else (text or "")
    tz = None
    zone = _RESET_TZ_RE.search(body)
    if zone:
        try:
            tz = timezone.utc if zone.group(1).upper() in {"UTC", "GMT", "Z"} else ZoneInfo(zone.group(1))
        except Exception:  # no tzdata on Windows: Istanbul has been fixed UTC+3 since 2016; any other unknown zone is unreadable
            if zone.group(1) not in ("Europe/Istanbul", "Asia/Istanbul"):
                return None  # never guess: the caller falls back to the safe default wait
            tz = timezone(timedelta(hours=3))
        body = _RESET_TZ_RE.sub(" ", body)
    current = datetime.fromtimestamp(now, tz) if tz else datetime.fromtimestamp(now).astimezone()
    clock = _RESET_TIME_RE.search(body)
    if not clock:
        return None
    if clock.group(1):
        hour, minute = int(clock.group(1)) % 12, int(clock.group(2) or 0)
        if not 1 <= int(clock.group(1)) <= 12 or minute > 59:
            return None
        hour += 12 if clock.group(3).lower() == "p" else 0
    else:
        hour, minute = int(clock.group(4)), int(clock.group(5))
    day = _RESET_DATE_RE.search(body)
    try:
        if day:
            month, dom = _MONTHS[day.group(1).lower()[:3]], int(day.group(2))
            target = current.replace(month=month, day=dom, hour=hour, minute=minute, second=0, microsecond=0)
            if target < current - timedelta(days=1):
                target = target.replace(year=target.year + 1)
        else:
            target = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
            week = _RESET_WEEKDAY_RE.search(body)
            if week:
                target += timedelta(days=(_WEEKDAYS[week.group(1).lower()[:3]] - current.weekday()) % 7)
            if target <= current:
                target += timedelta(days=7 if week else 1)
    except ValueError:
        return None
    result = target.timestamp()
    return result if 0 < result - now <= 8 * 86400 else None


def claude_limit_retry_at(error: Optional[BaseException], hits: int = 1, now: Optional[float] = None) -> float:
    """Wall-clock time to try Claude again after a usage-limit error: the parsed reset (+60 s), else 5 h + 60 s.

    ``hits`` = consecutive limit errors without a success; from the 2nd on the wait is at least 15 min doubling to 2 h,
    so a mis-parsed or still-limited reset never turns into a tight retry loop.
    """
    now = time.time() if now is None else now
    reason = claude_failure_reason(error) or ""
    reset = parse_limit_reset(reason, now) or parse_limit_reset(str(error or ""), now)
    wait = (reset - now + 60) if reset else _float_env("CLAUDE_LIMIT_DEFAULT_WAIT_SECONDS", 5 * 3600.0) + 60
    if hits >= 2:
        wait = max(wait, min(900.0 * 2 ** (hits - 2), 7200.0))
    return now + max(60.0, wait)


def is_claude_limit_reason(reason: Optional[str]) -> bool:
    return bool(reason) and reason.startswith(CLAUDE_LIMIT_REASON)


class ClaudeSlotTimeout(TimeoutError):
    """Waited too long for a free CLI slot: local congestion, not a slow Claude."""


class ClaudeCLIError(RuntimeError):
    def __init__(self, message: str, reason: Optional[str] = None) -> None:
        super().__init__(message)
        self.reason = reason


def claude_failure_reason(error: Optional[BaseException]) -> Optional[str]:
    """Turkish disable reason carried by a ClaudeCLIError (login/usage limit), else None (generic failure)."""
    for _ in range(4):
        if error is None:
            return None
        if isinstance(error, ClaudeCLIError):
            return error.reason
        error = getattr(error, "original_error", None) or error.__cause__
    return None


def _claude_child_env() -> Dict[str, str]:
    """Minimal child environment: no *_API_KEY / project secrets, only what the CLI needs to find its login."""
    return {
        k: v for k, v in os.environ.items()
        if (k.upper() in _CLAUDE_ENV_KEEP or k.upper().startswith("CLAUDE_CODE_OAUTH")) and not k.upper().endswith("_API_KEY")
    }


_claude_ready_cache: Dict[str, Any] = {"value": None, "at": 0.0}
CLAUDE_NOT_READY_TTL = 60.0  # a False result is rechecked after this, so `claude auth login` is picked up without restart


def claude_ready() -> bool:
    """CLI present AND logged in (`claude auth status`); False on any problem. True is cached per process, False for 60 s."""
    cached = _claude_ready_cache["value"]
    if cached is True or (cached is False and time.monotonic() - _claude_ready_cache["at"] < CLAUDE_NOT_READY_TTL):
        return cached
    value = False
    cmd = claude_cmd()
    if cmd:
        try:
            result = subprocess.run([cmd, "auth", "status"], capture_output=True, text=True, timeout=30,
                                    env=_claude_child_env())
            value = bool(json.loads(result.stdout).get("loggedIn"))
        except Exception:
            value = False
    _claude_ready_cache.update(value=value, at=time.monotonic())
    return value


def _claude_ready_cache_clear() -> None:
    _claude_ready_cache.update(value=None, at=0.0)


claude_ready.cache_clear = _claude_ready_cache_clear  # same helper name the lru_cache version had


def _reap_process(proc: Any) -> None:
    """After a tree kill: drain briefly; a surviving grandchild holding the pipes must not block (was an unbounded communicate())."""
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        logger.warning("claude CLI did not exit within 5s after tree kill")
    except (OSError, ValueError) as e:
        logger.debug("claude reap wait failed: %s", e)

    def _close():  # may block on a pipe held by a surviving grandchild: never on the caller's thread
        for s in (proc.stdin, proc.stdout, proc.stderr):
            try:
                s.close()
            except (OSError, ValueError, AttributeError):
                pass
    threading.Thread(target=_close, daemon=True).start()


def _kill_process_tree(proc: Any) -> None:
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=15)
        else:
            import signal
            os.killpg(proc.pid, signal.SIGKILL)
    except Exception:
        pass
    try:
        proc.kill()
    except Exception:
        pass


_ISOLATION_CACHE: Dict[str, tuple] = {}
_PROBE_LOCK = threading.Lock()  # one --help probe at a time; also guards _isolation_warned
_ISOLATION_FLAGS = ("--safe-mode", "--strict-mcp-config")
_PROBED_FLAGS = _ISOLATION_FLAGS + ("--effort",)
_EFFORT_LEVELS = {"low", "medium", "high", "xhigh", "max"}


def _claude_isolation_flags(cmd: str) -> Optional[tuple]:
    """Flags (exact tokens) this CLI lists in --help; None when the probe FAILED (never cached, retried next call).
    Without them every call loaded ~460k tokens of user context."""
    with _PROBE_LOCK:
        if cmd in _ISOLATION_CACHE:
            return _ISOLATION_CACHE[cmd]
        try:
            with tempfile.TemporaryDirectory() as tmp:
                help_text = subprocess.run([cmd, "--help"], capture_output=True, text=True, timeout=30,
                                           env=_claude_child_env(), cwd=tmp).stdout or ""
        except Exception:
            return None
        if not help_text.strip():
            return None
        flags = tuple(f for f in _PROBED_FLAGS if re.search(rf"(?<![\w-]){re.escape(f)}(?![\w-])", help_text))
        _ISOLATION_CACHE[cmd] = flags
        return flags


_ISOLATION_MISSING_REASON = ("Claude CLI --safe-mode/--strict-mcp-config bayraklarını desteklemiyor (veya sürüm sorgulanamadı); "
                             "her çağrı yüzbinlerce token bağlam yükler. CLI'yi güncelleyin ya da CLAUDE_REQUIRE_ISOLATION=0 ile kapatın")
_isolation_warned = False


_claude_context_warned = False


def _warn_if_context_bloat(usage: Dict[str, Any], prompt_chars: int) -> None:
    global _claude_context_warned
    if not _claude_context_warned and usage.get("input_tokens", 0) > prompt_chars // 3 + 50_000:
        _claude_context_warned = True
        logger.warning("Claude CLI çağrısı beklenenden çok fazla girdi bağlamı yüklüyor (%d token); abonelik kotası hızla "
                       "tükenebilir. CLI'nin --safe-mode/--strict-mcp-config desteğini ve MCP/eklenti ayarlarını kontrol edin.",
                       usage["input_tokens"])


def run_claude_cli(system_prompt: str, user_prompt: str, model: str, timeout: float,
                   usage_out: Optional[Dict[str, Any]] = None, effort: Optional[str] = None,
                   no_thinking: bool = False) -> str:
    """One headless `claude -p` call: prompt via stdin, no tools/session/slash commands, neutral cwd, tree kill on timeout."""
    argv = [claude_cmd() or "claude", "-p", "--model", model, "--tools", "", "--no-session-persistence",
            "--disable-slash-commands", "--output-format", "json"]
    flags = _claude_isolation_flags(argv[0])
    if flags is None or not all(f in flags for f in _ISOLATION_FLAGS):
        if os.getenv("CLAUDE_REQUIRE_ISOLATION", "1").strip().casefold() not in {"0", "false", "no", "off"}:
            raise ClaudeCLIError("claude CLI isolation flags missing", _ISOLATION_MISSING_REASON)
        global _isolation_warned
        with _PROBE_LOCK:
            first_warning, _isolation_warned = not _isolation_warned, True
        if first_warning:
            logger.warning("Claude CLI izolasyon bayrakları yok: %s", _ISOLATION_MISSING_REASON)
    argv += [f for f in (flags or ()) if f in _ISOLATION_FLAGS]
    if effort and effort.casefold() in _EFFORT_LEVELS and "--effort" in (flags or ()):
        argv += ["--effort", effort.casefold()]  # fewer thinking tokens; skipped silently on CLIs without the flag
    if system_prompt:
        argv += ["--system-prompt", system_prompt]
    child_env = _claude_child_env()
    if no_thinking:  # measured: adaptive thinking was ~half of a translation call's output tokens (haiku)
        child_env.update(MAX_THINKING_TOKENS="0", CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING="1")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:  # a surviving grandchild's cwd must not mask the TimeoutError
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                encoding="utf-8", env=child_env, cwd=tmp, start_new_session=os.name != "nt")
        try:
            out, err = proc.communicate(user_prompt + "\n\nRespond with a single valid JSON object only.", timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_process_tree(proc)
            _reap_process(proc)
            raise TimeoutError(f"claude CLI timed out after {timeout:.0f}s") from None
    text = (out or "").strip()
    try:  # --output-format json wraps the answer with stop_reason/usage; plain text is accepted too
        wrapper = json.loads(text)
    except ValueError:
        wrapper = None
    if isinstance(wrapper, dict) and (wrapper.get("type") == "result" or "session_id" in wrapper):
        text = str(wrapper.get("result") or "").strip()
        usage = wrapper.get("usage") or {}
        if usage_out is not None:
            usage_out.update(
                input_tokens=sum(int(usage.get(k) or 0) for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")),
                output_tokens=int(usage.get("output_tokens") or 0),
                thinking_tokens=int((usage.get("output_tokens_details") or {}).get("thinking_tokens") or 0),
                cost_usd=float(wrapper.get("total_cost_usd") or 0.0),
                stop_reason=wrapper.get("stop_reason"),
            )
        if usage_out:
            _warn_if_context_bloat(usage_out, len(system_prompt) + len(user_prompt))
        out = text
        is_error = bool(wrapper.get("is_error")) or (wrapper.get("subtype") or "success") != "success"
        if is_error and not text:
            text = str(wrapper.get("subtype") or "error")
    else:
        is_error = False
    failed = bool(proc.returncode) or is_error
    if failed:
        reason = _classify_claude_output(f"{err or ''}\n{text}")
    elif text:  # exit 0: only a single-line CLI-style error that is NOT a JSON answer counts
        try:
            json.loads(text)
            reason = None
        except ValueError:
            reason = _classify_claude_output(text, whole=True)
    else:
        reason = None
    if failed or not text or reason:
        raise ClaudeCLIError(f"claude CLI exit {proc.returncode}: {(err or text or '').strip()[:150]}", reason)
    return out


class MultiLLMManager:
    """Free-tier multi-provider router with rotation and quota-aware fallback.

    Hesaba özgü limitleri hiçbir sağlayıcı ortak bir kota API'siyle sunmadığı
    için UI iki sinyali ayrı gösterir: bu süreçte gözlenen kullanım ve API'nin
    döndürdüğü gerçek rate-limit başlıkları (Groq). Ortam değişkeniyle girilen
    limitler tahmin olarak etiketlenir.
    """

    GEMINI_MODELS = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
    GROQ_MODELS = [
        "openai/gpt-oss-120b",
        "openai/gpt-oss-20b",
        "qwen/qwen3.8-27b",
    ]  # qwen3.6-27b removed: Groq answers 404 model_not_found
    # Live bench (production-size prompts): r7b 11s gen / 15s translation, r-08 ~35s, command-a times out (>90s).
    # Groq on-demand per-minute input limits seen in production (413 "Limit 7000, Requested 7560" = prompt + max_tokens).
    GROQ_MODEL_ITPM = {"qwen/qwen3.8-27b": 7000, "openai/gpt-oss-20b": 8000}
    COHERE_MODELS = ["command-r7b-12-2024", "command-r-08-2024", "command-a-03-2025"]
    # Live bench (production-size prompts): bolt-e4b ~11s gen / ~15s translation (occasional invalid JSON);
    # minimax-m3.1-flash valid but 28-47s. gpt-oss-20b times out even on tiny pings; riva-translate is a
    # translation-only model (400 on generation, echoes the prompt on translation). gpt-oss-120b: 410 Gone.
    NVIDIA_MODELS = ["nvidia/nemotron-3.5-bolt-e4b", "minimaxai/minimax-m3.1-flash"]
    NVIDIA_BASE_URL = "https://integrate.api.nvidia.com/v1"
    CLAUDE_MODELS = ["haiku", "sonnet", "opus"]  # haiku first: cheapest subscription usage
    _claude_slots = threading.Semaphore(max(1, _int_env("CLAUDE_MAX_CONCURRENT", 6) or 6))  # concurrent CLI processes

    def __init__(self):
        self.providers: List[str] = []
        self._lock = threading.Lock()
        self._provider_cursor = 0
        self._provider_health: Dict[str, deque] = {}
        self._probe_cache: Dict[str, Any] = {"at": 0.0, "providers": {}}
        self._provider_cooldown_until: Dict[str, float] = {}
        self._provider_cooldown_retryable: Dict[str, bool] = {}
        self._provider_cooldown_quota: Dict[str, bool] = {}
        self._provider_429_count: Dict[str, int] = {}
        self._provider_disabled_reason: Dict[str, str] = {}
        self._provider_limit_until: Dict[str, float] = {}  # wall-clock retry time of a usage-limit cooldown (not a disable)
        self._claude_limit_hits = 0  # consecutive Claude limit errors without a success
        self._primary_timeouts = 0
        self._provider_timeouts: Dict[str, int] = {}  # consecutive timeouts per non-primary provider (escalating cooldown)
        self.usage: Dict[str, Dict[str, Any]] = {}
        self.last_call: Dict[str, Any] = {}

        excluded = self._excluded_models()
        self.gemini_models = [m for m in _csv_env("GEMINI_MODELS", self.GEMINI_MODELS) if m.casefold() not in excluded]
        quota_guard_setting = os.getenv("GEMINI_QUOTA_GUARD", "true").strip().casefold()
        self.gemini_quota_guard = (
            _GeminiQuotaGuard(self.gemini_models)
            if quota_guard_setting in {"1", "true", "yes", "on"}
            else None
        )
        self.groq_models = [m for m in _csv_env("GROQ_MODELS", self.GROQ_MODELS) if m.casefold() not in excluded]
        self.cohere_models = [m for m in _csv_env("COHERE_MODELS", self.COHERE_MODELS) if m.casefold() not in excluded]
        self.nvidia_models = [m for m in _csv_env("NVIDIA_MODELS", self.NVIDIA_MODELS) if m.casefold() not in excluded]
        self.claude_models = [m for m in _csv_env("CLAUDE_MODELS", self.CLAUDE_MODELS) if _valid_claude_model(m)]
        if not self.claude_models:
            self.claude_models = list(self.CLAUDE_MODELS)
        raw_provider_allowlist = os.getenv("LLM_ALLOWED_PROVIDERS")
        allowed_providers = (
            {provider.strip().casefold() for provider in raw_provider_allowlist.split(",") if provider.strip()}
            if raw_provider_allowlist is not None
            else {"gemini", "groq", "cohere", "nvidia"}
        )
        if raw_provider_allowlist is None and english_only_enabled():
            allowed_providers.add("claude")  # last-resort fallback (see _last_resort); still needs a ready CLI
        self.primary_provider = os.getenv("LLM_PRIMARY_PROVIDER", "").strip().casefold()
        self._primary_excluded = False
        if self.primary_provider == "claude":
            if not raw_provider_allowlist or "claude" in allowed_providers:
                allowed_providers.add("claude")  # primary implies enabled, but never overrides an explicit exclusion
            else:
                self._primary_excluded = True
                logger.warning("LLM_PRIMARY_PROVIDER=claude ama LLM_ALLOWED_PROVIDERS/seçim claude'u dışlıyor; claude kullanılmayacak.")
        if raw_provider_allowlist is None:
            logger.info(
                "LLM_ALLOWED_PROVIDERS ayarlı değil; anahtarı bulunan sağlayıcılar yedek sırasıyla etkin."
            )

        self.gemini_key = os.getenv("GEMINI_API_KEY")
        if self.gemini_key and self.gemini_models and (allowed_providers is None or "gemini" in allowed_providers):
            try:
                # Keep the default interactive timeout short, but allow bulk
                # backfills to request a longer deadline via environment.
                self.gemini_client = genai.Client(
                    api_key=self.gemini_key,
                    http_options={"timeout": _int_env("GEMINI_TIMEOUT_MS", 60000)},
                )
                self.providers.append("gemini")
            except Exception as exc:
                logger.warning("Gemini başlatılamadı: %s", exc)

        self.groq_key = os.getenv("GROQ_API_KEY")
        if self.groq_key and self.groq_models and (allowed_providers is None or "groq" in allowed_providers):
            try:
                self.groq_client = Groq(
                    api_key=self.groq_key,
                    timeout=_float_env("GROQ_TIMEOUT_SECONDS", 15.0),
                    max_retries=0,
                )
                self.providers.append("groq")
            except Exception as exc:
                logger.warning("Groq başlatılamadı: %s", exc)

        self.cohere_key = os.getenv("COHERE_API_KEY")
        if self.cohere_key and self.cohere_models and (allowed_providers is None or "cohere" in allowed_providers):
            try:
                self.cohere_client = cohere.ClientV2(
                    api_key=self.cohere_key,
                    timeout=_float_env("COHERE_TIMEOUT_SECONDS", 45.0),
                    max_retries=0,
                )
                self.providers.append("cohere")
            except Exception as exc:
                logger.warning("Cohere başlatılamadı: %s", exc)

        self.nvidia_key = os.getenv("NVIDIA_API_KEY")
        self.nvidia_base_url = os.getenv("NVIDIA_BASE_URL", self.NVIDIA_BASE_URL).rstrip("/")
        if self.nvidia_key and self.nvidia_models and (allowed_providers is None or "nvidia" in allowed_providers):
            self.providers.append("nvidia")

        # Claude CLI only when explicitly listed in LLM_ALLOWED_PROVIDERS (never in the default set) and logged in.
        if "claude" in allowed_providers and claude_ready():
            self.providers.append("claude")
        if self.primary_provider and self.primary_provider not in self.providers and not self._primary_excluded:
            logger.warning("LLM_PRIMARY_PROVIDER=%s ama sağlayıcı hazır değil (claude için CLI kurulu ve giriş yapılmış olmalı); "
                           "diğer sağlayıcılarla devam ediliyor.", self.primary_provider)

        if not self.providers:
            if allowed_providers is not None:
                raise ValueError(
                    "LLM_ALLOWED_PROVIDERS içinde kullanılabilir bir sağlayıcı anahtarı yok"
                )
            raise ValueError("Hiçbir LLM API anahtarı bulunamadı!")

        for provider in self.providers:
            self.usage[provider] = {
                "requests": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "last_model": None,
                "last_error": None,
                "rate_headers": {},
            }
        logger.info("Aktif LLM Sağlayıcıları: %s", self.providers)

    def _record_success(
        self,
        provider: str,
        model: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        headers: Optional[Dict[str, Any]] = None,
        thinking_tokens: int = 0,
    ) -> None:
        with self._lock:
            state = self.usage.setdefault(provider, {})
            state["requests"] = int(state.get("requests", 0)) + 1
            state["input_tokens"] = int(state.get("input_tokens", 0)) + int(input_tokens or 0)
            state["output_tokens"] = int(state.get("output_tokens", 0)) + int(output_tokens or 0)
            if provider == "claude":
                state["thinking_tokens"] = int(state.get("thinking_tokens", 0)) + int(thinking_tokens or 0)
            state["last_model"] = model
            state["last_error"] = None
            if headers:
                interesting = {
                    str(key).lower(): str(value)
                    for key, value in headers.items()
                    if str(key).lower().startswith("x-ratelimit-") or str(key).lower() == "retry-after"
                }
                state["rate_headers"] = interesting
            self.last_call = {
                "provider": provider,
                "model": model,
                "input_tokens": int(input_tokens or 0),
                "output_tokens": int(output_tokens or 0),
            }

    def _record_error(self, provider: str, error: Exception) -> None:
        with self._lock:
            self.usage.setdefault(provider, {})["last_error"] = self._safe_error_summary(error)

    def _safe_error_summary(self, error: Exception) -> str:
        text = str(error)
        for secret in (
            self.gemini_key,
            os.getenv("GROQ_API_KEY"),
            os.getenv("COHERE_API_KEY"),
            os.getenv("NVIDIA_API_KEY"),
            os.getenv("ANTHROPIC_API_KEY"),
            os.getenv("AZURE_TRANSLATOR_KEY"),
        ):
            if secret and len(secret.strip()) >= 8:
                text = text.replace(secret.strip(), "[redacted]")
        # Order matters: scheme+token first, then whole Authorization value, then key=value, then key shapes.
        text = re.sub(r"(?i)\b(Bearer|Basic)\s+\S+", r"\1 [redacted]", text)
        text = re.sub(r"(?i)(\bauthorization[\"']?\s*[:=]\s*[\"']?)[^\r\n,;\"'}]+", r"\1[redacted]", text)
        text = re.sub(
            r"(?i)(\b(?:x-goog-api-key|api[_-]?key|key|token|secret|password)[\"']?\s*[:=]\s*[\"']?)[^\s,;\"'&}]+",
            r"\1[redacted]",
            text,
        )
        text = re.sub(r"\b(?:sk[-_]|gsk_|nvapi-)[-_A-Za-z0-9]{10,}|\bAIza[-_A-Za-z0-9]{10,}", "[redacted]", text)
        return text[:300]  # truncate only after redaction so a cut key cannot leak

    def _groq_itpm_limits(self) -> Dict[str, int]:
        """GROQ_MODEL_ITPM plus env override GROQ_MODEL_ITPM_JSON='{"model": 6000}' (a paid tier: raise or set 0 to drop a model)."""
        limits = dict(self.GROQ_MODEL_ITPM)
        try:
            limits.update({str(k): int(v) for k, v in json.loads(os.getenv("GROQ_MODEL_ITPM_JSON") or "{}").items()})
        except (ValueError, TypeError, AttributeError):
            logging.warning("GROQ_MODEL_ITPM_JSON geçersiz, yok sayıldı.")
        return limits

    def _call_groq(self, system_prompt: str, user_prompt: str, max_output_tokens: Optional[int] = None) -> str:
        last_error: Optional[Exception] = None
        max_tokens = max_output_tokens or _int_env("GROQ_MAX_OUTPUT_TOKENS", 1800)
        est_tokens = int((len(system_prompt) + len(user_prompt)) / 3.4) + max_tokens  # ~3.7 chars/token measured; 3.4 = safety margin
        for model_name in self.groq_models:
            limit = self._groq_itpm_limits().get(model_name) if _env_flag("GROQ_SKIP_OVERSIZE", True) else None
            if limit and est_tokens > limit:  # would be a guaranteed 413: do not burn a request on it
                last_error = last_error or RuntimeError(f"istem ~{est_tokens} token, {model_name} sınırı {limit}")
                continue
            try:
                request = {
                    "model": model_name,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    "response_format": {"type": "json_object"},
                    # Free/on-demand Groq hesaplarında istem + azami çıktı
                    # birlikte TPM limitine sayılır. 2048 bu projenin uzun
                    # istemiyle 8000'i az farkla aşıyordu.
                    "max_tokens": max_tokens,
                    "temperature": 0.7,
                }
                effort = _groq_reasoning_effort(model_name)
                if effort:  # gpt-oss reasoning tokens count against max_tokens/TPM: pilot mean 1585 of 1800 for a ~900-token answer
                    request["reasoning_effort"] = effort
                headers: Dict[str, Any] = {}

                def send() -> Any:
                    try:
                        raw = self.groq_client.chat.completions.with_raw_response.create(**request)
                        return raw.parse(), dict(raw.headers)
                    except AttributeError:
                        return self.groq_client.chat.completions.create(**request), {}

                try:
                    completion, headers = send()
                except Exception as first:
                    if ("reasoning_effort" not in request or getattr(first, "status_code", None) != 400
                            or "reasoning_effort" not in str(first)):
                        raise
                    request.pop("reasoning_effort")  # model/API rejects the parameter: once without it
                    completion, headers = send()
                usage = getattr(completion, "usage", None)
                self._record_success(
                    "groq",
                    model_name,
                    getattr(usage, "prompt_tokens", 0) if usage else 0,
                    getattr(usage, "completion_tokens", 0) if usage else 0,
                    headers,
                )
                return completion.choices[0].message.content or "{}"
            except Exception as exc:
                last_error = exc
                error_text = str(exc).lower()
                status = getattr(exc, "status_code", None)
                if status is None:
                    status = getattr(getattr(exc, "response", None), "status_code", None)
                # HTTP status is authoritative; text matching only when there is none
                # (413 bodies contain numbers like "Requested 8403/9429").
                if status is None:
                    text_break = bool(re.search(r"\b(429|401|403)\b", error_text)) or "resource_exhausted" in error_text
                else:
                    text_break = False
                if _is_timeout_error(exc) or status in (401, 403, 429) or text_break:
                    # 413 (TPM/ITPM) is per model (gpt-oss 8000, qwen 7000): try the next model.
                    break
                continue
        if last_error:
            raise ProviderCallError("Groq", last_error) from last_error
        raise RuntimeError("Groq modellerinin hiçbirine erişilemedi.")

    def _call_cohere(
        self, system_prompt: str, user_prompt: str, max_output_tokens: Optional[int] = None,
        request_timeout: Optional[float] = None,
    ) -> str:
        last_error: Optional[Exception] = None
        for model_name in self.cohere_models:
            try:
                response = self.cohere_client.chat(
                    model=model_name,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": f"{user_prompt}\n\n" + (
                            "NOTE: Return only the raw JSON object." if english_only_enabled()  # a Turkish tail pulled answers into Turkish
                            else "NOT: Yalnızca ham JSON nesnesi döndür.")},
                    ],
                    response_format={"type": "json_object"},
                    # command-r/r7b reject max_tokens > 4096 with HTTP 400 (7-language translation asks for ~4900).
                    max_tokens=min(max_output_tokens or 4096, 8192 if model_name.lower().startswith("command-a") else 4096),
                    temperature=0.7,
                    # Fast mode: one bounded attempt instead of SDK retries x default timeout.
                    **({"request_options": {"timeout_in_seconds": request_timeout, "max_retries": 0}} if request_timeout else {}),
                )
                usage = getattr(response, "usage", None)
                tokens = getattr(usage, "tokens", None) if usage else None
                self._record_success(
                    "cohere",
                    model_name,
                    getattr(tokens, "input_tokens", 0) if tokens else 0,
                    getattr(tokens, "output_tokens", 0) if tokens else 0,
                )
                if str(getattr(response, "finish_reason", "")).upper() == "MAX_TOKENS":
                    # Truncated JSON is a failure for this model; the loop moves on (command-a allows 8192).
                    raise ValueError(f"{model_name} output truncated at max_tokens")
                return response.message.content[0].text
            except Exception as exc:
                last_error = exc
                error_text = str(exc).lower()
                status = getattr(exc, "status_code", None)
                if status is None:
                    status = getattr(getattr(exc, "response", None), "status_code", None)
                if (
                    _is_timeout_error(exc)
                    or status in (401, 403, 429)
                    or "429" in error_text
                    or "401" in error_text
                    or "403" in error_text
                    or "too many requests" in error_text
                ):
                    break
                continue
        if last_error:
            raise ProviderCallError("Cohere", last_error) from last_error
        raise RuntimeError("Cohere modellerinin hiçbirine erişilemedi.")

    def _call_gemini(
        self,
        system_prompt: str,
        user_prompt: str,
        response_schema: Optional[Dict[str, Any]] = None,
        request_timeout: Optional[float] = None,
    ) -> str:
        last_error: Optional[Exception] = None
        attempted: set[str] = set()
        quota_waits: list[int] = []
        local_quota_block = False
        api_errors_are_quota = True
        api_errors_are_retryable = True
        while len(attempted) < len(self.gemini_models):
            if self.gemini_quota_guard:
                # Treat each prompt character as one token for quota pacing.
                # This is intentionally conservative for multilingual prompts.
                prompt_tokens = max(1, len(system_prompt) + len(user_prompt))
                model_name, wait_seconds = self.gemini_quota_guard.reserve(prompt_tokens)
                # The local guard is the only blocker (no API error yet) and the wait is short:
                # sleep the exact remainder here instead of bouncing through fallback/worker pause.
                local_waits = 0
                while (
                    not model_name and last_error is None and local_waits < 3
                    and wait_seconds <= _float_env("GEMINI_LOCAL_WAIT_MAX_SECONDS", 10.0)
                ):
                    local_waits += 1
                    with stage("provider_wait"):
                        time.sleep(wait_seconds)
                    model_name, wait_seconds = self.gemini_quota_guard.reserve(prompt_tokens)
                if not model_name:
                    quota_waits.append(wait_seconds)
                    local_quota_block = True
                    break
            else:
                model_name = next((model for model in self.gemini_models if model not in attempted), "")
                if not model_name:
                    break
            attempted.add(model_name)
            try:
                config: Dict[str, Any] = {
                    "system_instruction": system_prompt,
                    "response_mime_type": "application/json",
                    "temperature": 0.7,
                    # A question or a four-language repair batch needs only a
                    # small JSON response. A 65k ceiling adds latency and can
                    # trigger Gemini's server-side deadline on these prompts.
                    "max_output_tokens": _int_env("GEMINI_MAX_OUTPUT_TOKENS", 8192),
                    "automatic_function_calling": types.AutomaticFunctionCallingConfig(disable=True),
                }
                if response_schema:
                    config["response_schema"] = response_schema
                if request_timeout:  # translation (fast) calls only; generation keeps the client-wide GEMINI_TIMEOUT_MS
                    config["http_options"] = types.HttpOptions(timeout=int(request_timeout * 1000))
                response = self.gemini_client.models.generate_content(
                    model=model_name,
                    contents=user_prompt,
                    config=config,
                )
                usage = getattr(response, "usage_metadata", None)
                self._record_success(
                    "gemini",
                    model_name,
                    getattr(usage, "prompt_token_count", 0) if usage else 0,
                    getattr(usage, "candidates_token_count", 0) if usage else 0,
                )
                if self.gemini_quota_guard:
                    self.gemini_quota_guard.succeed(model_name)
                return response.text or "{}"
            except Exception as exc:
                last_error = exc
                if _is_billing_error(exc):  # credits depleted: no local cooldown, no other-model retry
                    raise ProviderCallError("Gemini", exc) from exc
                status = getattr(exc, "status_code", None)
                if status is None:
                    status = getattr(getattr(exc, "response", None), "status_code", None)
                if self.gemini_quota_guard:
                    delay = self.gemini_quota_guard.fail(
                        model_name, exc,
                        timeout_cooldown=int(_float_env("TRANSLATION_TIMEOUT_COOLDOWN_SECONDS", 5.0)) if request_timeout else None,
                    )
                    quota_waits.append(delay)
                    text = str(exc).lower()
                    is_quota_error = (
                        status == 429
                        or status == 403 and "quota" in text
                        or "429" in text
                        or "resource_exhausted" in text
                        or "quota" in text
                    )
                    is_retryable_error = (
                        is_quota_error
                        or status in (408, 425, 500, 502, 503, 504)
                        or any(marker in text for marker in ("timeout", "deadline_exceeded", "temporarily unavailable"))
                        or bool(re.search(r"\b(?:408|425|500|502|503|504)\b", text))
                    )
                    if not is_quota_error:
                        api_errors_are_quota = False
                    if not is_retryable_error:
                        api_errors_are_retryable = False
                error_text = str(exc).casefold()
                auth_error = status in (401, 403) or any(
                    marker in error_text
                    for marker in ("unauthorized", "invalid api key", "invalid_api_key", "authentication failed")
                )
                if _is_timeout_error(exc) or auth_error and "quota" not in error_text:
                    # A credential/authorization error or a timeout is common to all
                    # models; trying each one repeats the same slow failed call.
                    break
        if quota_waits and self.gemini_quota_guard and (
            local_quota_block or api_errors_are_quota or api_errors_are_retryable
        ):
            wait_seconds = min(quota_waits)
            cooling = AllProvidersCoolingDown(
                wait_seconds,
                f"Gemini free-tier model quotas/cooldowns are active; next check in {wait_seconds}s. "
                f"Last API error: {last_error}",
                quota_limited=local_quota_block or api_errors_are_quota,
                retryable=local_quota_block or api_errors_are_retryable,
            )
            cooling.timed_out = last_error is not None and _is_timeout_error(last_error)
            raise cooling
        if last_error:
            raise ProviderCallError("Gemini", last_error) from last_error
        raise RuntimeError("Gemini modellerinin hiçbirine erişilemedi.")

    def _call_claude(self, system_prompt: str, user_prompt: str, max_output_tokens: Optional[int] = None,
                     fast: bool = False) -> str:
        effort = (os.getenv("CLAUDE_TRANSLATION_EFFORT", "low") if fast else os.getenv("CLAUDE_GENERATION_EFFORT", "")).strip()
        effort_kw = {"effort": effort} if effort else {}
        if fast and os.getenv("CLAUDE_TRANSLATION_THINKING", "").strip().casefold() not in {"1", "true", "yes", "on"}:
            effort_kw["no_thinking"] = True  # translation needs no reasoning; CLAUDE_TRANSLATION_THINKING=1 restores it
        last_error: Optional[Exception] = None
        timeout = min(_float_env("CLAUDE_TIMEOUT_SECONDS", 120.0), 180.0)  # hard cap 180s; 7-language translation batches exceed 60s
        models = self.claude_models
        translation_models: List[str] = []
        # OPT-IN only (default: none -> normal claude_models, i.e. haiku = Haiku 5.5). claude-haiku-4-5 honours the thinking-off
        # switches (~-36% output tokens) but costs 10x per token ($1/$5 vs $0.10/$0.50 per M): measured cost/question ~5x higher.
        if fast:
            now = time.monotonic()
            with _BAD_TRANSLATION_LOCK:
                translation_models = [m for m in _csv_env("CLAUDE_TRANSLATION_MODELS", [])
                                      if _valid_claude_model(m, "CLAUDE_TRANSLATION_MODELS")
                                      and m not in self.claude_models and _BAD_TRANSLATION_MODELS.get(m, 0.0) <= now]
            models = translation_models + list(models)
        ordered = list(dict.fromkeys(models))
        for model_name in ordered:
            try:
                for attempt in (0, 1):  # an unparsable answer is retried once on the same provider
                    started = time.monotonic()
                    if not self._claude_slots.acquire(timeout=timeout):
                        raise ClaudeSlotTimeout(f"claude CLI slot wait timed out after {timeout:.0f}s")
                    slot_wait = time.monotonic() - started
                    usage: Dict[str, Any] = {}
                    try:  # the slot wait counts against the same budget
                        raw = run_claude_cli(system_prompt, user_prompt, model_name,
                                             max(1.0, timeout - (time.monotonic() - started)), usage, **effort_kw)
                    finally:
                        self._claude_slots.release()
                    try:
                        _loads_json_loose(raw)
                        parsed = True
                    except json.JSONDecodeError:
                        parsed = False
                    with self._lock:  # real consumption is counted either way
                        state = self.usage["claude"]
                        state["cost_usd"] = round(float(state.get("cost_usd", 0.0)) + float(usage.get("cost_usd") or 0), 6)
                    if parsed:
                        with _BAD_TRANSLATION_LOCK:
                            _TRANSLATION_MODEL_FAILS.pop(model_name, None)
                        self._record_success("claude", model_name, usage.get("input_tokens", 0), usage.get("output_tokens", 0),
                                             thinking_tokens=usage.get("thinking_tokens") or 0)
                    else:
                        with self._lock:
                            state["input_tokens"] = int(state.get("input_tokens", 0)) + int(usage.get("input_tokens") or 0)
                            state["output_tokens"] = int(state.get("output_tokens", 0)) + int(usage.get("output_tokens") or 0)
                            state["thinking_tokens"] = int(state.get("thinking_tokens", 0)) + int(usage.get("thinking_tokens") or 0)
                    logger.info("CLAUDE çağrısı: model=%s süre=%.1fs slot_bekleme=%.1fs giriş=%s çıkış=%s düşünme=%s maliyet=$%.4f parse_ok=%s deneme=%d",
                                model_name, time.monotonic() - started, slot_wait, usage.get("input_tokens"),
                                usage.get("output_tokens"), usage.get("thinking_tokens") or 0,
                                float(usage.get("cost_usd") or 0), parsed, attempt + 1)
                    if parsed:
                        break
                    if usage.get("stop_reason") == "max_tokens":
                        truncated = ClaudeCLIError("claude yanıtı max_tokens nedeniyle kesildi")
                        truncated.truncated = True
                        raise truncated
                    logger.info("CLAUDE yanıtı JSON olarak çözülemedi (deneme %d); aynı sağlayıcıyla yeniden deneniyor.", attempt + 1)
                return raw
            except Exception as exc:
                last_error = exc
                if _is_timeout_error(exc) or getattr(exc, "truncated", False):
                    break
                reason = exc.reason if isinstance(exc, ClaudeCLIError) else None
                if reason == _CLAUDE_LOGIN_REASON or is_claude_limit_reason(reason):
                    # Login/limit hits every model: stop. Only a limit naming one model skips just that model.
                    named = re.search(r"\b(opus|sonnet|haiku)\b", f"{exc} {reason}", re.I)
                    if named and is_claude_limit_reason(reason) and named.group(1).lower() in model_name.lower():
                        continue
                    break
                if model_name in translation_models and isinstance(exc, ClaudeCLIError) and not exc.reason:
                    # Skip the model for a while only on a model-specific error (retired / flag rejected) or the 2nd
                    # consecutive generic failure; a single transient failure (exit!=0, empty output, 529) never excludes it.
                    retry = _float_env("CLAUDE_TRANSLATION_MODEL_RETRY_SECONDS", 1800.0)
                    with _BAD_TRANSLATION_LOCK:
                        fails = _TRANSLATION_MODEL_FAILS.get(model_name, 0) + 1
                        _TRANSLATION_MODEL_FAILS[model_name] = fails
                        exclude = fails >= 2 or bool(_MODEL_SPECIFIC_ERROR_RE.search(str(exc)))
                        if exclude:
                            _BAD_TRANSLATION_MODELS[model_name] = time.monotonic() + retry
                            _TRANSLATION_MODEL_FAILS.pop(model_name, None)
                        first = exclude and model_name not in _WARNED_TRANSLATION_MODELS
                        if first:
                            _WARNED_TRANSLATION_MODELS.add(model_name)
                    if first:
                        nxt = ordered[ordered.index(model_name) + 1:][:1]
                        logger.warning("Çeviri modeli %s kullanılamıyor (%s), %s'ye düşülüyor; düşünme token'ları geri açık olabilir "
                                       "(%.0f sn sonra yeniden denenecek).", model_name, str(exc)[:120], nxt[0] if nxt else "—", retry)
        if last_error:
            raise ProviderCallError("Claude", last_error) from last_error
        raise RuntimeError("Claude modellerinin hiçbirine erişilemedi.")

    def _call_nvidia(
        self, system_prompt: str, user_prompt: str, max_output_tokens: Optional[int] = None,
        request_timeout: Optional[float] = None,
    ) -> str:
        last_error: Optional[Exception] = None
        for model_name in self.nvidia_models:
            try:
                response = requests.post(
                    f"{self.nvidia_base_url}/chat/completions",
                    headers={
                        "Authorization": f"Bearer {self.nvidia_key}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": model_name,
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_prompt},
                        ],
                        "response_format": {"type": "json_object"},
                        "max_tokens": max_output_tokens or 4096,
                        "temperature": 0.7,
                    },
                    # Large structured question prompts often take longer than
                    # 12s on the shared inference endpoint; allow an actual
                    # response before this provider is marked failed.
                    timeout=min(_float_env("NVIDIA_TIMEOUT_SECONDS", 20.0 if english_only_enabled() else 30.0), request_timeout or 1e9),
                )
                response.raise_for_status()
                payload = response.json()
                usage = payload.get("usage") or {}
                self._record_success(
                    "nvidia",
                    model_name,
                    usage.get("prompt_tokens", 0),
                    usage.get("completion_tokens", 0),
                    dict(response.headers),
                )
                return payload["choices"][0]["message"]["content"] or "{}"
            except Exception as exc:
                last_error = exc
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if _is_timeout_error(exc) or status in (401, 403, 413, 429):
                    break
        if last_error:
            raise ProviderCallError("NVIDIA", last_error) from last_error
        raise RuntimeError("NVIDIA modellerinin hiçbirine erişilemedi.")

    @staticmethod
    def _cooldown_for_error(error: Exception) -> int:
        text = str(error).lower()
        retry_match = re.search(r"(?:retry(?:-|_after| in)?|cooldown)\D{0,20}(\d+(?:\.\d+)?)", text)
        if retry_match:
            return max(5, min(900, int(float(retry_match.group(1))) + 1))
        if "413" in text or "payload too large" in text:
            return 30
        if "429" in text or "resource_exhausted" in text:
            return 120
        if re.search(r"\b(?:500|502|503|504)\b", text) or "high demand" in text or "service unavailable" in text or "temporarily unavailable" in text:
            return 20  # transient overload: probe again soon instead of escalating
        if "timeout" in text or "timed out" in text:
            return 60
        return 45

    HEALTH_WINDOW_SECONDS = 300.0
    HEALTH_WINDOW_SIZE = 20

    def _record_health(self, provider: str, latency: float, outcome: str) -> None:
        with self._lock:
            window = self._provider_health.setdefault(provider, deque(maxlen=self.HEALTH_WINDOW_SIZE))
            window.append((time.monotonic(), float(latency), outcome))

    def _health_score(self, provider: str, now: float) -> tuple:
        """Lower is better: failure rate (10% buckets) then mean latency (2s buckets)."""
        samples = [row for row in self._provider_health.get(provider, ()) if now - row[0] <= self.HEALTH_WINDOW_SECONDS]
        if not samples:
            return (0, 0)
        failures = sum(1 for row in samples if row[2] != "ok")
        ok_latencies = [row[1] for row in samples if row[2] == "ok"]
        # A timeout counts at its full latency so slow providers sink even without successes.
        mean_latency = sum(row[1] for row in samples) / len(samples) if not ok_latencies else sum(ok_latencies) / len(ok_latencies)
        return (round(failures / len(samples) * 10), int(mean_latency // 2))

    WEAK_MODELS = ("command-r7b-12-2024",)  # live bench: invalid JSON / shallow facts; excluded by default in English-only mode

    @classmethod
    def _excluded_models(cls) -> set:
        """LLM_EXCLUDED_MODELS (csv, casefolded) else WEAK_MODELS in English-only mode, else nothing. A provider whose
        models are all excluded is not registered."""
        raw = os.getenv("LLM_EXCLUDED_MODELS")
        if raw is None:
            return {m.casefold() for m in cls.WEAK_MODELS} if english_only_enabled() else set()
        return {m.strip().casefold() for m in raw.split(",") if m.strip()}

    def provider_state(self) -> Dict[str, str]:
        """provider -> 'ready' | 'disabled: <reason>' | 'cooldown <n>s' (no keys, safe to log)."""
        now, state = time.time(), {}
        with self._lock:
            for p in self.providers:
                reason, until = self._provider_disabled_reason.get(p), float(self._provider_cooldown_until.get(p, 0.0))
                state[p] = f"disabled: {reason}" if reason else f"cooldown {int(until - now)}s" if until > now else "ready"
        return state

    def log_provider_state(self) -> None:
        last = self._last_resort()
        logger.info("Sağlayıcı ön-durumu (sıra: API'ler önce, son çare=%s): %s | modeller: gemini=%s groq=%s cohere=%s nvidia=%s",
                    sorted(last) or "-", self.provider_state(), self.gemini_models, self.groq_models,
                    self.cohere_models, self.nvidia_models)

    @staticmethod
    def _last_resort() -> set:
        """Providers tried only after every ready API provider: LLM_LAST_RESORT_PROVIDERS, else claude in English-only mode."""
        raw = os.getenv("LLM_LAST_RESORT_PROVIDERS")
        if raw is None:
            return {"claude"} if english_only_enabled() else set()
        return {p.strip().casefold() for p in raw.split(",") if p.strip()}

    def _health_ordered_providers(self) -> List[str]:
        """Usable providers by health, then cooling/disabled ones last; ties rotate in selection order."""
        now = time.time()
        with self._lock:
            monotonic_now = time.monotonic()
            # Equally healthy providers still rotate so free-tier quota is spread.
            last_resort = self._last_resort()
            cursor = self._provider_cursor % max(1, len(self.providers))
            self._provider_cursor = cursor + 1
            def rank(item: tuple) -> tuple:
                index, provider = item
                disabled = provider in self._provider_disabled_reason
                cooling = float(self._provider_cooldown_until.get(provider, 0.0)) > now
                return (disabled, cooling, provider in last_resort, provider != self.primary_provider, self._health_score(provider, monotonic_now), (index - cursor) % len(self.providers))
            return [provider for _i, provider in sorted(enumerate(self.providers), key=rank)]

    def generate_trivia(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        response_schema: Optional[Dict[str, Any]] = None,
        max_output_tokens: Optional[int] = None,
        fast: bool = False,
        provider_prompts: Optional[Dict[str, str]] = None,
        providers: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """``providers``: restrict to (and order by) these provider names; None = all, unchanged.
        ``provider_prompts``: per-provider replacement user prompt (compact translation format for claude only).
        ``fast``: latency-sensitive side calls (translation) skip providers that timed out
        recently and cap NVIDIA/Cohere per-call timeouts; generation never sets it."""
        errors: List[str] = []
        provider_errors: Dict[str, str] = {}
        base_user_prompt = user_prompt
        # Only forwarded when set (translation calls), so generation is unchanged.
        token_kwargs = {"max_output_tokens": max_output_tokens} if max_output_tokens else {}
        # Health-ordered provider selection (replaces blind rotation).
        ordered_providers = self._health_ordered_providers()
        if providers is not None:
            wanted = [str(p).strip().casefold() for p in providers]
            ordered_providers = [p for p in wanted if p in ordered_providers]
            if not ordered_providers:
                raise RuntimeError("İstenen LLM sağlayıcıları bu süreçte etkin değil.")
        if fast:
            now_m = time.monotonic()
            with self._lock:
                slow = {
                    p for p in ordered_providers
                    if any(o == "timeout" and now_m - t <= self.HEALTH_WINDOW_SECONDS
                           for t, _l, o in self._provider_health.get(p, ()))
                }
            slow.discard(self.primary_provider)  # one slow call must not demote the primary
            if slow:  # demote, never drop: a slow provider is still better than none
                ordered_providers = [p for p in ordered_providers if p not in slow] + [
                    p for p in ordered_providers if p in slow
                ]
        for provider in ordered_providers:
            with self._lock:
                disabled_reason = self._provider_disabled_reason.get(provider)
                cooldown_until = float(self._provider_cooldown_until.get(provider, 0.0))
            if disabled_reason:
                errors.append(f"{provider}: disabled ({disabled_reason})")
                provider_errors[provider] = f"disabled ({disabled_reason})"[:300]
                continue
            if cooldown_until > time.time():
                errors.append(f"{provider}: cooldown ({int(cooldown_until - time.time())}s)")
                provider_errors.setdefault(provider, self.usage.get(provider, {}).get("last_error") or "cooldown")
                continue
            call_started = time.monotonic()
            user_prompt = (provider_prompts or {}).get(provider, base_user_prompt)
            try:
                if provider == "groq":
                    raw = self._call_groq(system_prompt, user_prompt, **token_kwargs)
                elif provider in ("cohere", "nvidia"):
                    call = self._call_cohere if provider == "cohere" else self._call_nvidia
                    extra = {"request_timeout": _float_env("FAST_CALL_TIMEOUT_SECONDS", 20.0)} if fast else {}
                    raw = call(system_prompt, user_prompt, **token_kwargs, **extra)
                elif provider == "claude":
                    raw = self._call_claude(system_prompt, user_prompt, fast=fast, **token_kwargs)
                else:
                    extra = {"request_timeout": _translation_gemini_timeout()} if fast else {}
                    raw = self._call_gemini(system_prompt, user_prompt, response_schema, **extra)
                data = _loads_json_loose(raw)
                data["_provider"] = provider
                logger.info("LLM çağrısı tamam: sağlayıcı=%s amaç=%s süre=%.1fs", provider,
                            "çeviri" if fast else "üretim", time.monotonic() - call_started)
                self._record_health(provider, time.monotonic() - call_started, "ok")
                with self._lock:
                    data["_quota"] = dict(self.last_call)
                    self._provider_cooldown_until.pop(provider, None)
                    self._provider_cooldown_retryable.pop(provider, None)
                    self._provider_cooldown_quota.pop(provider, None)
                    self._provider_429_count.pop(provider, None)
                    self._provider_limit_until.pop(provider, None)
                    if provider == "claude":
                        self._claude_limit_hits = 0
                    if provider == self.primary_provider:
                        self._primary_timeouts = 0
                    self._provider_timeouts.pop(provider, None)
                return data
            except Exception as exc:
                self._record_error(provider, exc)
                # Right after the machine woke from sleep, instant timeouts/connection errors say nothing about the provider.
                woke = keep_awake.recently_resumed() and (
                    _is_timeout_error(exc) or _caused_by_timeout(exc) or _is_connection_error(exc))
                if not woke:
                    self._record_health(
                        provider,
                        time.monotonic() - call_started,
                        "timeout" if _is_timeout_error(exc)
                        else "429" if getattr(exc, "status_code", None) == 429 or "429" in str(exc)
                        else "error",
                    )
                billing = _is_billing_error(exc)
                with self._lock:
                    # A 429 that lands while an earlier 429's cooldown is still
                    # active (concurrent workers) must not count as a second one.
                    in_prior_cooldown = float(self._provider_cooldown_until.get(provider, 0.0)) > time.time()
                    retry_after = getattr(exc, "retry_after", None)
                    if isinstance(exc, json.JSONDecodeError):
                        # A malformed model response is not provider downtime;
                        # permit the caller to request a corrected response.
                        cooldown = 1
                    else:
                        cooldown = int(retry_after) if retry_after is not None else self._cooldown_for_error(exc)
                        if fast and provider == "gemini" and _caused_by_timeout(exc):
                            cooldown = int(_float_env("TRANSLATION_TIMEOUT_COOLDOWN_SECONDS", 5.0))
                        if getattr(exc, "short_window", False):
                            cooldown += 1 + int(random.random() * 2)  # small jitter past the hinted window
                    if woke:
                        cooldown = min(cooldown, int(_float_env("SLEEP_RESUME_COOLDOWN_SECONDS", 10.0)))
                    elif provider == self.primary_provider:
                        # Two consecutive primary timeouts: long cooldown so calls stop paying the full timeout each.
                        slot_wait = any(isinstance(e, ClaudeSlotTimeout) for e in (exc, getattr(exc, "original_error", None)))
                        if not slot_wait:  # local slot congestion is not a slow primary
                            self._primary_timeouts = self._primary_timeouts + 1 if _is_timeout_error(exc) else 0
                        if self._primary_timeouts >= 2:
                            cooldown = max(cooldown, int(_float_env("PRIMARY_TIMEOUT_COOLDOWN_SECONDS", 300.0)))
                    elif _caused_by_timeout(exc) and not (fast and provider == "gemini"):  # fast Gemini keeps its deliberate 5s cooldown
                        # Pilot: NVIDIA burned 74 x 30s and Cohere 65 x 45s on timeouts, each retried after a flat 60s.
                        # Consecutive timeouts double the cooldown (60, 120, 240, capped); a success resets it. Never a disable.
                        # Concurrent workers hitting the same slow provider in one wave count once (like the 429 path).
                        count = self._provider_timeouts.get(provider, 0)
                        if not in_prior_cooldown:
                            count = self._provider_timeouts[provider] = count + 1
                        cooldown = max(cooldown, min(int(_float_env("TIMEOUT_COOLDOWN_MAX_SECONDS", 300.0)), 60 * 2 ** (max(count, 1) - 1)))
                    if billing:
                        self._provider_cooldown_until.pop(provider, None)  # disabled, never a cooldown/retry loop
                    else:
                        self._provider_cooldown_until[provider] = time.time() + max(1, cooldown)
                status = getattr(exc, "status_code", None)
                if status is None:
                    status = getattr(getattr(exc, "response", None), "status_code", None)
                status_label = f"HTTP {status}" if status else type(exc).__name__
                if isinstance(exc, ProviderCallError):
                    # Wrapper text hides the cause; surface the sanitized original error.
                    detail = self._safe_error_summary(exc.original_error)
                    status_label = f"{status_label}: {detail}" if detail else status_label
                elif isinstance(exc, (AllProvidersCoolingDown, PermissionError)):
                    detail = self._safe_error_summary(exc)
                    if detail:
                        status_label = f"{status_label}: {detail}"
                error_text = str(exc).casefold()
                auth_failure = not billing and status in (401, 403) or any(
                    marker in error_text
                    for marker in ("unauthorized", "invalid api key", "invalid_api_key", "authentication failed")
                )
                claude_reason = claude_failure_reason(exc) if provider == "claude" else None
                if is_claude_limit_reason(claude_reason):
                    # Subscription limit: not a permanent failure. Cool down until the reset and let other providers work.
                    with self._lock:
                        retry_at = float(self._provider_limit_until.get(provider, 0.0))
                        if retry_at <= time.time():  # a concurrent worker's error for the same limit period counts once
                            self._claude_limit_hits += 1
                            retry_at = claude_limit_retry_at(exc, self._claude_limit_hits)
                        self._provider_limit_until[provider] = retry_at
                        self._provider_cooldown_until[provider] = retry_at
                    status_label = claude_reason
                    logger.warning("Claude limiti doldu; %.1f saat sonra yeniden denenecek (diğer sağlayıcılarla devam).",
                                   (retry_at - time.time()) / 3600)
                elif claude_reason:
                    with self._lock:
                        self._provider_disabled_reason[provider] = claude_reason
                    status_label = claude_reason
                elif billing:
                    reason = billing_disabled_reason(provider)
                    with self._lock:
                        self._provider_disabled_reason[provider] = reason
                    status_label = f"{reason}: {self._safe_error_summary(getattr(exc, 'original_error', exc))}"
                elif auth_failure:
                    reason = f"authentication failed (HTTP {status})" if status else "authentication failed"
                    with self._lock:
                        self._provider_disabled_reason[provider] = reason
                elif bool(getattr(exc, "quota_exhausted", False)):
                    with self._lock:
                        self._provider_disabled_reason[provider] = (
                            "provider daily or monthly free quota exhausted (HTTP 429)"
                        )
                elif status == 429 and not in_prior_cooldown and not getattr(exc, "short_window", False):
                    with self._lock:
                        count = self._provider_429_count.get(provider, 0) + 1
                        self._provider_429_count[provider] = count
                        if count >= 2:
                            self._provider_disabled_reason[provider] = (
                                "repeated HTTP 429; paused for the rest of this run"
                            )
                retryable = not billing and (
                    bool(getattr(exc, "retryable", False))
                    or isinstance(exc, json.JSONDecodeError)
                    or status in (408, 425, 429, 500, 502, 503, 504)
                    or "timeout" in str(exc).lower()
                    or "deadline_exceeded" in str(exc).lower()
                    or "temporarily unavailable" in str(exc).lower()
                    or bool(re.search(r"\b(?:408|425|429|500|502|503|504)\b", str(exc)))
                )
                quota_limited = bool(getattr(exc, "quota_limited", False)) and not billing
                with self._lock:
                    self._provider_cooldown_retryable[provider] = retryable
                    self._provider_cooldown_quota[provider] = quota_limited
                errors.append(f"{provider}: {status_label}")
                provider_errors[provider] = status_label[:300]
                disabled = provider in self._provider_disabled_reason
                log_method = logger.warning if disabled else logger.info
                log_method(
                    "%s çağrısı başarısız (%s); %s.",
                    provider.upper(),
                    status_label,
                    "bu süreçte devre dışı bırakıldı" if disabled else "sıradaki etkin sağlayıcı deneniyor",
                )
        now = time.time()
        with self._lock:  # snapshot: concurrent workers mutate these dicts
            disabled_snapshot = dict(self._provider_disabled_reason)
            cooldown_snapshot = dict(self._provider_cooldown_until)
            quota_snapshot = dict(self._provider_cooldown_quota)
            limit_snapshot = dict(self._provider_limit_until)
        recovering_providers = [
            provider
            for provider in self.providers
            if provider not in disabled_snapshot
            and float(cooldown_snapshot.get(provider, 0.0)) > now
        ]
        remaining = [
            max(1, int(cooldown_snapshot[provider] - now))
            for provider in recovering_providers
        ]
        all_providers_quota_blocked = bool(self.providers) and all(
            (
                provider in disabled_snapshot
                and (
                    "quota" in disabled_snapshot[provider].casefold()
                    or "429" in disabled_snapshot[provider]
                )
            )
            or (
                provider not in disabled_snapshot
                and float(cooldown_snapshot.get(provider, 0.0)) > now
                and bool(quota_snapshot.get(provider, False))
            )
            for provider in self.providers
        )
        # Only subscription-limit cooldowns are left to wait for: the caller may wait until the reset.
        limit_reset_at = (
            min(limit_snapshot[p] for p in recovering_providers)
            if recovering_providers and all(limit_snapshot.get(p, 0.0) > now for p in recovering_providers) else None
        )
        raise AllProvidersCoolingDown(
            min(remaining) if remaining else 30,
            "Tüm LLM sağlayıcıları hata verdi. " + " | ".join(errors),
            limit_reset_at=limit_reset_at,
            quota_limited=all_providers_quota_blocked,
            # Any provider that is merely cooling will recover: pause and resume, do not abort.
            retryable=bool(recovering_providers),
            provider_errors=provider_errors,
        )

    def _limits(self, provider: str) -> Dict[str, Any]:
        if provider == "gemini" and self.gemini_quota_guard:
            return {
                "rpm": _int_env("GEMINI_RPM", self.gemini_quota_guard.rpm),
                "period_requests": _int_env("GEMINI_RPD", self.gemini_quota_guard.rpd),
                "period": "day",
                "tpm": _int_env("GEMINI_TPM", self.gemini_quota_guard.tpm),
                "source": "local safety target; exact project quota is shown in AI Studio",
            }
        if provider == "groq":
            return {
                "rpm": _int_env("GROQ_RPM", 30),
                "period_requests": _int_env("GROQ_RPD", 1000),
                "period": "day",
                "tpm": _int_env("GROQ_TPM", 8000),
                "source": "configured_or_public_baseline",
            }
        if provider == "cohere":
            return {
                "rpm": _int_env("COHERE_RPM", 20),
                "period_requests": _int_env("COHERE_MONTHLY_REQUESTS", 1000),
                "period": "month",
                "tpm": None,
                "source": "configured_or_trial_baseline",
            }
        if provider == "claude":
            return {"rpm": None, "period_requests": None, "period": "day", "tpm": None,
                    "source": "Claude account usage limits apply"}
        if provider == "nvidia":
            return {
                "rpm": _int_env("NVIDIA_RPM", None),
                "period_requests": _int_env("NVIDIA_RPD", None),
                "period": "day",
                "tpm": _int_env("NVIDIA_TPM", None),
                "source": "configured; exact limits depend on the NVIDIA account",
            }
        return {
            "rpm": _int_env("GEMINI_RPM", None),
            "period_requests": _int_env("GEMINI_RPD", None),
            "period": "day",
            "tpm": _int_env("GEMINI_TPM", None),
            "source": "configured; exact project quota is shown in AI Studio",
        }

    def _probe_provider(self, provider: str) -> Dict[str, Any]:
        if provider == "gemini":
            names = [str(getattr(model, "name", "")).removeprefix("models/") for model in self.gemini_client.models.list()]
        elif provider == "groq":
            names = [str(model.id) for model in self.groq_client.models.list().data]
        elif provider == "claude":
            names = list(self.claude_models)
        elif provider == "nvidia":
            response = requests.get(
                f"{self.nvidia_base_url}/models",
                headers={"Authorization": f"Bearer {self.nvidia_key}"},
                timeout=15,
            )
            response.raise_for_status()
            names = [str(model.get("id", "")) for model in response.json().get("data", [])]
        else:
            response = self.cohere_client.models.list(page_size=100, endpoint="chat")
            names = [str(model.name) for model in response.models]
        preferred = getattr(self, f"{provider}_models")
        return {
            "reachable": True,
            "available_models": [name for name in preferred if name in names],
            "available_model_count": len(names),
        }

    def status(self, live: bool = False) -> Dict[str, Any]:
        now = time.time()
        if live and now - float(self._probe_cache.get("at", 0)) > 60:
            probed: Dict[str, Any] = {}
            for provider in self.providers:
                try:
                    probed[provider] = self._probe_provider(provider)
                except Exception as exc:
                    probed[provider] = {"reachable": False, "error": str(exc)[:240]}
            self._probe_cache = {"at": now, "providers": probed}
        result: Dict[str, Any] = {}
        for provider in ("gemini", "groq", "cohere", "nvidia", "claude"):
            if provider == "claude" and provider not in self.providers:
                continue
            configured = provider in self.providers
            usage = dict(self.usage.get(provider, {}))
            limits = self._limits(provider)
            period_limit = limits.get("period_requests")
            local_requests = int(usage.get("requests", 0))
            headers = usage.get("rate_headers", {}) or {}
            exact_remaining = headers.get("x-ratelimit-remaining-requests")
            estimated_remaining = (
                max(0, int(period_limit) - local_requests) if period_limit is not None else None
            )
            result[provider] = {
                "configured": configured,
                "disabled_reason": self._provider_disabled_reason.get(provider),
                "cooldown_remaining": max(
                    0, int(float(self._provider_cooldown_until.get(provider, 0.0)) - now)
                ),
                "models": getattr(self, f"{provider}_models"),
                "limits": limits,
                "session_usage": usage,
                "remaining_questions": int(exact_remaining) if str(exact_remaining).isdigit() else estimated_remaining,
                "remaining_is_exact": exact_remaining is not None,
                "live": self._probe_cache.get("providers", {}).get(provider),
            }
        return result


_global_llm_manager: Optional[MultiLLMManager] = None
_global_llm_manager_lock = threading.Lock()


def get_llm_manager() -> MultiLLMManager:
    global _global_llm_manager
    if _global_llm_manager is None:
        with _global_llm_manager_lock:
            if _global_llm_manager is None:
                _global_llm_manager = MultiLLMManager()
    return _global_llm_manager
