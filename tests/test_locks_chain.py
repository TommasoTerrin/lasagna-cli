"""One lock set per process, taken from the root run down to the child (PROTOCOL
section 7), and the chain of sessions a command on a child run needs."""

import subprocess
import sys
from pathlib import Path

import pytest
from conftest import git, make_log, run_started, write_pipeline

from lasagna_cli.gitops import head_commit
from lasagna_cli.locking import FileLock, LockBusyError, LockSet
from lasagna_cli.runs import run_lock_path
from lasagna_cli.session import RunBusyError, open_chain

HOLDER = Path(__file__).parent / "helpers" / "hold_lock.py"


def test_acquire_twice_returns_the_same_lock(tmp_path: Path) -> None:
    with LockSet(tmp_path) as locks:
        first = locks.acquire("p_01")
        assert locks.acquire("p_01") is first
        assert not FileLock.is_free(run_lock_path(tmp_path, "p_01"))
    assert FileLock.is_free(run_lock_path(tmp_path, "p_01"))


def test_adopt_registers_a_lock_that_is_already_held(tmp_path: Path) -> None:
    held = FileLock(run_lock_path(tmp_path, "p_01"))
    held.acquire()
    try:
        locks = LockSet(tmp_path)
        locks.adopt("p_01", held)
        assert locks.acquire("p_01") is held
    finally:
        held.release()


def test_a_lock_held_by_another_process_is_busy_and_release_all_frees_the_rest(
    tmp_path: Path,
) -> None:
    other = run_lock_path(tmp_path, "p_01.sub.1")
    other.parent.mkdir(parents=True)
    process = subprocess.Popen(
        [sys.executable, str(HOLDER), str(other)],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout is not None
        assert process.stdout.readline().strip() == "ready"
        locks = LockSet(tmp_path)
        locks.acquire("p_01")
        with pytest.raises(LockBusyError):
            locks.acquire("p_01.sub.1")
        locks.release_all()
        assert FileLock.is_free(run_lock_path(tmp_path, "p_01"))
    finally:
        process.kill()
        process.wait()


def test_open_chain_gives_the_sessions_from_the_root_to_the_child(
    committed_project: Path,
) -> None:
    root = committed_project
    write_pipeline(
        root,
        {
            "name": "sub",
            "phases": [{"id": "make", "actor": "machine", "with": {"command": "true"}}],
        },
    )
    write_pipeline(
        root,
        {
            "name": "p",
            "phases": [{"id": "s", "pipeline": "sub"}],
        },
    )
    git("add", "-A", cwd=root)
    git("commit", "-m", "pipelines", cwd=root)
    commit = head_commit(root)
    make_log(root, "p_01", [run_started("p_01", "p", definition=commit)])
    make_log(
        root,
        "p_01.s.1",
        [
            run_started(
                "p_01.s.1",
                "sub",
                by="p_01",
                parent={"run": "p_01", "phase": "p/s"},
                definition=commit,
            )
        ],
    )
    with LockSet(root) as locks:
        with open_chain(root, "p_01.s.1", locks) as sessions:
            assert [s.ctx.run_id for s in sessions] == ["p_01", "p_01.s.1"]
            assert [s.ctx.depth for s in sessions] == [0, 1]
            assert sessions[1].ctx.prefix == "p/s"
            assert not FileLock.is_free(run_lock_path(root, "p_01"))
            assert not FileLock.is_free(run_lock_path(root, "p_01.s.1"))
    assert FileLock.is_free(run_lock_path(root, "p_01"))
    assert FileLock.is_free(run_lock_path(root, "p_01.s.1"))


def test_open_chain_reports_a_busy_run(committed_project: Path) -> None:
    root = committed_project
    write_pipeline(
        root,
        {
            "name": "p",
            "phases": [{"id": "a", "actor": "machine", "with": {"command": "true"}}],
        },
    )
    git("add", "-A", cwd=root)
    git("commit", "-m", "p", cwd=root)
    make_log(root, "p_01", [run_started("p_01", "p", definition=head_commit(root))])
    holder = FileLock(run_lock_path(root, "p_01"))
    holder.acquire()
    try:
        with LockSet(root) as locks, pytest.raises(RunBusyError):
            with open_chain(root, "p_01", locks):
                pass
    finally:
        holder.release()
