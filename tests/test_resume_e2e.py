"""`spec-to-code` interrupted or failed, then resumed, with fake agents only."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import git, invoke, make_log, plain
from test_spec_to_code_e2e import IMPLEMENTER, RUN, of_kind, setup

from lasagna_cli.eventlog import read_events
from lasagna_cli.runenv import RunEnv
from lasagna_cli.runs import run_log_path
from lasagna_cli.shell import to_bash_path
from lasagna_cli.state import derive_state

IMPLEMENT = "spec-to-code/implement"


def events(root: Path) -> list[dict]:
    return read_events(run_log_path(root, RUN))


def implementer(tmp_path: Path) -> str:
    """The fake that fails in iteration 2 the first time it gets there."""
    marker = to_bash_path(tmp_path / "failed-once")
    return f'fail-in-2 "{marker}"'


def test_resume_after_a_failed_iteration_restarts_the_phase_at_iteration_1(
    committed_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup(committed_project, tmp_path, implement=implementer(tmp_path))
    monkeypatch.chdir(committed_project)
    base = git("rev-parse", "HEAD", cwd=committed_project)
    assert invoke("start", "spec-to-code").exit_code == 3
    failed = invoke("decide", "start")
    assert failed.exit_code == 1, failed.output
    before = events(committed_project)
    assert before[-2]["event"] == "phase_failed"
    assert (before[-2]["phase"], before[-2]["reason"]) == (IMPLEMENT, "exit_code")
    assert derive_state(before).status == "failed"

    result = invoke("resume")
    assert result.exit_code == 0, result.output
    log = events(committed_project)
    assert derive_state(log).status == "done"
    resumed = next(i for i, e in enumerate(log) if e["event"] == "run_resumed")
    assert [e["event"] for e in log[:resumed]][-2:] == ["phase_failed", "run_completed"]
    again = of_kind(log[resumed:], "phase_started", IMPLEMENT)
    assert [e["iteration"] for e in again] == [1, 2, 3]  # decision 4: from iteration 1
    assert len(of_kind(log, "phase_waiting")) == 1  # the trigger is not asked again

    branch = f"lasagna/{RUN}"
    subjects = git("log", "--format=%s", f"{base}..{branch}", cwd=committed_project)
    assert subjects.splitlines() == [
        f"lasagna({RUN}): {IMPLEMENT}",
        f"lasagna({RUN}): spec-to-code/brainstorm",
    ]
    spec = git("show", f"{branch}:specs/todo-app/spec.md", cwd=committed_project)
    assert spec.count("- [x]") == 3 and "- [ ]" not in spec
    summary = git("show", f"{branch}:specs/todo-app/summary.md", cwd=committed_project)
    assert "0 items left" in summary


def test_a_process_that_dies_after_iteration_1_is_shown_as_interrupted_and_resumes(
    committed_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup(committed_project, tmp_path)
    monkeypatch.chdir(committed_project)
    assert invoke("start", "spec-to-code").exit_code == 3

    real = RunEnv.run_command

    def dies_in_iteration_2(self, command, env, **kwargs):
        if env.get("LASAGNA_PHASE") == IMPLEMENT and env["LASAGNA_ITERATION"] == "2":
            raise KeyboardInterrupt
        return real(self, command, env, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(RunEnv, "run_command", dies_in_iteration_2)
        assert invoke("decide", "start").exit_code == 130
    closed = events(committed_project)
    assert [e["event"] for e in closed[-2:]] == ["phase_failed", "run_completed"]

    # What a process killed in the same place leaves: no closing events.
    make_log(committed_project, RUN, closed[:-2])
    text = plain(invoke("status", RUN).output)
    assert f"interrupted: {IMPLEMENT} (run lasagna resume {RUN})" in text

    result = invoke("resume")
    assert result.exit_code == 0, result.output
    log = events(committed_project)
    assert derive_state(log).status == "done"
    interrupted = [
        e
        for e in of_kind(log, "phase_failed", IMPLEMENT)
        if e["reason"] == "interrupted"
    ]
    assert len(interrupted) == 1
    branch = f"lasagna/{RUN}"
    spec = git("show", f"{branch}:specs/todo-app/spec.md", cwd=committed_project)
    assert spec.count("- [x]") == 3


def test_the_fake_implementer_fails_once_in_iteration_2(tmp_path: Path) -> None:
    """The helper of the first test: it must not fail forever."""
    folder = tmp_path / "spec"
    folder.mkdir()
    (folder / "spec.md").write_text("- [ ] a\n- [ ] b\n- [ ] c\n", encoding="utf-8")
    marker = tmp_path / "once"

    def run(iteration: str) -> int:
        env = {
            **os.environ,
            "LASAGNA_INPUT_SPEC_DIR": str(folder),
            "LASAGNA_ITERATION": iteration,
        }
        command = [sys.executable, str(IMPLEMENTER), "fail-in-2", str(marker)]
        return subprocess.run(command, env=env).returncode

    assert run("1") == 0
    assert run("2") == 1  # the first time in iteration 2
    assert run("2") == 0  # the marker exists now
