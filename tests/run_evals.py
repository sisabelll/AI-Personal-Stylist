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

    def fetch_accepted_revisions(self, *a, **kw):
        return []

    def fetch_liked_outfits(self, *a, **kw):
        return []

    def fetch_low_rated_lessons(self, *a, **kw):
        return []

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
