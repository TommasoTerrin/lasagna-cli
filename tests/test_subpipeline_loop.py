"""`loop`, `trigger` and `route` on a sub-pipeline phase (PROTOCOL sections 6, 8).

Each iteration is a child run merged as soon as it is done, before the `until`
decision, so the next child starts from a HEAD that holds the earlier work."""

from pathlib import Path

import pytest
from conftest import drive_run, git, plain, write_agent_actor, write_pipeline
from conftest import invoke as lasagna

from lasagna_cli.eventlog import read_events
from lasagna_cli.runs import run_log_path

SNAPSHOT = "lasagna: snapshot before a decision"
GROW = "echo x >> lines.txt"  # appends to a file the previous iterations made
THREE = "test $(wc -l < lines.txt) -ge 3"


def machine(phase_id: str, command: str = "true", *needs: str, **extra) -> dict:
    phase: dict = {"id": phase_id, "actor": "machine", "with": {"command": command}}
    if needs:
        phase["needs"] = list(needs)
    phase.update(extra)
    return phase


def setup(root: Path, parent: list[dict]) -> None:
    write_pipeline(root, {"name": "sub", "phases": [machine("add", GROW)]})
    write_pipeline(root, {"name": "p", "phases": parent})
    git("add", "-A", cwd=root)
    git("commit", "-m", "pipelines", cwd=root)


def loop_phase(until: dict, max_iterations: int = 5, **extra) -> dict:
    return {
        "id": "s",
        "pipeline": "sub",
        "loop": {"max_iterations": max_iterations, "until": until},
        **extra,
    }


def events_of(root: Path, run_id: str) -> list[dict]:
    return read_events(run_log_path(root, run_id))


def lines_at(root: Path, commit: str) -> int:
    try:
        return len(git("show", f"{commit}:lines.txt", cwd=root).splitlines())
    except Exception:  # the file does not exist at that commit yet
        return 0


def test_three_iterations_each_child_starts_from_the_earlier_work(
    committed_project: Path,
) -> None:
    root = committed_project
    setup(root, [loop_phase({"by": "machine", "check": THREE})])
    result = drive_run(root, "p")
    assert result.code == 0, result.events

    started = [e for e in result.events if e["event"] == "phase_started"]
    assert [(e["iteration"], e["child_run"]) for e in started] == [
        (1, "p_01.s.1"),
        (2, "p_01.s.2"),
        (3, "p_01.s.3"),
    ]
    decisions = [e for e in result.events if e["event"] == "decision"]
    assert [(d["kind"], d["by"], d["value"]) for d in decisions] == [
        ("loop", "machine", "continue"),
        ("loop", "machine", "continue"),
        ("loop", "machine", "stop"),
    ]
    # the merge of iteration n is the base commit of the child of n+1: it follows
    # from the log without any new event
    bases = [events_of(root, f"p_01.s.{n}")[0]["base_commit"] for n in (1, 2, 3)]
    assert [lines_at(root, b) for b in bases] == [0, 1, 2]
    assert len((result.worktree / "lines.txt").read_text().splitlines()) == 3

    done = next(e for e in result.events if e["event"] == "phase_completed")
    assert done["commit"] == git("rev-parse", "HEAD", cwd=result.worktree)
    merges = git("log", "--merges", "--format=%s", cwd=result.worktree).splitlines()
    assert merges == ["lasagna(p_01): p/s"] * 3
    for n in (1, 2, 3):
        assert not (root / ".lasagna" / "worktrees" / f"p_01.s.{n}").exists()


def test_a_loop_that_never_stops_fails_with_max_iterations(
    committed_project: Path,
) -> None:
    root = committed_project
    setup(root, [loop_phase({"by": "machine", "check": "false"}, max_iterations=2)])
    result = drive_run(root, "p")
    assert result.code == 1
    failed = next(e for e in result.events if e["event"] == "phase_failed")
    assert failed["reason"] == "max_iterations" and failed["phase"] == "p/s"
    assert run_log_path(root, "p_01.s.2").is_file()
    assert not run_log_path(root, "p_01.s.3").exists()


def test_a_human_until_waits_after_every_iteration(
    committed_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = committed_project
    setup(root, [loop_phase({"by": "human"})])
    monkeypatch.chdir(root)
    started = lasagna("start", "p")
    assert started.exit_code == 3
    assert "lasagna decide p_01 s stop|continue" in plain(started.output)
    waits = [e for e in events_of(root, "p_01") if e["event"] == "phase_waiting"]
    assert [(w["phase"], w["for"]) for w in waits] == [("p/s", "loop")]

    assert lasagna("decide", "p_01", "s", "continue").exit_code == 3
    assert lasagna("decide", "p_01", "s", "stop").exit_code == 0
    events = events_of(root, "p_01")
    assert [e["kind"] for e in events if e["event"] == "decision"] == ["loop", "loop"]
    assert sum(e["event"] == "phase_waiting" for e in events) == 2
    done = next(e for e in events if e["event"] == "phase_completed")
    assert done["phase"] == "p/s" and events[-1]["status"] == "done"
    worktree = root / ".lasagna" / "worktrees" / "p_01"
    assert len((worktree / "lines.txt").read_text().splitlines()) == 2


def test_an_agent_until_leaves_no_snapshot_commit(committed_project: Path) -> None:
    root = committed_project
    write_agent_actor(
        root,
        "judge",
        run=(
            "echo stray > stray.txt; "
            'if [ "$LASAGNA_ITERATION" -ge 2 ]; then echo decision=stop; '
            'else echo decision=continue; fi >> "$LASAGNA_OUTPUT"'
        ),
    )
    setup(root, [loop_phase({"by": "judge", "prompt": "Done?"}, max_iterations=3)])
    result = drive_run(root, "p")
    assert result.code == 0, result.events
    assert not (result.worktree / "stray.txt").exists()
    subjects = git("log", "--format=%s", "lasagna/p_01", cwd=root)
    assert SNAPSHOT not in subjects
    assert SNAPSHOT not in git("reflog", "--format=%gs", cwd=result.worktree)
    assert len((result.worktree / "lines.txt").read_text().splitlines()) == 2


def test_a_trigger_skip_starts_no_child(committed_project: Path) -> None:
    root = committed_project
    setup(
        root,
        [
            machine("a"),
            {
                "id": "s",
                "pipeline": "sub",
                "needs": ["a"],
                "trigger": {"by": "machine", "check": "false"},
            },
        ],
    )
    result = drive_run(root, "p")
    assert result.code == 0
    skipped = next(e for e in result.events if e["event"] == "phase_skipped")
    assert skipped["phase"] == "p/s" and skipped["reason"] == "trigger"
    assert not run_log_path(root, "p_01.s.1").exists()


def test_a_route_after_a_sub_pipeline_phase_picks_a_branch(
    committed_project: Path,
) -> None:
    root = committed_project
    choose = 'echo "next=y" >> "$LASAGNA_OUTPUT"'
    setup(
        root,
        [
            {
                "id": "s",
                "pipeline": "sub",
                "route": {"by": "machine", "check": choose},
            },
            machine("x", "echo x > x.txt", "s"),
            machine("y", "echo y > y.txt", "s"),
        ],
    )
    result = drive_run(root, "p")
    assert result.code == 0, result.events
    assert (result.worktree / "y.txt").is_file()
    assert not (result.worktree / "x.txt").exists()
