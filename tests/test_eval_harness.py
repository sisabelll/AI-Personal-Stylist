import json

from tests.run_evals import _load

RUBRIC_IDS = ["cohesion", "occasion_fit", "aesthetic_fidelity", "color_harmony", "proportion", "point_of_view"]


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
        self.researcher = None

    def start_new_session(self, request_context, user_query, use_cache=None):
        assert use_cache is False
        assert self.researcher.get_profile("Phoebe Philo") == {}  # no web search, no knowledge_base.json writes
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


# ---- Task 2b: frozen snapshot ----
import pytest  # noqa: E402

from tests.run_evals import SnapshotStorage  # noqa: E402

SNAP = {
    "meta": {"created": "2026-12-07", "user_id": "u1"},
    "tables": {
        "trend_cards": [
            {"season": "2026", "wear_scope": "womenswear", "updated_at": "2026-12-01", "trend_name": "old"},
            {"season": "2026", "wear_scope": "unisex", "updated_at": "2026-12-05", "trend_name": "new"},
            {"season": "2026", "wear_scope": "menswear", "updated_at": "2026-12-06", "trend_name": "mens"},
        ],
        "inspiration_knowledge": [
            {"user_id": "u1", "similar_icons": [{"name": "Phoebe Philo"}], "motifs": [{"phrase": "sculptural knit"}], "seed_brands": ["The Row"]},
        ],
    },
}


def test_snapshot_storage_filters_orders_and_limits():
    db = SnapshotStorage(SNAP).supabase
    rows = (db.table("trend_cards").select("*").eq("season", "2027")
            .in_("wear_scope", ["womenswear", "unisex"]).order("updated_at", desc=True).limit(1).execute().data)
    # season is ignored on purpose: the snapshot is frozen at one season, and the app keys season by calendar year
    assert [r["trend_name"] for r in rows] == ["new"]
    one = db.table("inspiration_knowledge").select("*").eq("user_id", "u1").maybe_single().execute().data
    assert one["seed_brands"] == ["The Row"]
    assert db.table("inspiration_knowledge").select("*").eq("user_id", "nobody").maybe_single().execute().data is None


def test_snapshot_storage_is_read_only_and_has_no_memory():
    s = SnapshotStorage(SNAP)
    assert s.fetch_accepted_revisions(user_id="u1", tags=[], limit=5) == []
    assert s.fetch_liked_outfits(user_id="u1", limit=5) == []
    assert s.fetch_low_rated_lessons(user_id="u1", limit=3) == []
    with pytest.raises(RuntimeError):
        s.insert_styling_revision({})
    with pytest.raises(RuntimeError):
        s.supabase.table("trend_cards").upsert({})


def test_manager_reads_inspiration_from_snapshot():
    from workflow.manager import ConversationManager
    m = ConversationManager(None, {"id": "u1", "preferences": {}}, {}, storage=SnapshotStorage(SNAP), dev_mode=False)
    ctx = m._get_inspiration_context()
    assert ctx["similar_icons"] == ["Phoebe Philo"] and ctx["seed_brands"] == ["The Row"]


# ---- Task 3: judge ----
from tests.run_evals import PairVerdict, case_outcome, compare_runs, render_outfit  # noqa: E402


@pytest.mark.parametrize("w1,w2,expected", [
    ("A", "B", "win"), ("B", "A", "loss"), ("A", "A", "tie"), ("tie", "B", "tie"),
])
def test_case_outcome_requires_agreement_across_orders(w1, w2, expected):
    assert case_outcome(PairVerdict(winner=w1, reason=""), PairVerdict(winner=w2, reason="")) == expected


def _rec(tag):
    return {"recommendation": {"outfit_options": [{"name": tag, "items": [{"category": "top", "item_name": tag, "reason": "SECRET"}]}],
                               "styling_rationale": tag}}


def _run(tmp_path, label, results, samples=1):
    p = tmp_path / f"{label}.json"
    p.write_text(json.dumps({"meta": {"label": label, "samples": samples}, "results": results}))
    return p


