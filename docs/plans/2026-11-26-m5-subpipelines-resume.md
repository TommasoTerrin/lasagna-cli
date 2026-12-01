# M5: Sub-pipelines and resume Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A pipeline can run another pipeline as a phase: the child run has its own worktree and log, its branch is merged into the parent's branch, `limits.max_depth` is enforced at run time, and `lasagna resume` recovers a failed or interrupted run (closing interrupted phases, resetting the worktree to the last recorded commit, recursing into child runs). `support.unsupported_features` is removed, because nothing is refused any more.

**Architecture:** The engine of M3/M4 stays the loop "derive state, ask `flow`, run the step, append events". Three things change underneath it. (1) Phase names get a **prefix** (`RunContext.prefix`): in a child run a phase is `bug-fix/tdd/red`, not `tdd/red`; this is a pure refactoring done first (Task 44). (2) A sub-pipeline phase is executed by a new module, `subpipelines`, which starts or re-enters a child run and drives it with a nested `Engine` in the same process, under one `LockSet` (locks taken root to leaf, once per process). (3) `resume` is a function over the log: `run_resumed`, closing the interrupted phases, resetting the worktree, and a "retry" rule in `flow` (a `failed` phase of a run that is not completed is run again). Every state stays derived from the events: no new event, no schema change.

**Tech Stack:** Python 3.11+, git CLI through `subprocess`, existing `FileLock`, `EventWriter`, `derive_state`, `Engine`, `run_shell`. No new runtime dependency.

**Spec:** `harness/PROTOCOL.md` §5 (pipeline, `trigger.by` for sub-pipelines), §6 (phases, flow, expressions, environment), §7 (locks, exit codes, lifecycle), §8 (worktrees, commits, merge, resume), §9 (state, events, derived states), §10 (validation, last paragraph), §11 (commands, ids); `harness/START_PROMPT.md` (M5 and the notes added during M4); `config/primitives/run.schema.yaml` and `phase.schema.yaml`; `CLAUDE.md`; the M4 plan for the modules it built.

