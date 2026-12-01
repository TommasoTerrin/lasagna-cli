"""Sub-pipeline phases run as child runs and are merged (PROTOCOL sections 6, 8, 9)."""

from pathlib import Path

import pytest
from conftest import (
    drive_run,
    git,
    machine_pipeline,
    write_pipeline,
)
from conftest import invoke as lasagna

import lasagna_cli.subpipelines as subpipelines_module
from lasagna_cli.engine import Engine
from lasagna_cli.eventlog import read_events
from lasagna_cli.gitops import GitError, branch_exists, run_git
from lasagna_cli.locking import FileLock, LockSet
from lasagna_cli.runner import Interrupted
from lasagna_cli.runs import run_lock_path, run_log_path
from lasagna_cli.session import open_chain
from lasagna_cli.state import derive_state


def commit(root: Path) -> None:
    git("add", "-A", cwd=root)
    git("commit", "-m", "pipelines", cwd=root)


def machine(phase_id: str, command: str, *needs: str, **extra) -> dict:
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


def events_of(root: Path, run_id: str) -> list[dict]:
    return read_events(run_log_path(root, run_id))


def kinds(root: Path, run_id: str) -> list[str]:
    return [e["event"] for e in events_of(root, run_id)]


def setup(root: Path, parent_phases: list[dict], child_phases: list[dict], **child):
    write_pipeline(root, {"name": "sub", "phases": child_phases, **child})
    write_pipeline(root, {"name": "p", "phases": parent_phases})
    commit(root)


def test_a_child_run_is_merged_and_its_outputs_reach_the_parent(
    committed_project: Path,
) -> None:
    root = committed_project
    setup(
        root,
        [sub_phase("s", "sub")],
        [
            machine(
                "make",
                'echo made > made.txt; echo "x=1" >> "$LASAGNA_OUTPUT"',
                outputs={"x": {"type": "value"}},
            )
        ],
        outputs={"x": "${{ phases.make.outputs.x }}"},
    )
    result = drive_run(root, "p")
    assert result.code == 0, result.events

    started = next(e for e in result.events if e["event"] == "phase_started")
    assert started["mode"] == "pipeline"
    assert started["pipeline"] == "sub"
    assert started["child_run"] == "p_01.s.1"
    done = next(e for e in result.events if e["event"] == "phase_completed")
    assert done["phase"] == "p/s"
    assert done["outputs"] == {"x": "1"}
    assert done["commit"] and "exit_code" not in done
    assert (result.worktree / "made.txt").is_file()
    parents = git("rev-list", "--parents", "-n", "1", done["commit"], cwd=root).split()
    assert len(parents) == 3  # a merge commit

    child = events_of(root, "p_01.s.1")
    assert child[0]["parent"] == {"run": "p_01", "phase": "p/s"}
    assert child[-1]["event"] == "run_completed" and child[-1]["status"] == "done"
    assert child[1]["phase"] == "p/s/make"
    assert derive_state(child).status == "done"
    assert "run_completed" == result.kinds()[-1]


def test_a_child_that_wrote_nothing_gives_a_null_commit_and_no_merge_commit(
    committed_project: Path,
) -> None:
    root = committed_project
    setup(root, [sub_phase("s", "sub")], [machine("make", "true")])
    result = drive_run(root, "p")
    assert result.code == 0
    done = next(e for e in result.events if e["event"] == "phase_completed")
    assert done["commit"] is None


def test_the_worktree_of_a_merged_child_is_removed_and_its_branch_stays(
    committed_project: Path,
) -> None:
    root = committed_project
    setup(root, [sub_phase("s", "sub")], [machine("make", "echo m > m.txt")])
    result = drive_run(root, "p")
    assert result.code == 0
    child = events_of(root, "p_01.s.1")[0]
    assert not (root / child["worktree"]).exists()
    assert branch_exists(root, child["branch"])
    assert FileLock.is_free(run_lock_path(root, "p_01.s.1"))


