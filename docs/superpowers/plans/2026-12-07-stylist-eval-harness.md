# Stylist Eval Harness Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Run every golden case through the real stylist pipeline with no prompts, then have an LLM judge compare two runs side by side and print the candidate's win rate and the cases it lost, with reasons.

**Architecture:** One module, `tests/run_evals.py`, run as `python -m tests.run_evals`. It has three parts:
- **Generator:** builds a fresh `ConversationManager` per case (a fixed base profile plus a per-case override) and writes one timestamped run file to `test_results/`.
- **Judge:** asks the same pair question twice (A/B, then B/A) with the rubric in the prompt, and reduces each case to win, loss or tie.
- **CLI:** argparse over the generator and the judge.

**Tech Stack:** Python 3.9 (`.venv`), OpenAI structured outputs via `OpenAIClient.structured` (`services/client.py:71`), Pydantic, pytest.

**Spec:** `docs/memos/stylist-quality-first.md` (approved 2026-12-06)

## Global Constraints

- The baseline is due by 2026-12-13. The KILL/CONTINUE bar is ≥60% side-by-side wins against that baseline by 2027-01-10.
- 30 golden cases covering:
  - ≥8 aesthetics, including at least 2 not in `style_rules.json`'s `aesthetic_style_summary`
  - ≥4 occasion types
  - all 3 body essences: `straight`, `wave`, `natural`
  - ≥3 of the 4 color seasons: `Spring Warm`, `Summer Cool`, `Autumn Warm`, `Winter Cool`
- Rubric: 6 criteria, each with a one-sentence pass test: cohesion, occasion fit, aesthetic fidelity, color harmony within the user's season, proportion, and a clear point of view.
- No `input()` anywhere in the eval path. Results go to `test_results/<YYYYmmdd-HHMMSS>_<label>.json`.
- The judge model is pinned to `gpt-4o-2024-08-06` at temperature 0 and recorded in every verdict file. Changing it invalidates comparisons against the old baseline.
- Run it as `.venv/bin/python -m tests.run_evals` from the repo root. `python tests/run_evals.py` fails with `ModuleNotFoundError: services`. `.env` loads via `core/config.py:8` when `services.client` is imported.
- No new dependencies and no new package.

## Review Focus

1. **State bleed between cases.** `_smart_update` merges each case's context into `self.current_context`, so reusing one manager carries case 1's aesthetic into case 2. Pin: a new `ConversationManager` for every case (Task 2 test).
2. **Position bias.** LLM judges favor whichever outfit comes first. Pin: judge each case in both orders, and count an order-flip disagreement as a tie (Task 3 test).
3. **A case errors on one side.** An API timeout must neither crash the run nor silently drop the case. Pin: the run file records the error. In a comparison, the side that errored loses the case; a case that errored on both sides is skipped and listed (Tasks 2 and 3 tests).
4. **Mismatched runs.** Comparing runs built from different case lists gives meaningless numbers. Pin: compare only case names present in both runs, and print the names missing from either side (Task 3 test).
5. **Noise mistaken for progress.** The stylist samples at temperature 0.45/0.7 (`agents/stylist.py:409,720`), so the same code compared with itself won't score exactly 50%. Pin: Task 5 measures that noise floor before anyone trusts a win rate.

---

### Task 1: Rubric and 30 golden cases

**Files:**
- Create: `data/eval_rubric.json`
- Modify: `data/golden_test_cases.json` (15 → 30 cases)
- Test: `tests/test_eval_harness.py`

**Interfaces:**
- Produces:
  - `data/eval_rubric.json`: a list of 6 objects, each `{"id": str, "name": str, "pass_test": str}`.
  - Every golden case gains two keys: `"profile": {"body_style_essence": str, "color_season": str, "aesthetic_keywords": [str]}` and `"tags": {"aesthetic": str, "occasion": str}`.
  - The existing `name`, `request_context` and `user_query` keys stay unchanged.

