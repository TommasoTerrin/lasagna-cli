"""`lasagna resume` through sub-pipelines (PROTOCOL section 8, "Ripresa")."""

from pathlib import Path

import pytest
from conftest import (
    drive_run,
    git,
    invoke,
    make_log,
    plain,
    write_pipeline,
)

import lasagna_cli.subpipelines as subpipelines_module
from lasagna_cli.eventlog import EventWriter, read_events
from lasagna_cli.locking import FileLock
from lasagna_cli.runs import run_lock_path, run_log_path
from lasagna_cli.shell import to_bash_path

GROW = "echo x >> lines.txt"  # appends to a file the earlier iterations made
THREE = "test $(wc -l < lines.txt) -ge 3"


def machine(phase_id: str, command: str = "true", *needs: str, **extra) -> dict:
    phase: dict = {"id": phase_id, "actor": "machine", "with": {"command": command}}
    if needs:
        phase["needs"] = list(needs)
    phase.update(extra)
    return phase


def sub_phase(phase_id: str, pipeline: str, *needs: str, **extra) -> dict:
    phase: dict = {"id": phase_id, "pipeline": pipeline}
    if needs:
        phase["needs"] = list(needs)
    phase.update(extra)
    return phase


def loop_phase(until: dict, max_iterations: int = 5) -> dict:
    loop = {"max_iterations": max_iterations, "until": until}
    return {"id": "s", "pipeline": "sub", "loop": loop}


def setup(root: Path, parent: list[dict], child: list[dict] | None = None) -> None:
    write_pipeline(root, {"name": "sub", "phases": child or [machine("make")]})
    write_pipeline(root, {"name": "p", "phases": parent})
    git("add", "-A", cwd=root)
    git("commit", "-m", "pipelines", cwd=root)


def mark(tmp_path: Path, name: str) -> tuple[Path, str]:
    """A marker file outside the repository: (path, bash path)."""
    path = tmp_path / "markers" / name
    path.parent.mkdir(exist_ok=True)
    return path, to_bash_path(path)


def flaky(marker: str) -> str:
    """Fails once, leaving a stray file, until the marker exists."""
    return (
        f"if [ -e {marker} ]; then echo ok > ok.txt; "
        f"else touch {marker}; echo stray > stray.txt; exit 1; fi"
    )


def events(root: Path, run_id: str = "p_01") -> list[dict]:
    return read_events(run_log_path(root, run_id))


def kinds(root: Path, run_id: str = "p_01") -> list[str]:
    return [e["event"] for e in events(root, run_id)]


def cli(monkeypatch: pytest.MonkeyPatch, root: Path, *args: str):
    monkeypatch.chdir(root)
    return invoke(*args)


def worktree(root: Path, run_id: str = "p_01") -> Path:
    return root / ".lasagna" / "worktrees" / run_id


def append(root: Path, run_id: str, *items: tuple[str, dict]) -> None:
    """Append events to a log as a command would (no engine involved)."""
    lock = FileLock(run_lock_path(root, run_id))
    lock.acquire()
    try:
        writer = EventWriter(run_log_path(root, run_id), run_id, lock)
        for kind, fields in items:
            writer.append(kind, **fields)
    finally:
        lock.release()


def lines(root: Path, run_id: str = "p_01") -> list[str]:
    path = worktree(root, run_id) / "lines.txt"
    return path.read_text(encoding="utf-8").split()


def merges(root: Path, run_id: str = "p_01") -> int:
    return int(git("rev-list", "--merges", "--count", f"lasagna/{run_id}", cwd=root))


# -- a failed child ----------------------------------------------------------------


