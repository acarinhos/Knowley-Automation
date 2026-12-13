import json

import pytest
from pydantic import ValidationError

from ap_engine import taxonomy as tx
from ap_engine.blueprint.model import CourseBlueprint, validate_all


def test_ten_courses_and_blueprints_valid():
    assert len(tx.COURSE_SLUGS) == 10 and "ap_physics_1" in tx.COURSE_SLUGS and "ap_us_government" not in tx.COURSE_SLUGS
    assert set(validate_all()) == set(tx.COURSE_SLUGS)


@pytest.mark.parametrize("slug", tx.COURSE_SLUGS)
def test_course_rules(slug):
    c = tx.course(slug)
    assert sum(u["weight"] for u in c["units"]) == 100 and sum(c["stimulus_mix"].values()) == 100
    assert {s for u in c["units"] for s in u["skills"]} == set(tx.skill_ids(slug))
    assert "verified against CED" in c["weights_note"] or "UNVERIFIED" in c["weights_note"]


def test_calculator_rules():
    pol = {s: tx.course(s)["calculator"]["policy"] for s in tx.COURSE_SLUGS}
    assert pol["ap_calculus_ab"] == pol["ap_precalculus"] == "mixed"
    assert pol["ap_physics_1"] == pol["ap_biology"] == pol["ap_statistics"] == "always"
    assert pol["ap_us_history"] == pol["ap_english_language"] == "never"


def test_blueprint_validation_rejects_bad_data():
    base = tx.load_course("ap_psychology")
    for mutate in (lambda d: d["units"][0].update(weight=50), lambda d: d["units"][0].update(skills=["nope"]),
                   lambda d: d.update(stimulus_mix={"none": 90}), lambda d: d.update(weights_note="exact"),
                   lambda d: d["calculator"].update(policy="always"), lambda d: d["skills"].append({"id": "orphan", "name": "x"})):
        d = json.loads(json.dumps(base))
        mutate(d)
        with pytest.raises(ValidationError):
            CourseBlueprint.model_validate(d)


def test_difficulty_scale_is_ap_1_to_5():
    assert tx.DIFFICULTY_BANDS == {"easy": (1, 2), "medium": (3, 3), "hard": (4, 5)} and tx.band_for(7) is None


def test_fields_doc(tmp_path):
    md, csv_ = tx.fields_doc_files(tmp_path)
    assert "question_type" in md.read_text(encoding="utf-8") and csv_.read_text(encoding="utf-8-sig").startswith("key,")
    for sat_only in ("passage_topic", "stem_form", "math_topic", "solve_steps", "order_in_module"):
        assert sat_only not in tx.FIELD_DOCS


def test_unknown_keys_rejected():
    d = json.loads(json.dumps(tx.load_course("ap_biology")))
    d["calculater"] = {}
    with pytest.raises(ValidationError):
        CourseBlueprint.model_validate(d)
    d = json.loads(json.dumps(tx.load_course("ap_biology")))
    d["units"][0]["wieght"] = 1
    with pytest.raises(ValidationError):
        CourseBlueprint.model_validate(d)


def test_count_limit_matches_order_range():
    from ap_engine.__main__ import main
    with pytest.raises(SystemExit):
        main(["--course", "ap_biology", "--count", str(tx.ORDER_RANGE[1] + 1)])
