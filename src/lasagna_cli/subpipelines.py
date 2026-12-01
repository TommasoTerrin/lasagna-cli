"""Sub-pipeline phases: the child run of a phase (PROTOCOL sections 6, 8, 9).

A phase with `pipeline:` starts a child run with its own log and worktree; its
branch is merged into the parent's when it is done.
"""

from dataclasses import dataclass

from lasagna_cli.eventlog import EventWriter, read_events
from lasagna_cli.gitops import head_commit
from lasagna_cli.ids import child_run_id
from lasagna_cli.locking import LockSet
from lasagna_cli.model import Phase
from lasagna_cli.runenv import EngineError, RunContext, RunEnv
from lasagna_cli.runs import run_log_path
from lasagna_cli.runstart import begin_run


@dataclass
class ChildHandle:
    """A child run just started: its context and the writer of its log."""

    ctx: RunContext
    writer: EventWriter


class ChildRuns:
    """Creates the child runs of the phases of one run."""

    def __init__(self, run: RunEnv, locks: LockSet) -> None:
        self.run = run
        self.locks = locks

    def start(
        self, phase: Phase, inputs: dict[str, str], iteration: int
    ) -> ChildHandle:
        """Begin the child run of `phase` for `iteration` (PROTOCOL sections 8, 9).

        The guard on `limits.max_depth` comes first: `start` validated the depth
        already, so this only protects against a snapshot that was changed by
        hand. It raises before anything is written.
        """
        run = self.run
        ctx = run.ctx
        assert phase.pipeline is not None
        depth = ctx.depth + 1
        limit = ctx.project.config.max_depth
        if depth > limit:
            raise EngineError(
                f"phase '{phase.id}': the sub-pipeline would be at depth {depth}, "
                f"beyond limits.max_depth {limit}"
            )
        child = ctx.project.pipelines[phase.pipeline]
        child_id = child_run_id(ctx.run_id, phase.id, iteration)
        if run_log_path(ctx.root, child_id).exists():
            raise EngineError(f"run '{child_id}' already exists")
        values = dict(inputs)
        for name, spec in child.inputs.items():
            if name not in values and spec.default is not None:
                values[name] = spec.default
        full = run.full(phase.id)
        base_commit = head_commit(ctx.worktree)
        lock = self.locks.acquire(child_id)
        writer, worktree, _ = begin_run(
            ctx.root,
            ctx.project,
            run_id=child_id,
            pipeline=child.name,
            by=ctx.run_id,
            inputs=values,
            parent={"run": ctx.run_id, "phase": full},
            base_commit=base_commit,
            definition=read_events(run.writer.path)[0]["definition"],
            bind=None,
            lock=lock,
        )
        child_ctx = RunContext(
            root=ctx.root,
            run_id=child_id,
            pipeline=child,
            project=ctx.project,
            worktree=worktree,
            inputs=values,
            base_commit=base_commit,
            prefix=full,
            parent=(ctx.run_id, full),
            depth=depth,
        )
        return ChildHandle(child_ctx, writer)
