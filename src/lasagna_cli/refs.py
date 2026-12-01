"""Resolve the `[RUN] [PHASE]` arguments of the commands (PROTOCOL section 11)."""

import re
from collections.abc import Callable
from pathlib import Path

from lasagna_cli.eventlog import read_events
from lasagna_cli.runs import run_log_path
from lasagna_cli.runtree import RunTree, load_root_summaries, load_run_tree

RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


class RefError(Exception):
    """An argument that does not point to a run or a phase."""


def _run_exists(root: Path, run_id: str) -> bool:
    return bool(RUN_ID_PATTERN.match(run_id)) and run_log_path(root, run_id).is_file()


def is_waiting(tree: RunTree) -> bool:
    return tree.status == "waiting"


def resolve_run(
    root: Path,
    given: str | None,
    accept: Callable[[RunTree], bool] = is_waiting,
    what: str = "waiting",
) -> str:
    """The run id; with `None`, the only root run that `accept` approves."""
    if given is not None:
        if not _run_exists(root, given):
            raise RefError(f"unknown run '{given}'")
        return given
    found = [t.state.run_id for t in load_root_summaries(root) if accept(t)]
    if not found:
        raise RefError(f"no run is {what}")
    if len(found) > 1:
        raise RefError(
            f"several runs are {what}: " + ", ".join(found) + "; pass the run id"
        )
    return found[0]


def waiting_phases(tree: RunTree) -> list[str]:
    """Full names of the phases awaiting a human: a decision or manual work."""
    names = [w.phase for w in tree.state.waiting]
    names += [
        p.phase
        for p in tree.state.phases
        if p.state == "running" and p.mode == "manual"
    ]
    return list(dict.fromkeys(names))


def resolve_phase(tree: RunTree, given: str | None) -> str:
    """Full name of the phase; with `None`, the only phase that is waiting."""
    state = tree.state
    if given is not None:
        full = given if "/" in given else f"{state.prefix}/{given}"
        if full not in {p.phase for p in state.phases}:
            raise RefError(f"unknown phase '{given}'")
        return full
    waiting = waiting_phases(tree)
    if not waiting:
        raise RefError("no phase is waiting")
    if len(waiting) > 1:
        raise RefError(
            "several phases are waiting: " + ", ".join(waiting) + "; pass the phase"
        )
    return waiting[0]


def root_run_of(root: Path, run_id: str) -> str:
    """The root run of the tree a run belongs to (itself for a root run)."""
    while True:
        first = read_events(run_log_path(root, run_id))[0]
        parent = first.get("parent")
        if not parent:
            return run_id
        run_id = parent["run"]


def waiting_in_tree(
    tree: RunTree, *, manual_only: bool = False
) -> list[tuple[str, str]]:
    """`(run id, full phase name)` of every phase awaiting a human, in the tree."""
    pairs: list[tuple[str, str]] = []
    for node in tree.walk():
        if manual_only:
            names = [
                p.phase
                for p in node.state.phases
                if p.state == "running" and p.mode == "manual"
            ]
        else:
            names = waiting_phases(node)
        pairs += [(node.state.run_id, name) for name in names]
    return pairs


def _describe(pairs: list[tuple[str, str]]) -> str:
    runs = {run for run, _ in pairs}
    if len(runs) == 1:
        return ", ".join(phase for _, phase in pairs)
    return ", ".join(f"{run} {phase}" for run, phase in pairs)


def resolve_target(
    root: Path,
    run_arg: str | None,
    phase_arg: str | None,
    *,
    manual_only: bool = False,
) -> tuple[str, str]:
    """The run and the full phase name a `decide` or `phase *` command acts on.

    `run_arg` may be a root or a child run; omitted, it is the only waiting root
    run. Without `phase_arg`, the only phase awaiting a human in the tree of that
    run. A full name is unique in the whole tree and resolves from any run of it;
    a bare id resolves inside the given run only (PROTOCOL section 11).
    """
    run_id = resolve_run(root, run_arg)
    tree = load_run_tree(root, run_id)
    pairs = waiting_in_tree(tree, manual_only=manual_only)
    if phase_arg is None:
        if not pairs:
            if manual_only:
                raise RefError(f"no manual phase is running in run '{run_id}'")
            raise RefError("no phase is waiting")
        if len(pairs) > 1:
            raise RefError(
                f"several phases are waiting: {_describe(pairs)}; pass the phase"
            )
        return pairs[0]
    if "/" in phase_arg:
        top = load_run_tree(root, root_run_of(root, run_id))
        for node in top.walk():
            if phase_arg in {p.phase for p in node.state.phases}:
                return node.state.run_id, phase_arg
        raise RefError(f"unknown phase '{phase_arg}'")
    if run_arg is not None:
        full = f"{tree.state.prefix}/{phase_arg}"
        if full not in {p.phase for p in tree.state.phases}:
            raise RefError(f"unknown phase '{phase_arg}'")
        return run_id, full
    found = [
        (node.state.run_id, f"{node.state.prefix}/{phase_arg}")
        for node in tree.walk()
        if f"{node.state.prefix}/{phase_arg}" in {p.phase for p in node.state.phases}
    ]
    if len(found) > 1:
        found = [item for item in found if item in pairs] or found
    if not found:
        raise RefError(f"unknown phase '{phase_arg}'")
    if len(found) > 1:
        raise RefError(
            f"phase '{phase_arg}' is in several runs: {_describe(found)}; pass the run"
        )
    return found[0]


def split_run_phase(root: Path, args: list[str]) -> tuple[str | None, str | None]:
    """`[RUN] [PHASE]` for the commands without a value."""
    if len(args) > 2:
        raise RefError("expected [RUN] [PHASE]")
    if len(args) == 2:
        return args[0], args[1]
    if len(args) == 1:
        if _run_exists(root, args[0]):
            return args[0], None
        return None, args[0]
    return None, None


def parse_decide_args(
    root: Path, args: list[str]
) -> tuple[str | None, str | None, str]:
    """`decide [RUN] [PHASE] VALUE`: (run, phase, value), None for the omitted."""
    if not 1 <= len(args) <= 3:
        raise RefError("expected [RUN] [PHASE] VALUE")
    *front, value = args
    run, phase = split_run_phase(root, front)
    return run, phase, value
