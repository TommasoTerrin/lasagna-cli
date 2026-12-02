"""The replay and scheduling rules that let a failed run be resumed (no git)."""

from pathlib import Path

import pytest
from conftest import ev, run_started, write_pipeline

from lasagna_cli.flow import DecideRoute, Execute, next_step
from lasagna_cli.loader import load_project
from lasagna_cli.model import Pipeline
from lasagna_cli.state import PhaseState, RunState, derive_state


def build(project: Path) -> Pipeline:
    phases = [
        {"id": "a", "actor": "machine", "with": {"command": "true"}},
        {"id": "b", "actor": "machine", "needs": ["a"], "with": {"command": "true"}},
        {"id": "c", "actor": "machine", "needs": ["a"], "with": {"command": "true"}},
    ]
    phases[0]["route"] = {"by": "human"}
    write_pipeline(project, {"name": "p", "phases": phases})
    return load_project(project).pipelines["p"]


def state(*events: tuple[str, dict]) -> RunState:
    log = [run_started()]
    for seq, (kind, fields) in enumerate(events, start=2):
        log.append(ev("p_01", seq, kind, **fields))
    return derive_state(log)


def phase_of(run: RunState, name: str) -> PhaseState:
    return next(p for p in run.phases if p.phase == name)


def started(iteration: int = 1) -> tuple[str, dict]:
    fields = {"phase": "p/a", "actor": "machine", "mode": "headless"}
    return "phase_started", {**fields, "iteration": iteration}


def completed() -> tuple[str, dict]:
    fields = {"outputs": {}, "commit": None, "duration_ms": 1}
    return "phase_completed", {"phase": "p/a", **fields}


def failed(reason: str = "exit_code") -> tuple[str, dict]:
    return "phase_failed", {"phase": "p/a", "reason": reason, "detail": "x"}


def run_failed() -> tuple[str, dict]:
    return "run_completed", {"status": "failed", "outputs": {}}


def resumed() -> tuple[str, dict]:
    return "run_resumed", {"by": "human"}


def decision(kind: str, value: str) -> tuple[str, dict]:
    return "decision", {"phase": "p/a", "kind": kind, "by": "human", "value": value}


def test_a_resumed_run_is_running_and_its_phase_stays_failed() -> None:
    run = state(started(), run_failed(), resumed(), failed("interrupted"))
    assert run.status == "running"
    assert phase_of(run, "p/a").state == "failed"
    assert phase_of(run, "p/a").reason == "interrupted"


def test_the_failed_phase_of_a_resumed_run_is_executed_again(project: Path) -> None:
    pipeline = build(project)
    run = state(started(), run_failed(), resumed(), failed("interrupted"))
    assert next_step(pipeline, run) == Execute("a")


def test_a_failed_run_still_blocks(project: Path) -> None:
    pipeline = build(project)
    run = state(started(), failed(), run_failed())
    with pytest.raises(ValueError, match="failed phase"):
        next_step(pipeline, run)


def test_a_phase_failed_before_run_completed_is_executed_again(
    project: Path,
) -> None:
    """The process died between `phase_failed` and `run_completed`."""
    pipeline = build(project)
    assert next_step(pipeline, state(started(), failed())) == Execute("a")


def test_a_phase_that_never_completed_is_not_marked_completed() -> None:
    run = state(started(), failed(), run_failed(), resumed())
    assert phase_of(run, "p/a").completed is False


def test_a_failed_route_leaves_the_phase_completed_and_only_the_route_repeats(
    project: Path,
) -> None:
    pipeline = build(project)
    events = (started(), completed(), failed("invalid_decision"), run_failed())
    assert phase_of(state(*events), "p/a").completed is True
    run = state(*events, resumed())
    assert phase_of(run, "p/a").state == "failed"
    assert phase_of(run, "p/a").completed is True
    assert next_step(pipeline, run) == DecideRoute("a")


def test_a_new_start_clears_completed() -> None:
    run = state(started(), completed(), failed("x"), resumed(), started())
    assert phase_of(run, "p/a").completed is False
    assert phase_of(run, "p/a").state == "running"


def test_a_recorded_trigger_decision_survives_the_retry() -> None:
    run = state(
        decision("trigger", "start"),
        started(),
        failed(),
        run_failed(),
        resumed(),
        started(),
    )
    assert [(d.kind, d.value) for d in phase_of(run, "p/a").decisions] == [
        ("trigger", "start")
    ]


def test_loop_decisions_of_a_failed_attempt_go_when_iteration_1_starts() -> None:
    run = state(
        started(1),
        decision("loop", "continue"),
        started(2),
        failed(),
        run_failed(),
        resumed(),
        started(1),
    )
    assert phase_of(run, "p/a").decisions == ()


def test_loop_decisions_stay_across_iteration_2_of_the_same_attempt() -> None:
    run = state(started(1), decision("loop", "continue"), started(2))
    assert [d.kind for d in phase_of(run, "p/a").decisions] == ["loop"]


def test_loop_decisions_stay_when_a_sub_pipeline_phase_is_retried() -> None:
    """A retried sub-pipeline phase reuses its child and its iteration."""
    fields = {"phase": "p/a", "pipeline": "sub", "mode": "pipeline", "inputs": {}}
    start = ("phase_started", {**fields, "iteration": 1, "child_run": "p_01.a.1"})
    run = state(
        start,
        decision("loop", "continue"),
        failed("interrupted"),
        run_failed(),
        resumed(),
        start,
    )
    assert [d.kind for d in phase_of(run, "p/a").decisions] == ["loop"]
