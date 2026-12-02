"""Resume a failed or interrupted run (PROTOCOL section 8).

Order: `run_resumed`, `phase_failed` `interrupted` for every phase left without a
final event, then the worktree is put back to the last recorded commit. The
engine then runs the failed phase again (`flow` retries it).
"""

from pathlib import Path

from lasagna_cli.eventlog import EventWriter, read_events
from lasagna_cli.gitops import ensure_worktree, reset_to
from lasagna_cli.runenv import RunContext
from lasagna_cli.state import derive_state


def last_recorded_commit(events: list[dict]) -> str:
    """The last non-null `commit` of a `phase_completed`, else the `base_commit`."""
    commit = events[0]["base_commit"]
    for event in events:
        if event["event"] == "phase_completed" and event.get("commit"):
            commit = event["commit"]
    return commit


def prepare_run(
    root: Path, ctx: RunContext, writer: EventWriter, *, by: str = "human"
) -> None:
    """Record the resume, close the interrupted phases, reset the worktree.

    A missing worktree or branch is recreated from the log. A phase that runs a
    sub-pipeline leaves the worktree alone here: what to reset depends on its
    child run (a later step).
    """
    events = read_events(writer.path)
    state = derive_state(events)
    writer.append("run_resumed", by=by)
    for phase in state.phases:
        if phase.state == "running":
            writer.append("phase_failed", phase=phase.phase, reason="interrupted")
    first = events[0]
    ensure_worktree(root, ctx.worktree, first["branch"], first["base_commit"])
    retried = [p for p in state.phases if p.state in ("running", "failed")]
    if not any(p.pipeline is not None and not p.completed for p in retried):
        reset_to(ctx.worktree, last_recorded_commit(events))