- [ ] **Step 1: Write the failing tests**

```python
def test_rubric_has_six_criteria_with_pass_tests():
    rubric = json.load(open("data/eval_rubric.json"))
    assert [c["id"] for c in rubric] == ["cohesion", "occasion_fit", "aesthetic_fidelity", "color_harmony", "proportion", "point_of_view"]
    assert all(c["pass_test"].strip() for c in rubric)

def test_golden_cases_cover_the_spread():
    cases = json.load(open("data/golden_test_cases.json"))
    listed = set(json.load(open("data/style_rules.json"))["aesthetic_style_summary"])
    assert len(cases) == 30
    assert len({c["name"] for c in cases}) == 30
    aesthetics = {c["tags"]["aesthetic"] for c in cases}
    assert len(aesthetics) >= 8 and len(aesthetics - listed) >= 2
    assert len({c["tags"]["occasion"] for c in cases}) >= 4
    assert {c["profile"]["body_style_essence"] for c in cases} == {"straight", "wave", "natural"}
    assert len({c["profile"]["color_season"] for c in cases}) >= 3
```

- [ ] **Step 2: Run them and confirm they fail**

Run: `.venv/bin/python -m pytest tests/test_eval_harness.py -v`
Expected: FAIL, with a `FileNotFoundError` for the rubric and `len(cases) == 15`.

- [ ] **Step 3: Write the rubric and the 15 new cases, and add `profile` and `tags` to the existing 15**

- Write each pass test as a check a non-expert can apply, e.g. proportion: "The outfit sets up one clear proportion (fitted vs. volume, or a defined waist) suited to the body essence, not two competing ones."
- Tag each occasion from a fixed set: `social_evening`, `work`, `daytime_casual`, `travel`, `formal`, `weather_driven`.
- Include unlisted aesthetics `dark academia` and `gorpcore` (gorpcore was the earlier Athleisure regression).
- Have several new cases name the aesthetic explicitly in `user_query`, so `requested_aesthetic` is exercised.

- [ ] **Step 4: Run them and confirm they pass:** `.venv/bin/python -m pytest tests/test_eval_harness.py -v` → PASS

- [ ] **Step 5: Commit:** `git add data/eval_rubric.json data/golden_test_cases.json tests/test_eval_harness.py && git commit -m "evals: rubric and 30 golden cases"`

---

### Task 2: Unattended generator

**Files:**
- Rewrite: `tests/run_evals.py` (generator section)
- Test: `tests/test_eval_harness.py`

**Interfaces:**
- Consumes:
  - The golden case shape from Task 1.
  - `ConversationManager(client, user_profile, style_rules, storage=None, dev_mode=False)` (`workflow/manager.py:32`).
  - `start_new_session(request_context, user_query, use_cache=False)` (`workflow/manager.py:138`).
- Produces:
  - `BASE_PROFILE: dict` = `{"id": "eval", "wear_preference": "Unisex", "preferences": {}}`
  - `build_profile(case: dict) -> dict`: a deep copy of `BASE_PROFILE` with `case["profile"]` merged in. `aesthetic_keywords` goes under `preferences`.
  - `generate_run(cases: list[dict], label: str, client, style_rules: dict, samples: int = 2, out_dir: Path = Path("test_results"), manager_cls=ConversationManager) -> Path` (D2: two samples per case)
  - Run file format: `{"meta": {"label", "created", "git_sha", "n_cases", "samples"}, "results": [{"case": name, "samples": [...]}]}`. Each sample is either `{"recommendation": dict}` or `{"error": str}`.

- [ ] **Step 1: Write the failing tests.** Use a fake manager class that records constructor calls and returns a canned dict, or raises for one named case:

