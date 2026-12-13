import pytest
from pydantic import ValidationError

from .helpers import q


def test_valid_defaults():
    x = q()
    assert (x.exam, x.language, x.question_type, x.est_time_s, x.taxonomy_version, x.difficulty_score) == ("AP", "en", "mcq", 75, 1, 1)


@pytest.mark.parametrize("kw", [
    {"question_type": "frq"}, {"course": "ap_us_government"}, {"unit": "unit_99"}, {"skill": "nope"}, {"stimulus_type": "diagram"},
    {"stimulus": None}, {"stimulus_type": "none"}, {"difficulty_score": 6}, {"difficulty_score": 4}, {"correct_answer": "E"},
    {"options": {"A": "x", "B": "x", "C": "y", "D": "z"}}, {"tags": ["Bad Tag"]}, {"calculator_allowed": True}, {"language": "tr"}, {"exam": "SAT"},
])
def test_rejects(kw):
    with pytest.raises(ValidationError):
        q(**kw)


def test_none_stimulus_and_calculator_course():
    x = q(course="ap_calculus_ab", unit="unit_1_limits_and_continuity", skill="justification", stimulus_type="none", stimulus="null", calculator_allowed=True)
    assert x.stimulus is None and x.calculator_allowed


def test_sat_fields_absent():
    assert not {"section", "passage", "module", "math_topic", "visual"} & set(q().model_dump())
