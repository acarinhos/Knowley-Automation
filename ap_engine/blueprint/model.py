"""Validated course blueprint (units, weights, skills, stimulus mix, calculator rule). Loaded from blueprints/<course>.json."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .. import taxonomy as tx


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")  # a misspelled key fails loudly


class Skill(_Strict):
    id: str
    name: str


class Unit(_Strict):
    id: str
    number: int = Field(ge=1)
    title: str
    weight: int = Field(ge=1, le=100)  # approximate share of exam questions (percent)
    skills: list[str] = Field(min_length=1)


class Calculator(_Strict):
    policy: Literal["never", "always", "mixed"]
    allowed_share: float = Field(ge=0, le=1)

    @model_validator(mode="after")
    def _check(self):
        want = {"never": 0.0, "always": 1.0}.get(self.policy)
        if want is not None and self.allowed_share != want:
            raise ValueError(f"policy {self.policy!r} needs allowed_share {want}")
        if self.policy == "mixed" and not 0 < self.allowed_share < 1:
            raise ValueError("mixed policy needs 0 < allowed_share < 1")
        return self


class CourseBlueprint(_Strict):
    slug: str
    name: str
    ced: str
    weights_note: str
    unit_gate: bool = True  # False when the CED units cannot be told apart by content (the judge unit check is skipped)
    units: list[Unit] = Field(min_length=1)
    skills: list[Skill] = Field(min_length=1)
    stimulus_mix: dict[str, int]
    calculator: Calculator

    @model_validator(mode="after")
    def _check(self):
        if self.slug not in tx.COURSE_SLUGS:
            raise ValueError(f"unknown course slug {self.slug!r}")
        if not any(t in self.weights_note for t in ("verified against CED", "UNVERIFIED")):
            raise ValueError("weights_note must say 'verified against CED' or 'UNVERIFIED'")
        if sum(u.weight for u in self.units) != 100:
            raise ValueError(f"unit weights sum to {sum(u.weight for u in self.units)}, need 100")
        if [u.number for u in self.units] != list(range(1, len(self.units) + 1)):
            raise ValueError("unit numbers must be 1..n in order")
        ids = [u.id for u in self.units]
        if len(set(ids)) != len(ids) or len({s.id for s in self.skills}) != len(self.skills):
            raise ValueError("duplicate unit or skill ids")
        sk = {s.id for s in self.skills}
        used = set()
        for u in self.units:
            if not set(u.skills) <= sk:
                raise ValueError(f"unit {u.id} maps to unknown skills {sorted(set(u.skills) - sk)}")
            used |= set(u.skills)
        if used != sk:
            raise ValueError(f"skills never tested by any unit: {sorted(sk - used)}")
        if sum(self.stimulus_mix.values()) != 100 or any(v <= 0 for v in self.stimulus_mix.values()):
            raise ValueError("stimulus_mix must be positive percentages summing to 100")
        if not set(self.stimulus_mix) <= set(tx.STIMULUS_TYPES):
            raise ValueError(f"unknown stimulus types {sorted(set(self.stimulus_mix) - set(tx.STIMULUS_TYPES))}")
        return self


def validate_all() -> dict[str, CourseBlueprint]:
    """Validate every course blueprint file; raises on the first problem. Also checks there is exactly one file per course slug."""
    files = sorted(p.stem for p in tx.BLUEPRINT_DIR.glob("*.json"))
    if files != sorted(tx.COURSE_SLUGS):
        raise ValueError(f"blueprint files {files} != courses {sorted(tx.COURSE_SLUGS)}")
    return {s: CourseBlueprint.model_validate(tx.load_course(s)) for s in tx.COURSE_SLUGS}