def _always_candidate_wins(client, rubric, case, first, second):
    return PairVerdict(winner="A" if "cand" in render_outfit(first) else "B", reason="cand better")


def test_compare_runs_scores_errors_and_missing(tmp_path):
    err = {"error": "boom"}
    base = _run(tmp_path, "base", [{"case": "x", "samples": [_rec("base")]}, {"case": "y", "samples": [_rec("base")]},
                                   {"case": "z", "samples": [err]}, {"case": "q", "samples": [err]},
                                   {"case": "only_base", "samples": [_rec("base")]}])
    cand = _run(tmp_path, "cand", [{"case": "x", "samples": [_rec("cand")]}, {"case": "y", "samples": [err]},
                                   {"case": "z", "samples": [_rec("cand")]}, {"case": "q", "samples": [err]},
                                   {"case": "only_cand", "samples": [_rec("cand")]}])
    cases = {n: {"name": n, "request_context": {}, "user_query": ""} for n in "xyzq"}
    summary = compare_runs(base, cand, client=None, rubric=[], cases_by_name=cases, judge=_always_candidate_wins, out_dir=tmp_path)
    assert summary["wins"] == 2 and summary["losses"] == 1
    assert summary["skipped"] == ["q#0"]
    assert sorted(summary["missing"]) == ["only_base", "only_cand"]
    assert summary["n"] == 3 and summary["win_rate"] == pytest.approx(2 / 3)
    assert summary["lost"][0]["case"] == "y"
    assert list(tmp_path.glob("compare_base_vs_cand_*.json"))


def test_compare_runs_pairs_samples_and_survives_judge_errors(tmp_path):
    base = _run(tmp_path, "base", [{"case": "x", "samples": [_rec("base"), _rec("base")]}], samples=2)
    cand = _run(tmp_path, "cand", [{"case": "x", "samples": [_rec("cand"), _rec("cand2")]}], samples=2)
    calls = []

    def judge(client, rubric, case, first, second):
        calls.append(1)
        if "cand2" in render_outfit(first) + render_outfit(second):
            raise ValueError("bad json")
        return _always_candidate_wins(client, rubric, case, first, second)

    summary = compare_runs(base, cand, client=None, rubric=[], cases_by_name={"x": {"name": "x"}}, judge=judge, out_dir=tmp_path)
    assert summary["n"] == 1 and summary["wins"] == 1 and summary["ties"] == 0
    assert summary["judge_errors"] == ["x#1"]
    assert len(calls) == 4


def test_render_outfit_shows_only_the_clothes():
    rec = _rec("cand")["recommendation"]
    rec["styling_rationale"] = {"color_season_fit": "PITCH"}
    text = render_outfit(rec)
    assert "cand" in text and "SECRET" not in text and "PITCH" not in text


def test_compare_runs_reports_unpaired_samples_and_setup_mismatch(tmp_path):
    base = _run(tmp_path, "base", [{"case": "x", "samples": [_rec("base"), _rec("base")]}], samples=2)
    cand = tmp_path / "cand.json"
    cand.write_text(json.dumps({"meta": {"label": "cand", "samples": 1, "snapshot": "eval_context_1.json"},
                                "results": [{"case": "x", "samples": [_rec("cand")]}]}))
    summary = compare_runs(base, cand, client=None, rubric=[], cases_by_name={}, judge=_always_candidate_wins, out_dir=tmp_path)
    assert summary["n"] == 1
    assert summary["missing"] == ["x#1"]
    assert any("snapshot" in w for w in summary["warnings"])
    assert any("samples" in w for w in summary["warnings"])


def test_eval_runs_are_never_versioned():
    import subprocess
    out = subprocess.run(["git", "check-ignore", "test_results/20261213-000000_baseline.json"], capture_output=True, text=True)
    assert out.returncode == 0, "baseline run files can echo the inspiration graph; keep them out of the public repo"