def test_resume_reruns_only_the_failed_phase_of_the_child_and_merges(
    committed_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = committed_project
    counter, count = mark(tmp_path, "count")
    _, marker = mark(tmp_path, "two")
    setup(
        root,
        [sub_phase("s", "sub"), machine("after", "echo a > after.txt", "s")],
        [
            machine("one", f"echo run >> {count}; echo 1 > one.txt"),
            machine("two", flaky(marker), "one"),
        ],
    )
    assert cli(monkeypatch, root, "start", "p").exit_code == 1
    child = "p_01.s.1"

    refused = cli(monkeypatch, root, "resume", child)
    assert refused.exit_code == 2 and "'p_01'" in plain(refused.output)

    result = cli(monkeypatch, root, "resume", "p_01")
    assert result.exit_code == 0, result.output
    assert "run_resumed" in kinds(root, child)
    assert counter.read_text(encoding="utf-8").splitlines() == ["run"]  # `one` once
    started = [
        (e["iteration"], e["child_run"])
        for e in events(root)
        if e["event"] == "phase_started" and e["phase"] == "p/s"
    ]
    assert started == [(1, child), (1, child)]  # same child, same iteration
    assert not run_log_path(root, "p_01.s.2").exists()
    assert (worktree(root) / "one.txt").exists() and (
        worktree(root) / "ok.txt"
    ).exists()
    assert (worktree(root) / "after.txt").exists()
    assert events(root)[-1]["status"] == "done"
    assert events(root, child)[-1]["status"] == "done"


def test_resume_after_ctrl_c_inside_a_child(
    committed_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = committed_project
    setup(root, [sub_phase("s", "sub")], [machine("make", "echo m > m.txt")])

    def interrupt(command, **kwargs):
        raise KeyboardInterrupt

    assert drive_run(root, "p", runner=interrupt).code == 130
    result = cli(monkeypatch, root, "resume")
    assert result.exit_code == 0, result.output
    assert (worktree(root) / "m.txt").exists()
    assert events(root, "p_01.s.1")[-1]["status"] == "done"


def test_resume_goes_down_three_levels(
    committed_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = committed_project
    _, marker = mark(tmp_path, "leaf")
    write_pipeline(root, {"name": "c", "phases": [machine("leaf", flaky(marker))]})
    write_pipeline(root, {"name": "b", "phases": [sub_phase("c", "c")]})
    write_pipeline(root, {"name": "a", "phases": [sub_phase("b", "b")]})
    git("add", "-A", cwd=root)
    git("commit", "-m", "pipelines", cwd=root)
    assert cli(monkeypatch, root, "start", "a").exit_code == 1

    result = cli(monkeypatch, root, "resume", "a_01")
    assert result.exit_code == 0, result.output
    for run_id in ("a_01", "a_01.b.1", "a_01.b.1.c.1"):
        assert "run_resumed" in kinds(root, run_id), run_id
        assert events(root, run_id)[-1]["status"] == "done", run_id
    assert (worktree(root, "a_01") / "ok.txt").exists()


def test_a_child_left_running_by_a_dead_process_is_prepared_too(
    committed_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = committed_project
    setup(root, [sub_phase("s", "sub")], [machine("make", "echo m > m.txt")])

    def dies(command, **kwargs):
        raise SystemExit  # nothing closes the child or the parent

    with pytest.raises(SystemExit):
        drive_run(root, "p", runner=dies)
    assert "run_completed" not in kinds(root, "p_01.s.1")

    result = cli(monkeypatch, root, "resume")
    assert result.exit_code == 0, result.output
    child = events(root, "p_01.s.1")
    assert [e["event"] for e in child].count("run_resumed") == 1
    assert any(
        e["event"] == "phase_failed" and e["reason"] == "interrupted" for e in child
    )
    assert child[-1]["status"] == "done"


def test_a_child_log_that_does_not_exist_yet_is_created_with_the_same_id(
    committed_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = committed_project
    setup(root, [sub_phase("s", "sub")], [machine("make", "echo m > m.txt")])

    def dies(*args, **kwargs):
        raise SystemExit  # between the parent's phase_started and run_started

    with monkeypatch.context() as patched:
        patched.setattr(subpipelines_module, "begin_run", dies)
        with pytest.raises(SystemExit):
            drive_run(root, "p")
    assert not run_log_path(root, "p_01.s.1").exists()

    result = cli(monkeypatch, root, "resume")
    assert result.exit_code == 0, result.output
    assert events(root, "p_01.s.1")[0]["event"] == "run_started"
    assert not run_log_path(root, "p_01.s.2").exists()
    assert (worktree(root) / "m.txt").exists()


# -- merge failures --------------------------------------------------------------


def conflicting(root: Path, tmp_path: Path, monkeypatch) -> str:
    """A run whose merge conflicts; returns the bash path of the child's counter."""
    _, count = mark(tmp_path, "count")
    setup(
        root,
        [sub_phase("s", "sub")],
        [
            {"id": "h", "actor": "human", "with": {"instructions": "wait"}},
            machine("make", f"echo run >> {count}; echo child > x.txt", "h"),
        ],
    )
    assert cli(monkeypatch, root, "start", "p").exit_code == 3
    parent = worktree(root)
    (parent / "x.txt").write_text("parent\n", encoding="utf-8")
    git("add", "-A", cwd=parent)
    git("commit", "-m", "manual", cwd=parent)
    assert invoke("phase", "done", "p_01.s.1", "h").exit_code == 1
    assert events(root)[-2]["reason"] == "merge_conflict"
    return count


def test_after_a_merge_conflict_resume_retries_only_the_merge(
    committed_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = committed_project
    conflicting(root, tmp_path, monkeypatch)
    counter = tmp_path / "markers" / "count"
    parent = worktree(root)
    (parent / "x.txt").write_bytes(b"child\n")  # the person resolves (LF, as bash)
    git("add", "-A", cwd=parent)
    git("commit", "-m", "resolve", cwd=parent)

    result = cli(monkeypatch, root, "resume")
    assert result.exit_code == 0, result.output
    assert counter.read_text(encoding="utf-8").splitlines() == ["run"]  # not re-run
    subjects = git("log", "--format=%s", cwd=parent).splitlines()
    assert "resolve" in subjects and "manual" in subjects  # their commits survive
    done = next(e for e in events(root) if e["event"] == "phase_completed")
    assert done["commit"] == git("rev-parse", "HEAD", cwd=parent)
    assert len(git("rev-list", "--parents", "-n", "1", "HEAD", cwd=parent).split()) == 3


def test_a_merge_conflict_that_is_still_there_fails_again(
    committed_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = committed_project
    conflicting(root, tmp_path, monkeypatch)
    parent = worktree(root)
    before = git("rev-parse", "HEAD", cwd=parent)

    result = cli(monkeypatch, root, "resume")
    assert result.exit_code == 1, result.output
    assert events(root)[-2]["reason"] == "merge_conflict"
    assert git("rev-parse", "HEAD", cwd=parent) == before  # "manual" is still there


def test_a_branch_the_person_merged_by_hand_completes_with_the_head_commit(
    committed_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = committed_project
    conflicting(root, tmp_path, monkeypatch)
    parent = worktree(root)
    branch = events(root, "p_01.s.1")[0]["branch"]
    git("merge", "-X", "theirs", "-m", "by hand", branch, cwd=parent)
    head = git("rev-parse", "HEAD", cwd=parent)

    result = cli(monkeypatch, root, "resume")
    assert result.exit_code == 0, result.output
    done = next(e for e in events(root) if e["event"] == "phase_completed")
    assert done["commit"] == head
    assert git("rev-parse", "HEAD", cwd=parent) == head


@pytest.mark.parametrize("merged", [True, False], ids=["merged", "not-merged"])
def test_a_done_child_whose_merge_was_never_recorded_is_merged(
    committed_project: Path, monkeypatch: pytest.MonkeyPatch, merged: bool
) -> None:
    root = committed_project
    setup(root, [sub_phase("s", "sub")], [machine("make", "echo m > m.txt")])
    assert cli(monkeypatch, root, "start", "p").exit_code == 0
    log = events(root)
    cut = next(i for i, e in enumerate(log) if e["event"] == "phase_started")
    make_log(root, "p_01", log[: cut + 1])  # the process died before recording
    if not merged:
        base = events(root, "p_01.s.1")[0]["base_commit"]
        git("reset", "--hard", base, cwd=worktree(root))

    result = cli(monkeypatch, root, "resume")
    assert result.exit_code == 0, result.output
    done = next(e for e in events(root) if e["event"] == "phase_completed")
    assert done["commit"] == git("rev-parse", "HEAD", cwd=worktree(root))
    assert (worktree(root) / "m.txt").exists()
    assert merges(root) == 1


# -- loops on sub-pipeline phases ---------------------------------------------------


def test_a_loop_interrupted_in_iteration_3_restarts_in_iteration_3(
    committed_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = committed_project
    setup(
        root,
        [loop_phase({"by": "machine", "check": THREE})],
        [machine("add", GROW)],
    )

    def runner(command, **kwargs):
        from lasagna_cli.runner import run_shell

        done = Path(kwargs["cwd"]) / "lines.txt"
        if command == GROW and done.exists() and len(done.read_text().split()) == 2:
            raise KeyboardInterrupt
        return run_shell(command, **kwargs)

    assert drive_run(root, "p", runner=runner).code == 130
    result = cli(monkeypatch, root, "resume")
    assert result.exit_code == 0, result.output

    started = [
        (e["iteration"], e["child_run"])
        for e in events(root)
        if e["event"] == "phase_started"
    ]
    assert started == [
        (1, "p_01.s.1"),
        (2, "p_01.s.2"),
        (3, "p_01.s.3"),
        (3, "p_01.s.3"),  # the retry reuses the child of iteration 3
    ]
    assert not run_log_path(root, "p_01.s.4").exists()
    assert lines(root) == ["x", "x", "x"]
    assert merges(root) == 3  # iterations 1 and 2 stayed merged


def loop_waiting(root: Path, monkeypatch) -> None:
    """A loop with a human `until`, stopped at its first wait (iteration 1 merged)."""
    setup(root, [loop_phase({"by": "human"})], [machine("add", GROW)])
    assert cli(monkeypatch, root, "start", "p").exit_code == 3
    assert events(root)[-1]["event"] == "phase_waiting"


def decision(value: str) -> tuple[str, dict]:
    fields = {"phase": "p/s", "kind": "loop", "by": "human", "value": value}
    return "decision", fields


def next_start(iteration: int) -> tuple[str, dict]:
    fields = {
        "phase": "p/s",
        "pipeline": "sub",
        "mode": "pipeline",
        "iteration": iteration,
        "inputs": {},
        "child_run": f"p_01.s.{iteration}",
    }
    return "phase_started", fields


@pytest.mark.parametrize("cut", ["before-decision", "after-decision", "after-start"])
def test_an_interruption_between_the_merge_of_n_and_the_start_of_n_plus_1(
    committed_project: Path, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    root = committed_project
    loop_waiting(root, monkeypatch)
    log = events(root)
    if cut == "before-decision":
        make_log(root, "p_01", log[:-1])  # died before recording the wait
    elif cut == "after-decision":
        append(root, "p_01", decision("continue"))
    else:
        append(root, "p_01", decision("continue"), next_start(2))

    result = cli(monkeypatch, root, "resume")
    assert result.exit_code == 3, result.output
    after = events(root)
    resumed = next(i for i, e in enumerate(after) if e["event"] == "run_resumed")
    tail = after[resumed:]
    if cut == "before-decision":
        # the wait of iteration 1 is asked again, the work of iteration 1 is kept
        assert lines(root) == ["x"]
        assert invoke("decide", "p_01", "continue").exit_code == 3
    else:
        # the decision of iteration 1 is honoured, not asked again
        first_wait = next(
            i for i, e in enumerate(tail) if e["event"] == "phase_waiting"
        )
        started = [e for e in tail[:first_wait] if e["event"] == "phase_started"]
        assert [e["iteration"] for e in started][-1] == 2
        assert sum(e["event"] == "phase_waiting" for e in tail) == 1
    assert lines(root) == ["x", "x"]
    assert invoke("decide", "p_01", "stop").exit_code == 0
    assert lines(root) == ["x", "x"]  # no iteration merged twice
    assert merges(root) == 2
    assert events(root)[-1]["status"] == "done"


# -- not losing merges that no event records ----------------------------------------


def test_a_later_failure_does_not_reset_before_the_merges_of_a_loop(
    committed_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = committed_project
    _, marker = mark(tmp_path, "after")
    grow_twice = (
        "if [ -e lines.txt ] && [ $(wc -l < lines.txt) -ge 2 ]; then true; "
        "else echo x >> lines.txt; fi"
    )
    until = {"by": "machine", "check": '[ "$LASAGNA_ITERATION" -ge 3 ]'}
    setup(
        root,
        [loop_phase(until), machine("after", flaky(marker), "s")],
        [machine("add", grow_twice)],
    )
    assert cli(monkeypatch, root, "start", "p").exit_code == 1
    done = next(e for e in events(root) if e["event"] == "phase_completed")
    assert done["commit"] is None  # the last iteration merged nothing

    result = cli(monkeypatch, root, "resume")
    assert result.exit_code == 0, result.output
    assert lines(root) == ["x", "x"]  # the merges of iterations 1 and 2 are kept
    assert (worktree(root) / "ok.txt").exists()