@pytest.mark.parametrize(
    "error",
    [GitError("git worktree remove failed: file in use"), PermissionError("in use")],
    ids=["git-error", "os-error"],
)
def test_a_worktree_that_cannot_be_removed_after_the_merge_is_only_a_warning(
    committed_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
) -> None:
    root = committed_project
    setup(root, [sub_phase("s", "sub")], [machine("make", "echo m > m.txt")])

    def locked(root: Path, path: Path) -> None:
        raise error

    monkeypatch.setattr(subpipelines_module, "remove_worktree", locked)
    result = drive_run(root, "p")
    assert result.code == 0, result.events
    done = next(e for e in result.events if e["event"] == "phase_completed")
    assert done["phase"] == "p/s" and done["commit"]
    assert (result.worktree / "m.txt").is_file()
    warning = capsys.readouterr().err
    assert "warning" in warning and "p_01.s.1" in warning
    assert "lasagna clean" in warning
    child = events_of(root, "p_01.s.1")[0]
    assert (root / child["worktree"]).exists()  # left for `lasagna clean`

    monkeypatch.undo()
    monkeypatch.chdir(root)
    cleaned = lasagna("clean", "p_01")
    assert cleaned.exit_code == 0, cleaned.output
    assert not (root / child["worktree"]).exists()
    assert branch_exists(root, child["branch"])


def test_the_child_phases_carry_the_prefix_in_the_environment(
    committed_project: Path,
) -> None:
    root = committed_project
    setup(
        root,
        [sub_phase("s", "sub")],
        [machine("make", 'echo "$LASAGNA_PHASE" > phase.txt')],
    )
    result = drive_run(root, "p")
    assert result.code == 0
    assert (result.worktree / "phase.txt").read_text().strip() == "p/s/make"


def test_a_later_parent_phase_reads_the_outputs_of_the_child(
    committed_project: Path,
) -> None:
    root = committed_project
    setup(
        root,
        [
            sub_phase("s", "sub"),
            machine(
                "after",
                'echo "$LASAGNA_INPUT_V" > got.txt',
                "s",
                inputs={"v": "${{ phases.s.outputs.x }}"},
            ),
        ],
        [
            machine(
                "make",
                'echo "x=7" >> "$LASAGNA_OUTPUT"',
                outputs={"x": {"type": "value"}},
            )
        ],
        outputs={"x": "${{ phases.make.outputs.x }}"},
    )
    result = drive_run(root, "p")
    assert result.code == 0, result.events
    assert (result.worktree / "got.txt").read_text().strip() == "7"


def test_a_failing_child_phase_fails_the_parent_phase_with_child_failed(
    committed_project: Path,
) -> None:
    root = committed_project
    setup(root, [sub_phase("s", "sub")], [machine("make", "exit 4")])
    result = drive_run(root, "p")
    assert result.code == 1
    failed = next(e for e in result.events if e["event"] == "phase_failed")
    assert failed["phase"] == "p/s" and failed["reason"] == "child_failed"
    assert "p_01.s.1" in failed["detail"] and "p/s/make" in failed["detail"]
    assert result.kinds()[-1] == "run_completed"
    assert result.events[-1]["status"] == "failed"
    assert events_of(root, "p_01.s.1")[-1]["status"] == "failed"
    child = events_of(root, "p_01.s.1")[0]
    assert (root / child["worktree"]).exists()  # kept for inspection


def test_a_child_that_waits_for_a_human_leaves_the_parent_phase_running(
    committed_project: Path,
) -> None:
    root = committed_project
    setup(
        root,
        [sub_phase("s", "sub")],
        [{"id": "h", "actor": "human", "with": {"instructions": "do it"}}],
    )
    result = drive_run(root, "p")
    assert result.code == 3
    state = derive_state(result.events)
    assert state.phases[0].state == "running" and state.phases[0].mode == "pipeline"
    assert "run_completed" not in result.kinds()

    # the human finishes the child's phase; the engine drives again from the root
    with LockSet(root) as locks, open_chain(root, "p_01.s.1", locks) as chain:
        child = chain[-1]
        Engine(child.ctx, child.writer, locks=locks).manual_done("h", {})
        top = chain[0]
        assert Engine(top.ctx, top.writer, locks=locks).drive() == 0
    assert events_of(root, "p_01")[-1]["status"] == "done"
    assert events_of(root, "p_01.s.1")[-1]["status"] == "done"
    assert kinds(root, "p_01").count("phase_started") == 1


