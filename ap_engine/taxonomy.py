"""AP metadata taxonomy: enums, per-course units/skills (loaded from blueprints/*.json, the single source), deterministic derivations and
FIELD_DOCS (single source of the field reference doc). All names and values are English snake_case slugs."""
from __future__ import annotations

import csv
import json
from functools import lru_cache
from pathlib import Path
from typing import Optional

TAXONOMY_VERSION = 1
EXAM = "AP"
LANGUAGE = "en"
BLUEPRINT_DIR = Path(__file__).parent / "blueprints"

COURSE_SLUGS = ("ap_english_language", "ap_us_history", "ap_psychology", "ap_calculus_ab", "ap_english_literature", "ap_physics_1",
                "ap_biology", "ap_world_history", "ap_statistics", "ap_precalculus")
# question_type: only mcq is produced in v1; the rest are reserved so FRQ-style items can be added later without a schema change.
QUESTION_TYPES = ("mcq", "frq", "dbq", "leq", "saq")
ENABLED_QUESTION_TYPES = ("mcq",)
STIMULUS_TYPES = ("none", "text_passage", "primary_source", "data_table", "graph_chart", "diagram", "image_described", "code_snippet", "equation_set")
DIFFICULTIES = ("easy", "medium", "hard")
# AP difficulty_score is 1-5 (NOT the SAT 1-7 scale): easy 1-2, medium 3, hard 4-5
DIFFICULTY_BANDS = {"easy": (1, 2), "medium": (3, 3), "hard": (4, 5)}
DIFFICULTY_MIX = {"easy": 30, "medium": 45, "hard": 25}  # target share of questions (percent)
COGNITIVE_LEVELS = ("recall", "application", "analysis")
COGNITIVE_BY_DIFFICULTY = {"easy": ("recall", "application"), "medium": ("application", "analysis"), "hard": ("analysis", "application")}
DISTRACTOR_TYPES = ("common_misconception", "partial_truth", "reversed_relation", "wrong_time_or_place", "out_of_scope", "calculation_error",
                    "overgeneralization", "plausible_but_unsupported", "other")
CALCULATOR_POLICIES = ("never", "always", "mixed")
DEFAULT_EST_TIME_S = 75  # AP MCQ ~ 60-90 s each
EST_TIME_RANGE = (20, 300)
ORDER_RANGE = (1, 80)
MAX_TAGS = 6
# stimulus types whose `stimulus` text must be present (everything but "none")
NEEDS_STIMULUS = tuple(s for s in STIMULUS_TYPES if s != "none")


def band_for(score: int) -> Optional[str]:
    return next((k for k, (lo, hi) in DIFFICULTY_BANDS.items() if lo <= score <= hi), None)


@lru_cache(maxsize=None)
def load_course(slug: str) -> dict:
    """Raw blueprint dict of one course (blueprints/<slug>.json)."""
    return json.loads((BLUEPRINT_DIR / f"{slug}.json").read_text(encoding="utf-8"))


def course(slug: str) -> dict:
    if slug not in COURSE_SLUGS:
        raise KeyError(f"unknown course {slug!r}")
    return load_course(slug)


def unit_ids(slug: str) -> list[str]:
    return [u["id"] for u in course(slug)["units"]]


def skill_ids(slug: str) -> list[str]:
    return [s["id"] for s in course(slug)["skills"]]


def unit_skills(slug: str, unit: str) -> list[str]:
    return next(u["skills"] for u in course(slug)["units"] if u["id"] == unit)


def calculator_for(slug: str, rnd=None) -> bool:
    """Calculator rule of the course: never / always / mixed (a fraction `allowed_share` of the questions, decided by `rnd`)."""
    c = course(slug)["calculator"]
    if c["policy"] == "mixed":
        return (rnd.random() if rnd else 0.0) < c["allowed_share"]
    return c["policy"] == "always"


def derive(d: dict) -> dict:
    """Deterministic fields from a (raw) question dict: pure, no LLM."""
    return {"exam": EXAM, "language": LANGUAGE, "est_time_s": DEFAULT_EST_TIME_S, "taxonomy_version": TAXONOMY_VERSION}


# ---------------------------------------------------------------- field reference (AP_DATA_FIELDS.md / .csv)
def F(type_, allowed, who, purpose):
    return {"type": type_, "allowed": allowed, "who": who, "purpose": purpose}