```python
def test_generate_run_uses_fresh_manager_per_sample_and_records_errors(tmp_path):
    path = generate_run(three_cases, "t", client=None, style_rules={}, samples=2, out_dir=tmp_path, manager_cls=FakeManager)
    run = json.load(open(path))
    assert FakeManager.instances == 6
    assert [r["case"] for r in run["results"]] == ["a", "b", "boom"]
    assert all(len(r["samples"]) == 2 for r in run["results"])
    assert "error" in run["results"][2]["samples"][0] and "recommendation" in run["results"][0]["samples"][1]
    assert run["meta"]["label"] == "t" and run["meta"]["n_cases"] == 3 and run["meta"]["samples"] == 2
    assert path.name.endswith("_t.json")

def test_build_profile_does_not_mutate_base():
    p = build_profile({"profile": {"body_style_essence": "wave", "color_season": "Summer Cool", "aesthetic_keywords": ["Boho"]}})
    assert p["preferences"]["aesthetic_keywords"] == ["Boho"]
    assert "aesthetic_keywords" not in BASE_PROFILE["preferences"]
```

- [ ] **Step 2: Run them and confirm they fail** (`ImportError: cannot import name 'generate_run'`)

- [ ] **Step 3: Implement the generator in `tests/run_evals.py`**

- After constructing each manager, set `manager.catalog = _NoCatalog()`, where `_NoCatalog.search_products_parallel` returns `{}`. Product search then makes no network calls, and no module-level patching is needed. The `CatalogClient()` constructor has no side effects (`services/catalog.py:231`).
- Pass `use_cache=False` explicitly.
- Wrap each case in `try/except Exception` and print one progress line per case.
- Get `git_sha` from `subprocess.run(["git", "rev-parse", "--short", "HEAD"])`, falling back to `"unknown"`.

- [ ] **Step 4: Run them and confirm they pass**

- [ ] **Step 5: Commit:** `git commit -m "evals: unattended generator, one fresh manager per case"`

---

### Task 2b: Frozen trend + inspiration snapshot (D3)

**Files:**
- Modify: `tests/run_evals.py` (snapshot section), `.gitignore`
- Test: `tests/test_eval_harness.py`

**Interfaces:**
- Produces:
  - `take_snapshot(storage, user_id: str, out_path: Path) -> Path`: reads every `trend_cards` row and the user's `inspiration_knowledge` row, then writes `{"meta": {"created", "user_id"}, "tables": {"trend_cards": [...], "inspiration_knowledge": [...]}}`.
  - `class SnapshotStorage`: a read-only stand-in passed as `storage=` to `ConversationManager`.
    - Its query-builder chain (`table().select().eq().in_().order().limit().execute()`) serves the snapshot rows to `TrendsRetriever` and `InspirationStore` unchanged.
    - `fetch_accepted_revisions`, `fetch_liked_outfits` and `fetch_low_rated_lessons` return `[]`, so past-outfit memory stays off.
    - `insert_styling_revision` and any upsert, update or delete raise `RuntimeError("eval is read-only")`, which the manager already catches (`workflow/manager.py:601`).
  - `generate_run(..., snapshot_path: Optional[Path] = None)`: when set, every manager gets `SnapshotStorage`, and `BASE_PROFILE["id"]` becomes the snapshot's `user_id`.
  - CLI: `--snapshot <user_id>` takes the snapshot; `--generate <label> --data <snapshot.json>` uses it. The run file's `meta.snapshot` records the snapshot's file name.
- Snapshot files are gitignored (`test_results/eval_context_*.json`): the repo is public and the inspiration graph is personal.

- [ ] **Step 1: Write the failing tests**
  - `SnapshotStorage` filters `trend_cards` by `season` and `wear_scope`, orders by `updated_at` descending, and honors `limit`.
  - Any write raises.
  - A manager built with it returns non-empty `_get_inspiration_context()` for the snapshot user.
- [ ] **Step 2: Run them and confirm they fail**
- [ ] **Step 3: Implement**
- [ ] **Step 4: Run them and confirm they pass**
- [ ] **Step 5: Commit:** `git commit -m "evals: frozen read-only trend + inspiration snapshot"`

