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


# ---- Task 2: generator ----
from tests.run_evals import BASE_PROFILE, build_profile, generate_run  # noqa: E402


def _case(name):
    return {"name": name, "request_context": {"occasion": name}, "user_query": "q",
            "profile": {"body_style_essence": "wave", "color_season": "Summer Cool", "aesthetic_keywords": ["Boho"]}}


class FakeManager:
    instances = 0

    def __init__(self, client, user_profile, style_rules, storage=None, dev_mode=False):
        FakeManager.instances += 1
        self.profile = user_profile

    def start_new_session(self, request_context, user_query, use_cache=None):
        assert use_cache is False
        if request_context["occasion"] == "boom":
            raise RuntimeError("api down")
        return {"outfit_options": [], "styling_rationale": request_context["occasion"]}


def test_generate_run_uses_fresh_manager_per_sample_and_records_errors(tmp_path):
    FakeManager.instances = 0
    cases = [_case("a"), _case("b"), _case("boom")]
    path = generate_run(cases, "t", client=None, style_rules={}, samples=2, out_dir=tmp_path, manager_cls=FakeManager)
    run = json.load(open(path))
    assert FakeManager.instances == 6
    assert [r["case"] for r in run["results"]] == ["a", "b", "boom"]
    assert all(len(r["samples"]) == 2 for r in run["results"])
    assert "error" in run["results"][2]["samples"][0] and "recommendation" in run["results"][0]["samples"][1]
    assert run["meta"]["label"] == "t" and run["meta"]["n_cases"] == 3 and run["meta"]["samples"] == 2
    assert path.name.endswith("_t.json")


def test_build_profile_does_not_mutate_base():
    p = build_profile(_case("x"))
    assert p["preferences"]["aesthetic_keywords"] == ["Boho"]
    assert p["body_style_essence"] == "wave" and p["color_season"] == "Summer Cool"
    assert "aesthetic_keywords" not in BASE_PROFILE["preferences"]
