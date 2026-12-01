"""Git through the `git` CLI, always without the local git environment variables.

Git exports `GIT_DIR`, `GIT_INDEX_FILE`, `GIT_WORK_TREE`, ... to its hooks. If
Lasagna is launched from a hook, those variables would point every git call at
the hook's repository, so every call in the package goes through `git_env()`.
"""

import functools
import os
import shutil
import stat
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal


class GitError(Exception):
    """A git command failed; the message holds the command and its stderr."""


def _clean_of_git_vars(base: Mapping[str, str]) -> dict[str, str]:
    return {k: v for k, v in base.items() if not k.upper().startswith("GIT_")}


@functools.cache
def local_git_env_vars() -> frozenset[str]:
    """Names printed by `git rev-parse --local-env-vars`, computed once."""
    # Any GIT_* variable could break this very call, so none is passed on.
    result = subprocess.run(
        ["git", "rev-parse", "--local-env-vars"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=_clean_of_git_vars(os.environ),
        check=True,
    )
    return frozenset(line.strip() for line in result.stdout.splitlines() if line)


def git_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """A copy of `base` (default: the process environment) without local git vars."""
    names = local_git_env_vars()
    source = os.environ if base is None else base
    return {k: v for k, v in source.items() if k not in names}


def _run(cwd: Path, args: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=git_env(),
        )
    except FileNotFoundError:
        raise GitError("git is not installed or not on PATH") from None
    return result


def _raw(cwd: Path, *args: str) -> str:
    result = _run(cwd, args)
    if result.returncode != 0:
        command = "git " + " ".join(args)
        raise GitError(f"{command} failed: {result.stderr.strip()}")
    return result.stdout


def run_git(cwd: Path, *args: str) -> str:
    """Run git in `cwd` and return its stripped stdout; `GitError` on failure."""
    return _raw(cwd, *args).strip()


def list_branches(root: Path, pattern: str) -> list[str]:
    """Local branch names matching a `git branch --list` glob."""
    out = _raw(root, "branch", "--list", "--format=%(refname:short)", pattern)
    return [line.strip() for line in out.splitlines() if line.strip()]


def branch_exists(root: Path, branch: str) -> bool:
    result = _run(root, ("show-ref", "--verify", "--quiet", f"refs/heads/{branch}"))
    return result.returncode == 0


def head_commit(cwd: Path) -> str:
    """Full sha of HEAD."""
    return run_git(cwd, "rev-parse", "HEAD")


def has_identity(cwd: Path) -> bool:
    """True if `user.name` and `user.email` are both set and not empty."""
    for key in ("user.name", "user.email"):
        result = _run(cwd, ("config", "--get", key))
        if result.returncode != 0 or not result.stdout.strip():
            return False
    return True


def lasagna_changes(root: Path) -> list[str]:
    """Porcelain lines for uncommitted changes under `.lasagna/`.

    `--no-optional-locks` keeps this read-only call from fighting an outer
    `git commit` over the index when Lasagna runs inside a hook.
    """
    out = _raw(
        root,
        "--no-optional-locks",
        "status",
        "--porcelain",
        "--untracked-files=all",
        "--",
        ".lasagna",
    )
    return [line for line in out.splitlines() if line.strip()]


def add_worktree(root: Path, path: Path, branch: str, base: str) -> None:
    """Create a worktree at `path` on a new branch started at `base`."""
    _raw(root, "worktree", "add", "-b", branch, str(path), base)


def ensure_worktree(root: Path, path: Path, branch: str, base: str) -> None:
    """Make sure `path` is a worktree on `branch`; create what is missing.

    Idempotent. A directory removed by hand leaves a stale registration, which
    is pruned first. A missing branch is created at `base`. A `path` that exists
    but is not on `branch` is an error.
    """
    _raw(root, "worktree", "prune")
    if path.exists():
        current = _run(path, ("rev-parse", "--abbrev-ref", "HEAD"))
        if current.returncode != 0 or current.stdout.strip() != branch:
            raise GitError(f"{path} exists but is not a worktree on branch {branch}")
        return
    if branch_exists(root, branch):
        _raw(root, "worktree", "add", str(path), branch)
    else:
        add_worktree(root, path, branch, base)


def _make_writable(function, path, _error) -> None:
    os.chmod(path, stat.S_IWRITE)
    function(path)


def remove_worktree(root: Path, path: Path) -> None:
    """Remove a worktree, even with local changes. The branch stays.

    A directory that git does not know (a worktree that was never fully created)
    is deleted as a plain directory.
    """
    try:
        _raw(root, "worktree", "remove", "--force", str(path))
    except GitError:
        if path.exists():
            shutil.rmtree(path, onerror=_make_writable)
        _raw(root, "worktree", "prune")


def commit_all(worktree: Path, message: str) -> str | None:
    """Stage everything and commit it; return the sha, or None if nothing changed."""
    _raw(worktree, "add", "-A")
    if _run(worktree, ("diff", "--cached", "--quiet")).returncode == 0:
        return None
    _raw(worktree, "commit", "--no-verify", "-m", message)
    return head_commit(worktree)


def run_git_bytes(cwd: Path, *args: str) -> bytes:
    """Run git in `cwd` and return its stdout as bytes; `GitError` on failure."""
    try:
        result = subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, env=git_env()
        )
    except FileNotFoundError:
        raise GitError("git is not installed or not on PATH") from None
    if result.returncode != 0:
        stderr = result.stderr.decode("utf-8", errors="replace").strip()
        raise GitError(f"git {' '.join(args)} failed: {stderr}")
    return result.stdout


SNAPSHOT_MESSAGE = "lasagna: snapshot before a decision"


def snapshot_commit(worktree: Path) -> str | None:
    """Commit everything as a temporary snapshot; None when nothing changed."""
    return commit_all(worktree, SNAPSHOT_MESSAGE)


def reset_to(worktree: Path, sha: str) -> None:
    """Bring the worktree back to `sha`: tracked files reset, untracked removed.

    Ignored files (such as the `$LASAGNA_OUTPUT` files) stay: no `-x`.
    """
    _raw(worktree, "reset", "--hard", sha)
    _raw(worktree, "clean", "-fd")


@dataclass(frozen=True)
class MergeResult:
    """`merged` (with the merge commit), `noop` (nothing to merge) or `conflict`."""

    kind: Literal["merged", "noop", "conflict"]
    sha: str | None = None
    detail: str | None = None


def abort_merge(worktree: Path) -> None:
    """`git merge --abort`; errors are ignored (there may be nothing to abort)."""
    _run(worktree, ("merge", "--abort"))


def merge_branch(worktree: Path, branch: str, message: str) -> MergeResult:
    """Merge `branch` into the branch checked out in `worktree`, with a merge commit.

    A branch already contained in HEAD is a no-op. Any failing merge is aborted
    and reported as a conflict with git's output, leaving the worktree clean.
    """
    contained = _run(worktree, ("merge-base", "--is-ancestor", branch, "HEAD"))
    if contained.returncode == 0:
        return MergeResult("noop")
    result = _run(worktree, ("merge", "--no-ff", "--no-verify", "-m", message, branch))
    if result.returncode != 0:
        detail = (result.stdout + result.stderr).strip()
        abort_merge(worktree)
        return MergeResult("conflict", detail=detail)
    return MergeResult("merged", sha=head_commit(worktree))


def drop_snapshot(worktree: Path, base: str) -> None:
    """Remove the snapshot commit, keeping its changes in the worktree."""
    _raw(worktree, "reset", "--mixed", base)