---

### Task 3: Side-by-side judge and comparison

**Files:**
- Modify: `tests/run_evals.py` (judge section)
- Test: `tests/test_eval_harness.py`

**Interfaces:**
- Consumes: the run file shape (Task 2); the rubric (Task 1); `OpenAIClient.structured(*, model, system, user, response_model, temperature)` (`services/client.py:71`).
- Produces:
  - `JUDGE_MODEL = "gpt-4o-2024-08-06"`
  - `class PairVerdict(BaseModel): winner: Literal["A", "B", "tie"]; reason: str`
  - `judge_pair(client, rubric: list[dict], case: dict, first: dict, second: dict) -> PairVerdict`
  - `case_outcome(v1: PairVerdict, v2: PairVerdict) -> Literal["win", "loss", "tie"]`: the candidate's result. `v1` has the candidate as A; `v2` has it as B.
  - `compare_runs(baseline_path: Path, candidate_path: Path, client, rubric: list[dict], cases_by_name: dict, judge=judge_pair, out_dir: Path = Path("test_results")) -> dict`
    - Pairs baseline sample i with candidate sample i, for each case present in both runs. Each pair is one comparison (D2: 30 cases × 2 = 60).
    - Returns `{"n", "wins", "losses", "ties", "win_rate", "lost": [{"case", "sample", "reason"}], "skipped": [str], "missing": [str]}`. `n` counts comparisons; `skipped` lists `"<case>#<i>"`.
    - Writes `<out_dir>/compare_<base-label>_vs_<cand-label>_<ts>.json` with every verdict.
  - `win_rate = (wins + 0.5 * ties) / n`

- [ ] **Step 1: Write the failing tests** with a fake `judge` callable (no API):

```python
@pytest.mark.parametrize("w1,w2,expected", [
    ("A", "B", "win"), ("B", "A", "loss"), ("A", "A", "tie"), ("tie", "B", "tie"),
])
def test_case_outcome_requires_agreement_across_orders(w1, w2, expected):
    assert case_outcome(PairVerdict(winner=w1, reason=""), PairVerdict(winner=w2, reason="")) == expected

def test_compare_runs_scores_errors_and_missing(tmp_path):
    # one sample per side, written with the run-file helper:
    # baseline: x ok, y ok, z error, q error, only_base ok ; candidate: x ok, y error, z ok, q error, only_cand ok
    summary = compare_runs(base, cand, client=None, rubric=[], cases_by_name=cases, judge=always_candidate_wins, out_dir=tmp_path)
    assert summary["wins"] == 2 and summary["losses"] == 1        # x judged; z wins by baseline error; y loses by candidate error
    assert summary["skipped"] == ["q#0"]
    assert sorted(summary["missing"]) == ["only_base", "only_cand"]
    assert summary["n"] == 3 and summary["win_rate"] == pytest.approx(2/3)
    assert summary["lost"][0]["case"] == "y"

def test_compare_runs_pairs_samples_and_survives_judge_errors(tmp_path):
    # case x with 2 samples each side; the judge raises on the second sample
    summary = compare_runs(base2, cand2, client=None, rubric=[], cases_by_name=cases, judge=wins_then_raises, out_dir=tmp_path)
    assert summary["n"] == 2 and summary["wins"] == 1 and summary["ties"] == 1
```

- [ ] **Step 2: Run them and confirm they fail**

- [ ] **Step 3: Implement the judge in `tests/run_evals.py`**

- The judge prompt contains the case's `request_context`, `user_query` and `profile`, the rubric criteria with their pass tests, and the two outfits rendered as plain text: option name, each item's category and `item_name`, then `styling_rationale`.
- Leave out per-item `reason` fields and IDs, so the judge scores the clothes, not the prose.
- If `judge_pair` raises (a parse or API failure), count that order as `winner="tie"` with the reason `"judge error: <msg>"`; never crash the comparison.
- Tell the judge to decide by the rubric, use "tie" only when the outfits are genuinely equivalent, and give a one-line reason naming the deciding criterion.
- Use temperature 0.
- For a lost case, report the reason from the order where the baseline was A.

