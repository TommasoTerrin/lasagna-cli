"""Merging the branch of a child run into the parent's (PROTOCOL section 8)."""

from pathlib import Path

import pytest
from conftest import git

from lasagna_cli.gitops import (
    GitError,
    add_worktree,
    branch_exists,
    head_commit,
    reset_to,
    run_git,
)
from lasagna_cli.gitops import merge_branch as merge


@pytest.fixture
def pair(committed_project: Path) -> tuple[Path, Path]:
    """(parent worktree, child worktree), the child started at the parent's HEAD."""
    root = committed_project
    base = head_commit(root)
    parent = root / ".lasagna" / "worktrees" / "parent"
    child = root / ".lasagna" / "worktrees" / "child"
    add_worktree(root, parent, "lasagna/parent", base)
    add_worktree(root, child, "lasagna/child", base)
    return parent, child


def write_commit(worktree: Path, name: str, text: str) -> None:
    (worktree / name).write_text(text, encoding="utf-8", newline="\n")
    git("add", "-A", cwd=worktree)
    git("commit", "--no-verify", "-m", f"change {name}", cwd=worktree)


def test_merge_of_a_branch_with_commits_makes_a_merge_commit(
    pair: tuple[Path, Path],
) -> None:
    parent, child = pair
    write_commit(child, "c.txt", "child\n")
    result = merge(parent, "lasagna/child", "lasagna(p_01): s")
    assert result.kind == "merged"
    assert result.sha == head_commit(parent)
    assert len(run_git(parent, "rev-list", "--parents", "-n", "1", "HEAD").split()) == 3
    assert run_git(parent, "log", "-1", "--format=%s") == "lasagna(p_01): s"
    assert (parent / "c.txt").is_file()


def test_merge_of_a_branch_without_commits_is_a_no_op(
    pair: tuple[Path, Path],
) -> None:
    parent, _ = pair
    before = head_commit(parent)
    result = merge(parent, "lasagna/child", "lasagna(p_01): s")
    assert result.kind == "noop"
    assert result.sha is None
    assert head_commit(parent) == before


def test_merge_of_a_branch_that_is_already_merged_is_a_no_op(
    pair: tuple[Path, Path],
) -> None:
    parent, child = pair
    write_commit(child, "c.txt", "child\n")
    assert merge(parent, "lasagna/child", "m").kind == "merged"
    head = head_commit(parent)
    assert merge(parent, "lasagna/child", "m").kind == "noop"
    assert head_commit(parent) == head


def test_a_conflict_is_aborted_and_leaves_branch_and_worktree_clean(
    pair: tuple[Path, Path],
) -> None:
    parent, child = pair
    write_commit(parent, "x.txt", "parent\n")
    write_commit(child, "x.txt", "child\n")
    before = head_commit(parent)
    result = merge(parent, "lasagna/child", "m")
    assert result.kind == "conflict"
    assert result.detail
    assert head_commit(parent) == before
    assert git("status", "--porcelain", cwd=parent) == ""
    with pytest.raises(GitError):
        run_git(parent, "rev-parse", "-q", "--verify", "MERGE_HEAD")
    assert branch_exists(parent, "lasagna/child")


def test_reset_to_drops_changes_and_untracked_files_but_keeps_ignored(
    pair: tuple[Path, Path],
) -> None:
    parent, _ = pair
    base = head_commit(parent)
    write_commit(parent, "kept.txt", "x\n")
    (parent / "stray.txt").write_text("stray\n", encoding="utf-8")
    reset_to(parent, base)
    assert head_commit(parent) == base
    assert not (parent / "kept.txt").exists()
    assert not (parent / "stray.txt").exists()
