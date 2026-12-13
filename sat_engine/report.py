"""Read-only report over the `generated_sat_questions` collection (`--report`, 'Firebase Raporu' window).
Only reads: fetch_docs() streams a projected query; build_report() is pure."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

from math import log

from . import consistency
from . import taxonomy as tx
from .config import FIRESTORE_COLLECTION

FIELDS = ("section", "tur", "module", "difficulty", "domain", "skill", "answer_type", "correct_answer", "stem", "session_id", "status", "active",
          "created_at", "has_visual", "visual.spec.kind", "meta.provider", "meta.model", "meta.created_at", "meta.verified", *tx.NEW_FIELDS)
TZ_NAME = "Europe/Istanbul"
UNKNOWN = "bilinmiyor"


def _slim(d: dict) -> dict:
    """Collapse the projected visual stub (visual.spec.kind only; never the SVG) into a has_visual flag."""
    if "visual" in d:
        d["has_visual"] = bool(d.pop("visual"))
    return d


def fetch_docs(fields=FIELDS, timeout: float = 120) -> list[dict]:
    """Stream the collection (projected fields only). Empty/nonexistent collection -> []. Raises on credential/network errors."""
    from .store import get_db, read_stream  # initialises firebase_admin; this module never writes
    col = get_db().collection(FIRESTORE_COLLECTION)
    return [_slim(d.to_dict() or {}) for d in read_stream(col.select(list(fields)), timeout)]


def _tz(name):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name), None
    except Exception:  # noqa: BLE001  (tzdata missing on Windows)
        return timezone(timedelta(hours=3)), f"{name} zaman dilimi bulunamadı; sabit UTC+3 kullanıldı"


def created_time(doc: dict) -> Optional[datetime]:
    """top-level created_at, else meta.created_at; datetime or ISO string -> aware UTC datetime, else None."""
    for v in (doc.get("created_at"), (doc.get("meta") or {}).get("created_at")):
        if isinstance(v, datetime):
            return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
        if isinstance(v, str) and v.strip():
            try:
                d = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
                return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
            except ValueError:
                continue
    return None


def _count(docs, fn) -> dict:
    c = Counter(str(x) for x in (fn(d) for d in docs) if x not in (None, ""))
    return dict(sorted(c.items(), key=lambda kv: (-kv[1], kv[0])))


def _has_visual(d):
    return bool(d["has_visual"]) if "has_visual" in d else bool(d.get("visual"))


# balance thresholds (flag when entropy < MIN_ENTROPY or min/max < MIN_RATIO); groups smaller than MIN_SAMPLE are not judged
MIN_ENTROPY, MIN_RATIO, MIN_SAMPLE = 0.75, 0.2, 8
TARGETS = {"passage_topic_min_share": 0.20, "stem_form_max_share": 0.30, "math_topic_max_share_in_skill": 0.40, "pure_math_min_share": 0.60, "pure_math_max_share": 0.80, "context_other_max_share": 0.20}
_SCOPE = {**dict.fromkeys(tx.RW_ONLY, "rw"), **dict.fromkeys(tx.MATH_ONLY, "math"), "reading_level": "rw", "calculator": "math"}
_ALLOWED = {"passage_topic": tx.PASSAGE_TOPICS, "passage_genre": tx.PASSAGE_GENRES, "stem_form": tx.STEM_FORMS, "distractor_types": tx.DISTRACTOR_TYPES,
            "context": tx.CONTEXTS}


_OPEN_ENDED = ("passage_genre", "distractor_types", "context")  # context has its own 60-80% / <=20% thresholds below; naturally skewed / multi-label: entropy is shown, never judged (tags have no allowed list)


def balance(counts: dict, allowed, judge: bool = True) -> dict:
    """min/max ratio and normalised Shannon entropy H/log(k) over the allowed categories (excluding 'other'); absent categories count 0.
    judge=False (open-ended fields): entropy only, min_max None, flag None."""
    cats = [a for a in allowed if a != "other"]
    c = [counts.get(a, 0) for a in cats]
    n = sum(c)
    if n < MIN_SAMPLE or len(cats) < 2:
        return {"n": n, "min_max": None, "entropy": None, "flag": None}
    h = -sum(x / n * log(x / n) for x in c if x) / log(len(cats))
    mm = min(c) / max(c)
    if not judge:
        return {"n": n, "min_max": None, "entropy": round(h, 3), "flag": None}
    return {"n": n, "min_max": round(mm, 3), "entropy": round(h, 3), "flag": h < MIN_ENTROPY or mm < MIN_RATIO}


def _vals(d, f):
    v = d.get(f)
    v = v if isinstance(v, list) else [v]
    if f == "reading_level" and isinstance(v[0], (int, float)):
        v = [f"{int(v[0]) // 2 * 2}-{int(v[0]) // 2 * 2 + 1}"]
    return [str(x) for x in v if x not in (None, "")]


def taxonomy_report(docs: list) -> tuple[dict, list]:
    """Distribution, 'missing' count and balance of every new field + the target/balance flags (strings)."""
    out, flags = {}, []
    for f in (f for f in tx.NEW_FIELDS if f not in tx.STRUCTURED_FIELDS):
        sc = [d for d in docs if f not in _SCOPE or _SCOPE[f] == d.get("section")]
        c = Counter(x for d in sc for x in _vals(d, f))
        e = {"applies": len(sc), "missing": sum(1 for d in sc if not _vals(d, f)),
             "counts": dict(sorted(c.items(), key=lambda kv: (-kv[1], kv[0])))}
        if f in _ALLOWED:
            e["balance"] = balance(c, _ALLOWED[f], judge=f not in _OPEN_ENDED)
            if e["balance"]["flag"]:
                flags.append(f"{f}: unbalanced (entropy {e['balance']['entropy']}, min/max {e['balance']['min_max']})")
        out[f] = e
    n = sum(out["passage_topic"]["counts"].values())
    if n >= MIN_SAMPLE:
        for t in tx.PASSAGE_TOPICS:
            if out["passage_topic"]["counts"].get(t, 0) / n < TARGETS["passage_topic_min_share"]:
                flags.append(f"passage_topic {t} below {TARGETS['passage_topic_min_share']:.0%} ({out['passage_topic']['counts'].get(t, 0)}/{n})")
    n = sum(out["stem_form"]["counts"].values())
    for k, v in out["stem_form"]["counts"].items():
        if n >= MIN_SAMPLE and v / n > TARGETS["stem_form_max_share"]:
            flags.append(f"stem_form {k} above {TARGETS['stem_form_max_share']:.0%} ({v}/{n})")
    ctx = out["context"]["counts"]
    n = sum(ctx.values())
    if n >= MIN_SAMPLE:
        pm = ctx.get("pure_math", 0) / n
        if not TARGETS["pure_math_min_share"] <= pm <= TARGETS["pure_math_max_share"]:
            flags.append(f"context pure_math outside {TARGETS['pure_math_min_share']:.0%}-{TARGETS['pure_math_max_share']:.0%} ({ctx.get('pure_math', 0)}/{n})")
        flags += [f"context {k} above {TARGETS['context_other_max_share']:.0%} ({v}/{n})" for k, v in ctx.items()
                  if k != "pure_math" and v / n > TARGETS["context_other_max_share"]]
    bs = {}
    for sk, topics in tx.MATH_TOPICS.items():
        c = Counter(x for d in docs if d.get("skill") == sk for x in _vals(d, "math_topic"))
        n = sum(c.values())
        if not n:
            continue
        bs[sk] = balance(c, topics)
        if bs[sk]["flag"]:
            flags.append(f"math_topic [{sk}]: unbalanced (entropy {bs[sk]['entropy']}, min/max {bs[sk]['min_max']})")
        top = c.most_common(1)[0]
        if n >= MIN_SAMPLE and top[1] / n > TARGETS["math_topic_max_share_in_skill"]:
            flags.append(f"math_topic {top[0]} above {TARGETS['math_topic_max_share_in_skill']:.0%} of [{sk}] ({top[1]}/{n})")
    out["math_topic"]["balance_by_skill"] = bs
    out["difficulty_by_module"] = {}
    for m in (1, 2):
        c = Counter(d.get("difficulty") for d in docs if d.get("module") == m)
        b = balance(c, tx.DIFFICULTY_BANDS)
        out["difficulty_by_module"][str(m)] = {"counts": dict(c), "balance": b}
        if b["flag"]:
            flags.append(f"module {m} difficulty bands unbalanced (entropy {b['entropy']}, min/max {b['min_max']})")
    out["difficulty_score_by_band"] = {}
    for band, (lo, hi) in tx.DIFFICULTY_BANDS.items():  # evenness of the 1-7 score inside each band (judged only when the band has several values)
        c = Counter(d["difficulty_score"] for d in docs if d.get("difficulty") == band and isinstance(d.get("difficulty_score"), int))
        b = balance(c, range(lo, hi + 1))
        out["difficulty_score_by_band"][band] = {"counts": dict(sorted(c.items())), "balance": b}
        if b["flag"]:
            flags.append(f"difficulty_score [{band}]: unevenly spread over {lo}-{hi} (entropy {b['entropy']}, min/max {b['min_max']})")
    bad = sum(1 for d in docs if isinstance(d.get("difficulty_score"), int) and tx.band_for(d["difficulty_score"]) != d.get("difficulty"))
    if bad:
        flags.append(f"difficulty_score outside the difficulty band: {bad} docs")
    return out, flags


MISTAKE_MAX_SHARE = 0.40


def remediation_report(docs: list) -> tuple[dict, list]:
    """Coverage (docs carrying the remediation set / total, by section) and distributions of wrong-option mistake_type and gap_subskills; flags a
    mistake_type above 40% of a section's wrong options."""
    out, flags = {"coverage": {}, "mistake_type": {}, "gap_subskills": {}}, []
    out["inconsistent_diagnostics"] = sum(1 for d in docs if consistency.problems(d, letters=False))
    out["docs_with_letter_references"] = sum(1 for d in docs if consistency.letter_refs(d))  # legacy docs: the app must not reorder options
    if out["inconsistent_diagnostics"]:
        flags.append(f"{out['inconsistent_diagnostics']} docs with inconsistent diagnostics (is_correct != correct_answer)")
    done = lambda d: bool(d.get("remediation") and d.get("explanation_v2") and d.get("gap_subskills") and (d.get("option_diagnostics") or d.get("common_wrong_answers")))  # noqa: E731
    for sec in ("rw", "math", None):
        ds = [d for d in docs if sec is None or d.get("section") == sec]
        out["coverage"][sec or "all"] = {"with_remediation": sum(1 for d in ds if done(d)), "total": len(ds)}
        if sec is None:
            continue
        mt = Counter()
        for d in ds:
            mt.update(x["mistake_type"] for x in (d.get("option_diagnostics") or {}).values() if isinstance(x, dict) and not x.get("is_correct") and x.get("mistake_type"))
            mt.update(w["mistake_type"] for w in d.get("common_wrong_answers") or [] if isinstance(w, dict) and w.get("mistake_type"))
        n = sum(mt.values())
        out["mistake_type"][sec] = {"n": n, "counts": dict(mt.most_common())}
        out["gap_subskills"][sec] = dict(Counter(g for d in ds for g in d.get("gap_subskills") or []).most_common())
        if n >= MIN_SAMPLE and (top := mt.most_common(1)[0])[1] / n > MISTAKE_MAX_SHARE:
            flags.append(f"mistake_type {top[0]} above {MISTAKE_MAX_SHARE:.0%} of {sec} wrong options ({top[1]}/{n})")
    return out, flags