- [ ] **Step 4: Run them and confirm they pass**

- [ ] **Step 5: Commit:** `git commit -m "evals: two-order pairwise judge and run comparison"`

---

### Task 4: CLI, and remove the broken scripts

**Files:**
- Modify: `tests/run_evals.py` (the `main()` / argparse section)
- Delete: `tests/eval.py`, plus the stale December 2025 output `test_results/results.json` and `test_results/results2.json` (git history keeps them)

**Interfaces:**
- Consumes: `generate_run` (Task 2), `compare_runs` (Task 3).
- Produces two commands:
  - `python -m tests.run_evals --generate <label> [--limit N]`
  - `python -m tests.run_evals --compare <baseline.json> <candidate.json>`

- [ ] **Step 1: Write `main()`**

- Use an argparse mutually exclusive group.
- If `Config.OPENAI_API_KEY` is empty, exit with a clear message.
- Print a summary like this:

```
win rate 63.3%  (17 W / 9 L / 4 T of 30)   judge=gpt-4o-2024-08-06
LOST:
  Gallery Opening — B: aesthetic fidelity; A reads generic polished, not avant-garde
SKIPPED (both errored): ...
MISSING from one run: ...
```

- [ ] **Step 2: Smoke-test against the real API on 2 cases**

Run: `.venv/bin/python -m tests.run_evals --generate smoke --limit 2`
Expected: `test_results/<ts>_smoke.json` contains 2 `recommendation` entries, and nothing prompts for input.
Then run `--compare` with that file against itself. Expected: 2 ties or a mix; the point is that it doesn't crash. Delete the smoke files afterward.

- [ ] **Step 3: Run the full offline suite:** `.venv/bin/python -m pytest tests/ -q` → all pass (138 passed / 10 skipped before this plan)

- [ ] **Step 4: Commit:** `git commit -m "evals: unattended CLI; remove broken eval.py and stale results"`

---

### Task 5: Baseline, noise floor, spot-check

**Files:**
- Create:
  - `test_results/<ts>_baseline.json`
  - `test_results/<ts>_baseline-rerun.json`
  - the compare output
  - `docs/memos/eval-baseline-2026-12.md`
- Modify: `.gitignore`

- [ ] **Step 1: Generate the baseline and a second run of the same code**

Run `.venv/bin/python -m tests.run_evals --snapshot <your user id>` once, then `--generate baseline --data <snapshot>` and `--generate baseline-rerun --data <snapshot>`.
Expected: 30 cases × 2 samples each. Note any errors.

- [ ] **Step 2: Compare baseline-rerun against baseline.** That win rate is the noise floor. With 60 comparisons, a fair judge lands between 37% and 63% about 95% of the time. If the result falls outside that range, the judge or the generation is too noisy for a 60% bar. Record that in the memo and raise it before relying on the baseline.

- [ ] **Step 3: Spot-check.** The founder reads 10 verdicts from the noise-floor compare file and marks each agree or disagree. The memo records each disagreement against the rubric criterion it involves.

- [ ] **Step 4: Version only the baselines.** Add `test_results/*` and `!test_results/*_baseline.json` to `.gitignore`, then commit the baseline run and the memo.

---

## Scope record (plan-eng-review)

feature answers: none asked (no cuts proposed); structure: A (Smaller arrangement, D1, 2026-12-07); accepted scope: Tasks 1–5 with generator, judge and CLI in `tests/run_evals.py`, run via `python -m tests.run_evals`; corrections applied without behavior change: dropped the separate dotenv load, catalog stubbed per instance instead of by module patch; pending remedies: R1 (sample size / noise).
Scope Challenge result: scope accepted as-is (a smaller arrangement that preserves scope).

