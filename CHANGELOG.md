# Changelog

Behaviour changes are marked **Changed behaviour**.

## 3.3.0 (2026-12-23)

- **Changed behaviour** `wave-finish` no longer fails a task for a declared file it deleted and reported, or left out
  with a reason (`not_created`). A task that changed nothing passes if it says why (`no_change`) and its reviewer agrees.
- **Changed behaviour** test-lint `depends-on-existing-rows` also looks at the test helpers a test imports directly.
- **Changed behaviour** test-lint `server-import-in-client` ignores type-only imports and stops at `"use server"` modules.
  The local 3.1.1 had this fix; 3.2.0 was released without it.
- `wave-close` closes a wave in one command: results (straight from the Workflow tool's output file), `wave-finish`, commit,
  next `wave-start`, at most 20 lines. It stops for problems, open reviews and high-risk waves.
- Related tests: with `test_files_cmd` in `init.sh` each wave runs only the tests related to its change, in groups with a
  database each. **The full `test` gate then waits for the last wave.** Files that pass only when run alone are reported as
  UNSTABLE: not a pass, but no reason to stop the wave. Without `test_files_cmd` nothing changes. New command `run-tests`.
- `known-red`: files whose tests or types stay red until a later task. `complete` refuses while one is listed.
- `workspace`: own worktree, branch, database prefix and reserved migration number per spec.
- `.claude/specs/rules.md` and `<spec>/rules.md` go into every wave prompt, and so do the review findings of earlier waves.
- **Changed behaviour** LOW review findings are fixed too, without a second look. This costs one more agent for such a task.
- `**Review**: light` in a task skips its reviewer. Only the owner sets it; high-risk tasks are always reviewed.
- Implementers report what they did not run and did not check; `wave-finish` shows it.
- **Changed behaviour** In headless runs the tokens of implementers are no longer counted twice.
- **Changed behaviour** `init` accepts an existing folder that holds no spec file yet, for example only `run/`.

- **Changed behaviour** Gates run at the same time (`gates_serial=1` in `init.sh` for the old order), and a gate
  that passed is skipped while no file changed (`run-gates --no-cache` runs it anyway). A gate that times out is
  a FAIL; before, it crashed `run-gates`.
- **Changed behaviour** Up to 8 tasks of a wave run at once in new specs (was 3; the setting is
  `parallel.max_parallel_agents`). The old limit split a wave of 10 independent tasks into four groups that
  waited for each other. Running specs keep their stored value.
- **Changed behaviour** `wave.js` runs one pipeline per task: implement, review, fix, second look. Medium and
  higher findings are fixed even when the task is approved. No task waits for the
  slowest one before its review. The wave-level review in `verify.js` now runs only for waves with high-risk
  stories (`taskReviews: true`). `wave-finish` writes the task reviews to `evidence/reviews/wave-N-tasks.md`.
- **Changed behaviour** Reviewers read the diff and design.md from files; the new `task-diff` command writes the diff.
  Before, both were pasted into the prompt.
- Every wave prompt names the checkout path. `parallel.isolation: "shared"` runs a group in the main checkout.
- New specs get an incremental `tsc` gate.

## 3.2.0 (2026-12-23)

- **Changed behaviour** `wave-finish` no longer reverts edits to `parallel.shared_files` that no task of
  the wave owns. The edit stays in the tree, a copy goes to `run/wave-N-shared.patch`, and it is reported
  as a PROBLEM. Keep it with the new `wave-finish --keep-shared <file> ...`, or undo it yourself.
- **Changed behaviour** `wave-finish` no longer deletes a worktree that holds uncommitted work, and no longer
  fails its task. It reports a PROBLEM; commit the work there and re-run. Stray files that no task reported
  are saved to `run/wave-N-T-x.patch` before a merged worktree is removed.
- **Changed behaviour** `wave-commit` refuses unless the last `wave-finish` passed on exactly the present
  files (specs excluded). `--force` overrides it and is logged as `wave_commit_forced`; giving tasks up after
  a STOP is now `wave-commit --force --fail <ids>`. A wave opened with an older version needs one more
  `wave-finish` before its commit.
- **Changed behaviour** `wave-commit` no longer runs `git add -A`. It commits files the wave's tasks own or
  reported, kept shared files, post-merge output and the spec's folder, and lists the rest
  (`--include <file> ...` adds some of them). Files other people staged stay staged and out of the commit.
- `wave-commit` leaves the wave open and the state untouched when git refuses the commit (for example a
  failing pre-commit hook). Before, the tasks were booked although nothing was committed.
- **Changed behaviour** `wave-commit` leaves the code of failed tasks out of the commit, also when their branch
  was already merged. The code stays in the working tree for the retry, with a copy in
  `run/wave-N-T-x.patch`, and does not block `wave-start` or `spec-loop.sh`. `--include-failed` commits it.
  New commands: `check-clean`, and `clear-failed <spec> T-x` for tasks that were skipped or split.
- **Changed behaviour** `verify-wired` accepts Next.js entry files (pages, layouts, route handlers, middleware) as
  wired when the nearest package.json depends on `next`. A task that also delivers other modules still needs
  a usage of one of them. `parallel.entry_patterns` adds regexes for other frameworks.
- **Changed behaviour** `validate` rejects placeholders and globs in a task's `Files` (`drizzle/<NNNN>_x.sql`,
  `src/*.ts`). Before, the finished task failed with "declared files missing". Finished tasks are not checked.
- **Changed behaviour** The test-lint rule `depends-on-existing-rows` only looks at test files that import a
  database client (a driver, an ORM, or a project module named `db`, `database`, `prisma`, `drizzle` or
  `knex`), and only at code and at SQL handed to the database. "Select row a" in a label, comment or test
  name no longer triggers it. Tests that get their connection from a global or another module are missed.
- **Changed behaviour** Only debugger runs count towards the two attempts before STOP:
  `wave-finish --after-debugger` counts one, a plain repeat counts nothing. `execution.finish_attempts` is
  replaced by `execution.debugger_runs`; a wave opened with an older version starts at 0.
- **Changed behaviour** A gate that fails without printing a countable error is a FAIL. Before, it counted as
  "0 errors" and passed against a clean baseline, and against any baseline with errors. It is recorded as -1
  and passes only if the baseline failed the same way. If such a gate already failed silently when a running
  spec recorded its baseline, record it again: `run-gates <spec> --baseline`.
- **Changed behaviour** `init` detects the quality gates, and `init --parent` copies the parent's.
- **Changed behaviour** Missing gates are a PROBLEM in `wave-finish`, and `run-gates` exits 1. Before, both
  passed with "no gates configured; skipping". `gates_off="<reason>"` in `init.sh` switches gates off on purpose.
- **Changed behaviour** Agents with `maxTurns` are told their limit, save partial results under `run/` and report
  before they are cut off. `wave.js` and `verify.js` continue a silent agent once. A tester that stays silent
  now has the verdict `NO_REPORT`; before, it was dropped from the results. The validator stays read-only and
  returns `VALIDATION PARTIAL` with a `Not checked` list.
- **Changed behaviour** `wave-rollback` saves what it undoes to `run/wave-N-rollback.patch` first.
