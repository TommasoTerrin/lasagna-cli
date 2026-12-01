"""`start` writes `run_started` before it creates the worktree, so every worktree
has a log; a run whose worktree is missing or that stopped between phases is
shown as interrupted (PROTOCOL sections 8 and 9)."""

import json
import shutil
from pathlib import Path

import pytest
from conftest import (
    ev,
    git,
    invoke,
    machine_pipeline,
    make_log,
    plain,
    run_started,
)

from lasagna_cli import runstart
from lasagna_cli.eventlog import read_events
from lasagna_cli.gitops import (
    GitError,
    add_worktree,
    branch_exists,
    ensure_worktree,
    head_commit,
    remove_worktree,
)
from lasagna_cli.locking import FileLock
from lasagna_cli.runs import run_lock_path, run_log_path
from lasagna_cli.runtree import load_run_tree


def commit(root: Path, message: str = "pipeline") -> None:
    git("add", "-A", cwd=root)
    git("commit", "-m", message, cwd=root)


@pytest.fixture
def ready(committed_project: Path) -> Path:
    machine_pipeline(committed_project, "p", "echo a > a.txt", "echo b > b.txt")
    commit(committed_project)
    return committed_project


def status_json(root: Path, run_id: str) -> dict:
    result = invoke("status", run_id, "--json")
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


# -- start ---------------------------------------------------------------------


def test_start_leaves_a_log_when_the_worktree_cannot_be_created(
    ready: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args, **kwargs):
        raise GitError("git worktree add failed: boom")

    monkeypatch.setattr(runstart, "ensure_worktree", refuse)
    monkeypatch.chdir(ready)
    result = invoke("start", "p")
    assert result.exit_code != 0
    assert "boom" in result.output

    events = read_events(run_log_path(ready, "p_01"))
    assert [e["event"] for e in events] == ["run_started"]
    assert not (ready / ".lasagna" / "worktrees" / "p_01").exists()

    assert status_json(ready, "p_01")["interrupted_run"] == "worktree_missing"
    text = plain(invoke("status", "p_01").output)
    assert "interrupted: run (worktree not created) (run lasagna resume p_01)" in text


def test_a_normal_start_is_unchanged(
    ready: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(ready)
    result = invoke("start", "p")
    assert result.exit_code == 0, result.output
    kinds = [e["event"] for e in read_events(run_log_path(ready, "p_01"))]
    assert kinds[0] == "run_started" and kinds[-1] == "run_completed"
    assert (ready / ".lasagna" / "worktrees" / "p_01" / "a.txt").is_file()
    assert status_json(ready, "p_01")["interrupted_run"] is None


# -- RunTree.interrupted_run -----------------------------------------------------


def test_a_run_that_stopped_between_phases_is_interrupted(
    ready: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(ready)
    assert invoke("start", "p").exit_code == 0
    events = read_events(run_log_path(ready, "p_01"))
    first_done = next(
        i for i, e in enumerate(events) if e["event"] == "phase_completed"
    )
    make_log(ready, "p_01", events[: first_done + 1])

    assert status_json(ready, "p_01")["interrupted_run"] == "stopped"
    text = plain(invoke("status", "p_01").output)
    assert "interrupted: run (stopped between phases) (run lasagna resume p_01)" in text


def test_a_waiting_run_is_not_interrupted(ready: Path) -> None:
    make_log(
        ready,
        "p_01",
        [
            run_started(),
            ev(
                "p_01",
                2,
                "phase_waiting",
                phase="p/a",
                **{"for": "trigger"},
                by="human",
            ),
        ],
    )
    tree = load_run_tree(ready, "p_01", definition_loader=None)
    assert tree.interrupted_run is None


def test_a_run_whose_lock_is_held_is_not_interrupted(ready: Path) -> None:
    make_log(ready, "p_01", [run_started()])
    lock = FileLock(run_lock_path(ready, "p_01"))
    lock.acquire()
    try:
        tree = load_run_tree(ready, "p_01", definition_loader=None)
    finally:
        lock.release()
    assert tree.interrupted_run is None


def test_a_concluded_run_is_not_interrupted(ready: Path) -> None:
    make_log(
        ready,
        "p_01",
        [run_started(), ev("p_01", 2, "run_completed", status="cancelled", outputs={})],
    )
    tree = load_run_tree(ready, "p_01", definition_loader=None)
    assert tree.interrupted_run is None


# -- ensure_worktree -------------------------------------------------------------


def test_ensure_worktree_recreates_a_directory_removed_by_hand(
    committed_project: Path,
) -> None:
    root = committed_project
    base = head_commit(root)
    path = root / ".lasagna" / "worktrees" / "w"
    add_worktree(root, path, "lasagna/w", base)
    shutil.rmtree(path)  # git still lists it: a stale registration
    ensure_worktree(root, path, "lasagna/w", base)
    assert (path / ".git").exists()
    assert head_commit(path) == base


def test_ensure_worktree_recreates_a_missing_branch_from_the_base(
    committed_project: Path,
) -> None:
    root = committed_project
    base = head_commit(root)
    path = root / ".lasagna" / "worktrees" / "w"
    add_worktree(root, path, "lasagna/w", base)
    remove_worktree(root, path)
    git("branch", "-D", "lasagna/w", cwd=root)
    assert not branch_exists(root, "lasagna/w")
    ensure_worktree(root, path, "lasagna/w", base)
    assert branch_exists(root, "lasagna/w")
    assert head_commit(path) == base


def test_ensure_worktree_is_a_no_op_when_everything_is_there(
    committed_project: Path,
) -> None:
    root = committed_project
    base = head_commit(root)
    path = root / ".lasagna" / "worktrees" / "w"
    add_worktree(root, path, "lasagna/w", base)
    (path / "mine.txt").write_text("keep\n", encoding="utf-8")
    ensure_worktree(root, path, "lasagna/w", base)
    assert (path / "mine.txt").read_text(encoding="utf-8") == "keep\n"


def test_ensure_worktree_refuses_a_directory_on_another_branch(
    committed_project: Path,
) -> None:
    root = committed_project
    base = head_commit(root)
    path = root / ".lasagna" / "worktrees" / "w"
    add_worktree(root, path, "lasagna/other", base)
    with pytest.raises(GitError):
        ensure_worktree(root, path, "lasagna/w", base)


# -- clean -----------------------------------------------------------------------


def test_clean_of_a_cancelled_run_whose_worktree_was_never_created(
    ready: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_log(
        ready,
        "p_01",
        [run_started(), ev("p_01", 2, "run_completed", status="cancelled", outputs={})],
    )
    monkeypatch.chdir(ready)
    result = invoke("clean", "p_01")
    assert result.exit_code == 0, result.output
    assert "already removed" in plain(result.output)


def test_clean_removes_a_directory_that_git_does_not_know(
    ready: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_log(
        ready,
        "p_01",
        [run_started(), ev("p_01", 2, "run_completed", status="cancelled", outputs={})],
    )
    stray = ready / ".lasagna" / "worktrees" / "p_01"
    stray.mkdir(parents=True)
    (stray / "x.txt").write_text("x\n", encoding="utf-8")
    monkeypatch.chdir(ready)
    result = invoke("clean", "p_01")
    assert result.exit_code == 0, result.output
    assert not stray.exists()