## Review: Architecture (Section 1)

- **Two shapes considered.**
  - (a) Pairwise judge, chosen: per case, "A or B?" asked in both orders.
  - (b) Pointwise judge: each outfit scored 1–10 per criterion, and runs compared by their mean scores.
  - Pick: (a). The memo specifies side-by-side, and pairwise judgments are more sensitive to small quality differences than absolute scores, which drift. Cost: a new candidate must be judged against the baseline; you can't just reuse stored scores.
- **Red flags:** none blocking.
  - The rubric ids appear in both `data/eval_rubric.json` and the Task 1 test. That's deliberate: the test is the check.
- **Production failure per path:**
  - An OpenAI 429 or timeout mid-run is recorded as that case's error, after the client's own retry/backoff (`services/client.py:10`).
  - A judge parse failure in `structured()` raises, and `compare_runs` must count it as a tie with the reason "judge error". **Added to Task 3 Step 3.**
- **Security:** a local CLI, with the key from env and no user data. Same-family bias (gpt-4o judging gpt-4o output) hits both sides of a pair equally, so it's acceptable for relative comparison. [INFORMATIONAL, 6/10]

## Review: Code quality (Section 2)

- [INFORMATIONAL] (8/10) `workflow/manager.py:51`: `self.catalog = CatalogClient()`. The per-instance stub replaces the module monkeypatch the plan first proposed. Applied.
- [INFORMATIONAL] (7/10) `tests/run_evals.py:4`: `from services.storage import DataLoader` doesn't exist. The full rewrite in Tasks 2–4 removes it; nothing else imports it (`tests/eval.py` is deleted in Task 4).
- No shared-code extraction: `judge_pair` and `generate_run` each have one caller.

## Decision ledger

### R1: Sample size vs. the 60% kill bar
Finding: 4, INFORMATIONAL, confidence 7/10, docs/memos/stylist-quality-first.md (KILL/CONTINUE), Test review
Plan baseline: 30 cases × 1 generation per side = 30 comparisons; 60% bar (original proposal, memo approved 2026-12-06)
Runtime evidence: computed exactly, the chance a coin-flip judge reaches ≥60% is 18.1% at n=30, 10.1% at n=50, and 7.8% at n=60 (binomial, p=0.5)
Comparison grid:
| Choice | Current | A | B | C |
|---|---|---|---|---|
| Comparisons per run | 30 | 60 (30 cases × 2 generations per side) | 30 | 50 (50 cases) |
| Golden cases | 30 (approved) | 30 | 30 | 50 |
| False-pass chance at 60% | 18.1% | 7.8% | 18.1% | 10.1% |
| Generation cost per run [estimated] | ~$2 | ~$4 | ~$2 | ~$3.3 |
| Extra authoring | none | none | none | 20 more cases |
Question D2: see the AskUserQuestion payload of the same id (sent verbatim)
Header: Sample size
Options:
A) Two samples per case
B) Keep 30 as-is
C) Grow to 50 cases
State: approved
Actual answer: A) Two samples per case (D2, 2026-12-07)
Accepted scope: `generate_run(samples=2)`, a fresh manager per sample, compare pairs sample i with sample i (60 comparisons), noise-floor band updated to 37–63% for n=60; Tasks 2, 3 and 5 amended
History: none

### R2: Trend + inspiration data in the eval
Finding: storage=None skips trends (`workflow/manager.py:333`), the inspiration graph (`:376`) and past-outfit memory (`:786`); a live storage connection would also write eval outfits (`:601`). Raised by the founder, 2026-12-07.
State: approved
Actual answer: A) Frozen copy (D3, 2026-12-07)
Accepted scope: Task 2b; no DB writes; memory off; snapshot kept local
History: none

## Review: Tests (Section 3)

