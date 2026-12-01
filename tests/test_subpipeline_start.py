"""Creating the child run of a sub-pipeline phase (PROTOCOL sections 8, 9, 11)."""

from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import git, write_pipeline

from lasagna_cli import runstart
from lasagna_cli.definition import snapshot_project
from lasagna_cli.eventlog import read_events
from lasagna_cli.gitops import GitError, head_commit
from lasagna_cli.locking import FileLock, LockSet
from lasagna_cli.runenv import EngineError, RunContext, RunEnv
from lasagna_cli.runner import run_shell
from lasagna_cli.runs import run_lock_path, run_log_path
from lasagna_cli.runstart import begin_run
from lasagna_cli.subpipelines import ChildRuns

MakeParent = Callable[..., tuple[RunEnv, LockSet]]


@pytest.fixture
def make_parent(committed_project: Path):
    """Build a started parent run `p_01` whose phase `s` runs the pipeline `sub`."""
    root = committed_project
    stack = ExitStack()

    def build(max_depth: int | None = None) -> tuple[RunEnv, LockSet]:
        write_pipeline(
            root,
            {
                "name": "sub",
                "inputs": {
                    "t": {"required": True},
                    "topic": {"required": False, "default": "dflt"},
                },
                "phases": [
                    {"id": "make", "actor": "machine", "with": {"command": "true"}}
                ],
            },
        )
        write_pipeline(
            root,
            {
                "name": "p",
                "phases": [{"id": "s", "pipeline": "sub", "inputs": {"t": "x"}}],
            },
        )
        if max_depth is not None:
            (root / ".lasagna" / "config" / "lasagna.yaml").write_text(
                f"version: 1\nlimits:\n  max_depth: {max_depth}\n", encoding="utf-8"
            )
        git("add", "-A", cwd=root)
        git("commit", "-m", "pipelines", cwd=root)
        commit = head_commit(root)
        snapshot = stack.enter_context(snapshot_project(root, commit))
        lock = FileLock(run_lock_path(root, "p_01"))
        lock.acquire()
        stack.callback(lock.release)
        writer, worktree, _ = begin_run(
            root,
            snapshot,
            run_id="p_01",
            pipeline="p",
            by="human",
            inputs={},
            parent=None,
            base_commit=commit,
            definition=commit,
            bind=None,
            lock=lock,
        )
        ctx = RunContext(
            root=root,
            run_id="p_01",
            pipeline=snapshot.pipelines["p"],
            project=snapshot,
            worktree=worktree,
            inputs={},
            base_commit=commit,
        )
        locks = LockSet(root)
        locks.adopt("p_01", lock)
        stack.callback(locks.release_all)
        return RunEnv(ctx, writer, run_shell, "linux"), locks

    yield build
    stack.close()


def test_start_writes_the_run_started_of_the_child(
    make_parent: MakeParent, committed_project: Path
) -> None:
    run, locks = make_parent()
    parent_head = head_commit(run.ctx.worktree)
    handle = ChildRuns(run, locks).start(run.ctx.pipeline.phase("s"), {"t": "x"}, 1)

    first = read_events(run_log_path(committed_project, "p_01.s.1"))[0]
    assert first["event"] == "run_started"
    assert first["pipeline"] == "sub"
    assert first["by"] == "p_01"
    assert first["parent"] == {"run": "p_01", "phase": "p/s"}
    assert first["definition"] == read_events(run.writer.path)[0]["definition"]
    assert first["base_commit"] == parent_head
    assert "bind" not in first
    assert first["inputs"] == {"t": "x", "topic": "dflt"}
    assert first["branch"] == "lasagna/p_01.s.1"
    assert handle.ctx.worktree.is_dir()
    assert (handle.ctx.run_id, handle.ctx.prefix, handle.ctx.depth) == (
        "p_01.s.1",
        "p/s",
        1,
    )
    assert handle.ctx.parent == ("p_01", "p/s")
    assert handle.ctx.pipeline.name == "sub"
    assert handle.ctx.bind == {}
    assert not FileLock.is_free(run_lock_path(committed_project, "p_01.s.1"))


def test_the_log_is_written_before_the_worktree(
    make_parent: MakeParent,
    committed_project: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, locks = make_parent()

    def refuse(*args, **kwargs):
        raise GitError("boom")

    monkeypatch.setattr(runstart, "ensure_worktree", refuse)
    with pytest.raises(GitError):
        ChildRuns(run, locks).start(run.ctx.pipeline.phase("s"), {"t": "x"}, 1)
    events = read_events(run_log_path(committed_project, "p_01.s.1"))
    assert [e["event"] for e in events] == ["run_started"]


def test_the_id_follows_the_iteration(make_parent: MakeParent) -> None:
    run, locks = make_parent()
    handle = ChildRuns(run, locks).start(run.ctx.pipeline.phase("s"), {"t": "x"}, 2)
    assert handle.ctx.run_id == "p_01.s.2"
    assert handle.ctx.worktree.name == "p_01.s.2"


def test_a_child_deeper_than_max_depth_is_refused_before_its_log(
    make_parent: MakeParent, committed_project: Path
) -> None:
    run, locks = make_parent(max_depth=0)
    with pytest.raises(EngineError, match="max_depth"):
        ChildRuns(run, locks).start(run.ctx.pipeline.phase("s"), {"t": "x"}, 1)
    assert not run_log_path(committed_project, "p_01.s.1").exists()


def test_a_grandchild_beyond_max_depth_is_refused(
    make_parent: MakeParent, committed_project: Path
) -> None:
    run, locks = make_parent(max_depth=1)
    deeper = RunEnv(replace(run.ctx, depth=1), run.writer, run_shell, "linux")
    with pytest.raises(EngineError, match="max_depth"):
        ChildRuns(deeper, locks).start(deeper.ctx.pipeline.phase("s"), {"t": "x"}, 1)
    assert not run_log_path(committed_project, "p_01.s.1").exists()
    # one level less is fine
    ChildRuns(run, locks).start(run.ctx.pipeline.phase("s"), {"t": "x"}, 1)
