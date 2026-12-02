"""`lasagna resume` for runs without sub-pipelines (PROTOCOL section 8)."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import (
    drive_run,
    ev,
    git,
    invoke,
    make_log,
    plain,
    run_started,
    write_agent_actor,
    write_pipeline,
)

from lasagna_cli import engine as engine_module
from lasagna_cli import runstart
from lasagna_cli.eventlog import read_events
from lasagna_cli.gitops import SNAPSHOT_MESSAGE, GitError, remove_worktree
from lasagna_cli.locking import FileLock
from lasagna_cli.resume import last_recorded_commit
from lasagna_cli.runenv import EngineError, RunEnv
from lasagna_cli.runner import run_shell
from lasagna_cli.runs import run_lock_path, run_log_path
from lasagna_cli.shell import to_bash_path


def machine(id: str, command: str = "true", *needs: str, **extra) -> dict:
    phase: dict = {"id": id, "actor": "machine", "with": {"command": command}}
    if needs:
        phase["needs"] = list(needs)
    phase.update(extra)
    return phase


def setup(root: Path, *phases: dict, **pipeline) -> None:
    (root / ".gitignore").write_text("*.log\n", encoding="utf-8", newline="\n")
    write_pipeline(root, {"name": "p", "phases": list(phases), **pipeline})
    git("add", "-A", cwd=root)
    git("commit", "-m", "p", cwd=root)


def mark(tmp_path: Path, name: str) -> tuple[Path, str]:
    """A marker file outside the repository: (path, bash path)."""
    path = tmp_path / "markers" / name
    path.parent.mkdir(exist_ok=True)
    return path, to_bash_path(path)


def flaky(marker: str) -> str:
    """Fails (once, leaving a stray file) until the marker exists."""
    return (
        f"if [ -e {marker} ]; then echo ok > ok.txt; "
        f"else touch {marker}; echo stray > stray.txt; echo x > run.log; "
        "exit 1; fi"
    )


def events(root: Path, run_id: str = "p_01") -> list[dict]:
    return read_events(run_log_path(root, run_id))


def kinds(root: Path, run_id: str = "p_01") -> list[str]:
    return [e["event"] for e in events(root, run_id)]


def cli(monkeypatch: pytest.MonkeyPatch, root: Path, *args: str):
    monkeypatch.chdir(root)
    return invoke(*args)


def worktree(root: Path) -> Path:
    return root / ".lasagna" / "worktrees" / "p_01"


# -- pure helpers ----------------------------------------------------------------


def test_last_recorded_commit_is_the_last_non_null_commit() -> None:
    log = [
        run_started(base_commit="base"),
        ev("p_01", 2, "phase_completed", phase="p/a", commit="c1"),
        ev("p_01", 3, "phase_completed", phase="p/b", commit=None),
    ]
    assert last_recorded_commit(log) == "c1"


def test_last_recorded_commit_falls_back_to_the_base_commit() -> None:
    log = [
        run_started(base_commit="base"),
        ev("p_01", 2, "phase_completed", phase="p/a", commit=None),
    ]
    assert last_recorded_commit(log) == "base"
    assert last_recorded_commit(log[:1]) == "base"


def test_the_duration_of_a_resumed_phase_starts_at_its_latest_iteration_1(
    tmp_path: Path,
) -> None:
    def started(seq: int, iteration: int) -> dict:
        fields = {"phase": "p/a", "actor": "machine", "mode": "headless"}
        fields["iteration"] = iteration
        return ev("p_01", seq, "phase_started", **fields)

    log = make_log(
        tmp_path,
        "p_01",
        [run_started(), started(2, 1), started(3, 2), started(4, 1)],
    )
    run = RunEnv(SimpleNamespace(), SimpleNamespace(path=log), runner=run_shell)
    assert run.started_event("p/a", first=True)["seq"] == 4
    assert run.started_event("p/a")["seq"] == 4


# -- failed runs -----------------------------------------------------------------


def test_a_failed_machine_phase_runs_again_from_a_clean_worktree(
    committed_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, marker = mark(tmp_path, "a")
    setup(committed_project, machine("a", flaky(marker)), machine("b", "true", "a"))
    first = cli(monkeypatch, committed_project, "start", "p")
    assert first.exit_code == 1, first.output
    assert (worktree(committed_project) / "stray.txt").exists()

    result = cli(monkeypatch, committed_project, "resume")
    assert result.exit_code == 0, result.output
    assert not (worktree(committed_project) / "stray.txt").exists()  # reset, clean
    assert (worktree(committed_project) / "run.log").exists()  # ignored: kept
    assert (worktree(committed_project) / "ok.txt").exists()
    log = kinds(committed_project)
    assert log.index("run_resumed") > log.index("run_completed")
    assert log[-1] == "run_completed"
    assert events(committed_project)[-1]["status"] == "done"
    assert "Run p_01: done" in plain(result.output)


def test_an_interrupted_run_resumes_without_a_second_interruption_event(
    committed_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup(committed_project, machine("a", "echo a > a.txt"), machine("b", "true", "a"))

    def runner(command, **kwargs):
        raise KeyboardInterrupt

    result = drive_run(committed_project, "p", runner=runner)
    assert result.code == 130
    result = cli(monkeypatch, committed_project, "resume", "p_01")
    assert result.exit_code == 0, result.output
    interrupted = [
        e
        for e in events(committed_project)
        if e["event"] == "phase_failed" and e["reason"] == "interrupted"
    ]
    assert len(interrupted) == 1
    assert events(committed_project)[-1]["status"] == "done"


def test_a_phase_started_and_nothing_else_is_closed_as_interrupted(
    committed_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup(committed_project, machine("a", "echo a > a.txt"))

    def dies(command, **kwargs):
        raise SystemExit  # the process dies: no event closes the phase

    with pytest.raises(SystemExit):
        drive_run(committed_project, "p", runner=dies)
    assert kinds(committed_project) == ["run_started", "phase_started"]

    result = cli(monkeypatch, committed_project, "resume")
    assert result.exit_code == 0, result.output
    after = kinds(committed_project)[2:]
    assert after[:2] == ["run_resumed", "phase_failed"]
    assert events(committed_project)[3]["reason"] == "interrupted"


def test_an_engine_error_leaves_the_run_interrupted_and_resume_finishes_it(
    committed_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup(committed_project, machine("a"), machine("b", "true", "a"))
    real = engine_module.next_step
    state = {"calls": 0, "armed": True}

    def broken(pipeline, run, prefix=None):
        state["calls"] += 1
        if state["armed"] and state["calls"] == 2:
            raise EngineError("boom")
        return real(pipeline, run, prefix)

    monkeypatch.setattr(engine_module, "next_step", broken)
    first = cli(monkeypatch, committed_project, "start", "p")
    assert first.exit_code == 1
    text = plain(first.output)
    assert "error: boom" in text
    assert "run p_01 was left interrupted; lasagna resume p_01" in text
    assert kinds(committed_project)[-1] == "phase_completed"
    status = json.loads(invoke("status", "p_01", "--json").output)
    assert status["interrupted_run"] == "stopped"

    state["armed"] = False
    result = cli(monkeypatch, committed_project, "resume")
    assert result.exit_code == 0, result.output
    assert events(committed_project)[-1]["status"] == "done"
    assert kinds(committed_project).count("phase_started") == 2


def test_a_recorded_trigger_start_is_not_asked_again(
    committed_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, marker = mark(tmp_path, "a")
    setup(
        committed_project,
        machine("a", flaky(marker), trigger={"by": "human"}),
    )
    assert cli(monkeypatch, committed_project, "start", "p").exit_code == 3
    assert invoke("decide", "p_01", "start").exit_code == 1

    result = cli(monkeypatch, committed_project, "resume")
    assert result.exit_code == 0, result.output
    assert kinds(committed_project).count("phase_waiting") == 1
    triggers = [e for e in events(committed_project) if e["event"] == "decision"]
    assert [d["value"] for d in triggers] == ["start"]


def test_a_failed_route_repeats_only_the_route(
    committed_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    counter, count = mark(tmp_path, "count")
    ok, ok_path = mark(tmp_path, "ok")
    route = {
        "by": "machine",
        "check": f'if [ -e {ok_path} ]; then echo next=b >> "$LASAGNA_OUTPUT"; '
        'else echo next=zzz >> "$LASAGNA_OUTPUT"; fi',
    }
    setup(
        committed_project,
        machine("a", f"echo run >> {count}", route=route),
        machine("b", "echo b > b.txt", "a"),
        machine("c", "true", "a"),
    )
    first = cli(monkeypatch, committed_project, "start", "p")
    assert first.exit_code == 1, first.output
    assert events(committed_project)[-2]["reason"] == "invalid_decision"

    ok.write_text("", encoding="utf-8")
    result = cli(monkeypatch, committed_project, "resume")
    assert result.exit_code == 0, result.output
    assert counter.read_text(encoding="utf-8").splitlines() == ["run"]  # `a` ran once
    assert kinds(committed_project).count("phase_started") == 2  # a, then b
    assert (worktree(committed_project) / "b.txt").exists()


# -- loops -----------------------------------------------------------------------

LOOP = {
    "max_iterations": 5,
    "until": {"by": "machine", "check": '[ "$LASAGNA_ITERATION" -ge 3 ]'},
}


def test_a_loop_interrupted_in_iteration_2_restarts_at_iteration_1(
    committed_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    command = 'echo "it$LASAGNA_ITERATION" >> trace.txt'
    setup(committed_project, machine("a", command, loop=LOOP))

    def runner(command, **kwargs):
        if kwargs["env"]["LASAGNA_ITERATION"] == "2" and "trace.txt" in command:
            raise KeyboardInterrupt
        return run_shell(command, **kwargs)

    assert drive_run(committed_project, "p", runner=runner).code == 130
    result = cli(monkeypatch, committed_project, "resume")
    assert result.exit_code == 0, result.output
    after = events(committed_project)
    index = next(i for i, e in enumerate(after) if e["event"] == "run_resumed")
    restarted = next(e for e in after[index:] if e["event"] == "phase_started")
    assert restarted["iteration"] == 1
    trace = (worktree(committed_project) / "trace.txt").read_text(encoding="utf-8")
    assert trace.split() == ["it1", "it2", "it3"]  # the first attempt was reset


def test_a_human_until_decided_before_the_failure_does_not_break_the_restart(
    committed_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, marker = mark(tmp_path, "it2")
    command = (
        f'if [ "$LASAGNA_ITERATION" = 2 ] && [ ! -e {marker} ]; then '
        f"touch {marker}; exit 1; fi; echo ok >> trace.txt"
    )
    loop = {"max_iterations": 5, "until": {"by": "human"}}
    setup(committed_project, machine("a", command, loop=loop))
    assert cli(monkeypatch, committed_project, "start", "p").exit_code == 3
    assert invoke("decide", "p_01", "continue").exit_code == 1  # iteration 2 fails

    resumed = cli(monkeypatch, committed_project, "resume")
    assert resumed.exit_code == 3, resumed.output  # iteration 1 waits again
    assert invoke("decide", "p_01", "continue").exit_code == 3
    assert invoke("decide", "p_01", "stop").exit_code == 0
    assert events(committed_project)[-1]["status"] == "done"


def test_an_agent_until_interrupted_in_its_decision_leaves_no_snapshot_after_resume(
    committed_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_agent_actor(
        committed_project,
        "judge",
        run='echo stray > stray.txt; echo decision=stop >> "$LASAGNA_OUTPUT"',
    )
    loop = {"max_iterations": 3, "until": {"by": "judge", "prompt": "Done?"}}
    setup(committed_project, machine("a", "echo w > work.txt", loop=loop))
    base = git("rev-parse", "HEAD", cwd=committed_project)

    def runner(command, **kwargs):
        code = run_shell(command, **kwargs)
        if "stray.txt" in command:
            raise KeyboardInterrupt  # after the snapshot commit was made
        return code

    assert drive_run(committed_project, "p", runner=runner).code == 130
    log = git("log", "--format=%s", "lasagna/p_01", cwd=committed_project)
    assert SNAPSHOT_MESSAGE in log.splitlines()

    result = cli(monkeypatch, committed_project, "resume")
    assert result.exit_code == 0, result.output
    log = git("log", "--format=%s", "lasagna/p_01", cwd=committed_project)
    assert SNAPSHOT_MESSAGE not in log.splitlines()
    done = [e for e in events(committed_project) if e["event"] == "phase_completed"]
    parent = git("rev-parse", f"{done[-1]['commit']}^", cwd=committed_project)
    assert parent == base  # the phase commit sits right on the recorded commit


# -- an unfinished start ---------------------------------------------------------


def test_resume_finishes_a_run_whose_worktree_was_never_created(
    committed_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup(committed_project, machine("a", "echo a > a.txt"), machine("b", "true", "a"))

    def refuse(*args, **kwargs):
        raise GitError("git worktree add failed: boom")

    with monkeypatch.context() as patched:
        patched.setattr(runstart, "ensure_worktree", refuse)
        assert cli(patched, committed_project, "start", "p").exit_code != 0
    assert kinds(committed_project) == ["run_started"]

    result = cli(monkeypatch, committed_project, "resume")
    assert result.exit_code == 0, result.output
    assert (worktree(committed_project) / "a.txt").exists()
    base = events(committed_project)[0]["base_commit"]
    tip = git("rev-parse", "lasagna/p_01", cwd=committed_project)
    assert git("merge-base", base, tip, cwd=committed_project) == base


def test_resume_recreates_a_worktree_that_clean_removed(
    committed_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, marker = mark(tmp_path, "a")
    setup(committed_project, machine("a", flaky(marker)))
    assert cli(monkeypatch, committed_project, "start", "p").exit_code == 1
    remove_worktree(committed_project, worktree(committed_project))
    assert not worktree(committed_project).exists()

    result = cli(monkeypatch, committed_project, "resume")
    assert result.exit_code == 0, result.output
    assert (worktree(committed_project) / "ok.txt").exists()


# -- refusals and the RUN argument ------------------------------------------------


def started_failed(root: Path, tmp_path: Path, monkeypatch, name: str = "a") -> None:
    _, marker = mark(tmp_path, name)
    setup(root, machine("a", flaky(marker)))
    assert cli(monkeypatch, root, "start", "p").exit_code == 1


def test_an_unknown_run_exits_2(
    committed_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = cli(monkeypatch, committed_project, "resume", "nope")
    assert result.exit_code == 2
    assert "unknown run 'nope'" in result.output


def test_a_done_run_cannot_be_resumed(
    committed_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup(committed_project, machine("a"))
    assert cli(monkeypatch, committed_project, "start", "p").exit_code == 0
    result = cli(monkeypatch, committed_project, "resume", "p_01")
    assert result.exit_code == 2
    assert "run 'p_01' is done" in plain(result.output)


def test_a_cancelled_run_cannot_be_resumed(
    committed_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup(committed_project, machine("a", trigger={"by": "human"}))
    assert cli(monkeypatch, committed_project, "start", "p").exit_code == 3
    assert invoke("cancel", "p_01").exit_code == 0
    result = cli(monkeypatch, committed_project, "resume", "p_01")
    assert result.exit_code == 2
    assert "run 'p_01' is cancelled" in plain(result.output)


def test_a_waiting_run_points_to_decide_and_phase(
    committed_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup(committed_project, machine("a", trigger={"by": "human"}))
    assert cli(monkeypatch, committed_project, "start", "p").exit_code == 3
    result = cli(monkeypatch, committed_project, "resume", "p_01")
    assert result.exit_code == 2
    text = plain(result.output)
    assert "waiting" in text and "lasagna decide" in text and "lasagna phase" in text


def test_a_run_whose_lock_is_held_cannot_be_resumed(
    committed_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started_failed(committed_project, tmp_path, monkeypatch)
    lock = FileLock(run_lock_path(committed_project, "p_01"))
    lock.acquire()
    try:
        result = cli(monkeypatch, committed_project, "resume", "p_01")
    finally:
        lock.release()
    assert result.exit_code == 2
    assert "run is being advanced by another command" in plain(result.output)
    assert "run_resumed" not in kinds(committed_project)


def test_a_child_id_names_the_root(
    committed_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup(committed_project, machine("a"))
    parent = {"run": "p_01", "phase": "p/sub"}
    make_log(committed_project, "p_01", [run_started()])
    make_log(
        committed_project,
        "p_01.sub.1",
        [run_started(run_id="p_01.sub.1", parent=parent)],
    )
    result = cli(monkeypatch, committed_project, "resume", "p_01.sub.1")
    assert result.exit_code == 2
    assert "child run" in result.output and "'p_01'" in result.output


def test_run_omitted_picks_the_only_resumable_run(
    committed_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started_failed(committed_project, tmp_path, monkeypatch)
    result = cli(monkeypatch, committed_project, "resume")
    assert result.exit_code == 0, result.output
    assert "run_resumed" in kinds(committed_project)


def test_run_omitted_with_nothing_resumable_exits_2(
    committed_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup(committed_project, machine("a"))
    result = cli(monkeypatch, committed_project, "resume")
    assert result.exit_code == 2
    assert "no run is resumable" in plain(result.output)


def test_run_omitted_with_several_resumable_runs_exits_2(
    committed_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, marker = mark(tmp_path, "never")
    setup(committed_project, machine("a", f"touch {marker}.x; exit 1"))
    assert cli(monkeypatch, committed_project, "start", "p").exit_code == 1
    assert invoke("start", "p").exit_code == 1
    result = invoke("resume")
    assert result.exit_code == 2
    text = plain(result.output)
    assert "several runs" in text and "p_01" in text and "p_02" in text
