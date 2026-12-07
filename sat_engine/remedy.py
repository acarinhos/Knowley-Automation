"""Remediation pass: ONE separate LLM call per accepted question producing the five remediation fields (see remediation.py / SAT_REMEDIATION_SPEC.md).
remediate() never raises; None means "no remediation" (the question stays accepted). check_remediation() is the deterministic consistency gate."""
from __future__ import annotations

import json
import re
import unicodedata
from difflib import SequenceMatcher

from pydantic import ValidationError

from . import consistency, llm
from . import remediation as rm
from . import taxonomy as tx
from .schema import _NULLS, SATQuestion
from .pipeline import verify

SYSTEM = "You are an expert SAT tutor writing diagnostic feedback. Answer with JSON only, using exactly the allowed ids."
TRIES = 3  # first attempt + 2 retries with the validation error fed back
MIN_TEXT = 40
SIM = 0.80  # cross-option similarity above this = copied diagnosis
_NUM = re.compile(r"-?\d+(?:\.\d+)?(?:/\d+)?")
_WORD = re.compile(r"[a-z][a-z'-]{3,}")
_ARITH = re.compile(r"\d\s*(?:[-+*/x×÷^=]|−)\s*\d|\d\s*(?:times|plus|minus|divided by)\s*\d")
_KEYS = ("gap_subskills", "option_diagnostics", "common_wrong_answers", "remediation", "explanation_v2")


def _norm(s) -> str:
    return re.sub(r"\s+", " ", str(s or "").lower()).strip()


def _vocab(q) -> tuple[list, list]:
    """(sub-skill/technique vocab, mistake vocab) allowed for THIS question."""
    if q.section == "math":
        vs = [v for t, l in rm.MATH_SUBSKILLS.get(q.skill, {}).items() if q.math_topic in (None, t) for v in l]
    else:
        vs = rm.RW_TECHNIQUES.get(q.skill, []) + rm.RW_SUBSKILLS.get(q.skill, [])
    return vs, rm.MISTAKE_TYPES[q.section]


def _strings(x):
    if isinstance(x, str):
        yield x
    elif isinstance(x, dict):
        for v in x.values():
            yield from _strings(v)
    elif isinstance(x, (list, tuple)):
        for v in x:
            yield from _strings(v)


def _language_problems(data) -> list[str]:
    """English-only, no-URL rule enforced in code on every free-text field."""
    txt = " ".join(_strings(data))
    p = []
    if re.search(r"https?:|www\.|://", txt, re.I):
        p.append("no URLs allowed")
    if re.search(r"[çğıİöşüÇĞÖŞÜ]", txt):
        p.append("English only: Turkish characters found")
    if any(c.isalpha() and not unicodedata.name(c, "").startswith(("LATIN", "GREEK")) for c in txt):  # Greek letters stay legal as math symbols
        p.append("English only: non-Latin script found")
    return p


def build_prompt(q, feedback: str | None = None) -> str:
    subs, mist = _vocab(q)
    lines = lambda vs: "\n".join(f"  {v.id}: {v.desc}" for v in vs)  # noqa: E731
    mcq = q.answer_type == "mcq"
    sec = [f"Section: {q.section}; skill: {q.skill}; difficulty: {q.difficulty}" + (f"; math_topic: {q.math_topic}" if q.math_topic else "")
           + (f"; passage_topic: {q.passage_topic}" if q.passage_topic else "") + (f"; stem_form: {q.stem_form}" if q.stem_form else "")]
    if q.passage:
        sec.append(f"PASSAGE:\n{q.passage}")
    sec.append(f"QUESTION: {q.stem}")
    if mcq:
        sec.append("OPTIONS:\n" + "\n".join(f"{k}. {v}" for k, v in q.options.items()))
    if q.visual and q.visual.get("spec"):
        sec.append("FIGURE SPEC: " + json.dumps(q.visual["spec"], ensure_ascii=False)[:700])
    sec.append(f"CORRECT ANSWER: {q.correct_answer}\nEXISTING EXPLANATION: {q.explanation}")
    pools = rm.READING_SUGGESTIONS.get(q.passage_topic) if q.section == "rw" and q.passage_topic else None
    rs = (f"reading_suggestions: choose ONLY from these exact strings -- areas {json.dumps(pools['areas'])}; example_authors_works "
          f"{json.dumps(pools['example_authors_works'])} (max 4 areas / 6 works, copy the strings exactly)" if pools else "reading_suggestions: null")
    if mcq:
        diag = ('"option_diagnostics": {"A": {...}, "B": {...}, "C": {...}, "D": {...}}  -- all four keys. Each entry: {"is_correct": bool, "mistake_type": id or null, '
                '"why_tempting": str<=220, "gap_subskill": id or null, "fix": str<=220}. Exactly ONE entry has is_correct true and it is the correct answer '
                f'({q.correct_answer}); for it mistake_type and gap_subskill are null, why_tempting says why it is right, fix is a one-line habit. '
                "For EVERY wrong option: name the concrete wrong reasoning that leads to exactly THAT option, grounded in the option's actual content "
                + ("(e.g. the exact arithmetic or algebra slip that produces that value; quote the option's value in why_tempting). " if q.section == "math" else
                   "(quote or paraphrase a word or phrase of that option and say what in the text or rule it ignores). ")
                + "Generic text such as 'wrong answer' or 'incorrect' is rejected. Each option's text must differ from the others.")
    else:
        diag = ('"common_wrong_answers": [1 to 3 items {"value": numeric string different from the correct answer, "mistake_type": id, "why": str<=220 naming the exact slip '
                'that produces that value, "gap_subskill": id}]')
    return "\n\n".join([
        "Write remediation data for this ORIGINAL SAT question so a student who misses it learns what to fix. English only, no URLs.", *sec,
        "ALLOWED gap_subskill / technique ids (use ONLY these):\n" + lines(subs), "ALLOWED mistake_type ids (use ONLY these):\n" + lines(mist),
        "Return ONE JSON object with exactly these keys:\n"
        '"gap_subskills": [1-4 unique sub-skill ids the question needs]\n' + diag + "\n"
        '"remediation": {"headline": str<=120, "study_topics": [1-3 short strings], "techniques": [<=4 ids from the sub-skill list above], "practice_tip": str<=250, '
        f'"reading_suggestions": null or {{"areas": [...], "example_authors_works": [...]}}}} -- {rs}\n'
        '"explanation_v2": {"key_idea": str<=200, "steps": [2-6 strings each <=200], "common_trap": str<=200}\n'
        "LETTER RULE: free texts (why_tempting, fix, why, headline, study_topics, practice_tip, key_idea, steps, common_trap) must NEVER mention option letters "
        "('Option B', 'choice C', '(A)', 'answer A', 'both A and B'); refer to an option by quoting its content or value. The letters appear ONLY as keys of option_diagnostics.\n"
        "Keep every text concise and specific to this question." + (f"\n\nYour previous answer was REJECTED: {feedback}\nFix exactly that and return the full JSON again." if feedback else "")])