def build_report(docs: Iterable[dict], now: Optional[datetime] = None, tz: str = TZ_NAME, latest: int = 20) -> dict:
    docs = list(docs)
    zone, note = _tz(tz)
    now = (now or datetime.now(timezone.utc))
    now = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    today = now.astimezone(zone).date()
    timed = [(t, d) for d in docs if (t := created_time(d))]
    days = Counter(t.astimezone(zone).date() for t, _ in timed)
    since = lambda n: sum(c for day, c in days.items() if today - timedelta(days=n - 1) <= day <= today)  # noqa: E731
    meta = lambda d, k: (d.get("meta") or {}).get(k)  # noqa: E731
    r = {
        "collection": FIRESTORE_COLLECTION, "timezone": tz, "generated_at": now.astimezone(zone).isoformat(timespec="seconds"),
        "total": len(docs),
        "counts": {"today": since(1), "last_7_days": since(7), "last_30_days": since(30), "all_time": len(docs), "unknown_date": len(docs) - len(timed)},
        "per_day_30": {(today - timedelta(days=i)).isoformat(): days.get(today - timedelta(days=i), 0) for i in range(29, -1, -1)},
        "by_section": _count(docs, lambda d: d.get("section")),
        "by_domain": _count(docs, lambda d: d.get("domain")),
        "by_skill": _count(docs, lambda d: d.get("skill")),
        "by_tur": _count(docs, lambda d: d.get("tur")),
        "tur_missing": sum(1 for d in docs if not d.get("tur")),
        "by_difficulty": _count(docs, lambda d: d.get("difficulty")),
        "by_answer_type": _count(docs, lambda d: d.get("answer_type")),
        "by_has_visual": _count(docs, lambda d: "visual var" if _has_visual(d) else "görsel yok"),
        "by_module": _count(docs, lambda d: d.get("module")),
        "by_session": _count(docs, lambda d: d.get("session_id")),
        "by_provider": _count(docs, lambda d: meta(d, "provider")),
        "by_model": _count(docs, lambda d: meta(d, "model")),
    }
    kl = Counter(str(d.get("correct_answer", "")).strip().upper() for d in docs if d.get("answer_type") == "mcq")
    r["key_letters"] = {k: kl.get(k, 0) for k in "ABCD"} if kl else {}
    if kl and sum(kl.values()) > sum(r["key_letters"].values()):
        r["key_letters"]["other"] = sum(kl.values()) - sum(r["key_letters"].values())
    if any("active" in d or str(d.get("status", "")).lower() in ("active", "passive", "inactive") for d in docs):
        r["active_passive"] = _count(docs, lambda d: ("aktif" if d["active"] else "pasif") if "active" in d else
                                     ("aktif" if str(d.get("status")).lower() == "active" else "pasif" if d.get("status") else None))
    for key, fn in (("status", lambda d: d.get("status")), ("verified", lambda d: meta(d, "verified"))):
        c = _count(docs, fn)
        if c:
            r[f"by_{key}"] = c
    r["taxonomy"], r["balance_flags"] = taxonomy_report(docs)
    r["remediation"], rf = remediation_report(docs)
    r["balance_flags"] += rf
    r["latest"] = [{"created": t.astimezone(zone).strftime("%Y-%m-%d %H:%M"), "section": d.get("section"), "domain": d.get("domain"),
                    "skill": d.get("skill"), "difficulty": d.get("difficulty"),
                    "stem": " ".join(str(d.get("stem") or "").split())[:90]}
                   for t, d in sorted(timed, key=lambda x: x[0], reverse=True)[:latest]]
    if note:
        r["note"] = note
    return r


