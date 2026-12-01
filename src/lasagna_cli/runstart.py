"""Begin a run: `run_started` first, then the worktree (PROTOCOL sections 8, 9).

The log comes first so that every worktree has a log: if creating the worktree
fails, the run is shown as interrupted and `resume` or `clean` can deal with it.
Root runs (`start`) and child runs use the same code.
"""

from pathlib import Path, PurePosixPath

from lasagna_cli.eventlog import EventWriter
from lasagna_cli.gitops import ensure_worktree
from lasagna_cli.locking import FileLock
from lasagna_cli.model import Project
from lasagna_cli.runs import run_log_path


def begin_run(
    root: Path,
    project: Project,
    *,
    run_id: str,
    pipeline: str,
    by: str,
    inputs: dict[str, str],
    parent: dict[str, str] | None,
    base_commit: str,
    definition: str,
    bind: dict[str, str] | None,
    lock: FileLock,
) -> tuple[EventWriter, Path, str]:
    """Append `run_started`, then create the worktree; (writer, worktree, branch).

    A `GitError` from the worktree leaves the log in place.
    """
    config = project.config
    relative = PurePosixPath(config.worktrees_dir.replace("\\", "/")) / run_id
    worktree = root / relative
    branch = f"{config.branch_prefix}{run_id}"
    writer = EventWriter(run_log_path(root, run_id), run_id, lock)
    extra: dict[str, object] = {"bind": bind} if bind else {}
    writer.append(
        "run_started",
        pipeline=pipeline,
        by=by,
        inputs=inputs,
        parent=parent,
        worktree=relative.as_posix(),
        branch=branch,
        base_commit=base_commit,
        definition=definition,
        **extra,
    )
    ensure_worktree(root, worktree, branch, base_commit)
    return writer, worktree, branch
