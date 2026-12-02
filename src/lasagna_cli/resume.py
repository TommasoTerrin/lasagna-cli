"""Resume a failed or interrupted run (PROTOCOL section 8).

Order: `run_resumed`, `phase_failed` `interrupted` for every phase left without a
final event, then the worktree is put back to where it must be. The engine then
runs the failed phase again (`flow` retries it).
"""

from collections.abc import Mapping
from pathlib import Path

from lasagna_cli.eventlog import EventWriter, read_events
from lasagna_cli.gitops import ensure_worktree, reset_to
from lasagna_cli.runenv import RunContext
from lasagna_cli.runs import run_log_path
from lasagna_cli.state import PhaseState, derive_state


def last_recorded_commit(
    events: list[dict], child_bases: Mapping[str, str] | None = None
) -> str:
    """The last commit the log records, else the `base_commit`.

    That is the last non-null `commit` of a `phase_completed`. A child run starts
    from the HEAD of its parent, so `child_bases` (child run id -> its
    `base_commit`) also record the merges of the earlier iterations of a loop: a
    last iteration that merged nothing has no commit of its own.
    """
    bases = child_bases or {}
    commit = events[0]["base_commit"]
    for event in events:
        if event["event"] == "phase_completed" and event.get("commit"):
            commit = event["commit"]
        elif event["event"] == "phase_started" and event.get("child_run") in bases:
            commit = bases[event["child_run"]]
    return commit


def reset_target(
    retried: PhaseState | None,
    events: list[dict],
    child_events: list[dict] | None,
    child_bases: Mapping[str, str] | None = None,
) -> str:
    """Where the worktree goes back to: a sha, or "HEAD" to keep every commit.

    A sub-pipeline phase is judged by its child run (`child_events`, None when
    its log does not exist yet). The parent keeps its HEAD when the child is
    done: the merge may already be in it, the commits of an earlier iteration
    must not be lost, and after a `merge_conflict` (which needs a done child) the
    person may have committed the resolution. With a child that failed or was
    interrupted the parent goes back to the `base_commit` of that child. Every
    other case uses the last recorded commit.
    """
    if retried is None or retried.pipeline is None or retried.child_run is None:
        return last_recorded_commit(events, child_bases)
    if child_events is None or derive_state(child_events).status == "done":
        return "HEAD"
    return child_events[0]["base_commit"]


def prepare_run(
    root: Path, ctx: RunContext, writer: EventWriter, *, by: str = "human"
) -> None:
    """Record the resume, close the interrupted phases, reset the worktree.

    A missing worktree or branch is recreated from the log.
    """
    events = read_events(writer.path)
    state = derive_state(events)
    writer.append("run_resumed", by=by)
    for phase in state.phases:
        if phase.state == "running":
            writer.append("phase_failed", phase=phase.phase, reason="interrupted")
    first = events[0]
    ensure_worktree(root, ctx.worktree, first["branch"], first["base_commit"])
    retried = next(
        (
            p
            for p in state.phases
            if p.state in ("running", "failed") and not p.completed
        ),
        None,
    )
    child_events = None
    if retried is not None and retried.child_run is not None:
        child_events = _read_if_there(root, retried.child_run)
    child_bases = _child_bases(root, events)
    reset_to(ctx.worktree, reset_target(retried, events, child_events, child_bases))


def _read_if_there(root: Path, run_id: str) -> list[dict] | None:
    path = run_log_path(root, run_id)
    return read_events(path) if path.is_file() else None


def _child_bases(root: Path, events: list[dict]) -> dict[str, str]:
    """`base_commit` of every child run of this run that has a log."""
    bases: dict[str, str] = {}
    for event in events:
        child = event.get("child_run") if event["event"] == "phase_started" else None
        if child and child not in bases:
            log = _read_if_there(root, child)
            if log:
                bases[child] = log[0]["base_commit"]
    return bases
