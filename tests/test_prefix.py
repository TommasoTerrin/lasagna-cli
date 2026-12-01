"""Phase names carry a prefix: the pipeline name in a root run, the full name of
the parent phase in a child run (PROTOCOL sections 8 and 9)."""

import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest
from conftest import git, write_pipeline

from lasagna_cli.definition import snapshot_project
from lasagna_cli.eventlog import EventWriter, read_events
from lasagna_cli.flow import DecideRoute, Execute, next_step
from lasagna_cli.gitops import head_commit
from lasagna_cli.locking import FileLock
from lasagna_cli.refs import resolve_phase
from lasagna_cli.runenv import RunContext, RunEnv
from lasagna_cli.runner import run_shell
from lasagna_cli.runs import run_lock_path, run_log_path
from lasagna_cli.runtree import load_run_tree
from lasagna_cli.session import open_session
from lasagna_cli.state import derive_state

FIXTURES = Path(__file__).parent / "fixtures" / "runs"


@pytest.fixture
def pair(committed_project: Path) -> Iterator[tuple[RunContext, EventWriter]]:
    write_pipeline(
        committed_project,
        {
            "name": "p",
            "phases": [
                {"id": "a", "actor": "machine", "with": {"command": "true"}},
                {
                    "id": "b",
                    "actor": "machine",
                    "needs": ["a"],
                    "with": {"command": "true"},
                },
            ],
        },
    )
    git("add", "-A", cwd=committed_project)
    git("commit", "-m", "p", cwd=committed_project)
    commit = head_commit(committed_project)
    with snapshot_project(committed_project, commit) as snapshot:
        lock = FileLock(run_lock_path(committed_project, "p_01"))
        lock.acquire()
        try:
            writer = EventWriter(run_log_path(committed_project, "p_01"), "p_01", lock)
            ctx = RunContext(
                root=committed_project,
                run_id="p_01",
                pipeline=snapshot.pipelines["p"],
                project=snapshot,
                worktree=committed_project / ".lasagna" / "worktrees" / "p_01",
                inputs={},
                base_commit=commit,
            )
            yield ctx, writer
        finally:
            lock.release()


def test_a_root_context_is_prefixed_with_the_pipeline_name(
    pair: tuple[RunContext, EventWriter],
) -> None:
    ctx, writer = pair
    assert (ctx.prefix, ctx.parent, ctx.depth) == ("p", None, 0)
    assert RunEnv(ctx, writer, run_shell, "linux").full("a") == "p/a"


def test_a_child_context_names_phases_after_the_parent_phase(
    pair: tuple[RunContext, EventWriter],
) -> None:
    ctx, writer = pair
    child = RunContext(
        root=ctx.root,
        run_id="p_01.sub.1",
        pipeline=ctx.pipeline,
        project=ctx.project,
        worktree=ctx.worktree,
        inputs={},
        base_commit=ctx.base_commit,
        prefix="p/sub",
        parent=("p_01", "p/sub"),
        depth=1,
    )
    run = RunEnv(child, writer, run_shell, "linux")
    assert run.full("a") == "p/sub/a"
    assert run.phase_state(_state("p/sub/a"), "a") is not None
    assert run.done_outputs(_state("p/sub/a")) == {"a": {"x": "1"}}


def _state(phase: str):
    events = read_events(FIXTURES / "bug-fix_03.tdd.1.jsonl")
    first = dict(events[0])
    done = {
        "v": 1,
        "seq": 2,
        "ts": first["ts"],
        "run": first["run"],
        "event": "phase_completed",
        "phase": phase,
        "outputs": {"x": "1"},
        "commit": None,
        "duration_ms": 1,
    }
    started = {**done, "seq": 2, "event": "phase_started", "actor": "machine"}
    started.update(mode="headless", iteration=1, inputs={})
    for key in ("outputs", "commit", "duration_ms"):
        started.pop(key)
    done["seq"] = 3
    return derive_state([first, started, done])


def test_next_step_in_a_child_uses_the_prefix(
    pair: tuple[RunContext, EventWriter],
) -> None:
    ctx, _ = pair
    state = _state("p/sub/a")
    assert next_step(ctx.pipeline, state, prefix="p/sub") == Execute("b")
    assert next_step(ctx.pipeline, state) == Execute("a")
    assert not isinstance(next_step(ctx.pipeline, state, prefix="p/sub"), DecideRoute)


def test_a_child_run_state_has_the_parent_phase_as_prefix() -> None:
    child = derive_state(read_events(FIXTURES / "bug-fix_03.tdd.1.jsonl"))
    root = derive_state(read_events(FIXTURES / "bug-fix_03.jsonl"))
    assert child.prefix == "bug-fix/tdd"
    assert root.prefix == "bug-fix"


def test_open_session_of_a_child_run_reads_prefix_parent_and_depth(
    committed_project: Path,
) -> None:
    write_pipeline(
        committed_project,
        {
            "name": "tdd",
            "phases": [{"id": "red", "actor": "machine", "with": {"command": "true"}}],
        },
    )
    git("add", "-A", cwd=committed_project)
    git("commit", "-m", "tdd", cwd=committed_project)
    commit = head_commit(committed_project)
    logs = committed_project / ".lasagna" / "runs"
    logs.mkdir(parents=True, exist_ok=True)
    for name in ("bug-fix_03.jsonl", "bug-fix_03.tdd.1.jsonl"):
        text = (FIXTURES / name).read_text(encoding="utf-8")
        (logs / name).write_text(text.replace("a1b2c3d", commit), encoding="utf-8")
    with open_session(committed_project, "bug-fix_03.tdd.1") as session:
        ctx = session.ctx
        assert ctx.prefix == "bug-fix/tdd"
        assert ctx.parent == ("bug-fix_03", "bug-fix/tdd")
        assert ctx.depth == 1
        assert RunEnv(ctx, session.writer, run_shell, "linux").full("red") == (
            "bug-fix/tdd/red"
        )
    shutil.rmtree(logs)


def test_resolve_phase_of_a_bare_id_in_a_child_tree(tmp_path: Path) -> None:
    logs = tmp_path / ".lasagna" / "runs"
    logs.mkdir(parents=True)
    for name in ("bug-fix_03.jsonl", "bug-fix_03.tdd.1.jsonl"):
        shutil.copy(FIXTURES / name, logs / name)
    child = load_run_tree(tmp_path, "bug-fix_03.tdd.1", definition_loader=None)
    assert resolve_phase(child, "red") == "bug-fix/tdd/red"
    assert resolve_phase(child, "bug-fix/tdd/green") == "bug-fix/tdd/green"
