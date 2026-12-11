"""Source-level recovery CLI.

  python src/recover.py status [--stale-hours 6]      per-source freshness and failures (exit 1 if any)
  python src/recover.py replay --failed               poll only sources whose last attempt failed
  python src/recover.py replay --stale-hours 6        poll only sources without a recent success
  python src/recover.py replay --source greenhouse:Example [--source ...]
  add --dry-run to print the plan without polling

A replay runs the normal pipeline (enrich, dedupe, score, upsert, queue, notify) on the selected
sources only; healthy sources are not re-polled. Each run is recorded in state.json with its kind
and source list, and per-source health is kept in data/source_state.json.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_monitor as runner  # noqa: E402
from state import SourceState  # noqa: E402


def status(stale_hours: float) -> int:
    cfg = runner.load_yaml("sources.yaml")
    st = SourceState(runner.DATA_DIR / "source_state.json")
    configured = runner.configured_sources(cfg)
    now = datetime.now(timezone.utc)
    stale = set(st.stale(configured, stale_hours, now))
    rows = []
    for key in configured:
        e = st.data["sources"].get(key, {})
        age = (
            (now - datetime.fromisoformat(e["last_success"])).total_seconds() / 3600
            if e.get("last_success")
            else None
        )
        rows.append(
            {
                "source": key,
                "hours_since_success": None if age is None else round(age, 1),
                "consecutive_failures": e.get("consecutive_failures", 0),
                "stale": key in stale,
                "last_error": e.get("last_error"),
            }
        )
    print(json.dumps(rows, indent=2))
    return 1 if any(r["stale"] or r["consecutive_failures"] for r in rows) else 0


def plan(args) -> list[str]:
    cfg = runner.load_yaml("sources.yaml")
    st = SourceState(runner.DATA_DIR / "source_state.json")
    configured = set(runner.configured_sources(cfg))
    keys = set(args.source or [])
    if args.failed:
        keys |= set(st.failing())
    if args.stale_hours is not None:
        keys |= set(st.stale(sorted(configured), args.stale_hours))
    unknown = keys - configured
    if unknown:
        raise SystemExit(f"not configured: {sorted(unknown)}")
    return sorted(keys)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("status")
    s.add_argument("--stale-hours", type=float, default=6.0)
    r = sub.add_parser("replay")
    r.add_argument("--failed", action="store_true")
    r.add_argument("--stale-hours", type=float)
    r.add_argument("--source", action="append")
    r.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "status":
        return status(a.stale_hours)
    keys = plan(a)
    print(json.dumps({"replay": keys}))
    if not keys or a.dry_run:
        return 0
    result = runner.run(only=set(keys), label="replay")
    print(json.dumps({"outcomes": result["outcomes"], "ready": result["ready"]}, indent=2))
    return 0 if all(o["ok"] for o in result["outcomes"].values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
