"""A pipeline with a sub-pipeline, end to end through the CLI (M5a)."""

from pathlib import Path

import pytest
from conftest import git, plain, write_pipeline
from conftest import invoke as lasagna

from lasagna_cli.eventlog import read_events
from lasagna_cli.runs import run_log_path
from lasagna_cli.state import derive_state


def machine(phase_id: str, command: str, *needs: str, **extra) -> dict:
    phase: dict = {"id": phase_id, "actor": "machine", "with": {"command": command}}
    if needs:
        phase["needs"] = list(needs)
    phase.update(extra)
    return phase


def commit(root: Path) -> None:
    git("add", "-A", cwd=root)
    git("commit", "-m", "pipelines", cwd=root)


def status_of(root: Path, run_id: str) -> str:
    return derive_state(read_events(run_log_path(root, run_id))).status


def test_a_root_pipeline_runs_a_sub_pipeline_with_a_human_route_and_phase(
    committed_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = committed_project
    write_pipeline(
        root,
        {
            "name": "sub",
            "phases": [
                machine("triage", "echo t > triage.txt", route={"by": "human"}),
                {
                    "id": "quick",
                    "actor": "human",
                    "needs": ["triage"],
                    "with": {"instructions": "Check it by hand."},
                },
                machine("deep", "echo d > deep.txt", "triage"),
            ],
        },
    )
    write_pipeline(
        root,
        {
            "name": "p",
            "phases": [
                machine("prep", "echo prep > prep.txt"),
                {"id": "s", "pipeline": "sub", "needs": ["prep"]},
                machine("wrap", "test -f triage.txt && echo ok > wrap.txt", "s"),
            ],
        },
    )
    commit(root)
    monkeypatch.chdir(root)
    assert lasagna("validate").exit_code == 0

    started = lasagna("start", "p")
    assert started.exit_code == 3, started.output
    assert "lasagna decide p_01.s.1 triage quick|deep" in plain(started.output)

    chosen = lasagna("decide", "p_01.s.1", "triage", "quick")
    assert chosen.exit_code == 3, chosen.output
    assert "lasagna phase done|fail p_01.s.1 quick" in plain(chosen.output)

    finished = lasagna("phase", "done", "p_01.s.1", "quick")
    assert finished.exit_code == 0, finished.output

    assert status_of(root, "p_01") == "done"
    assert status_of(root, "p_01.s.1") == "done"
    shown = plain(lasagna("status", "p_01").output)
    assert "p_01 (p): done" in shown and "p_01.s.1 (sub): done" in shown

    worktree = root / ".lasagna" / "worktrees" / "p_01"
    assert (worktree / "wrap.txt").is_file() and (worktree / "triage.txt").is_file()
    assert not (worktree / "deep.txt").exists()
    subjects = git("log", "--format=%s", "lasagna/p_01", cwd=root).splitlines()
    assert "lasagna(p_01): p/prep" in subjects and "lasagna(p_01): p/wrap" in subjects
    merges = git("log", "--merges", "--format=%s", "lasagna/p_01", cwd=root)
    assert merges.splitlines() == ["lasagna(p_01): p/s"]
    graph = git("log", "--graph", "--oneline", "lasagna/p_01", cwd=root)
    assert any(line.startswith("|\\") for line in graph.splitlines()), graph
    assert not (root / ".lasagna" / "worktrees" / "p_01.s.1").exists()
    assert lasagna("validate").exit_code == 0


def test_a_pipeline_nested_deeper_than_max_depth_is_refused_by_start(
    committed_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = committed_project
    write_pipeline(root, {"name": "c", "phases": [machine("leaf", "true")]})
    write_pipeline(root, {"name": "b", "phases": [{"id": "c", "pipeline": "c"}]})
    write_pipeline(root, {"name": "a", "phases": [{"id": "b", "pipeline": "b"}]})
    (root / ".lasagna" / "config" / "lasagna.yaml").write_text(
        "version: 1\nlimits:\n  max_depth: 1\n", encoding="utf-8"
    )
    commit(root)
    monkeypatch.chdir(root)
    result = lasagna("start", "a")
    assert result.exit_code == 2
    assert "max_depth" in result.output
    assert not run_log_path(root, "a_01").exists()
