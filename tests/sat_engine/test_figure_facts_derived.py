import pytest
from sat_engine.pipeline.generator import check_facts

FIGS = {
    "function_graph": ({"kind": "function_graph", "curves": [{"type": "linear", "m": 2, "b": -8}],
                        "points": [{"x": 1, "y": 3}, {"x": 5, "y": 7}]}, {"x_int": 4, "dx": 4, "dy": 4}, 6.5),
    "scatter": ({"kind": "scatter_with_line", "points": [[1, 2], [3, 5], [7, 4]]}, {"leftmost": 1, "sum_x": 11, "range_y": 3}, 9),
    "bar": ({"kind": "bar_chart", "categories": ["a", "b", "c"], "values": [10, 25, 40]}, {"diff": 30, "sum": 75, "n": 3}, 31),
    "hist": ({"kind": "histogram", "bin_edges": [0, 10, 20, 30], "counts": [4, 9, 2]}, {"bins": 3, "mx": 9, "span": 30}, 17),
    "dot": ({"kind": "dot_plot", "values": [1, 2, 2, 5]}, {"sum": 10}, 11),
    "table": ({"kind": "table", "columns": ["n", "v"], "rows": [["a", 4], ["b", 10]]}, {"max": 10, "mean": 7}, 8),
    "numline": ({"kind": "number_line", "min": 0, "max": 10, "points": [{"value": 2}, {"value": 9}]}, {"dist": 7, "mid": 5.5}, 6),
    "lines": ({"kind": "coordinate_lines", "lines": [{"m": 1, "b": 0}, {"m": -2, "b": 6}]}, {"x_int2": 3, "inter_x": 2}, 5),
    "sector": ({"kind": "circle_sector", "radius": 6, "central_angle": 90}, {"diameter": 12}, 13),
}


@pytest.mark.parametrize("name", FIGS)
def test_derived_passes_and_wrong_fails(name):
    spec, good, bad = FIGS[name]
    check_facts(good, spec)
    with pytest.raises(ValueError, match="not supported"):
        check_facts({"x": bad}, spec)


def test_non_derivable_stays_unsupported():
    with pytest.raises(ValueError):
        check_facts({"estimate": 6.3}, FIGS["scatter"][0])


def _false_pass(spec):
    passed = 0
    for n in range(1, 21):
        try:
            check_facts({"v": n}, spec)
            passed += 1
        except ValueError:
            pass
    return passed / 20


def test_pool_stays_tight():
    fg = {"kind": "function_graph", "curves": [{"type": "linear", "m": 2, "b": -3}],
          "points": [{"x": 1, "y": 3}, {"x": 2, "y": 7}, {"x": 4, "y": 10}, {"x": 5, "y": 2}, {"x": 7, "y": 8}, {"x": 9, "y": 6}]}
    bar = {"kind": "bar_chart", "categories": list("abcdef"), "values": [12, 7, 19, 4, 15, 9]}
    for spec in (fg, bar):
        frac = _false_pass(spec)
        print(frac)
        assert frac <= 0.6, frac  # old all-pairs sums/diffs let ~all of 1..20 through
