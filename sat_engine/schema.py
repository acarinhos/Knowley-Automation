"""Pydantic v2 schema + official digital SAT taxonomy."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Annotated, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from . import remediation as rm
from . import taxonomy as tx

TAXONOMY: dict[str, dict[str, list[str]]] = {
    "rw": {
        "Craft and Structure": ["Cross-Text Connections", "Text Structure and Purpose", "Words in Context"],
        "Information and Ideas": ["Central Ideas and Details", "Command of Evidence", "Inferences"],
        "Standard English Conventions": ["Boundaries", "Form, Structure, and Sense"],
        "Expression of Ideas": ["Rhetorical Synthesis", "Transitions"],
    },
    "math": {
        "Algebra": [
            "Linear equations in one variable", "Linear functions", "Linear equations in two variables",
            "Systems of two linear equations in two variables", "Linear inequalities in one or two variables",
        ],
        "Advanced Math": [
            "Equivalent expressions", "Nonlinear equations in one variable and systems of equations in two variables",
            "Nonlinear functions",
        ],
        "Problem-Solving and Data Analysis": [
            "Ratios, rates, proportional relationships, and units", "Percentages",
            "One-variable data: distributions and measures of center and spread", "Two-variable data: models and scatterplots",
            "Probability and conditional probability", "Inference from sample statistics and margin of error",
            "Evaluating statistical claims: observational studies and experiments",
        ],
        "Geometry and Trigonometry": [
            "Area and volume", "Lines, angles, and triangles", "Right triangles and trigonometry", "Circles",
        ],
    },
}

Section = Literal["rw", "math"]
TUR = {"rw": "eng", "math": "math"}
Difficulty = Literal["easy", "medium", "hard"]
_GRID_RE = re.compile(r"^-?(\d+(\.\d+)?|\.\d+|\d+/\d+)$")


_NULLS = {"", "null", "none", "n/a", "na", "nil"}
_ZW = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff"))
_SPACES = dict.fromkeys(map(ord, "\u00a0\u202f\u2007\u2009\u200a\u2002\u2003"), " ")
_QUOTES = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201c": '"', "\u201d": '"', "\u201e": '"'})


def normalize_text(s, math: bool = False):
    """Single typography normaliser for all generated text (non-str passes through)."""
    if not isinstance(s, str):
        return s
    s = s.translate(_ZW).translate(_SPACES).translate(_QUOTES)
    s = re.sub(r"(?<=\w)[\u2010\u2011\u2013](?=\w)", "-", s)
    s = s.replace("\u2010", "-").replace("\u2011", "-")
    return s if math else s.replace("\u2212", "-")


def _none_if_null(v):
    return None if v is None or (isinstance(v, str) and v.strip().lower() in _NULLS) or v == {} else v


def _T(n):  # non-empty (after strip) text bounded to n chars
    return Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=n)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OptionDiag(_Strict):
    is_correct: bool
    mistake_type: Optional[str] = None  # id from MISTAKE_TYPES[section]; null for the correct option
    why_tempting: _T(220)
    gap_subskill: Optional[str] = None  # id from the sub-skill vocabulary; null for the correct option
    fix: _T(220)


class WrongAnswer(_Strict):  # grid_in: a typical wrong numeric answer
    value: _T(20)
    mistake_type: str
    why: _T(220)
    gap_subskill: str


class ReadingSuggestions(_Strict):
    areas: list[_T(120)] = Field(max_length=4)
    example_authors_works: list[_T(120)] = Field(max_length=6)


class Remediation(_Strict):
    headline: _T(120)
    study_topics: list[_T(120)] = Field(min_length=1, max_length=3)
    techniques: list[_T(80)] = Field(default_factory=list, max_length=4)  # technique ids or short phrases
    practice_tip: _T(250)
    reading_suggestions: Optional[ReadingSuggestions] = None  # rw only


class ExplanationV2(_Strict):
    key_idea: _T(200)
    steps: list[_T(200)] = Field(min_length=2, max_length=6)
    common_trap: _T(200)


class QuestionMeta(BaseModel):
    blueprint_id: Optional[str] = None
    provider: Optional[str] = None
    model: Optional[str] = None
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    originality_score: Optional[float] = Field(default=None, ge=0, le=1)


class SATQuestion(BaseModel):
    id: str
    section: Section
    tur: Literal["eng", "math"]  # derived from section (rw -> eng, math -> math); never stored independently
    module: Literal[1, 2]
    difficulty: Difficulty
    domain: str
    skill: str
    passage: Optional[str] = None
    stem: str = Field(min_length=1)
    answer_type: Literal["mcq", "grid_in"]
    options: Optional[dict[str, str]] = None
    correct_answer: str
    explanation: str
    visual: Optional[dict] = None  # validated later by the visuals package
    meta: QuestionMeta = Field(default_factory=QuestionMeta)
    # optional metadata (see taxonomy.py); derived ones auto-fill, classifier ones may stay None
    passage_topic: Optional[Literal[tx.PASSAGE_TOPICS]] = None
    passage_genre: Optional[Literal[tx.PASSAGE_GENRES]] = None
    reading_level: Optional[float] = Field(default=None, ge=0)
    stem_form: Optional[Literal[tx.STEM_FORMS]] = None
    distractor_types: Optional[list[Literal[tx.DISTRACTOR_TYPES]]] = None
    math_topic: Optional[str] = None
    context: Optional[Literal[tx.CONTEXTS]] = None
    visual_kind: Optional[Literal[tx.VISUAL_KINDS]] = None
    solve_steps: Optional[int] = Field(default=None, ge=tx.SOLVE_STEPS_RANGE[0], le=tx.SOLVE_STEPS_RANGE[1])
    calculator: Optional[bool] = None
    est_time_s: Optional[int] = Field(default=None, ge=tx.EST_TIME_RANGE[0], le=tx.EST_TIME_RANGE[1])
    difficulty_score: Optional[int] = Field(default=None, ge=tx.DIFFICULTY_BANDS["easy"][0], le=tx.DIFFICULTY_BANDS["hard"][1])
    tags: Optional[list[str]] = Field(default=None, max_length=tx.MAX_TAGS)
    taxonomy_version: Optional[int] = Field(default=None, ge=1)
    # remediation fields (taxonomy_version 3; all optional, see remediation.py)
    gap_subskills: Optional[list[str]] = Field(default=None, min_length=1, max_length=4)
    option_diagnostics: Optional[dict[str, OptionDiag]] = None
    common_wrong_answers: Optional[list[WrongAnswer]] = Field(default=None, min_length=1, max_length=3)
    remediation: Optional[Remediation] = None
    explanation_v2: Optional[ExplanationV2] = None
    order_in_module: Optional[int] = Field(default=None, ge=tx.ORDER_RANGE[0], le=tx.ORDER_RANGE[1])  # derived when a session is finalised

    @model_validator(mode="before")
    @classmethod
    def _normalize(cls, d):
        if not isinstance(d, dict):
            return d
        d = dict(d)
        math = d.get("section") == "math"
        if d.get("tur") in (None, "") and d.get("section") in TUR:
            d["tur"] = TUR[d["section"]]
        for k in ("passage", "options"):
            d[k] = _none_if_null(d.get(k))
        for k in ("stem", "passage", "explanation", "correct_answer"):
            d[k] = normalize_text(d.get(k), math) if k in d else None
            if d[k] is None:
                d.pop(k)
        if isinstance(d.get("options"), dict):
            d["options"] = {k: normalize_text(v, math) for k, v in d["options"].items()}
        if d.get("answer_type") == "grid_in":
            d["options"] = None
        tv = d.get("taxonomy_version")
        if isinstance(tv, int) and not isinstance(tv, bool) and tv < 2 and d.get("difficulty_score") is not None:  # old v1 doc (1-10 scale): normalise on load
            d["difficulty_score"], d["taxonomy_version"] = tx.legacy_score(d["difficulty_score"], d.get("difficulty")), tx.TAXONOMY_VERSION
        bump = False
        if d.get("section") in TUR:
            if any(d.get(k) is not None for k in tx.REMEDIATION_FIELDS) and not (isinstance(tv, int) and tv >= tx.REMEDIATION_VERSION):
                bump = True
            der = tx.derive(d)
            d["visual_kind"], d["reading_level"] = der["visual_kind"], der["reading_level"]  # always recomputed (text may have been cleaned)
            for k in ("est_time_s", "taxonomy_version", "calculator"):
                if d.get(k) is None:
                    d[k] = der[k]
            if bump:
                d["taxonomy_version"] = tx.REMEDIATION_VERSION
        return d

    @model_validator(mode="after")
    def _check(self):
        if self.tur != TUR[self.section]:
            raise ValueError(f"tur {self.tur!r} inconsistent with section {self.section!r}")
        bad = [k for k in (tx.MATH_ONLY if self.section == "rw" else tx.RW_ONLY) if getattr(self, k) is not None]
        if bad:
            raise ValueError(f"field(s) {bad} are not valid for section {self.section!r}")
        if self.difficulty_score is not None and tx.band_for(self.difficulty_score) != self.difficulty:
            raise ValueError(f"difficulty_score {self.difficulty_score} outside the {self.difficulty!r} band {tx.DIFFICULTY_BANDS[self.difficulty]}")
        if self.tags is not None and not all(re.fullmatch(r"[a-z0-9_]{1,40}", t) for t in self.tags):
            raise ValueError("tags must be short lowercase snake_case slugs")
        if self.domain not in TAXONOMY[self.section]:
            raise ValueError(f"unknown domain {self.domain!r} for section {self.section}")
        if self.skill not in TAXONOMY[self.section][self.domain]:
            raise ValueError(f"unknown skill {self.skill!r} for domain {self.domain}")
        if self.math_topic is not None and self.math_topic not in tx.MATH_TOPICS.get(self.skill, ()):
            raise ValueError(f"math_topic {self.math_topic!r} not valid for skill {self.skill!r}")
        if self.distractor_types is not None and self.answer_type != "mcq":
            raise ValueError("distractor_types only for mcq")
        self._check_remediation()
        if self.answer_type == "mcq":
            o = self.options or {}
            if sorted(o) != ["A", "B", "C", "D"]:
                raise ValueError("mcq needs exactly options A-D")
            if len({v.strip().lower() for v in o.values()}) != 4 or any(not v.strip() for v in o.values()):
                raise ValueError("mcq options must be 4 distinct non-empty strings")
            if self.correct_answer not in o:
                raise ValueError("correct_answer must be one of A-D")
        else:
            if re.search(r"wrong (choice|option|answer)s?|incorrect (choice|option)s?|distractor", self.explanation, re.I):
                raise ValueError("grid_in explanation must not discuss answer choices")
            if not _GRID_RE.match(self.correct_answer.strip()):
                raise ValueError("grid_in answer must be numeric or a fraction")
        return self

    def _check_remediation(self):
        math = self.section == "math"
        sub = rm.math_subskill_ids(self.skill, self.math_topic) if math else rm.rw_subskill_ids(self.skill)
        mist = rm.mistake_ids(self.section)
        g = self.gap_subskills
        if g is not None and (len(set(g)) != len(g) or any(x not in sub for x in g)):
            raise ValueError(f"gap_subskills must be unique ids valid for {self.skill!r}/{self.math_topic!r}: {g}")
        if self.option_diagnostics is not None:
            od = self.option_diagnostics
            if self.answer_type != "mcq" or sorted(od) != ["A", "B", "C", "D"]:
                raise ValueError("option_diagnostics: mcq only, with exactly keys A-D")
            if [k for k, v in od.items() if v.is_correct] != [self.correct_answer]:
                raise ValueError("option_diagnostics: exactly one is_correct option, and it must equal correct_answer")
            for k, v in od.items():
                if v.is_correct:
                    if v.mistake_type is not None or v.gap_subskill is not None:
                        raise ValueError(f"option_diagnostics[{k}]: mistake_type and gap_subskill must be null for the correct option")
                elif v.mistake_type not in mist or v.gap_subskill not in sub:
                    raise ValueError(f"option_diagnostics[{k}]: unknown mistake_type {v.mistake_type!r} or gap_subskill {v.gap_subskill!r}")
        if self.common_wrong_answers is not None:
            if self.answer_type != "grid_in":
                raise ValueError("common_wrong_answers only for grid_in")
            for w in self.common_wrong_answers:
                if not _GRID_RE.match(w.value) or w.value == self.correct_answer.strip() or w.mistake_type not in mist or w.gap_subskill not in sub:
                    raise ValueError(f"common_wrong_answers: bad entry {w.value!r}")
        r = self.remediation
        if r is not None:
            if (bad := [t for t in r.techniques if rm.ID_RE.fullmatch(t) and t not in sub]):  # snake_case tokens must be vocab ids; other strings are short phrases
                raise ValueError(f"remediation.techniques: unknown ids {bad}")
            rs = r.reading_suggestions
            if rs is not None:
                if math:
                    raise ValueError("remediation.reading_suggestions only for rw")
                pools = [rm.READING_SUGGESTIONS[self.passage_topic]] if self.passage_topic else list(rm.READING_SUGGESTIONS.values())
                for f in ("areas", "example_authors_works"):
                    if (bad := [x for x in getattr(rs, f) if x not in {y for p in pools for y in p[f]}]):
                        raise ValueError(f"remediation.reading_suggestions.{f}: not in READING_SUGGESTIONS for passage_topic: {bad}")
