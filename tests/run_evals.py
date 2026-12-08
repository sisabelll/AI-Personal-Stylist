"""Unattended stylist eval: generate runs, then judge two runs side by side.

    python -m tests.run_evals --generate <label> [--limit N] [--data <snapshot.json>]
    python -m tests.run_evals --compare <baseline.json> <candidate.json>

Plan: docs/superpowers/plans/2026-12-07-stylist-eval-harness.md
"""
import copy
import json
import subprocess
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from workflow.manager import ConversationManager

OUT_DIR = Path("test_results")
BASE_PROFILE = {"id": "eval", "wear_preference": "Unisex", "preferences": {}}


def _load(path):
    return json.loads(Path(path).read_text())


def _git_sha() -> str:
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=True)
        return out.stdout.strip()
    except Exception:
        return "unknown"


def _stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


# ---------------------------------------------------------------- snapshot

class _ReadOnlyQuery:
    """The slice of the supabase query builder that TrendsRetriever and InspirationStore use."""

    def __init__(self, rows):
        self._rows = list(rows)
        self._single = False

    def select(self, *_args, **_kw):
        return self

    def eq(self, col, val):
        if col != "season":  # frozen snapshot: the app keys season by calendar year
            self._rows = [r for r in self._rows if r.get(col) == val]
        return self

    def in_(self, col, vals):
        self._rows = [r for r in self._rows if r.get(col) in vals]
        return self

    def order(self, col, desc=False):
        self._rows.sort(key=lambda r: str(r.get(col) or ""), reverse=desc)
        return self

    def limit(self, n):
        self._rows = self._rows[:n]
        return self

    def maybe_single(self):
        self._single = True
        return self

    def execute(self):
        data = (self._rows[0] if self._rows else None) if self._single else self._rows
        return type("Resp", (), {"data": data})()

    def __getattr__(self, name):  # insert / upsert / update / delete / anything else
        raise RuntimeError(f"eval is read-only (tried .{name})")


class _ReadOnlyDB:
    def __init__(self, tables):
        self._tables = tables

    def table(self, name):
        return _ReadOnlyQuery(self._tables.get(name, []))


class SnapshotStorage:
    """Read-only stand-in for StorageService: frozen trends + inspiration, no memory, no writes."""

    db_admin = None  # InspirationStore probes this with getattr()

    def __init__(self, snapshot: dict):
        self.supabase = _ReadOnlyDB(snapshot.get("tables", {}))

    # past-outfit memory stays off: it changes every time the app is used
    fetch_accepted_revisions = fetch_liked_outfits = fetch_low_rated_lessons = staticmethod(lambda *a, **k: [])

    def insert_styling_revision(self, row):
        raise RuntimeError("eval is read-only")


def take_snapshot(storage, user_id: str, out_path: Path) -> Path:
    db = storage.supabase
    tables = {
        "trend_cards": db.table("trend_cards").select("*").execute().data or [],
        "inspiration_knowledge": db.table("inspiration_knowledge").select("*").eq("user_id", user_id).execute().data or [],
    }
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w") as f:
        json.dump({"meta": {"created": datetime.now().isoformat(timespec="seconds"), "user_id": user_id},
                   "tables": tables}, f, indent=2, ensure_ascii=False, default=str)
    return out_path


# ---------------------------------------------------------------- generator

class _NoCatalog:
    """Product image search is irrelevant to outfit quality; skip the network."""

    def search_products_parallel(self, items):
        return {}


class _NoResearch:
    """The style-icon researcher web-searches and writes data/knowledge_base.json; keep runs hermetic."""

    def get_profile(self, name):
        return {}


def build_profile(case: dict) -> dict:
    profile = copy.deepcopy(BASE_PROFILE)
    overrides = dict(case.get("profile") or {})
    keywords = overrides.pop("aesthetic_keywords", None)
    profile.update(overrides)
    if keywords:
        profile["preferences"]["aesthetic_keywords"] = keywords
    return profile


def generate_run(cases, label, client, style_rules, samples=2, out_dir=OUT_DIR,
                 manager_cls=ConversationManager, storage=None, user_id=None, meta_extra=None) -> Path:
    results = []
    for case in cases:
        profile = build_profile(case)
        if user_id:
            profile["id"] = user_id
        case_samples = []
        for i in range(samples):
            # A fresh manager per sample: _smart_update merges context across sessions.
            manager = manager_cls(client, profile, style_rules, storage=storage, dev_mode=False)
            manager.catalog = _NoCatalog()
            manager.researcher = _NoResearch()
            try:
                rec = manager.start_new_session(case["request_context"], case.get("user_query", ""), use_cache=False)
                case_samples.append({"recommendation": rec})
                status = "ok"
            except Exception as e:
                case_samples.append({"error": f"{type(e).__name__}: {e}"})
                status = f"ERROR {type(e).__name__}"
            print(f"[{label}] {case['name']} #{i}: {status}", flush=True)
        results.append({"case": case["name"], "samples": case_samples})

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    meta = {"label": label, "created": datetime.now().isoformat(timespec="seconds"),
            "git_sha": _git_sha(), "n_cases": len(cases), "samples": samples, **(meta_extra or {})}
    path = out_dir / f"{_stamp()}_{label}.json"
    with open(path, "w") as f:
        json.dump({"meta": meta, "results": results}, f, indent=2, ensure_ascii=False, default=str)
    return path


