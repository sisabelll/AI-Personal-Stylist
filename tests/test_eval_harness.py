import json

RUBRIC_IDS = ["cohesion", "occasion_fit", "aesthetic_fidelity", "color_harmony", "proportion", "point_of_view"]


def _load(path):
    with open(path) as f:
        return json.load(f)


def test_rubric_has_six_criteria_with_pass_tests():
    rubric = _load("data/eval_rubric.json")
    assert [c["id"] for c in rubric] == RUBRIC_IDS
    assert all(c["pass_test"].strip() for c in rubric)


def test_golden_cases_cover_the_spread():
    cases = _load("data/golden_test_cases.json")
    listed = set(_load("data/style_rules.json")["aesthetic_style_summary"])
    assert len(cases) == 30
    assert len({c["name"] for c in cases}) == 30
    aesthetics = {c["tags"]["aesthetic"] for c in cases}
    assert len(aesthetics) >= 8 and len(aesthetics - listed) >= 2
    assert len({c["tags"]["occasion"] for c in cases}) >= 4
    assert {c["profile"]["body_style_essence"] for c in cases} == {"straight", "wave", "natural"}
    assert len({c["profile"]["color_season"] for c in cases}) >= 3