_E = " | ".join
FIELD_DOCS: dict[str, dict] = {
    "id": F("string", "any", "pipeline", "Slot id inside a generation session (the Firestore document id is a content hash of course+stem+stimulus)."),
    "exam": F("string", "AP", "derived", "Exam family; always AP in this collection."),
    "course": F("string", _E(COURSE_SLUGS), "pipeline", "AP course slug (set by code from the plan slot)."),
    "unit": F("string", "unit id from the course blueprint, e.g. unit_3_land_based_empires", "pipeline", "College Board CED unit (or period) of the course."),
    "skill": F("string", "skill id from the course blueprint", "pipeline", "CED skill / practice category tested (per course)."),
    "question_type": F("string", _E(QUESTION_TYPES) + " (only mcq is generated in v1)", "pipeline", "Item format. frq/dbq/leq/saq are reserved for later."),
    "stimulus_type": F("string", _E(STIMULUS_TYPES), "generator", "Kind of stimulus the question is built on."),
    "stimulus": F("string | null", "free text (null when stimulus_type is none)", "generator", "The stimulus as text: passage, source, table rows, described graph/diagram/image, code, or equations."),
    "stem": F("string", "free text", "generator", "The question text itself."),
    "options": F("map", "keys A-D", "generator", "Four answer choices, exactly one correct."),
    "options.A": F("string", "free text", "generator", "Choice A text."),
    "options.B": F("string", "free text", "generator", "Choice B text."),
    "options.C": F("string", "free text", "generator", "Choice C text."),
    "options.D": F("string", "free text", "generator", "Choice D text."),
    "correct_answer": F("string", "A | B | C | D", "generator", "The key."),
    "explanation": F("string", "free text", "generator", "Rationale: why the key is right and why each other option is wrong."),
    "difficulty": F("string", _E(DIFFICULTIES), "pipeline", "Coarse difficulty requested by the plan."),
    "difficulty_score": F("int | null", "1-5; easy 1-2, medium 3, hard 4-5", "pipeline", "Fine difficulty on the AP scale (1-5, not the SAT 1-7 scale), consistent with `difficulty`."),
    "cognitive_level": F("string | null", _E(COGNITIVE_LEVELS), "generator", "Cognitive demand: recall, application or analysis."),
    "distractor_types": F("list[string] | null", _E(DISTRACTOR_TYPES), "generator", "How the wrong options are wrong."),
    "calculator_allowed": F("bool", "true | false", "pipeline", "Whether a calculator is allowed for this question (from the course calculator rule)."),
    "est_time_s": F("int", f"{EST_TIME_RANGE[0]}-{EST_TIME_RANGE[1]} (default {DEFAULT_EST_TIME_S})", "derived", "Estimated solving time in seconds (AP MCQ ~ 60-90 s)."),
    "order_in_set": F("int | null", f"{ORDER_RANGE[0]}-{ORDER_RANGE[1]}", "pipeline", "1-based position of the question inside its generated set (course session), easiest to hardest."),
    "tags": F("list[string] | null", f"up to {MAX_TAGS} snake_case slugs", "generator", "Short free-form English keywords."),
    "taxonomy_version": F("int", "1", "derived", "Version of this metadata scheme the fields follow."),
    "language": F("string", "en", "derived", "Language of the question text (English only)."),
    "session_id": F("string", "free text", "pipeline", "Generation session that wrote the document."),
    "meta.provider": F("string | null", "gemini | groq | cohere | nvidia | claude | ...", "pipeline", "LLM provider that wrote the question."),
    "meta.model": F("string | null", "free text", "pipeline", "Model name used."),
    "meta.created_at": F("string", "ISO-8601 UTC", "pipeline", "Creation time."),
    "meta.originality_score": F("float | null", "0-1", "pipeline", "Similarity-based originality score (1 = nothing shared)."),
}
_HEAD = ("key", "type", "allowed_values", "filled_by", "purpose")


def fields_doc_files(out_dir) -> list[Path]:
    """Write AP_DATA_FIELDS.md and .csv from FIELD_DOCS; returns the paths."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    rows = [(k, v["type"], v["allowed"], v["who"], v["purpose"]) for k, v in FIELD_DOCS.items()]
    esc = lambda s: str(s).replace("|", "\\|")  # noqa: E731
    md = ["# AP data fields", "", "Generated by `python -m ap_engine --fields-doc` from `FIELD_DOCS` in `ap_engine/taxonomy.py`. Do not edit by hand.", "",
          "All questions are ORIGINAL; nothing is copied from College Board materials. Per-course units and skills live in `ap_engine/blueprints/<course>.json`.", "",
          "filled_by: generator (LLM question writer) | derived (computed in code) | pipeline (set by code from the plan slot / session).", "",
          "| " + " | ".join(_HEAD) + " |", "|" + "---|" * len(_HEAD)] + ["| " + " | ".join(esc(c) for c in r) + " |" for r in rows]
    p_md, p_csv = out / "AP_DATA_FIELDS.md", out / "AP_DATA_FIELDS.csv"
    p_md.write_text("\n".join(md) + "\n", encoding="utf-8")
    with p_csv.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(_HEAD)
        w.writerows(rows)
    return [p_md, p_csv]


def unit_label(u: dict) -> str:
    """Unit title for prompts; placeholder titles ("teacher-titled") collapse to just "Unit N"."""
    return f"Unit {u['number']}" if "teacher-titled" in u["title"] else u["title"]
