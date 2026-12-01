"""The CLI over a tree of runs: phases and decisions inside child runs, `cancel`
and `clean` over children (PROTOCOL sections 8 and 11)."""

from pathlib import Path

import pytest
from conftest import git, plain, write_pipeline
from conftest import invoke as lasagna

from lasagna_cli.eventlog import read_events
from lasagna_cli.runs import run_log_path
from lasagna_cli.state import derive_state


def machine(phase_id: str, command: str = "true", *needs: str, **extra) -> dict:
    phase: dict = {"id": phase_id, "actor": "machine", "with": {"command": command}}
    if needs:
        phase["needs"] = list(needs)
    phase.update(extra)
    return phase


def human(phase_id: str, *needs: str, **extra) -> dict:
    phase: dict = {"id": phase_id, "actor": "human", "with": {"instructions": "do it"}}
    if needs:
        phase["needs"] = list(needs)
    phase.update(extra)
    return phase


def setup(root: Path, parent: list[dict], child: list[dict]) -> None:
    write_pipeline(root, {"name": "sub", "phases": child})
    write_pipeline(root, {"name": "p", "phases": parent})
    git("add", "-A", cwd=root)
    git("commit", "-m", "pipelines", cwd=root)


def run(monkeypatch: pytest.MonkeyPatch, root: Path, *args: str):
    monkeypatch.chdir(root)
    return lasagna(*args)


def status_of(root: Path, run_id: str) -> str:
    return derive_state(read_events(run_log_path(root, run_id))).status


SUB = [{"id": "s", "pipeline": "sub"}]


def test_start_prints_a_hint_with_the_child_run_id(
    committed_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup(committed_project, SUB, [human("h"), machine("m", "true", "h")])
    result = run(monkeypatch, committed_project, "start", "p")
    assert result.exit_code == 3, result.output
    text = plain(result.output)
    assert "lasagna phase done|fail p_01.s.1 h" in text
    assert "p/s/h (manual)" in text


@pytest.mark.parametrize(
    "args",
    [
        ("p_01.s.1", "h"),
        (),
        ("p_01", "p/s/h"),
        ("p_01.s.1",),
    ],
)
def test_phase_done_reaches_a_phase_of_a_child_run(
    committed_project: Path, monkeypatch: pytest.MonkeyPatch, args: tuple[str, ...]
) -> None:
    setup(committed_project, SUB, [human("h"), machine("m", "echo x > x.txt", "h")])
    assert run(monkeypatch, committed_project, "start", "p").exit_code == 3
    result = run(monkeypatch, committed_project, "phase", "done", *args)
    assert result.exit_code == 0, result.output
    assert status_of(committed_project, "p_01.s.1") == "done"
    assert status_of(committed_project, "p_01") == "done"
    assert (committed_project / ".lasagna" / "worktrees" / "p_01" / "x.txt").is_file()


def test_phase_fail_on_a_child_phase_fails_the_whole_tree(
    committed_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup(committed_project, SUB, [human("h")])
    assert run(monkeypatch, committed_project, "start", "p").exit_code == 3
    result = run(monkeypatch, committed_project, "phase", "fail", "p_01.s.1", "h")
    assert result.exit_code == 1, result.output
    assert status_of(committed_project, "p_01.s.1") == "failed"
    assert status_of(committed_project, "p_01") == "failed"


@pytest.mark.parametrize(
    "args",
    [
        ("p_01.s.1", "m", "start"),
        ("start",),
        ("p_01", "p/s/m", "start"),
        ("p_01.s.1", "start"),
    ],
)
def test_decide_reaches_a_decision_of_a_child_run(
    committed_project: Path, monkeypatch: pytest.MonkeyPatch, args: tuple[str, ...]
) -> None:
    setup(committed_project, SUB, [machine("m", "true", trigger={"by": "human"})])
    started = run(monkeypatch, committed_project, "start", "p")
    assert started.exit_code == 3, started.output
    assert "lasagna decide p_01.s.1 m start|skip" in plain(started.output)
    result = run(monkeypatch, committed_project, "decide", *args)
    assert result.exit_code == 0, result.output
    assert status_of(committed_project, "p_01") == "done"


def test_a_route_inside_a_child_lists_the_phases_of_the_child(
    committed_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup(
        committed_project,
        SUB,
        [
            machine("pick", "true", route={"by": "human"}),
            machine("x", "echo x > x.txt", "pick"),
            machine("y", "echo y > y.txt", "pick"),
        ],
    )
    started = run(monkeypatch, committed_project, "start", "p")
    assert started.exit_code == 3, started.output
    assert "lasagna decide p_01.s.1 pick x|y" in plain(started.output)
    done = run(monkeypatch, committed_project, "decide", "p_01.s.1", "pick", "x")
    assert done.exit_code == 0, done.output
    worktree = committed_project / ".lasagna" / "worktrees" / "p_01"
    assert (worktree / "x.txt").is_file() and not (worktree / "y.txt").exists()
    bad = run(monkeypatch, committed_project, "decide", "p_01.s.1", "pick", "zzz")
    assert bad.exit_code == 2


def test_a_bare_phase_id_resolves_inside_the_given_run_only(
    committed_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup(committed_project, SUB, [machine("m", "true", trigger={"by": "human"})])
    assert run(monkeypatch, committed_project, "start", "p").exit_code == 3
    result = run(monkeypatch, committed_project, "decide", "p_01", "m", "start")
    assert result.exit_code == 2
    assert "unknown phase 'm'" in plain(result.output)


def test_cancel_cascades_to_the_children(
    committed_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup(committed_project, SUB, [human("h")])
    assert run(monkeypatch, committed_project, "start", "p").exit_code == 3
    result = run(monkeypatch, committed_project, "cancel", "p_01")
    assert result.exit_code == 0, result.output
    assert status_of(committed_project, "p_01.s.1") == "cancelled"
    assert status_of(committed_project, "p_01") == "cancelled"


def test_cancel_and_clean_given_a_child_id_name_the_root(
    committed_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup(committed_project, SUB, [human("h")])
    assert run(monkeypatch, committed_project, "start", "p").exit_code == 3
    for command in ("cancel", "clean"):
        result = run(monkeypatch, committed_project, command, "p_01.s.1")
        assert result.exit_code == 2, command
        assert "p_01" in plain(result.output) and "child" in plain(result.output)
    shown = run(monkeypatch, committed_project, "status", "p_01")
    assert plain(shown.output).startswith("p_01 (p): waiting")


def test_clean_removes_the_worktrees_of_the_run_and_of_its_children(
    committed_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup(committed_project, SUB, [machine("m", "exit 3")])
    assert run(monkeypatch, committed_project, "start", "p").exit_code == 1
    worktrees = committed_project / ".lasagna" / "worktrees"
    assert (worktrees / "p_01").is_dir() and (worktrees / "p_01.s.1").is_dir()
    result = run(monkeypatch, committed_project, "clean", "p_01")
    assert result.exit_code == 0, result.output
    assert not (worktrees / "p_01").exists()
    assert not (worktrees / "p_01.s.1").exists()
    assert run_log_path(committed_project, "p_01.s.1").is_file()
    branches = git("branch", "--list", "lasagna/*", cwd=committed_project)
    assert "lasagna/p_01.s.1" in branches and "lasagna/p_01" in branches
