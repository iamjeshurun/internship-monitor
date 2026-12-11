from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
from dedupe import deduplicate
from notifications import send_digest
from paths import CONFIG_DIR, DATA_DIR
from priority import classify_priority
from scoring import assess, hits
from sources import ashby, custom_jsonld, enrich_descriptions, greenhouse, lever, simplify
from state import SourceState, StateStore


def load_yaml(name, default=None):
    path = CONFIG_DIR / name
    if default is not None and not path.exists():
        return default
    return yaml.safe_load(path.read_text())


def _age_days(value) -> float | None:
    if isinstance(value, (int, float)):
        return value / 24
    if not value:
        return None
    try:
        posted = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if posted.tzinfo is None:
            posted = posted.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - posted).total_seconds() / 86400)
    except ValueError:
        return None


def prepare_jobs(jobs, programs=None):
    prepared = []
    for job in jobs:
        value = job.as_dict()
        age = _age_days(value.get("age_hours"))
        if age is None:  # an age of 0 (just posted) must not fall through
            age = _age_days(value.get("posted_at"))
        if age is not None:
            value["age_days"] = round(age, 2)
        priority = classify_priority(value, programs or {})
        if priority:
            value["priority_program"] = priority
        prepared.append(value)
    return deduplicate(prepared)


def source_key(provider: str, company: str | None = None) -> str:
    return f"{provider}:{company}" if company else provider


def collect(cfg, only=None, outcomes=None):
    """Poll every configured source (or only the keys in `only`). Per-source outcomes, when a dict
    is passed, record {"ok", "jobs", "error"} so a later run can replay just the failed sources."""
    jobs, errors = [], []
    providers = {"greenhouse": greenhouse, "lever": lever, "ashby": ashby, "custom_pages": custom_jsonld}

    def attempt(key, fn, *args):
        if only is not None and key not in only:
            return
        try:
            got = fn(*args)
            jobs.extend(got)
            if outcomes is not None:
                outcomes[key] = {"ok": True, "jobs": len(got), "error": None}
        except Exception as exc:
            errors.append(f"{key}: {exc}")
            if outcomes is not None:
                outcomes[key] = {"ok": False, "jobs": 0, "error": str(exc)[:300]}

    for provider, fn in providers.items():
        for company, identifier in cfg.get("boards", {}).get(provider, {}).items():
            attempt(source_key(provider, company), fn, company, identifier)
    scfg = cfg.get("sources", {}).get("simplify", {})
    if scfg.get("enabled"):
        attempt(source_key("simplify"), simplify, scfg)
    return jobs, errors


def configured_sources(cfg) -> list[str]:
    keys = [
        source_key(p, c)
        for p in ("greenhouse", "lever", "ashby", "custom_pages")
        for c in cfg.get("boards", {}).get(p, {})
    ]
    if cfg.get("sources", {}).get("simplify", {}).get("enabled"):
        keys.append(source_key("simplify"))
    return keys


def run(only=None, cfg=None, label="scheduled"):
    """One pipeline pass. `only` limits polling to those source keys (selective replay)."""
    profile, cfg = load_yaml("resume_profile.yaml"), cfg if cfg is not None else load_yaml("sources.yaml")
    if cfg.get("freshness_days"):
        profile.setdefault("scoring", {})["max_age_days"] = cfg["freshness_days"]
    companies = load_yaml("companies.yaml").get("companies", {})
    programs = load_yaml("priority_programs.yaml", {}).get("programs", {})
    store = StateStore(DATA_DIR / "state.json")
    sources_state = SourceState(DATA_DIR / "source_state.json")
    outcomes = {}
    jobs, errors = collect(cfg, only=only, outcomes=outcomes)

    # Aggregator listings carry no JD text. Pull it for the ones that look
    # relevant enough to score properly (skills / sponsorship / grad-year).
    must = profile["role_titles"]["must_match_any"]
    strong = profile["role_titles"]["strong_titles"]["terms"]
    reject = profile["role_titles"]["reject_titles"]["terms"]

    def _worth_fetching(job):
        return hits(job.title, must) and hits(job.title, strong) and not hits(job.title, reject)

    try:
        enrich_descriptions(jobs, _worth_fetching, limit=int(cfg.get("enrich_limit", 40)))
    except Exception as exc:
        errors.append(f"enrich: {exc}")

    fetched = len(jobs)
    jobs = prepare_jobs(jobs, programs)
    ready = []
    for job in jobs:
        assessment = assess(job, profile, companies.get(job["company"])).as_dict()
        record, new = store.upsert(job, assessment)
        # Notify whenever a job *enters* the ready queue this run — including a
        # previously screened-out job that now qualifies (description arrived,
        # scoring changed), not only brand-new discoveries.
        if store.alert_due(record):
            ready.append(record)
    delivered = send_digest(ready, errors)
    store.record_delivery(ready, delivered)
    store.add_run(
        {
            "fetched": fetched,
            "checked": len(jobs),
            "new_ready": len(ready),
            "errors": errors,
            "kind": label,
            **({"sources": sorted(only)} if only is not None else {}),
        }
    )
    store.save()
    store.save_queue(DATA_DIR / "review_queue.json")
    sources_state.record(outcomes)
    sources_state.save()
    print(f"Fetched {fetched} listings; {fetched - len(jobs)} removed as duplicates")
    print(f"Checked {len(jobs)} jobs; {len(ready)} new review items; notification_delivered={delivered}")
    for error in errors:
        print("WARNING", error)
    return {
        "jobs": len(jobs),
        "ready": len(ready),
        "errors": errors,
        "outcomes": outcomes,
        "exit": 0 if jobs or not cfg.get("sources", {}).get("simplify", {}).get("enabled") else 2,
    }


def main():
    return run()["exit"]


if __name__ == "__main__":
    raise SystemExit(main())
