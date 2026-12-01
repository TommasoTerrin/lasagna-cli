"""Open an existing run for a command that advances it (`decide`, `phase *`)."""

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from lasagna_cli.definition import snapshot_project
from lasagna_cli.engine import RunContext
from lasagna_cli.eventlog import EventWriter, read_events
from lasagna_cli.locking import FileLock, LockBusyError, LockSet
from lasagna_cli.runs import run_lock_path, run_log_path
from lasagna_cli.state import RunState, derive_state


class RunBusyError(Exception):
    """Another command holds the lock of the run."""


@dataclass
class Session:
    ctx: RunContext
    writer: EventWriter

    def state(self) -> RunState:
        return derive_state(read_events(self.writer.path))


@contextmanager
def open_writer(root: Path, run_id: str) -> Iterator[EventWriter]:
    """Take the run lock and yield a writer for its log.

    Raises `RunBusyError` when the lock is held elsewhere.
    """
    lock = FileLock(run_lock_path(root, run_id))
    try:
        lock.acquire()
    except LockBusyError:
        raise RunBusyError(run_id) from None
    try:
        yield EventWriter(run_log_path(root, run_id), run_id, lock)
    finally:
        lock.release()


@contextmanager
def _session_of(root: Path, run_id: str, writer: EventWriter) -> Iterator[Session]:
    """The session of a run whose lock is held: definition from the recorded commit."""
    first = read_events(writer.path)[0]
    parent = first.get("parent")
    with snapshot_project(root, first["definition"]) as snapshot:
        ctx = RunContext(
            root=root,
            run_id=run_id,
            pipeline=snapshot.pipelines[first["pipeline"]],
            project=snapshot,
            worktree=root / first["worktree"],
            inputs=dict(first["inputs"]),
            base_commit=first["base_commit"],
            bind=dict(first.get("bind", {})),
            prefix=parent["phase"] if parent else "",
            parent=(parent["run"], parent["phase"]) if parent else None,
            depth=_depth(root, parent),
        )
        yield Session(ctx, writer)


@contextmanager
def open_session(root: Path, run_id: str) -> Iterator[Session]:
    """Open a run to advance it: lock, writer, definition from the recorded commit."""
    with open_writer(root, run_id) as writer, _session_of(root, run_id, writer) as s:
        yield s


@contextmanager
def open_chain(root: Path, run_id: str, locks: LockSet) -> Iterator[list[Session]]:
    """Sessions from the root run down to `run_id`, locks taken in that order.

    The locks stay in `locks`, which the caller releases. Raises `RunBusyError`
    when one of them is held by another process.
    """
    ids = [run_id]
    parent = read_events(run_log_path(root, run_id))[0].get("parent")
    while parent:
        ids.insert(0, parent["run"])
        parent = read_events(run_log_path(root, parent["run"]))[0].get("parent")
    with ExitStack() as stack:
        sessions: list[Session] = []
        for rid in ids:
            try:
                lock = locks.acquire(rid)
            except LockBusyError:
                raise RunBusyError(rid) from None
            writer = EventWriter(run_log_path(root, rid), rid, lock)
            sessions.append(stack.enter_context(_session_of(root, rid, writer)))
        yield sessions


def _depth(root: Path, parent: dict | None) -> int:
    """Number of ancestors of a run, from the `parent` of its first event."""
    depth = 0
    while parent:
        depth += 1
        parent = read_events(run_log_path(root, parent["run"]))[0].get("parent")
    return depth