def _mentions(opt: str, text: str, math: bool) -> bool:
    o, t = _norm(opt), _norm(text)
    if o and o in t:
        return True
    if math or any(c.isdigit() for c in o):
        nums = _NUM.findall(o.replace("−", "-").replace(",", ""))
        return any(n in t.replace(",", "") for n in nums) or (not nums and any(w in t for w in _WORD.findall(o)))
    return any(re.search(rf"\b{re.escape(w)}\b", t) for w in _WORD.findall(o)) or not _WORD.findall(o)  # option has no content word (e.g. "was"): only the substring test applies


def _similar(a, b) -> bool:
    a, b = _norm(a), _norm(b)
    return a == b or SequenceMatcher(None, a, b).ratio() > SIM


def check_remediation(q, data: dict, strict_letters: bool = True) -> list[str]:
    """Deterministic consistency problems of `data` (the five fields, plain dict) for question `q`; [] = consistent. Assumes schema-valid shapes."""
    p, math = [], q.section == "math"
    subs = {v.id for v in _vocab(q)[0]}
    mist = rm.mistake_ids(q.section)
    g = data.get("gap_subskills") or []
    if not g or any(x not in subs for x in g):
        p.append("gap_subskills must be ids from the allowed list for this skill/topic")
    od, cw = data.get("option_diagnostics"), data.get("common_wrong_answers")
    if q.answer_type == "mcq":
        if cw:
            p.append("common_wrong_answers is for grid_in only")
        if not isinstance(od, dict) or set(od) != set(q.options or {}):
            p.append("option_diagnostics keys must equal the option letters")
        else:
            key_val = q.options[q.correct_answer]
            seen, fixes = [], []
            for k, v in od.items():
                if bool(v.get("is_correct")) != (k == q.correct_answer):
                    p.append(f"option {k}: is_correct must be {k == q.correct_answer}")
                    continue
                if k == q.correct_answer:
                    continue
                if v.get("mistake_type") not in mist or v.get("gap_subskill") not in subs:
                    p.append(f"option {k}: mistake_type/gap_subskill not in the allowed lists")
                wt, fx = v.get("why_tempting") or "", v.get("fix") or ""
                if math and verify.to_number(q.options[k]) is not None and verify.same_number(q.options[k], key_val):
                    p.append(f"option {k} equals the correct value but is marked wrong")
                if len(wt.strip()) < MIN_TEXT or len(fx.strip()) < MIN_TEXT:
                    p.append(f"option {k}: diagnosis too short/generic (min {MIN_TEXT} chars for why_tempting and fix)")
                elif not _mentions(q.options[k], wt + " " + fx, math):
                    p.append(f"option {k}: why_tempting must mention the option's content or value ({q.options[k][:40]!r}) and the concrete wrong reasoning")
                if any(_similar(wt, s) for s in seen):
                    p.append(f"option {k}: why_tempting copies another option's diagnosis")
                if any(_similar(fx, s) for s in fixes):
                    p.append(f"option {k}: fix copies another option's fix")
                seen.append(wt)
                fixes.append(fx)
    else:
        if od:
            p.append("option_diagnostics is for mcq only")
        vals = [str(w.get("value")).strip() for w in cw or []]
        if not vals:
            p.append("grid_in needs common_wrong_answers")
        if len(set(vals)) != len(vals) or any(verify.same_number(x, q.correct_answer) for x in vals):
            p.append("common_wrong_answers values must be distinct and different from the correct answer")
        for w in cw or []:
            t, val = w.get("why") or "", str(w.get("value")).strip()
            if len(t.strip()) < MIN_TEXT or not (val.replace(",", "") in t.replace(",", "") or _ARITH.search(t)):
                p.append(f"wrong answer {val}: why must mention that value or the arithmetic that yields it (min {MIN_TEXT} chars)")
    p += _language_problems(data)
    if strict_letters and (refs := consistency.letter_refs(data)):
        p.append(f"texts must not reference option letters (found {refs[:3]}); quote the option's content instead")
    r = data.get("remediation") or {}
    rs = r.get("reading_suggestions")
    if math and rs:
        p.append("reading_suggestions must be null for math")
    if rs:
        pool = rm.READING_SUGGESTIONS.get(q.passage_topic)
        if pool is None or any(x not in pool[f] for f in ("areas", "example_authors_works") for x in rs.get(f, [])):
            p.append("reading_suggestions must come from READING_SUGGESTIONS[passage_topic]")
    if not math and any(rm.ID_RE.fullmatch(t) and t not in subs for t in r.get("techniques", [])):
        p.append("techniques ids must belong to this question's skill")
    return p