# ---------------------------------------------------------------- judge

JUDGE_MODEL = "gpt-5.4-mini-2026-03-17"  # a different model than the stylist; keep fixed across every comparison

JUDGE_SYSTEM = """You are a senior fashion editor judging two outfit recommendations for the same request.
Decide using the rubric below, applying each criterion's pass test. When criteria conflict, weigh them in
the order listed. You see only the garments, so judge them as a stylist would picture them on this person.
Answer "tie" only if the two outfits are genuinely equivalent.
Give a one-line reason that names the deciding criterion.

RUBRIC:
{rubric}"""


class PairVerdict(BaseModel):
    winner: Literal["A", "B", "tie"]
    reason: str


def render_outfit(rec: dict) -> str:
    """Plain-text outfit for the judge: the clothes only. The stylist's rationale and per-item reasons
    argue the rubric criteria directly, so showing them would reward persuasion over the outfit."""
    lines = []
    for opt in (rec or {}).get("outfit_options") or []:
        lines.append(f"Look: {opt.get('name', '')}")
        for it in opt.get("items") or []:
            lines.append(f"- {it.get('category', '')}: {it.get('item_name', '')}")
    return "\n".join(lines)


def judge_pair(client, rubric, case, first, second) -> PairVerdict:
    rubric_text = "\n".join(f"{i}. {c['name']}: {c['pass_test']}" for i, c in enumerate(rubric, 1))
    user = (
        f"REQUEST CONTEXT: {json.dumps(case.get('request_context', {}), ensure_ascii=False)}\n"
        f"USER SAID: {case.get('user_query', '')}\n"
        f"USER PROFILE: {json.dumps(case.get('profile', {}), ensure_ascii=False)}\n\n"
        f"OUTFIT A:\n{render_outfit(first)}\n\nOUTFIT B:\n{render_outfit(second)}"
    )
    return client.structured(model=JUDGE_MODEL, system=JUDGE_SYSTEM.format(rubric=rubric_text),
                             user=user, response_model=PairVerdict, temperature=0)


def case_outcome(v1: PairVerdict, v2: PairVerdict) -> str:
    """v1 has the candidate as A, v2 has it as B. Only an order-consistent verdict counts."""
    if v1.winner == "A" and v2.winner == "B":
        return "win"
    if v1.winner == "B" and v2.winner == "A":
        return "loss"
    return "tie"


def _safe_judge(judge, client, rubric, case, first, second) -> PairVerdict:
    try:
        return judge(client, rubric, case, first, second)
    except Exception as e:
        return PairVerdict(winner="tie", reason=f"judge error: {type(e).__name__}: {e}")


