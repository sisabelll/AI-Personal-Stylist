"""Unattended stylist eval: generate runs, then judge two runs side by side.

    python -m tests.run_evals --generate <label> [--limit N] [--data <snapshot.json>]
    python -m tests.run_evals --compare <baseline.json> <candidate.json>

Plan: docs/superpowers/plans/2026-12-07-stylist-eval-harness.md
"""
import copy
import json
import subprocess
from datetime import datetime
from pathlib import Path

from workflow.manager import ConversationManager

OUT_DIR = Path("test_results")
BASE_PROFILE = {"id": "eval", "wear_preference": "Unisex", "preferences": {}}


def _load(path):
    with open(path) as f:
        return json.load(f)


def _git_sha() -> str:
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=True)
        return out.stdout.strip()
    except Exception:
        return "unknown"


def _stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


# ---------------------------------------------------------------- generator

class _NoCatalog:
    """Product image search is irrelevant to outfit quality; skip the network."""

    def search_products_parallel(self, items):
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