def _clean(data) -> dict:
    """Keep only the five keys; the string 'null'/'none' becomes None for the nullable diagnostic fields."""
    d = {k: data[k] for k in _KEYS if isinstance(data, dict) and data.get(k) is not None}
    nul = lambda v: None if isinstance(v, str) and v.strip().lower() in _NULLS else v  # noqa: E731
    if isinstance(d.get("option_diagnostics"), dict):
        d["option_diagnostics"] = {k: ({**v, **{f: nul(v.get(f)) for f in ("mistake_type", "gap_subskill")}} if isinstance(v, dict) else v) for k, v in d["option_diagnostics"].items()}
    if isinstance(d.get("remediation"), dict) and "reading_suggestions" in d["remediation"]:
        d["remediation"] = {**d["remediation"], "reading_suggestions": nul(d["remediation"]["reading_suggestions"])}
    return d


def _validated(q, data: dict) -> SATQuestion:
    base = q.model_dump()
    base.update({k: None for k in _KEYS})
    return SATQuestion.model_validate({**base, **data})


def attach(q, data: dict) -> None:
    """Copy validated remediation data onto `q` (same fields + taxonomy_version 3)."""
    v = _validated(q, data)
    for k in (*_KEYS, "taxonomy_version"):
        setattr(q, k, getattr(v, k))


def has_remediation(q) -> bool:
    d = q if isinstance(q, dict) else q.model_dump()
    return bool(d.get("remediation") and d.get("explanation_v2") and d.get("gap_subskills") and (d.get("option_diagnostics") or d.get("common_wrong_answers")))


def remediate(question, providers=None, errors: list | None = None, stats: dict | None = None) -> dict | None:
    """One LLM call (+ up to 2 retries with the error fed back). Returns the schema-valid, consistency-checked fields as a plain dict, or None.
    `errors` (optional list) receives the last failure reason; `stats["check_failed"]` counts consistency-check rejections."""
    q = question if isinstance(question, SATQuestion) else SATQuestion.model_validate(question)
    fb, last = None, "no attempt"
    for _ in range(TRIES):
        try:
            data = _clean(llm.generate_json(build_prompt(q, fb), SYSTEM, providers=verify.judge_providers(q, providers), exclude=verify.exclusions(q)))
            v = _validated(q, data)
            out = {k: x for k in _KEYS if (x := v.model_dump(mode="json").get(k)) is not None}
            if (bad := check_remediation(q, out)):
                if stats is not None:
                    stats["check_failed"] = stats.get("check_failed", 0) + 1
                raise ValueError("consistency check: " + "; ".join(bad[:4]))
            return out
        except llm.LLMError as e:  # every provider failed: retrying right away only burns quota
            last = f"LLMError: {str(e)[:200]}"
            break
        except (ValidationError, ValueError) as e:
            last = (("schema: " + "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg'][:80]}" for x in e.errors()[:4])) if isinstance(e, ValidationError)
                    else (str(e)[:300] if type(e) is ValueError else f"{type(e).__name__}: {str(e)[:300]}"))
            fb = last
        except Exception as e:  # noqa: BLE001
            last = f"{type(e).__name__}: {str(e)[:200]}"
            fb = last
    if errors is not None:
        errors.append(last)
    return None