def format_text(r: dict) -> str:
    c = r["counts"]
    out = [f"Firebase Raporu - {r['collection']} ({r['timezone']}, {r['generated_at']})",
           f"Toplam {r['total']} | Bugün {c['today']} | 7 gün {c['last_7_days']} | 30 gün {c['last_30_days']} | Tüm zamanlar {c['all_time']} | Tarihsiz {c['unknown_date']}"]
    if r.get("note"):
        out.append("Not: " + r["note"])
    for key, title in (("by_section", "Bölüm"), ("by_domain", "Alan"), ("by_skill", "Konu"), ("by_difficulty", "Zorluk"), ("by_tur", "Tür (eng/math)"), ("by_answer_type", "Tür"),
                       ("by_has_visual", "Görsel"), ("by_module", "Modül"), ("by_session", "Oturum"), ("by_provider", "Sağlayıcı"), ("by_model", "Model"),
                       ("key_letters", "Anahtar harfi (mcq)"), ("active_passive", "Aktif/pasif"), ("by_status", "Durum"), ("by_verified", "Doğrulama")):
        if r.get(key):
            out += ["", f"[{title}]"] + [f"  {k}: {v}" for k, v in r[key].items()]
    out += ["", f"tur eksik: {r['tur_missing']}"]
    out += ["", "[Taksonomi alanları] (eksik = alanı olması gereken ama boş olan kayıt)"]
    for f, e in r["taxonomy"].items():
        if "counts" not in e:
            continue
        b = e.get("balance") or {}
        out.append(f"  {f}: eksik {e['missing']}/{e['applies']}" + (f" | entropi {b['entropy']}" + (f" min/max {b['min_max']}" if b.get("min_max") is not None else "") if b.get("entropy") is not None else ""))
        out += [f"      {k}: {v}" for k, v in list(e["counts"].items())[:25]]
    rm_ = r["remediation"]
    out += ["", f"[Remediation] {rm_.get('inconsistent_diagnostics', 0)} docs with inconsistent diagnostics; {rm_.get('docs_with_letter_references', 0)} docs with option-letter references in texts"]
    out += ["", "[Remediation] kapsama: " + ", ".join(f"{k} {v['with_remediation']}/{v['total']}" for k, v in rm_["coverage"].items())]
    for sec, v in rm_["mistake_type"].items():
        out += [f"  mistake_type ({sec}, {v['n']} yanlış seçenek): {v['counts']}", f"  gap_subskills ({sec}): {dict(list(rm_['gap_subskills'][sec].items())[:15])}"]
    out += ["", "[Modül başına zorluk]"] + [f"  modül {m}: {v['counts']}" for m, v in r["taxonomy"]["difficulty_by_module"].items()]
    out += ["", "[DENGE UYARILARI]"] + ([f"  ! {x}" for x in r["balance_flags"]] or ["  yok"])
    out += ["", "[Son 30 gün]", "  " + (" ".join(f"{k[5:]}:{v}" for k, v in r["per_day_30"].items() if v) or "-"), "", "[Son eklenenler]"]
    out += [f"  {x['created']} {x['section']} {x['difficulty']} {x['skill']} | {x['stem']}" for x in r["latest"]] or ["  -"]
    return "\n".join(out)
