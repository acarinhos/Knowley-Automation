"""Read-only coverage report: question counts per course/unit/skill/difficulty and the gap to the blueprint targets."""
from __future__ import annotations

import json
from collections import Counter

from . import taxonomy as tx
from .config import get_env
from .pipeline import dedupe


def build(courses=None, existing_by_course: dict | None = None) -> dict:
    """existing_by_course: {course: {doc_id: APQuestion}}; loaded locally when omitted."""
    rep = {}
    for slug in courses or tx.COURSE_SLUGS:
        qs = list((existing_by_course[slug] if existing_by_course else dedupe.load_existing(slug)).values())
        n, bp = len(qs), tx.course(slug)
        wsum = sum(u["weight"] for u in bp["units"])
        cu, cs, cd = (Counter(getattr(q, k) for q in qs) for k in ("unit", "skill", "difficulty"))
        units = [{"unit": u["id"], "count": cu[u["id"]], "target": round(n * u["weight"] / wsum, 1),
                  "gap": round(n * u["weight"] / wsum - cu[u["id"]], 1)} for u in bp["units"]]
        mix = sum(tx.DIFFICULTY_MIX.values())
        diffs = [{"difficulty": d, "count": cd[d], "target": round(n * tx.DIFFICULTY_MIX[d] / mix, 1)} for d in tx.DIFFICULTIES]
        skills = {s: cs[s] for u in bp["units"] for s in u["skills"]}
        rep[slug] = {"total": n, "units": units, "difficulty": diffs, "skills": skills, "uncovered_skills": [s for s, c in skills.items() if not c]}
    return rep


def collect(courses=None, local_only: bool = False, db=None) -> tuple[dict, str]:
    """(report, source). Tries Firestore (read-only, via the store) when credentials are configured; otherwise local session outputs."""
    remote = not local_only and (db is not None or bool(get_env("FIREBASE_CREDENTIALS_PATH")))
    slugs = courses or tx.COURSE_SLUGS
    local = {s: dedupe.load_existing(s) for s in slugs}  # local errors are real errors: not swallowed
    if remote:
        try:
            return build(slugs, {s: dedupe.load_existing(s, db=db, remote=True, strict=True) for s in slugs}), "firestore+local"
        except Exception as e:  # noqa: BLE001  (only the Firestore read may fall back to local)
            import logging
            logging.getLogger("ap_engine.report").warning("Firestore unavailable (%s): local outputs only", type(e).__name__)
    return build(slugs, local), "local"


def format_text(rep: dict, source: str) -> str:
    lines = [f"AP coverage report (source: {source})"]
    for slug, r in rep.items():
        lines.append(f"\n{slug}: {r['total']} questions; difficulty " + ", ".join(f"{d['difficulty']} {d['count']}/{d['target']}" for d in r["difficulty"]))
        for u in r["units"]:
            lines.append(f"  {u['unit']}: {u['count']} (target {u['target']}, gap {u['gap']:+})")
        if r["uncovered_skills"]:
            lines.append("  uncovered skills: " + ", ".join(r["uncovered_skills"]))
    return "\n".join(lines)


def run(course: str | None, as_json: bool, local_only: bool = False) -> str:
    rep, src = collect([course] if course and course != "all" else None, local_only)
    return json.dumps({"source": src, "courses": rep}, indent=1) if as_json else format_text(rep, src)
