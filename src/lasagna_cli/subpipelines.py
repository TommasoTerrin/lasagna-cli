"""Sub-pipeline phases: the child run of a phase (PROTOCOL sections 6, 8, 9).

A phase with `pipeline:` starts a child run with its own log and worktree; its
branch is merged into the parent's when it is done.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from lasagna_cli.eventlog import EventWriter, read_events
from lasagna_cli.gitops import head_commit, merge_branch, remove_worktree
from lasagna_cli.ids import child_run_id
from lasagna_cli.locking import LockSet
from lasagna_cli.model import Phase
from lasagna_cli.runenv import EXIT_OK, EXIT_WAITING, EngineError, RunContext, RunEnv
from lasagna_cli.runs import run_log_path
from lasagna_cli.runstart import begin_run
from lasagna_cli.state import PhaseState, RunState, derive_state

# Drives a child run with a nested engine and returns the exit code of `drive()`.
DriveChild = Callable[[RunContext, EventWriter], int]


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

    def reopen(self, phase: Phase, child_id: str) -> ChildHandle:
        """Open the child run that already has a log (its lock, its context)."""
        run = self.run
        ctx = run.ctx
        lock = self.locks.acquire(child_id)
        path = run_log_path(ctx.root, child_id)
        first = read_events(path)[0]
        full = run.full(phase.id)
        child_ctx = RunContext(
            root=ctx.root,
            run_id=child_id,
            pipeline=ctx.project.pipelines[first["pipeline"]],
            project=ctx.project,
            worktree=ctx.root / first["worktree"],
            inputs=dict(first["inputs"]),
            base_commit=first["base_commit"],
            prefix=full,
            parent=(ctx.run_id, full),
            depth=ctx.depth + 1,
        )
        return ChildHandle(child_ctx, EventWriter(path, child_id, lock))


class SubPipelines:
    """Runs a sub-pipeline phase: start or re-enter its child, merge, complete."""

    def __init__(self, run: RunEnv, locks: LockSet, drive_child: DriveChild) -> None:
        self.run = run
        self.locks = locks
        self.children = ChildRuns(run, locks)
        self.drive_child = drive_child

    def run_phase(
        self, phase: Phase, inputs: Mapping[str, str], iteration: int
    ) -> int | None:
        """Start the phase: `phase_started`, then the child run, then the result."""
        run = self.run
        child_id = child_run_id(run.ctx.run_id, phase.id, iteration)
        run.writer.append(
            "phase_started",
            phase=run.full(phase.id),
            pipeline=phase.pipeline,
            mode="pipeline",
            iteration=iteration,
            inputs=dict(inputs),
            child_run=child_id,
        )
        held = self.locks.holds(child_id)
        try:
            handle = self.children.start(phase, dict(inputs), iteration)
            return self._drive(phase, handle)
        finally:
            if not held:
                self.locks.release(child_id)

    def reenter(self, phase: Phase, existing: PhaseState) -> int | None:
        """The phase is running: go on with its child run."""
        run = self.run
        child_id = existing.child_run
        assert child_id is not None
        held = self.locks.holds(child_id)
        try:
            if not run_log_path(run.ctx.root, child_id).exists():
                handle = self.children.start(
                    phase, dict(existing.inputs), existing.iteration or 1
                )
                return self._drive(phase, handle)
            handle = self.children.reopen(phase, child_id)
            state = derive_state(read_events(handle.writer.path))
            if state.status == "done":
                return self._finish(phase, state)
            if state.status in ("failed", "cancelled"):
                return self._child_ended(phase, state)
            return self._drive(phase, handle)
        finally:
            if not held:
                self.locks.release(child_id)

    def _drive(self, phase: Phase, handle: ChildHandle) -> int | None:
        """Drive the child and turn its exit code into the result of the phase."""
        code = self.drive_child(handle.ctx, handle.writer)
        state = derive_state(read_events(handle.writer.path))
        if code == EXIT_OK:
            return self._finish(phase, state)
        if code == EXIT_WAITING:
            return code
        if code == 1:
            return self._child_ended(phase, state)
        raise KeyboardInterrupt

    def _child_ended(self, phase: Phase, child: RunState) -> int | None:
        """The child run failed or was cancelled: the parent phase fails with it.

        A child closed by Ctrl+C (`interrupted`) makes the parent phase
        `interrupted` too, with exit code 130 (PROTOCOL section 8).
        """
        failed = next((p for p in child.phases if p.state == "failed"), None)
        if failed is not None and failed.reason == "interrupted":
            raise KeyboardInterrupt
        where = (
            f"phase {failed.phase} failed ({failed.reason})" if failed else child.status
        )
        return self.run.fail(phase.id, "child_failed", f"{child.run_id}: {where}")

    def _finish(self, phase: Phase, child: RunState) -> int | None:
        """Check the outputs, merge the child's branch, record `phase_completed`."""
        run = self.run
        ctx = run.ctx
        assert phase.pipeline is not None
        declared = ctx.project.pipelines[phase.pipeline].outputs
        missing = [name for name in declared if name not in child.outputs]
        if missing:
            detail = f"{child.run_id} did not provide: {', '.join(missing)}"
            return run.fail(phase.id, "missing_output", detail)
        full = run.full(phase.id)
        merged = merge_branch(
            ctx.worktree, child.branch, f"lasagna({ctx.run_id}): {full}"
        )
        if merged.kind == "conflict":
            return run.fail(phase.id, "merge_conflict", merged.detail)
        remove_worktree(ctx.root, ctx.root / child.worktree)
        run.writer.append(
            "phase_completed",
            phase=full,
            outputs=dict(child.outputs),
            commit=merged.sha,
            duration_ms=run.since_started(full),
        )
        return None
