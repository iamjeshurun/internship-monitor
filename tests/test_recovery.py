"""Interrupted multi-source run and selective replay (one command: pytest tests/test_recovery.py).

Run 1: greenhouse:Broken times out while greenhouse:Healthy succeeds, so the run is interrupted for
one source. `recover.py replay --failed` then polls only the failed source, and its job lands in
state without re-polling the healthy one.
"""

import json
import socket

import pytest
import requests

import recover
import run_monitor as runner
from models import Job


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(
        socket.socket, "connect", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no network"))
    )
    monkeypatch.setattr(runner, "DATA_DIR", tmp_path)
    real = runner.load_yaml
    cfg = {"boards": {"greenhouse": {"Broken": "broken", "Healthy": "healthy"}}}
    monkeypatch.setattr(
        runner, "load_yaml", lambda name, default=None: cfg if name == "sources.yaml" else real(name, default)
    )
    monkeypatch.setattr(runner, "send_digest", lambda ready, errors: False)
    monkeypatch.setattr(runner, "enrich_descriptions", lambda jobs, pred, limit=40: None)
    calls = {"broken": 0, "healthy": 0}
    behaviour = {"broken": "fail"}

    def greenhouse(company, token):
        calls[token] += 1
        if token == "broken" and behaviour["broken"] == "fail":
            raise requests.Timeout("read timed out")
        return [
            Job(
                "greenhouse",
                f"{token}-1",
                company,
                "Software Engineer Intern",
                "New York, NY",
                f"https://boards.example.test/{token}/1",
            )
        ]

    monkeypatch.setattr(runner, "greenhouse", greenhouse)
    return tmp_path, calls, behaviour


def stored(path):
    # Job keys are hashes and non-ready jobs are stored compacted, so count stored postings.
    return len(json.loads((path / "state.json").read_text())["jobs"])


def test_interrupted_run_then_replay_only_the_failed_source(env, capsys):
    data, calls, behaviour = env
    first = runner.run()
    assert first["outcomes"]["greenhouse:Broken"]["ok"] is False
    assert first["outcomes"]["greenhouse:Healthy"] == {"ok": True, "jobs": 1, "error": None}
    assert stored(data) == 1
    health = json.loads((data / "source_state.json").read_text())["sources"]
    assert health["greenhouse:Broken"]["consecutive_failures"] == 1
    assert recover.main(["status"]) == 1

    assert recover.main(["replay", "--failed", "--dry-run"]) == 0
    assert calls == {"broken": 1, "healthy": 1}, "dry run polls nothing"

    behaviour["broken"] = "ok"
    assert recover.main(["replay", "--failed"]) == 0
    assert calls == {"broken": 2, "healthy": 1}, "the healthy source is not re-polled"
    assert stored(data) == 2, "the failed source's posting arrives on replay"
    health = json.loads((data / "source_state.json").read_text())["sources"]
    assert health["greenhouse:Broken"]["consecutive_failures"] == 0
    runs = json.loads((data / "state.json").read_text())["runs"]
    assert runs[-1]["kind"] == "replay" and runs[-1]["sources"] == ["greenhouse:Broken"]
    assert recover.main(["status"]) == 0


def test_replay_of_an_unconfigured_source_is_refused(env):
    with pytest.raises(SystemExit):
        recover.main(["replay", "--source", "greenhouse:Nope"])


def test_stale_sources_include_never_succeeded(env):
    data, calls, behaviour = env
    runner.run()
    from state import SourceState

    st = SourceState(data / "source_state.json")
    assert st.stale(["greenhouse:Broken", "greenhouse:Healthy"], 6) == ["greenhouse:Broken"]