def compare_runs(baseline_path, candidate_path, client, rubric, cases_by_name, judge=judge_pair, out_dir=OUT_DIR) -> dict:
    base, cand = _load(baseline_path), _load(candidate_path)
    base_by = {r["case"]: r["samples"] for r in base["results"]}
    cand_by = {r["case"]: r["samples"] for r in cand["results"]}
    missing = sorted(set(base_by) ^ set(cand_by))
    warnings = [f"{key} differs: baseline={base['meta'].get(key)!r} candidate={cand['meta'].get(key)!r}"
                for key in ("snapshot", "samples") if base["meta"].get(key) != cand["meta"].get(key)]

    lost, skipped, judge_errors, verdicts = [], [], [], []
    for name, b_samples in base_by.items():
        if name not in cand_by:
            continue
        case = cases_by_name.get(name, {"name": name})
        c_samples = cand_by[name]
        missing += [f"{name}#{i}" for i in range(min(len(b_samples), len(c_samples)), max(len(b_samples), len(c_samples)))]
        for i, (b, c) in enumerate(zip(b_samples, c_samples)):
            row = {"case": name, "sample": i}
            if "error" in b and "error" in c:
                skipped.append(f"{name}#{i}")
                continue
            if "error" in b:
                outcome, reason = "win", f"baseline errored: {b['error']}"
            elif "error" in c:
                outcome, reason = "loss", f"candidate errored: {c['error']}"
            else:
                v1 = _safe_judge(judge, client, rubric, case, c["recommendation"], b["recommendation"])
                v2 = _safe_judge(judge, client, rubric, case, b["recommendation"], c["recommendation"])
                row.update(candidate_first=v1.model_dump(), baseline_first=v2.model_dump())
                if v1.reason.startswith("judge error") or v2.reason.startswith("judge error"):
                    judge_errors.append(f"{name}#{i}")  # not a real tie: keep it out of the win rate
                    verdicts.append({**row, "outcome": "judge_error"})
                    continue
                outcome, reason = case_outcome(v1, v2), v2.reason
            row.update(outcome=outcome, reason=reason)
            verdicts.append(row)
            if outcome == "loss":
                lost.append({"case": name, "sample": i, "reason": reason})

    count = Counter(v["outcome"] for v in verdicts)
    wins, losses, ties = count["win"], count["loss"], count["tie"]
    n = wins + losses + ties
    summary = {"n": n, "wins": wins, "losses": losses, "ties": ties,
               "win_rate": (wins + 0.5 * ties) / n if n else 0.0,
               "lost": lost, "skipped": skipped, "missing": missing, "judge_errors": judge_errors,
               "warnings": warnings, "judge_model": JUDGE_MODEL}
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"compare_{base['meta']['label']}_vs_{cand['meta']['label']}_{_stamp()}.json"
    with open(out, "w") as f:
        json.dump({"baseline": str(baseline_path), "candidate": str(candidate_path),
                   "summary": summary, "verdicts": verdicts}, f, indent=2, ensure_ascii=False)
    return summary


# ---------------------------------------------------------------- CLI

def _print_summary(s: dict) -> None:
    print(f"\nwin rate {s['win_rate']:.1%}  ({s['wins']} W / {s['losses']} L / {s['ties']} T of {s['n']})"
          f"   judge={s['judge_model']}")
    if s["lost"]:
        print("LOST:")
        for x in s["lost"]:
            print(f"  {x['case']} #{x['sample']} — {x['reason']}")
    if s["skipped"]:
        print("SKIPPED (both errored):", ", ".join(s["skipped"]))
    if s["missing"]:
        print("MISSING from one run:", ", ".join(s["missing"]))
    if s["judge_errors"]:
        print(f"JUDGE ERRORS ({len(s['judge_errors'])}, excluded from the win rate):", ", ".join(s["judge_errors"]))
    for w in s["warnings"]:
        print(f"WARNING: {w} (runs were set up differently; the win rate may measure the setup)")


def main(argv=None) -> int:
    import argparse

    from core.config import Config
    from services.client import OpenAIClient

    ap = argparse.ArgumentParser(prog="python -m tests.run_evals", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--snapshot", metavar="USER_ID", help="freeze trend cards + this user's inspiration graph")
    mode.add_argument("--generate", metavar="LABEL", help="run every golden case through the stylist")
    mode.add_argument("--compare", nargs=2, metavar=("BASELINE", "CANDIDATE"), help="judge two runs side by side")
    ap.add_argument("--data", metavar="SNAPSHOT", help="snapshot file to use with --generate")
    ap.add_argument("--limit", type=int, help="only the first N cases (smoke runs)")
    ap.add_argument("--samples", type=int, default=2)
    args = ap.parse_args(argv)

    if args.snapshot:
        from services.storage import StorageService
        path = take_snapshot(StorageService(), args.snapshot, OUT_DIR / f"eval_context_{_stamp()}.json")
        snap = _load(path)["tables"]
        print(f"saved {path}: {len(snap['trend_cards'])} trend cards, "
              f"{len(snap['inspiration_knowledge'])} inspiration graph row(s)")
        return 0

    if not Config.OPENAI_API_KEY:
        print("OPENAI_API_KEY is not set (.env or environment).")
        return 1
    client = OpenAIClient()
    cases = _load("data/golden_test_cases.json")

    if args.generate:
        if args.limit:
            cases = cases[: args.limit]
        storage, user_id, extra = None, None, {"snapshot": None}
        if args.data:
            snap = _load(args.data)
            storage, user_id = SnapshotStorage(snap), snap["meta"]["user_id"]
            extra = {"snapshot": Path(args.data).name}
        path = generate_run(cases, args.generate, client, _load("data/style_rules.json"), samples=args.samples,
                            storage=storage, user_id=user_id, meta_extra=extra)
        print(f"saved {path}")
        return 0

    summary = compare_runs(args.compare[0], args.compare[1], client, _load("data/eval_rubric.json"),
                           {c["name"]: c for c in cases})
    _print_summary(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
