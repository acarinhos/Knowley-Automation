from ap_engine.schema import APQuestion


def q(stem="What drove the change?", course="ap_us_history", unit="unit_3_period_3_1754_1800", skill="sourcing_and_situation", **kw):
    d = dict(id="1", course=course, unit=unit, skill=skill, stimulus_type="text_passage", stimulus="An original passage about trade.", stem=stem,
             options={"A": "alpha", "B": "beta", "C": "gamma", "D": "delta"}, correct_answer="A", explanation="because", difficulty="easy")
    d.update(kw)
    return APQuestion.model_validate(d)