def test_a_missing_child_output_fails_the_parent_and_is_not_merged(
    committed_project: Path,
) -> None:
    root = committed_project
    setup(
        root,
        [sub_phase("s", "sub")],
        [machine("make", "echo m > m.txt")],
        outputs={"x": "${{ phases.make.outputs.x }}"},
    )
    result = drive_run(root, "p")
    assert result.code == 1
    failed = next(e for e in result.events if e["event"] == "phase_failed")
    assert failed["reason"] == "missing_output" and "x" in failed["detail"]
    assert not (result.worktree / "m.txt").exists()


def test_a_merge_conflict_fails_the_parent_and_keeps_the_child(
    committed_project: Path,
) -> None:
    root = committed_project
    setup(
        root,
        [sub_phase("s", "sub")],
        [
            {"id": "h", "actor": "human", "with": {"instructions": "wait"}},
            machine("make", "echo child > x.txt", "h"),
        ],
    )
    result = drive_run(root, "p")
    assert result.code == 3
    # someone commits a conflicting change on the parent's branch meanwhile
    (result.worktree / "x.txt").write_text("parent\n", encoding="utf-8")
    git("add", "-A", cwd=result.worktree)
    git("commit", "-m", "manual", cwd=result.worktree)
    before = git("rev-parse", "HEAD", cwd=result.worktree)

    with LockSet(root) as locks, open_chain(root, "p_01.s.1", locks) as chain:
        child = chain[-1]
        Engine(child.ctx, child.writer, locks=locks).manual_done("h", {})
        top = chain[0]
        code = Engine(top.ctx, top.writer, locks=locks).drive()
    assert code == 1
    failed = next(e for e in events_of(root, "p_01") if e["event"] == "phase_failed")
    assert failed["reason"] == "merge_conflict" and failed["detail"]
    assert git("rev-parse", "HEAD", cwd=result.worktree) == before
    assert git("status", "--porcelain", cwd=result.worktree) == ""
    with pytest.raises(GitError):
        run_git(result.worktree, "rev-parse", "-q", "--verify", "MERGE_HEAD")
    child_meta = events_of(root, "p_01.s.1")[0]
    assert (root / child_meta["worktree"]).exists()
    assert branch_exists(root, child_meta["branch"])


def test_ctrl_c_inside_a_child_closes_the_child_then_the_parent(
    committed_project: Path,
) -> None:
    root = committed_project
    setup(root, [sub_phase("s", "sub")], [machine("make", "true")])

    def interrupt(command, **kwargs):
        raise Interrupted

    result = drive_run(root, "p", runner=interrupt)
    assert result.code == 130
    child = events_of(root, "p_01.s.1")
    assert child[-2]["event"] == "phase_failed" and child[-2]["reason"] == "interrupted"
    assert child[-1]["event"] == "run_completed" and child[-1]["status"] == "failed"
    parent = result.events
    assert parent[-2]["event"] == "phase_failed" and parent[-2]["phase"] == "p/s"
    assert parent[-2]["reason"] == "interrupted"
    assert parent[-1]["status"] == "failed"


def test_two_levels_of_nesting_complete_and_one_failure_reaches_the_root(
    committed_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = committed_project
    write_pipeline(root, {"name": "c", "phases": [machine("leaf", "echo l > l.txt")]})
    write_pipeline(root, {"name": "b", "phases": [sub_phase("c", "c")]})
    write_pipeline(root, {"name": "a", "phases": [sub_phase("b", "b")]})
    commit(root)

    acquired: list[str] = []
    real = FileLock.acquire

    def spy(self):
        acquired.append(self.path.name)
        return real(self)

    monkeypatch.setattr(FileLock, "acquire", spy)
    result = drive_run(root, "a")
    monkeypatch.undo()
    assert result.code == 0, result.events
    assert events_of(root, "a_01.b.1.c.1")[0]["parent"] == {
        "run": "a_01.b.1",
        "phase": "a/b/c",
    }
    assert (result.worktree / "l.txt").is_file()
    assert sorted(acquired) == sorted(set(acquired))  # no lock taken twice

    # the same shape with a failing leaf
    machine_pipeline(root, "c", "exit 2")
    commit(root)
    failed = drive_run(root, "a", run_id="a_02")
    assert failed.code == 1
    reason = next(e for e in failed.events if e["event"] == "phase_failed")
    assert reason["reason"] == "child_failed"
    inner = next(e for e in events_of(root, "a_02.b.1") if e["event"] == "phase_failed")
    assert inner["reason"] == "child_failed" and "a_02.b.1.c.1" in inner["detail"]