```
CODE PATHS (proposed, tests/run_evals.py)               USER FLOWS
[+] build_profile()                                      [+] Founder runs baseline
  └── [★★ PLANNED] merge, base not mutated — T2            ├── [★★ PLANNED] --generate, no input() — T4 smoke
[+] generate_run()                                         └── [GAP→accepted] 30×2 real run — T5 (manual, live API)
  ├── [★★★ PLANNED] fresh manager per sample — T2        [+] Founder compares candidate
  ├── [★★★ PLANNED] case raises → error recorded — T2      ├── [★★★ PLANNED] win/loss/tie/skip/missing — T3
  └── catalog stub → no network (exercised by T4 smoke)     └── [★ PLANNED] printed summary — T4 smoke (eyeball)
[+] judge_pair()  [→EVAL] live judge; validated by T5 noise floor + 10-verdict spot-check
[+] case_outcome() [★★★ PLANNED] 4-row table — T3
[+] compare_runs()
  ├── [★★★ PLANNED] error on one side / both / missing — T3
  └── [★★★ PLANNED] sample pairing + judge raises → tie — T3
[+] data files: [★★ PLANNED] rubric ids, 30-case spread — T1

COVERAGE (planned): 9/10 paths with ★★+ tests | the remaining path is the live judge's quality, which the eval itself covers
```

- Regression risk: none. No production code path changes, and `tests/run_evals.py` / `tests/eval.py` have no callers (they're already broken).
- Tests retired: `tests/eval.py` (calls the nonexistent `manager._generate_recommendation`).
- Test plan artifact: written to `~/.gstack/projects/sisabelll-AI-Personal-Stylist/` (see the report below).

## Review: Performance (Section 4)

- [INFORMATIONAL] (6/10) Sequential generation: 60 sessions × ~4 LLM calls [estimated] ≈ 40–60 min per run. Judging: 60 comparisons × 2 orders = 120 calls, ≈ 5 min. That's fine for runs every week or two, so no parallelism (each sample already has its own manager, which would make a later `ThreadPoolExecutor` safe).
- Cost [estimated, re-measure on the first run]: ~$4 per generate run and ~$1 per compare at gpt-4o rates. Task 5 needs 2 generates + 1 compare, about $9.
- No DB access. Run files are about 60 recommendations ≈ <1 MB.

## Outside voice

Skipped this session, to keep the founder's time on two decisions. If you want a second opinion before building, run `/codex` on this file.

## GSTACK REVIEW REPORT

| Item | Result |
|---|---|
| Target | docs/superpowers/plans/2026-12-07-stylist-eval-harness.md |
| Scope Challenge | scope accepted as-is; structure A (smaller arrangement, D1) |
| Architecture | 0 critical; judge-error path added to Task 3 |
| Code quality | 0 critical; per-instance catalog stub applied |
| Tests | 1 decision (D2 → two samples per case); 9/10 planned paths ★★+ |
| Performance | 0 issues; ~$9 for the Task 5 baseline [estimated] |
| Critical findings | 1: `python tests/run_evals.py` import failure (probed); fixed by `python -m tests.run_evals` |
| Unresolved | none |
| Outside voice | skipped |
| Verdict | **READY TO IMPLEMENT** |

REALITY: premise-table pass (unverified=0; import failure probed, temperatures at agents/stylist.py:409,720, catalog ctor at services/catalog.py:231)
REALITY: already-done pass (no origin/main commits since 2026-12-06 on these paths)
REALITY: surface-check finding (the memo's `python tests/run_evals.py` fails; replaced with `python -m tests.run_evals`)
REALITY: binding-decisions pass (memo 2026-12-06 + D1 + D2 respected; no branch decisions logged)
REALITY: numbers pass (binomial tails computed: 18.1/10.1/7.8%; costs tagged [estimated])
REALITY: deferred-asks pass (no linked issue; memo's "flagged for later" items stay out of scope)
REALITY: pr-count pass (one PR, no ship-policy file)
