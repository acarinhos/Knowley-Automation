"""Pydantic v2 schema for AP multiple-choice questions (question_type is an enum so FRQ-style types can be enabled later)."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Literal, Optional

from pydantic import BaseModel, Field, model_validator

from . import taxonomy as tx

_NULLS = {"", "null", "none", "n/a", "na", "nil"}
_ZW = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff"))
_SPACES = dict.fromkeys(map(ord, "\u00a0\u202f\u2007\u2009\u200a\u2002\u2003"), " ")
_QUOTES = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201c": '"', "\u201d": '"', "\u201e": '"'})


def normalize_text(s):
    """Single typography normaliser for all generated text (non-str passes through). Keeps the minus sign: AP math uses it."""
    if not isinstance(s, str):
        return s
    s = s.translate(_ZW).translate(_SPACES).translate(_QUOTES)
    return re.sub(r"(?<=\w)[\u2010\u2011\u2013](?=\w)", "-", s).replace("\u2010", "-").replace("\u2011", "-")


def _none_if_null(v):
    return None if v is None or (isinstance(v, str) and v.strip().lower() in _NULLS) or v == {} else v


class QuestionMeta(BaseModel):
    provider: Optional[str] = None
    model: Optional[str] = None
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    originality_score: Optional[float] = Field(default=None, ge=0, le=1)


class APQuestion(BaseModel):
    id: str
    exam: Literal["AP"] = "AP"
    course: str
    unit: str
    skill: str
    question_type: Literal["mcq", "frq", "dbq", "leq", "saq"] = "mcq"
    stimulus_type: Literal[tx.STIMULUS_TYPES] = "none"
    stimulus: Optional[str] = None
    stem: str = Field(min_length=1)
    options: Optional[dict[str, str]] = None
    correct_answer: str
    explanation: str = Field(min_length=1)
    difficulty: Literal[tx.DIFFICULTIES]
    difficulty_score: Optional[int] = Field(default=None, ge=1, le=5)
    cognitive_level: Optional[Literal[tx.COGNITIVE_LEVELS]] = None
    distractor_types: Optional[list[Literal[tx.DISTRACTOR_TYPES]]] = Field(default=None, max_length=3)
    calculator_allowed: bool = False
    est_time_s: Optional[int] = Field(default=None, ge=tx.EST_TIME_RANGE[0], le=tx.EST_TIME_RANGE[1])
    order_in_set: Optional[int] = Field(default=None, ge=tx.ORDER_RANGE[0], le=tx.ORDER_RANGE[1])
    tags: Optional[list[str]] = Field(default=None, max_length=tx.MAX_TAGS)
    taxonomy_version: Optional[int] = Field(default=None, ge=1)
    language: Literal["en"] = "en"
    meta: QuestionMeta = Field(default_factory=QuestionMeta)

    @model_validator(mode="before")
    @classmethod
    def _normalize(cls, d):
        if not isinstance(d, dict):
            return d
        d = dict(d)
        for k in ("stimulus", "options", "distractor_types", "tags"):
            if k in d:
                d[k] = _none_if_null(d[k])
        for k in ("stem", "stimulus", "explanation", "correct_answer"):
            if k in d:
                d[k] = normalize_text(d[k])
        if isinstance(d.get("options"), dict):
            d["options"] = {k: normalize_text(v) for k, v in d["options"].items()}
        if isinstance(d.get("correct_answer"), str):
            d["correct_answer"] = d["correct_answer"].strip().upper()
        if isinstance(d.get("difficulty"), str) and d.get("difficulty_score") is None:
            lo, hi = tx.DIFFICULTY_BANDS.get(d["difficulty"], (None, None))
            d["difficulty_score"] = lo  # fallback: bottom of the band; the planner assigns the real rank-spread score
        for k, v in tx.derive(d).items():
            if d.get(k) is None:
                d[k] = v
        return d

    @model_validator(mode="after")
    def _check(self):
        if self.question_type not in tx.ENABLED_QUESTION_TYPES:
            raise ValueError(f"question_type {self.question_type!r} is defined but not enabled yet (enabled: {tx.ENABLED_QUESTION_TYPES})")
        if self.course not in tx.COURSE_SLUGS:
            raise ValueError(f"unknown course {self.course!r}")
        if self.unit not in tx.unit_ids(self.course):
            raise ValueError(f"unit {self.unit!r} not in course {self.course}")
        if self.skill not in tx.skill_ids(self.course):
            raise ValueError(f"skill {self.skill!r} not in course {self.course}")
        if self.skill not in tx.unit_skills(self.course, self.unit):
            raise ValueError(f"skill {self.skill!r} is not tested in unit {self.unit!r}")
        mix = tx.course(self.course)["stimulus_mix"]
        if self.stimulus_type not in mix and self.stimulus_type != "none":
            raise ValueError(f"stimulus_type {self.stimulus_type!r} not used by course {self.course}")
        if (self.stimulus_type == "none") != (not (self.stimulus or "").strip()):
            raise ValueError("stimulus text is required when stimulus_type is not none, and must be empty when it is none")
        if self.difficulty_score is not None and tx.band_for(self.difficulty_score) != self.difficulty:
            raise ValueError(f"difficulty_score {self.difficulty_score} outside the {self.difficulty!r} band {tx.DIFFICULTY_BANDS[self.difficulty]}")
        pol = tx.course(self.course)["calculator"]["policy"]
        if (pol == "never" and self.calculator_allowed) or (pol == "always" and not self.calculator_allowed):
            raise ValueError(f"calculator_allowed contradicts the course rule {pol!r}")
        if self.tags is not None and not all(re.fullmatch(r"[a-z0-9_]{1,40}", t) for t in self.tags):
            raise ValueError("tags must be short lowercase snake_case slugs")
        o = self.options or {}
        if sorted(o) != ["A", "B", "C", "D"]:
            raise ValueError("mcq needs exactly options A-D")
        if any(not v.strip() for v in o.values()) or len({v.strip().lower() for v in o.values()}) != 4:
            raise ValueError("mcq options must be 4 distinct non-empty strings")
        if self.correct_answer not in o:
            raise ValueError("correct_answer must be one of A-D")
        return self