**Status:** APPROVED 2026-12-01. All 18 proposals approved as recommended; Proposal 7 option A (with resume restarting at the interrupted iteration) and Proposal 13 option A. Two additions by the user: (1) every intermediate merge must follow from the log without a schema change (the `base_commit` of the next child), and the interruption between the merge of iteration `n` and the start of `n+1` is covered by a test (Tasks 49, 53); in that gap the parent is **never reset to a commit older than the merge**: `reset --hard HEAD` only, and re-merging gives "Already up to date"; (2) **the worktree of a child is removed right after a successful merge** (branch stays), kept on failure for inspection and `resume`, for all sub-pipelines (Task 47; `resume` recreates it with `ensure_worktree`). Recorded in the local `harness/PROTOCOL.md` §8. M4b is merged (PR #7, `96c3262`); branch `m5-subpipelines`.

## Decisions already taken (annotated during M4, 2026-11-20)

Included as given; the Task that implements each one is in brackets.

1. **`start` writes `run_started` before it creates the worktree**, so every worktree has a log. `status` shows as interrupted a run whose worktree was not fully created; `resume` and `clean` handle it (the log exists, the worktree or the branch may not). [Tasks 45, 52]
2. **An `EngineError` in the middle of a run leaves it without `run_completed`**: `status` shows it as interrupted and `resume` recovers it. [Tasks 45, 52]
3. **Test:** a Ctrl+C during a `loop.until` decision taken by an agent leaves the temporary snapshot commit on the branch; `resume`, resetting the worktree to the last recorded commit, removes it. [Task 52]
4. **A loop interrupted in the middle of an iteration is treated like any interrupted phase**: `resume` restarts the phase at iteration 1. This holds for phases run by machines and agents; for loops on sub-pipeline phases see Proposal 7. [Tasks 51, 52]

## Proposals (to approve)

Every gap or ambiguity I found is a numbered proposal with a recommendation. None changes `PROTOCOL.md` or a schema before you approve it.

1. **Split M5 in two**, like M3 and M4. **M5a** (Tasks 44-50): sub-pipelines, child runs, merge, `merge_conflict`, `max_depth`, addressing of children in the CLI, `cancel` and `clean` over children, removal of `support.py`. **M5b** (Tasks 51-54): `resume` and the recovery cases. Two branches (`m5-subpipelines` for M5a, `m5b-resume` for M5b), two PRs, a stop for review after each. *Recommended: the pre-commit runs the whole suite (~11 minutes) on every commit, and M5 is at least as large as M4; M5a leaves a working system without resume, and M5b is the riskiest part (`git reset --hard`, recursion). If you prefer one branch and one PR, the Tasks do not change; only the stop after Task 50 becomes optional.*
2. **Phase-name prefix, as a pure refactoring first (Task 44).** `RunContext.prefix` is the pipeline name for a root run and the full name of the parent phase for a child (`bug-fix/tdd`). `RunEnv.full`, `RunEnv.done_outputs`, `flow.next_step`, `refs.resolve_phase`, `cli._report`, `cli._decide`, `cli._open_manual_phase`, and the test helpers `drive_run` / `redrive` all hard-code `f"{pipeline.name}/{id}"` today; every one is wrong in a child run. `runtree._pending_phases` already uses the right rule. `LASAGNA_PHASE`, `LASAGNA_MAIN_SKILL_NAME`, the commit message `lasagna(<run-id>): <phase>` and the iteration file names follow from it. *Recommended: otherwise the bug shows up as a diffuse failure of the first child run.*
3. **The child run** (§8, §9, §11). Id `<parent-run>.<phase-id>.<n>` (`child_run_id`, already in `ids.py`), `n` the iteration of the parent phase. `run_started`: `by` is the parent run id (as in the fixture and §5), `parent` is `{run, phase}` with the **full** name of the parent phase, `inputs` are the phase `inputs` matched by name with the child's defaults filled in for the ones not provided (validation only requires the inputs without a default), **no `bind`** (`--bind` only covers the started pipeline), `definition` is the parent's `definition` (the whole tree reads one commit), `base_commit` is the HEAD of the parent's worktree. Like a root run, it is written **before** the worktree is created (decision 1). Branch `<branch_prefix><child-id>`, worktree `<worktrees.dir>/<child-id>`. *Recommended: every point follows from the protocol text except "the same `definition`" and "defaults filled in", which fill small gaps.*
4. **One lock set per process, root to leaf.** A new `LockSet` takes the lock of a run once and hands the same `FileLock` back on a second request; a second `FileLock` on the same file in the same process would fail (certainly with `msvcrt`). `Engine` receives it, and a nested `Engine` for a child receives the child's writer and the same set. A command that acts on a child (`decide`, `phase *`) takes the chain of locks root to child, appends its event to the child's log, then **drives from the root**: the parent's executor re-enters the child. *Recommended: it is the one rule that works for any depth and keeps the "root to child" order of §7.*
5. **Result codes of a child reach the parent.** Child returns 3 (waiting): the parent returns 3 and writes nothing, its phase stays `running` (mode `pipeline`); `status` already treats it as `waiting` through the child. Child returns 1 (failed): the parent phase fails with `child_failed` and `detail` `<child-run>: phase <full name> failed (<reason>)`, then `run_completed` `failed`. Child returns 130 (Ctrl+C): the child has already closed itself, and the **parent phase fails with `interrupted`** (not `child_failed`), then `run_completed` `failed`, exit 130. *Recommended: Ctrl+C is not a failure of the child's logic, and `resume` treats `interrupted` uniformly.*
6. **End of a child, inside the parent phase.** In this order: verify that every declared output of the child pipeline is in its `run_completed.outputs` (`missing_output` otherwise, §6); merge; record `phase_completed` with the child's outputs, `commit` the merge commit and no `exit_code` (like `phase done`). The merge is `git merge --no-ff --no-verify -m "lasagna(<parent>): <phase>"` in the parent's worktree. If the child made no commit its branch equals the parent's HEAD, `merge --no-ff` is a no-op, no merge commit exists, and `commit` is `null`. Any failing `git merge` (a content conflict, or an untracked file in the way) is `merge_conflict` with git's message in `detail`, after `git merge --abort`; the child's branch and worktree stay. *Recommended. Note that, since the parent does not move while the child runs, a conflict can only come from someone committing on the parent's branch in the meantime; the e2e test creates exactly that.*
7. **`loop` on a sub-pipeline phase (blocks Task 49).** §6 says repeating several phases means putting the loop on a sub-pipeline phase, but three rules of §8 clash on it: a child starts "from the last commit of the parent's branch"; the merge commit is the phase's commit; a looping phase has one commit. If only the last child is merged, child `.2` never sees the work of `.1`, and merging `.1` and `.2` together conflicts. And §8 says a resumed child restarts at "the same iteration" while decision 4 says a loop restarts at iteration 1. **Recommended:** (a) **each iteration's child is merged as soon as it is done**, before the `until` decision, so child `.n+1` starts from a HEAD that contains the work of `.n` and no conflict arises between iterations; (b) `phase_completed.commit` is the merge commit of the last iteration, the earlier merge commits stay in the history (the "one commit" rule keeps meaning "one commit per iteration" for this kind of phase); (c) the intermediate merge commit needs no event: it is the `base_commit` of the next child's `run_started`; (d) **a resumed sub-pipeline phase restarts at the interrupted iteration, not at 1**, reusing its child (§8 text), because each earlier iteration is already committed. Decision 4 keeps holding for phases run by machines and agents. Without your answer, Task 49 is not implemented; Tasks 44-48 and 50 do not depend on it, and until it lands a `loop` on a sub-pipeline phase is simply not exercised.
8. **What `resume` resets, per case (§8 says "the last recorded commit").** Plain phase: `git reset --hard <last recorded commit>` and `git clean -fd` (no `-x`); the last recorded commit is the last non-null `commit` of a `phase_completed` in the log, else `base_commit`. Sub-pipeline phase, child failed or interrupted, or child done and the phase interrupted: the parent is reset to the `base_commit` of that child's `run_started` (equal to the last recorded commit unless Proposal 7 applies; it undoes a merge whose event was never written), or to `HEAD` when the child's log does not exist yet. Sub-pipeline phase failed with `merge_conflict`: **only `git reset --hard HEAD` and `clean -fd`**, so a commit the person made on the parent's branch to resolve the conflict survives; resetting further back would discard exactly the commit that caused the conflict and the retry would always succeed, which makes the conflict meaningless. If the retry finds the branch already merged ("Already up to date"), the phase completes with `commit` equal to the current HEAD when it differs from the child's `base_commit`, else `null`. *Recommended; the third case is the only one that departs from the letter of §8.*
9. **How `resume` is written in the log and replayed.** (a) Order: `run_resumed` (`by` is `human`: §11 gives `resume` no `--as`), then `phase_failed` `interrupted` for every phase with `phase_started` and no final event, then the reset, then the engine drives. (b) **Retry rule in `flow`:** a phase whose latest state is `failed`, in a run that has no `run_completed` after it, is run again. Today `next_step` raises on any failed phase; a failed phase in a run that is `failed` stays an error (the engine is never asked). (c) A failed phase that had completed first (`phase_completed` then `phase_failed`, which is how a failed `route` looks) counts as `done`, so only the route decision is repeated; `PhaseState` gets a `completed` flag for it. (d) A recorded `trigger` decision stays valid and is not asked again; the `loop` decisions of the failed attempt are **dropped when `phase_started` arrives with `iteration` 1**, otherwise the count of decisions used by the human `until` (n-1 pending, n decided) breaks and `_resume_loop` raises "already running". (e) For a sub-pipeline phase the retry reads the child from the phase's `child_run`: child failed or interrupted, resume it (its own `run_resumed`, closing, reset, drive) and write a new `phase_started` with the same `child_run` and iteration; child done, retry only the finalisation (output check, merge, completion), also with a new `phase_started`. A new child `.n+1` only for a new iteration of a loop on the parent phase. *Recommended: it needs no new event and almost no change to `derive_state`.*
10. **`resume` command rules.** `lasagna resume [RUN]`; `RUN` may be omitted when exactly one root run is resumable (`failed`, or `running` with a free lock). Exit 2 with a message for: unknown run; a child id (the message names the root); a `done` or `cancelled` run; a `waiting` run (the message says `decide` or `phase`); a run whose lock is held. Otherwise the exit code is the one of `drive` (0, 1, 3, 130) and the report is the usual `_report`. *Recommended, consistent with `cancel` and `clean`.*
11. **`status` of an unfinished run.** A run that is `running`, has a free lock, is not waiting, and either has no usable worktree or branch, or has no running phase (the log stops between two phases, as after an `EngineError`) is shown as interrupted: text line `interrupted: run (worktree not created) (run lasagna resume <root>)` or `interrupted: run (stopped between phases) (...)`; in the JSON a new key `interrupted_run` with `null`, `"worktree_missing"` or `"stopped"`. The existing `interrupted` list keeps naming phases. *Recommended: it adds one key and changes nothing that exists.*
12. **`EngineError` in the CLI.** Today it is not caught and the user gets a traceback. The commands that drive a run catch it, print `error: <message>` and `run <id> was left interrupted; lasagna resume <id>`, and exit 1. The log is left as the error found it (decision 2). *Recommended; exit 1 because exit 2 means a usage error and this is not one.*
13. **`max_depth` at run time (blocks Task 46's guard).** `start` already validates it (R11) on the same snapshot the children read, so the runtime check is only a guard. The `reason` enum has no value for it, and a new one is a schema change. **Recommended:** the guard raises `EngineError` before the child's `run_started` is written (depth of the child greater than `limits.max_depth`, the root being 0), which Proposal 12 reports. The alternative, `child_failed` with a `detail`, would blame a child that never started. If you want a dedicated reason it is a schema change and yours to make.
14. **Addressing runs and phases inside children (CLI).** `decide` and `phase run|done|fail` accept a child run id as `RUN` (§11 says the phase is derived from the run). With `RUN` omitted they search the whole tree of the only waiting root run: if exactly one phase is waiting anywhere, that is the target; if several, the error lists `<run> <phase>` pairs. `PHASE` as a full name (`bug-fix/tdd/green`) is unique in the whole tree and resolves from any run of it; a bare id resolves inside the target run only. The wait hints printed after a command walk the tree and use the child's run id and the child's pipeline for the options of a route (`lasagna decide bug-fix_03.tdd.1 green stop`). *Recommended; it is the simplest rule with no ambiguity: a bare id can only clash when two phases wait at once, and that case already errors.*
15. **`cancel` and `clean` over children.** `cancel <root>` cascades: every child that is not concluded gets `run_completed` `cancelled`, children first, locks root to leaf. `clean <root>` removes the worktrees of the run and of all its descendants (§8 says so; the current code removes only the root's). `cancel`, `clean` and `resume` given a **child id** exit 2 naming the root. *Recommended: a cancelled parent with a child still `waiting` would be a log nobody can close.*
16. **`timeout` on a `pipeline:` phase.** The schema allows it, but a sub-pipeline has no main command to time. *Recommended:* `lasagna validate` rejects it ("not allowed on a sub-pipeline phase: the child's own phases carry their timeouts"), a new rule in §10 that you would approve. If you prefer not to touch §10, the engine ignores it and `validate` warns.
17. **Remove `support.py`** and its call in `start`; the tests that name it now assert that a pipeline with sub-pipelines starts. §10 loses its last paragraph ("Fino al completamento dei rispettivi milestone `lasagna start` esce con 2 ..."), which is no longer true; I would write it in the local `PROTOCOL.md` after your approval. *Recommended: a function that always returns `[]` is dead code.*
18. **Tests that stay deterministic.** `merge_conflict`: the child waits on a human decision (exit 3); the test commits a conflicting change on the parent's branch in the parent's worktree; `decide` lets the child finish; the merge conflicts; assert exit 1, `phase_failed` `merge_conflict`, a clean parent worktree with no `MERGE_HEAD`, the child branch still there; then resolve and `resume` and assert that only the merge was retried. The snapshot test of decision 3 asserts the branch tip equals the last recorded commit and that `git log` has no commit with `SNAPSHOT_MESSAGE`. No test depends on a real terminal.

## Global Constraints

Copied from the M3/M4 plans and still in force.

- Everything committed is in English. Never `git add harness/`.
- User commands (`with.command`, `check`, agent commands) run with `bash -c` on every OS through `shell.host_bash()`; `shell_env(sys.platform)` is added to every command environment. Values reach commands only as environment variables; `${{ }}` is never interpolated into a shell string.
- Lasagna's git calls and every phase command run without the local git variables (`gitops.git_env()`, `runner.build_env(..., drop=local_git_env_vars())`).
- Before setting its own variables Lasagna removes every inherited `LASAGNA_*` variable. `LASAGNA_WORKTREE`, `LASAGNA_OUTPUT`, `LASAGNA_STATE` are absolute; all paths use forward slashes.
- Only Lasagna writes `.lasagna/runs/*.jsonl`, through `EventWriter`, while holding the run lock. No background process. Current state is always derived by replaying the events.
- During a run, actors, pipelines and config are read from the `definition` commit. A phase ends with `git add -A` and `git commit --no-verify`, or no commit and `commit: null`.
- Exit codes (§7): 0 done, 1 failed, 2 usage or validation error, 3 waiting for a human, 130 Ctrl+C.
- Every command has a one-line docstring and every option and argument a `help` text.
- Tests never call Claude, OpenCode or the network; agents in tests are fake agents (`tests/fakes/`). Git tests use real repositories in `tmp_path`. Tests pass on Windows, Linux and macOS. `tests/conftest.py` keeps the guard that puts fake `claude` and `opencode` first on `PATH`; it is never removed or bypassed.
- Workflow: test first, small commits with imperative English messages ending with the `Co-Authored-By` line. The local pre-commit hook runs `uv run pytest -q` (~11 minutes) and both ruff checks on the working tree, so **a test that is not yet green stays out of the tree when committing**; never `--no-verify`; never pipe test or lint commands; before pushing run `uv run ruff check --no-cache .`; tests on the output of the CLI go through `plain()` of `tests/conftest.py`.
- One branch per milestone; stop after each for review; M6 does not start without the user's go.

## File Structure

```
src/lasagna_cli/
  runstart.py      (T45) begin_run: run_started first, then the worktree; shared by `start` and by child runs
  subpipelines.py  (T46-T47) start or re-enter a child run, drive it, finish the parent phase (outputs, merge, completion)
  resume.py        (T52-T53) last_recorded_commit, close_interrupted, reset_target, prepare_run
  locking.py       + LockSet
  gitops.py        + ensure_worktree, merge_branch, abort_merge, reset_to; remove_worktree tolerates a partial directory
  state.py         + PhaseState.completed; loop decisions dropped at phase_started iteration 1
  flow.py          next_step(pipeline, state, prefix); retry rule
  runenv.py        RunContext.prefix, .parent, .depth; RunEnv.full uses the prefix
  engine.py        Engine(..., locks=); nested drive of a child; EngineError report stays in cli
  phases.py        sub-pipeline branch of execute(); loop re-entry for pipeline phases
  runtree.py       interrupted run, descendants walk
  status.py        interrupted_run in text and JSON
  refs.py          waiting phases across the tree, target resolution for decide and phase *
  session.py       open_chain (locks root to child), open_session builds prefix, parent, depth
  cli.py           resume, cancel and clean over children, EngineError, start via begin_run, tree-wide wait hints
  support.py       DELETED (T50)
tests/
  conftest.py      drive_run / redrive with prefix, parent; sub_pipeline helpers
  test_prefix.py (T44), test_start_log_first.py (T45), test_locks_chain.py (T46), test_subpipeline.py (T47),
  test_subpipeline_cli.py (T48), test_subpipeline_loop.py (T49), test_subpipeline_e2e.py (T50),
  test_resume_state.py (T51), test_resume.py (T52), test_resume_children.py (T53), test_resume_e2e.py (T54)
```

---

## M5a: sub-pipelines

(Branch `m5-subpipelines`, already created from `develop`.)

### Task 44: phase-name prefix (pure refactoring)

No change of behaviour for root runs. Every name built as `f"{pipeline.name}/{id}"` becomes `f"{ctx.prefix}/{id}"`, with `prefix` equal to the pipeline name in a root run.

**Files:** Modify `src/lasagna_cli/runenv.py` (`RunContext.prefix`, `parent`, `depth`; `RunEnv.full`, `done_outputs`), `flow.py` (`next_step(pipeline, state, prefix=None)`, the default being `pipeline.name`), `refs.py` (`resolve_phase`), `cli.py` (`_report`, `_decide`, `_open_manual_phase`), `session.py` (build `prefix`, `parent`, `depth` from the first event), `tests/conftest.py` (`drive_run`, `redrive`); create `tests/test_prefix.py`.

**Interfaces:**
- `RunContext.prefix: str = ""` filled by `__post_init__` with `pipeline.name` when empty; `RunContext.parent: tuple[str, str] | None = None` (parent run id, full parent phase name); `RunContext.depth: int = 0`.
- `session.open_session` sets `prefix` to the parent phase name and `depth` to the number of ancestors for a run whose first event has a `parent`.

- [ ] **Step 1: Run the full suite and both ruff checks and note the test count.** Expected: all green (the "before").
- [ ] **Step 2: Write `tests/test_prefix.py`**: `RunContext` of a root run has `prefix == pipeline.name`, `depth == 0`; `RunEnv.full("red")` is `p/red` for a root context and `bug-fix/tdd/red` for a context built with `prefix="bug-fix/tdd"`; `done_outputs` strips the prefix; `next_step(pipeline, state, prefix="bug-fix/tdd")` on a hand-built state of a child (the fixture `bug-fix_03.tdd.1.jsonl` replayed up to a given event) returns the right next phase; `open_session` of the fixture child gives `prefix == "bug-fix/tdd"`, `parent == ("bug-fix_03", "bug-fix/tdd")`, `depth == 1`; `refs.resolve_phase` of a bare id inside a child tree gives the full name with the prefix.
- [ ] **Step 3: Replace the hard-coded names**, running `uv run pytest` after each module. No assertion of an existing test changes.
- [ ] **Step 4: Full suite and both ruff checks, each exit code checked.** Expected: green with the Step 1 count plus the Step 2 tests.
- [ ] **Step 5: Commit** `git commit -m "Name phases with a prefix so child runs can reuse the engine"`

### Task 45: `run_started` before the worktree; an unfinished run is shown as interrupted

Decision 1, Proposal 11, and the shared start code a child run will use.

**Files:** Create `src/lasagna_cli/runstart.py`, `tests/test_start_log_first.py`; modify `src/lasagna_cli/gitops.py` (`ensure_worktree`, `remove_worktree` falls back for a directory git does not know), `cli.py` (`_start_from_snapshot` uses `begin_run`; `clean` handles a missing branch or directory), `runtree.py` (`RunTree.interrupted_run`), `status.py`, `tests/fixtures/expected/*.status.json` if the key appears there.

**Interfaces:**
- `runstart.begin_run(root, project, *, run_id, pipeline, by, inputs, parent, base_commit, definition, bind, lock) -> tuple[EventWriter, Path, str]`: appends `run_started` first, then `gitops.ensure_worktree(root, path, branch, base_commit)`; returns the writer, the worktree path and the branch. A `GitError` from the worktree leaves the log in place (the run is then shown as interrupted and can be resumed or cancelled).
- `gitops.ensure_worktree(root, path, branch, base)`: `git worktree prune` first; if `path` does not exist, add it on `branch` when the branch exists, else create the branch at `base`; if `path` exists, check that it is a worktree on `branch` (`GitError` otherwise). Idempotent.
- `RunTree.interrupted_run: str | None`: `"worktree_missing"` when the run is `running`, its lock is free, it is not waiting, and the worktree directory or the branch is missing; `"stopped"` when it is `running`, lock free, not waiting, and no phase is `running`; else `None`. `status` prints the line of Proposal 11 and the JSON key `interrupted_run`.

- [ ] **Step 1: Write the failing tests**: `start` leaves a log whose first event is `run_started` even when the worktree creation is made to fail (monkeypatch `add_worktree` to raise `GitError`): the log exists, the run is not completed, `status` prints `interrupted: run (worktree not created)` and the JSON has `interrupted_run: "worktree_missing"`; a normal `start` is unchanged (same events, same worktree); a run with phases and a free lock whose log stops after a `phase_completed` is `"stopped"`; a waiting run and a run whose lock is held are `null`; `ensure_worktree` recreates a directory removed by hand (with a stale registration: `prune`), recreates a missing branch from `base_commit`, and is a no-op when everything is there; `clean` of a cancelled run whose worktree was never created prints "already removed" and does not fail; `clean` of a run whose worktree directory exists but is unknown to git removes the directory.
- [ ] **Step 2: Run to make sure they fail.** **Step 3: Implement.** **Step 4: Tests, ruff, exit codes.**
- [ ] **Step 5: Commit** `git commit -m "Write run_started before creating the worktree"`

### Task 46: lock set, git merge helpers, child run creation, `max_depth`

**Files:** Modify `src/lasagna_cli/locking.py` (`LockSet`), `gitops.py` (`merge_branch`, `abort_merge`, `reset_to`), `session.py` (`open_chain`); create `src/lasagna_cli/subpipelines.py` (the start half), `tests/test_locks_chain.py`, `tests/test_subpipeline_start.py`.

**Interfaces:**
- `LockSet(root: Path)`: `acquire(run_id) -> FileLock` (idempotent per run id; `LockBusyError` when another process holds it), `release_all()`, usable as a context manager. Locks are taken in the order requested; callers request root first.
- `gitops.merge_branch(worktree, branch, message) -> MergeResult` where `MergeResult` is `merged(sha)`, `noop`, or `conflict(detail)`: runs `git merge --no-ff --no-verify -m <message> <branch>`; on a non-zero exit runs `abort_merge` (errors ignored) and returns `conflict` with git's stderr; "Already up to date" is `noop`. `abort_merge(worktree)`: `git merge --abort`. `reset_to(worktree, sha)`: `reset --hard <sha>` and `clean -fd` (the existing `restore_to` is reused or renamed, one function).
- `session.open_chain(root, run_id, locks) -> list[Session]`: the sessions from the root down to `run_id`, locks acquired in that order, each with its `RunContext` (`prefix`, `parent`, `depth`).
- `subpipelines.ChildRuns(run: RunEnv, locks: LockSet).start(phase, inputs, iteration) -> ChildHandle(ctx, writer)`: guard first (`ctx.depth + 1 > config.max_depth` raises `EngineError`, Proposal 13), then `child_run_id`, input matching with the child's defaults, `begin_run` with the fields of Proposal 3, and the child's `RunContext` (`prefix` the full parent-phase name, `depth + 1`, same `project` and `definition`, no `bind`).

- [ ] **Step 1: Write the failing tests**: `LockSet.acquire` twice for one id returns the same lock and does not raise; another process holding the lock (use `tests/helpers/hold_lock.py`) makes `acquire` raise `LockBusyError` and `release_all` frees the ones already taken; `open_chain` of a child id returns two sessions in root-then-child order and takes both locks; `merge_branch`: merged (a real child branch with a commit, merge commit has two parents and the right message), noop (child without commits), conflict (both branches change the same line: the worktree is clean afterwards, no `MERGE_HEAD`, the branch is still there); `ChildRuns.start` writes a `run_started` with `by` the parent run id, `parent` with the full phase name, `definition` of the parent, `base_commit` equal to the parent worktree's HEAD, no `bind`, inputs matched by name with the child's default filled in, the log written before the worktree exists (monkeypatch `ensure_worktree` to raise: log present); the id for iteration 2 is `<run>.<phase>.2`; **`max_depth`**: with `max_depth` 1 and a three-level chain `ChildRuns.start` at depth 1 raises `EngineError` and no child log is created (the test uses `drive_run`, which does not validate).
- [ ] **Step 2: Run to make sure they fail.** **Step 3: Implement.** **Step 4: Tests, ruff, exit codes.**
- [ ] **Step 5: Commit** `git commit -m "Add the lock set, merge helpers and child run creation"`

### Task 47: sub-pipeline phases in the engine

**Files:** Modify `src/lasagna_cli/subpipelines.py` (the drive and finish half), `phases.py` (the `phase.pipeline` branch of `execute`, which today raises "sub-pipelines do not run yet"), `engine.py` (`Engine(..., locks=)`, `_drive_child`, interrupt handling, `_finish` of a child omits nothing: the parent checks), `tests/conftest.py` (`sub_pipeline` helpers: a parent pipeline with a sub-pipeline phase, a child with machine phases); create `tests/test_subpipeline.py`.

**Interfaces:**
- `PhaseExecutor.execute` for a phase with `pipeline`: trigger (recorded decisions stay valid), `inputs` resolved, then `SubPipelines.run(phase, inputs, state, iteration)`; a phase that is already `running` in mode `pipeline` re-enters its child (`existing.child_run`) instead of starting one.
- `SubPipelines.run`: writes `phase_started` (`pipeline`, `mode` `pipeline`, `iteration`, `inputs`, `child_run`), drives the child with a nested `Engine`, and translates the result per Proposal 5: 3 returns 3; 1 fails the phase with `child_failed`; 130 raises `KeyboardInterrupt` so the parent's own `_close_interrupted` runs (phase `interrupted`, run `failed`); 0 finishes the phase per Proposal 6 (output check, merge, `phase_completed`).
- `SubPipelines.finish(phase, child_state, state)`: `outputs` are the child's `run_completed.outputs`; every key of the child pipeline's `outputs` must be present (`missing_output` with the names in `detail` otherwise); `merge_branch`; `conflict` gives `phase_failed` `merge_conflict` and `run_completed` `failed`; `noop` gives `commit: null`.

- After a successful merge (also a no-op one) `SubPipelines.finish` removes the child's worktree (`gitops.remove_worktree`), the branch stays; on `child_failed`, `merge_conflict` and `missing_output` the worktree stays.

- [ ] **Step 1: Write the failing tests** (`test_subpipeline.py`, machine phases, real git; plus: after success the child's worktree directory is gone and its branch exists; after a failed child and after `merge_conflict` the worktree is still there): a parent with one sub-pipeline phase whose child writes a file: events of the parent are `phase_started` (mode `pipeline`, `child_run` `p_01.sub.1`) then `phase_completed` with the child's outputs and a merge commit as `commit`; the parent branch holds the child's file; the child log has `parent` and a `done` status; the child's phase names carry the prefix (`p/sub/make` in the child log, `LASAGNA_PHASE` equal to it); `commit` of a child that wrote nothing is `null` and no merge commit exists; a later parent phase reads `${{ phases.sub.outputs.x }}`; a child phase that fails gives `phase_failed` `child_failed` in the parent with the child run and its failed phase in `detail`, `run_completed` `failed` in both logs, exit 1; a child that waits for a human returns 3, the parent phase is `running` and `status` shows the parent `waiting`; a missing child output gives `missing_output` in the parent and the branch is not merged; **`merge_conflict`** (Proposal 18): exit 1, the parent worktree is clean, no `MERGE_HEAD`, the child branch and worktree remain; Ctrl+C inside the child (a `_wait` hook that raises `Interrupted`) closes the child (phase `interrupted`, run `failed`), then the parent (phase `interrupted`, run `failed`) and returns 130; two levels of nesting (`a` runs `b` runs `c`) complete, with ids `a_01.b.1` and `a_01.b.1.c.1`, and the failure of the innermost phase reaches the root as a chain of `child_failed`; a nested `Engine` never calls `FileLock.acquire` a second time for a run it already holds (spy).
- [ ] **Step 2: Run to make sure they fail.** **Step 3: Implement.** **Step 4: Tests, ruff, exit codes.**
- [ ] **Step 5: Commit** `git commit -m "Run sub-pipeline phases as child runs and merge them"`

### Task 48: CLI over a tree of runs

Proposals 14 and 15.

**Files:** Modify `src/lasagna_cli/refs.py` (`waiting_phases` returns `(run id, full name)` pairs across descendants; `resolve_target`), `session.py` (`open_chain`), `cli.py` (`decide`, `_manual_command`, `_report`, `cancel`, `clean`), `runtree.py` (`descendants`); create `tests/test_subpipeline_cli.py`.

**Interfaces:**
- `refs.resolve_target(root, run_arg, phase_arg) -> (run_id, full_phase)`: rules of Proposal 14.
- `decide` and `phase *`: take the lock chain with `open_chain`, append the event to the target run's writer, then **drive from the root**'s `Engine` sharing the `LockSet`; the report is made on the root.
- `_report(...)`: walks the tree; for each wait prints `lasagna decide <run id> <phase> <options>` using the pipeline of that run (so a child's route lists the child's phases); manual phases of children get their `phase run|done|fail` hint with the child's run id.
- `cancel <root>`: cascades to every non-concluded descendant (children first); a child id exits 2 naming the root. `clean <root>`: removes the worktrees of the run and of every descendant; a child id exits 2 naming the root.

- [ ] **Step 1: Write the failing tests** (CLI through `invoke`, output through `plain()`): `start` of a pipeline whose child has a human phase exits 3 and prints a hint with the child run id; `decide <child-run> <phase> done` and the same with the run omitted both complete the child and the parent; a full name given with the root run id resolves the child's phase; two phases waiting at once error with both pairs listed; `phase run|done|fail` on a human phase of a child; a route inside a child lists the child's phases as options; `cancel <root>` with a waiting child writes `run_completed` `cancelled` in both logs, `cancel <child>` exits 2 naming the root; `clean <root>` removes the parent's and the child's worktrees and leaves the branches and logs; `clean <child>` exits 2.
- [ ] **Step 2: Run to make sure they fail.** **Step 3: Implement.** **Step 4: Tests, ruff, exit codes.**
- [ ] **Step 5: Commit** `git commit -m "Address phases and runs inside child runs from the CLI"`

### Task 49: `loop`, `trigger` and `route` on a sub-pipeline phase

**Proposal 7 approved (option A).** `trigger` and `route` on a sub-pipeline phase need nothing new (Task 47 already honours recorded trigger decisions; `route` runs after `phase_completed`); this Task proves it and adds the loop.

**Files:** Modify `src/lasagna_cli/phases.py` (loop iterations for pipeline phases; `_resume_loop` for a human `until`), `subpipelines.py`; create `tests/test_subpipeline_loop.py`.

**Interfaces (if Proposal 7 is approved as recommended):**
- Each iteration `n`: child `<run>.<phase>.<n>` started from the parent's HEAD, merged as soon as it is done, then the `until` decision with `outputs.<name>` set to that child's outputs; `continue` starts iteration `n+1` (new `phase_started`, new child, `base_commit` the previous merge commit); `stop` records `phase_completed` with the outputs of the last child and, as `commit`, the HEAD when it differs from that child's `base_commit`, else `null`; `continue` after `max_iterations` fails with `max_iterations`.

- [ ] **Step 1: Write the failing tests**: a loop of three iterations over a child that appends a line to a file: three children `.1`, `.2`, `.3`, each starting from a HEAD that already holds the earlier lines, the file ends with three lines, no conflict, one `decision` of kind `loop` per iteration, `phase_completed.commit` is the last merge; `max_iterations: 2` that never stops fails with `max_iterations`; a human `until` waits once (`phase_waiting` for `loop`), `decide continue` runs the next iteration, `decide stop` completes; an agent `until` leaves the worktree as before (the merge is already committed, so no snapshot commit is made); a trigger `skip` on a sub-pipeline phase skips it and starts no child; a route after a sub-pipeline phase picks a branch; **the merge of iteration `n` is derivable from the log**: `run_started.base_commit` of child `.n+1` equals the HEAD after merge `n` (assert on the log, no new event).
- [ ] **Step 2: Run to make sure they fail.** **Step 3: Implement.** **Step 4: Tests, ruff, exit codes.**
- [ ] **Step 5: Commit** `git commit -m "Repeat sub-pipeline phases with loop"`

### Task 50: remove `support.py`, end-to-end test, M5a verification

**Files:** Delete `src/lasagna_cli/support.py`; modify `cli.py` (the call in `_start_from_snapshot`), `tests/test_start_cli.py`, `tests/test_engine_human.py`, `tests/test_engine_machine.py`, `tests/test_engine_agent.py`, `tests/test_spec_to_code_e2e.py` (they mention `unsupported_features`); create `tests/test_subpipeline_e2e.py`. After approval, edit the local `harness/PROTOCOL.md` (§10 last paragraph, §9 `status`, §11) with every approved decision.

- [ ] **Step 1: Write the failing test**: a project with a root pipeline of three phases, the middle one a sub-pipeline with a human phase and a machine phase, a route inside the child; `lasagna start` exits 3; `lasagna decide` of the child's phase exits 0; `status` is `done` for the root and the child; the root's branch has the phase commits and one merge commit; `git log --graph` shows the merge; `lasagna validate` passes; **`start` no longer refuses a pipeline with sub-pipelines, and nothing is refused any more** (the tests that asserted the refusal now assert the start). `start` of a pipeline nested deeper than `max_depth` still exits 2 through validation (R11).
- [ ] **Step 2: Run to make sure it fails.** **Step 3: Fix what it shows.** **Step 4: Full verification.** `uv run pytest -v`, `uv run ruff check --no-cache .`, `uv run ruff format --check .`, each exit code checked. By hand in a scratch repo outside the project: a parent pipeline with a machine phase, a sub-pipeline phase whose child has a human phase and a machine phase, and a final machine phase; `lasagna start`, `lasagna status`, `lasagna decide`, `git log --graph --oneline`, `lasagna clean`. Expected: exit 3, then 0 and `done`, a merge commit on the parent's branch, both worktrees removed by `clean`.
- [ ] **Step 5: Commit** `git commit -m "Stop refusing sub-pipelines"`; push, wait for every CI job of the push and of the pull request, open a PR to `develop`, then stop for the M5a review.

---

## M5b: resume

(Branch `m5b-resume`, after M5a is merged.)

### Task 51: resume rules in the replay (`state` and `flow`)

Proposal 9 (b), (c), (d). Pure: no I/O.

**Files:** Modify `src/lasagna_cli/state.py` (`PhaseState.completed`, loop decisions dropped when `phase_started` has `iteration` 1), `flow.py` (the retry rule), `status.py` if it lists `completed`; create `tests/test_resume_state.py`.

**Interfaces:**
- `PhaseState.completed: bool = False`: true when a `phase_completed` came after the latest `phase_started`, whatever event follows (a failed route is `phase_completed` then `phase_failed`).
- `flow.next_step`: a phase that is `failed` while the run is not `failed` (a `run_resumed` or the closing events came after) is `Execute` again, or counts as `done` when `completed` (so `DecideRoute` follows). A `failed` run still raises, as before.

- [ ] **Step 1: Write the failing tests** (hand-built event lists, no git): replay of `run_completed` `failed`, `run_resumed`, `phase_failed` `interrupted` leaves the run `running` and the phase `failed`; `next_step` then returns `Execute` of that phase; a phase with `phase_completed` then `phase_failed` (route failure) then `run_resumed` gives `completed` true and `next_step` returns `DecideRoute`; the `trigger` decision survives; the `loop` decisions of the first attempt are gone after `phase_started` iteration 1 but kept across `phase_started` iteration 2 in the same attempt; the existing replay tests are unchanged.
- [ ] **Step 2: Run to make sure they fail.** **Step 3: Implement.** **Step 4: Tests, ruff, exit codes.**
- [ ] **Step 5: Commit** `git commit -m "Replay resumed runs and retry their failed phase"`

### Task 52: `lasagna resume` for a run without sub-pipelines

Decisions 1-4, Proposals 8-12 (plain phases).

**Files:** Create `src/lasagna_cli/resume.py`, `tests/test_resume.py`; modify `cli.py` (`resume` command, `EngineError` handling in every driving command), `session.py` (`open_session` accepts a run that is `failed` or interrupted), `phases.py` (a failed phase restarts at iteration 1; `_resume_loop` only for `running` or `waiting`).

**Interfaces:**
- `resume.last_recorded_commit(events) -> str`: the last non-null `commit` of a `phase_completed`, else `base_commit`. Pure.
- `resume.prepare_run(root, ctx, writer, *, by="human")`: appends `run_resumed`; appends `phase_failed` `interrupted` for every phase `running` (including a child phase in mode `pipeline`) with no final event; `gitops.ensure_worktree` (recreating a missing worktree or branch from the log); `reset_to(worktree, last_recorded_commit)` unless the failed phase is a sub-pipeline phase (Task 53).
- CLI `lasagna resume [RUN]`: rules of Proposal 10, then `Engine.drive()` and `_report`.
- Every driving command (`start`, `resume`, `decide`, `phase *`) catches `EngineError`, prints `error: <message>` and `run <id> was left interrupted; lasagna resume <id>`, exits 1.

- [ ] **Step 1: Write the failing tests** (real repositories; fake agents and machine phases; `resume` through the CLI): a run whose machine phase failed with `exit_code` resumes, the phase re-runs from a clean worktree (a stray file the first attempt left is gone, an ignored file stays) and the run completes; a run interrupted by Ctrl+C resumes (`phase_failed` `interrupted` already there, no duplicate); a run left by an `EngineError` (monkeypatch to raise between two phases) shows as interrupted, prints the message with exit 1, and `resume` finishes it; a log with `phase_started` and nothing else (the process died) gets `phase_failed` `interrupted` written by `resume`; a recorded trigger `start` is not asked again; a failed `route` repeats only the route (the phase does not run again: a marker file counts one run); **a loop interrupted in iteration 2 restarts at iteration 1** (decision 4: the first `phase_started` after `run_resumed` has `iteration` 1 and the iteration-1 output file is rewritten); a human `until` that was decided before the failure does not break the count after the restart; **snapshot test (decision 3, Proposal 18)**: an agent `until` interrupted during its decision (the fake agent raises `Interrupted` through the runner after `snapshot_commit`) leaves the temporary commit on the branch; after `resume`, the branch tip equals the last recorded commit, `git log` contains no commit with `SNAPSHOT_MESSAGE`, and the run completes; **unfinished start (decision 1)**: a log with only `run_started` and no worktree, then no branch, resumes by creating them (the branch from `base_commit`) and runs to the end; a worktree removed by `clean` after a failure is recreated from the branch on `resume`; the refusals of Proposal 10 (unknown, `done`, `cancelled`, `waiting`, busy lock, child id) each exit 2 with their message; `RUN` omitted picks the only resumable run and errors with several.
- [ ] **Step 2: Run to make sure they fail.** **Step 3: Implement.** **Step 4: Tests, ruff, exit codes.**
- [ ] **Step 5: Commit** `git commit -m "Add lasagna resume"`

### Task 53: resume through sub-pipelines

Proposals 7(d), 8, 9(e). The loop part is blocked on Proposal 7.

**Files:** Modify `src/lasagna_cli/resume.py` (`reset_target`, recursive `resume_child`), `subpipelines.py` (re-enter a child that is failed, interrupted or done), `phases.py`; create `tests/test_resume_children.py`.

**Interfaces:**
- `resume.reset_target(phase, child_log_exists, reason, events, child_events) -> Reset`: the cases of Proposal 8 (`last_recorded_commit`, the child's `base_commit`, or `HEAD` only).
- In `SubPipelines.run`, when the parent phase is retried: child `failed` or interrupted, call `resume.prepare_run` on the child (its own `run_resumed`, closing, reset) and write a parent `phase_started` with the same `child_run` and iteration; child `done`, skip to `finish`.

- [ ] **Step 1: Write the failing tests**: a child phase fails, the root run is `failed`; `resume <root>` writes `run_resumed` in the **child's** log as well (`resume <child>` exits 2 naming the root), re-runs only the failed child phase (the completed ones are not run again: marker files), merges, and the root completes; the parent's new `phase_started` has the same `child_run` and the same iteration and no `.2` child exists; Ctrl+C inside a child and a `resume` of the whole tree; three levels deep; **merge-only retry (Proposal 18)**: after `merge_conflict`, the person resolves by committing on the parent's branch, `resume` runs only `merge_branch` (the child's phases are not re-run: markers), the commit of the person survives (`reset --hard HEAD` only), and `phase_completed` has the right `commit`; a child that was `done` whose merge event was never written (the log stops after the child's `run_completed`) is merged again after a reset to the child's `base_commit`; a branch the person already merged by hand completes with the commit of HEAD; a child log that does not exist yet (the process died between the parent's `phase_started` and the child's `run_started`) is created with the same id; a loop sub-pipeline interrupted in iteration 3 restarts at iteration 3 reusing its child and iterations 1 and 2 stay merged; **interruption between the merge of iteration `n` and the start of `n+1`** (three cut points: after the merge before the `until` decision; after the decision before the parent's `phase_started` of `n+1`; after that before the child's `run_started`): in each, `resume` keeps the work of iterations 1..n in the parent branch (file contents), no iteration is merged twice (no duplicated line, merge commits counted), and the run completes.
- [ ] **Step 2: Run to make sure they fail.** **Step 3: Implement.** **Step 4: Tests, ruff, exit codes.**
- [ ] **Step 5: Commit** `git commit -m "Resume child runs and retry failed merges"`

### Task 54: `spec-to-code` resume end to end and M5b verification

**Files:** Create `tests/test_resume_e2e.py`; modify `tests/fakes/fake_agent.py` if needed; after approval, finish the local `harness/PROTOCOL.md` (§7, §8, §9, §11).

- [ ] **Step 1: Write the failing test**: `spec-to-code` with fake agents as in `test_spec_to_code_e2e.py`, an implement fake that fails in iteration 2 (the run is `failed`), then `lasagna resume` and an implement fake that completes: the phase restarts at iteration 1 (decision 4), the branch ends with the same two phase commits, `status` is `done`, `phase_failed` `interrupted` or `exit_code` is in the log before `run_resumed`. A second case: the process dies after iteration 1 (the log is cut with an `Interrupted` runner) and a `status` right after shows `interrupted: <phase> (run lasagna resume <run>)`.
- [ ] **Step 2: Run to make sure it fails.** **Step 3: Fix what it shows.** **Step 4: Full verification.** `uv run pytest -v`, `uv run ruff check --no-cache .`, `uv run ruff format --check .`, each exit code checked. By hand in a scratch repo: a sub-pipeline whose child phase fails the first time (a marker file makes it pass the second time), `lasagna start` exits 1, `lasagna resume` exits 0, `git log --graph --oneline` shows the merge, `lasagna status` shows both runs `done` and `lasagna clean` removes both worktrees.
- [ ] **Step 5: Commit** `git commit -m "Cover resume end to end with fake agents"`; push, wait for every CI job of the push and of the pull request, open a PR to `develop`, then stop for the M5b review.

## Out of scope for M5 (later milestones)

- `README.md`, install instructions and the acceptance checklist (M6). M6 carry-overs already recorded: the manual check of Task 43 of M4 (an agent wrapping `bash -c`, trigger, route and `until` decided by an agent, no snapshot commit in the log); the real-terminal check of interactive phases; the explicit Python version in the install docs; restoring `readme` in `pyproject.toml`; `lasagna init` completing an incomplete `.lasagna/`. New from this plan: the manual `merge_conflict` and `resume` check goes into the checklist.
- `foreach` and parallelism between sub-pipelines, active triggers, roles, machine constraints, optional phase inputs, SQLite index (§12).

## Open points

- **The retry after `max_iterations` of a loop on a sub-pipeline phase** (Proposal 7) restarts at the failed iteration, whose child is already `done`: it merges again, the recorded `continue` decision and the limit fail it again at once. The recommendation keeps it that way (a deterministic failure the person can cancel); say if you prefer that this one failure restart from iteration 1 with a new child.
- **`cli.py` is 643 lines** and M5 adds `resume`, the tree walk and the cascades (~200 lines). Splitting the commands out of it is not part of M5; if it passes 850 lines, a pure-refactoring Task goes first in the next milestone.
- A `resume` that follows a manual commit on the parent's branch in the plain case (not a merge conflict) discards that commit, as §8 says; the README of M6 should warn that the worktree of a run is Lasagna's.
