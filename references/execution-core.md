# Execution Core

The single per-wave algorithm used by `/spec-exec`, `/spec-loop`, `/spec-team` and `/spec-quick`.
Deterministic work is done by the CLI; agent fan-out is done by the Workflow tool; you make the
judgment calls in between.

```
SS="python3 ${CLAUDE_PLUGIN_ROOT}/scripts/spec-state.py"
```

Call it via Bash. It never prompts (the plugin's PreToolUse hook auto-allows it). Every subcommand
takes the spec name first; `$SS -h` lists them.

## Rules that are enforced for you

- **Stop hook**: you cannot end the turn while the current batch has tasks `in_progress` or
  `completed` with `wired: pending`. Finish the wave (`wave-commit`) or undo it (`wave-rollback`).
- **Commit hook**: `git commit` is denied while `state.json` has unstaged changes. Stage it with the code.
- **Merges, files, gates and wiring** are decided by `$SS wave-finish` (git, stat, grep), never by an
  agent's self-report.
- **Autonomy**: never call AskUserQuestion during execution. Decide, log with `$SS log`, continue.

## Agents that stop early

Sonnet agents have a turn limit (`maxTurns`) and are cut off at it. They know the limit and save partial
results. When one returns nothing, or a report that says it is partial, continue it **once**; never
treat silence as success and never start over from zero:

- Workflows do this themselves (`run/wave-N-partial-*.md`). A tester that stays silent has the verdict
  `NO_REPORT`: its task is not verified.
- Agent tool: name a partial file in every dispatch (`<absolute spec dir>/run/partial-<agent>.md`). To
  continue, use SendMessage to the same agent if you can, otherwise dispatch a new one with the original
  prompt plus "you continue an earlier run; read <partial file> first".
- `spec-validator` is read-only: it returns `VALIDATION PARTIAL` with a `Not checked` list. Dispatch it again
  with that report in the prompt.
- Still unfinished after the continuation: treat the work as failed and say what is missing.

## Step 0: Preflight (once per invocation)

```
$SS phase-gate <spec> validated        # stop with its message if it fails
$SS deps <spec>                        # cross-spec dependency gate
$SS drift <spec>                       # exit 1 => referenced files changed
$SS validate <spec>                    # tasks.md <-> state.json structure; exact paths in Files
$SS integrity <spec>                   # warn on mismatch, then: $SS integrity <spec> --update
$SS detect-gates <spec>                # no-op if init.sh already has gates (init detects or inherits them)
$SS exec-start <spec>
```

- On **drift**: dispatch `spec-debugger` with the drift output and the rule "the codebase is the source
  of truth; fix spec files only (requirements.md, design.md, tasks.md)". Then `$SS sync-tasks`,
  `$SS integrity --update`, `$SS set <spec> reproducibility.git_sha_start "<HEAD sha>"`.
- On **validate** failure: dispatch `spec-debugger` with the errors (spec files only), re-run, stop if still failing.
- If `$SS get <spec> quality_gates.baseline_errors` is `{}`: run `$SS run-gates <spec> --baseline`.

## Step 1: Open the wave

```
$SS wave-start <spec> [--no-parallel]
```

It refuses to start while files outside `.claude/specs/` are uncommitted (it lists them: commit or
stash them), detects a wave left open by an interrupted run (exit 3: run `wave-finish` if
`run/wave-N-results.json` exists, else `wave-rollback`), marks the batch `in_progress`, records the
pre-wave commit, and writes the complete Workflow input to `run/wave-N-args.json`: groups, task
blocks, file boundaries, state summary with one-line summaries of finished tasks, the import manifest
(path -> exported symbols of earlier waves), lessons, and the full spec on the first wave or a retry.
`{"done": true}` -> go to Step 5.

Then `$SS hook <spec> wave_start N` and `$SS progress <spec> "Wave N" "<k> tasks"`. If several tasks
in the wave add packages, install them all on the main branch first and commit.

## Step 2: Implement (Workflow)

Call the **Workflow** tool with `scriptPath` = `${CLAUDE_PLUGIN_ROOT}/workflows/wave.js` (no need to read it) and `args` = the JSON object in `run/wave-N-args.json` (pass it as real JSON, not a
string). Each task runs through its own pipeline and waits for no other task of its group: `spec-implementer` ->
`spec-reviewer` (that task's diff, read from `run/wave-N-T-X.diff`, plus the files its siblings change) ->
on any finding one `spec-debugger`, and a second look unless all findings were LOW. Low-risk tasks, and tasks the owner
marked `**Review**: light`, are not reviewed. Groups run in order,
because they share files, then `sequential` one at a time. Wait for the completion notification; do not poll.

Tasks of a group work in git worktrees. `$SS set <spec> parallel.isolation '"shared"'` lets them work in the main
checkout instead: faster to set up, no merges, but one agent's half-finished file can break another
agent's test run. Agents do not commit then; `wave-commit` does.

The completion notification names the tool's output file. Do not copy the results by hand; pass that file to `wave-close`,
which also books the tokens.

Every prompt also gets `.claude/specs/rules.md` and `.claude/specs/<spec>/rules.md` (rules of the project and of the
spec: write them there once, not into each task) and what reviewers found in earlier waves.

Without the Workflow tool, dispatch the same agents with the Agent tool (`isolation: "worktree"` for
groups of 2+, all in one message) using the prompt text from `wave.js`, and write their structured
results to the same file.

## Step 3: Close the wave

```
$SS wave-close <spec> --results <output file of the Workflow tool>
```

It stores the results, runs `wave-finish`, and if nothing is open also `wave-commit` and the next `wave-start`. It prints at most
20 lines; everything is in `run/wave-N-finish.txt`. Exit 0: go on with Step 2 for the new wave. If it stops, it says what is next:

- **exit 1**, a problem: handle it as described below, then `wave-close <spec> [--after-debugger] [--keep-shared ...]`.
- **exit 2**, a review point: a task is still REJECTED, has a CRITICAL finding or was not reviewed, or the wave has a
  high-risk task and needs the wave review (Step 4). Settle it, then `wave-close <spec> --reviewed [--fail T-x]`.

Use `--no-start` in single-iteration runs (`/spec-exec`, `/spec-quick`) and `/spec-team`, and when the wave needs docs (Step 4 item 5).
`T-x says <file> stays red until T-y`: check that it is true, then run the printed `known-red` command.
`not run` / `not checked` lines are gaps an implementer admits: close them or repeat them in your final report.

What `wave-finish` does and how to handle its problems:

In task order it merges each worktree branch (a conflict aborts that merge and fails only that task,
which re-runs sequentially next wave), removes merged worktrees, fails tasks with no result, no changes or
missing files, reports edits to `parallel.shared_files` that no task in the wave owns, runs
`parallel.post_merge_commands`, the gates in diff mode with the secret scan, and `verify-wired` on the
surviving tasks. A declared file counts as delivered when the task deleted it and reported that, or names it in
`not_created` with a reason; a task with `no_change` passes only if its reviewer approved it (results in `tasks.<id>.wiring`). Uncommitted work in the main tree is kept;
`wave-commit` commits the wave's part of it.

- Exit 0: go to Step 4.
- Exit 1: it prints the problems and the next action. Dispatch `spec-debugger` with them (gate
  evidence is in `evidence/tests/`; for wiring, the task's `Wire into` line), then run
  `$SS wave-finish <spec> --after-debugger`. Only that flag counts an attempt; a repeat after your own small
  fix (results file, `set-task`) is plain `wave-finish` and free. Never leave the flag out after a debugger
  run: it is what ends the loop. After 2 attempts it says STOP and prints the `wave-commit --force --fail` /
  `wave-rollback` choice: take `wave-commit --force --fail <ids>` unless the wave broke the build, then `wave-rollback`.
- Gates run at the same time and are skipped while no file changed since they passed (`gates_serial=1` and
  `run-gates --no-cache` turn this off; see `quality-gates.md`).
- **Diff mode** compares error counts with the baseline. A gate that fails without a countable error (shown as
  `errors -1`: crash, killed, missing command) passes only if the baseline failed the same way.
- **Missing gates are a PROBLEM.** Add them to the spec's `init.sh` (`$SS detect-gates <spec>` tries it for
  you). `gates_off="<reason>"` there switches them off; that is the owner's choice, never yours.
- **It never discards work.** Two problems are yours to decide, not a debugger's; both leave the files
  where they are and put a copy in `run/wave-N-*.patch`:
  - *Shared file changed, no owner*: read the diff. Wanted (a finished fix, a package you installed for
    the wave) -> `$SS wave-finish <spec> --keep-shared <file> ...` (remembered for this wave).
    Unwanted -> undo that edit yourself and re-run.
  - *Uncommitted work in a worktree*: commit it there and re-run, or give the task up with
    `wave-commit --force --fail`.
- `wave-rollback` saves everything it undoes to `run/wave-N-rollback.patch` (`git apply` restores it).
- Next.js pages, layouts, route handlers and middleware count as wired: the framework loads them by path.
  Other modules of the same task still need a usage. For another framework set regexes:
  `$SS set <spec> parallel.entry_patterns '["^src/routes/.*\\.tsx$"]'`.
- test-lint `depends-on-existing-rows` means: this test file imports a database client and reads through it,
  but never creates a row. Labels, comments and test names that say "select" do not count.
- Config-only tasks with no exports: `$SS set-task <spec> T-X --wired n/a` with a logged reason, then re-run.
- Several failing tasks: debuggers run one at a time (they share the working tree).

## Step 4: Review and commit

`wave-close` has done all of this when it exits 0, except the docs of item 5. The steps by hand, for a wave that needs more:

The task reviews of step 2 are in `evidence/reviews/wave-N-tasks.md`; `wave-finish` writes that file and prints the
verdicts. A task that is still REJECTED: debugger once, then `--fail` it. `NO_REVIEW`: nobody reviewed it; review it
yourself. CRITICAL findings are in `review.critical` of the results file; item 2 applies to them too.

0. Before the wave review of `/spec-team`, run `$SS wave-finish <spec>` instead of `wave-close`.
1. Only if the wave has a `high` risk task or you run `/spec-team` (otherwise go to item 2):
   read `${CLAUDE_PLUGIN_ROOT}/workflows/verify.js` and call **Workflow** with `args` =
   `{ spec, wave, ids, tasks: { id: { block, handoff, risk } }, diffPath: <output of $SS task-diff <spec>>, taskReviews: true,
   wiringEvidence: <the wiring section of wave-finish's output>, team: <true in /spec-team>, rules, designPath, root, runDir: <from the args file> }`
   (`block` from the args file, `pre_wave_sha` from `$SS get <spec> execution.pre_wave_sha`).
   Review depth follows each task's story risk: `high` deep, `normal` standard, `low` neither tester
   nor reviewer (a wave of only low-risk tasks skips the review). Team mode runs one `spec-tester` per
   non-low task first.
2. Write `review.report` to `evidence/reviews/wave-N.md` and each `review.critical` entry to
   `handoffs/security-T-X-critical.md`; add the counts to `security.findings` with `$SS set`.
3. Tester failures (`NO_REPORT`: test that task yourself or list it as not verified) and CRITICAL findings: `spec-debugger` (max 2 per issue), then
   `$SS wave-finish <spec> --after-debugger`. Unresolved CRITICAL: `$SS log <spec> unresolved_critical --wave N` and continue. Rejected
   non-security tasks: debugger once, then continue.
4. `$SS wave-commit <spec> [--fail <ids still rejected>]`: marks tasks completed (wired yes/n/a) or
   failed, clears the batch and makes the single wave commit. It refuses unless the last `wave-finish`
   passed on exactly the present files: after any later change (tests a tester wrote, a debugger fix)
   run `wave-finish` again. `--force` overrides this and is logged; use it only after a STOP.
   It commits only files the wave's tasks own or reported, kept shared files, post-merge output and this
   spec's own folder. `wave-finish` and `wave-commit` list everything else: add what belongs to the wave
   (a debugger's extra file, the testers' `test_files`) with `--include <file> ...`, leave other people's
   files alone. **Code of failed tasks is not committed**: it stays in the working tree for the retry, with
   a copy in `run/wave-N-T-X.patch`. Files a finished task also needs are committed and named.
   `--include-failed` commits all of it. Then `$SS hook <spec> task_complete T-X completed`
   per completed task and `$SS progress <spec> "Wave N done" "<done>/<total>"`.
5. **Docs for the wave**: if a completed task changed user-facing behaviour (UI, API, CLI, config),
   dispatch `spec-documenter` in incremental mode with the one-line task summaries
   (`$SS summary <spec>`), `decisions.md` and the changed files: "update the project's docs (`docs/`,
   or the path `$SS get <spec> docs_path` names) for these changes only; Edit existing pages, create a
   page only for a new feature". Commit with `git commit -m "docs(<spec>): wave N"`. Skip it for waves
   with only internal changes.
6. **Stuck tasks** (`failures >= 3`): if `decomposed` is already true -> `--status skipped` and log
   `AUTO-SKIP`. Otherwise dispatch `spec-tasker` to split it into 2-3 tasks with non-overlapping
   Files, new IDs after the max existing, `decomposed_from: T-X`; set the original's `Status` to
   `decomposed` in tasks.md, `$SS set <spec> tasks.T-X.decomposed true`, `$SS sync-tasks`, `$SS integrity --update`.
   In both cases run `$SS clear-failed <spec> T-X`: it undoes the uncommitted code the task left behind
   (a patch is kept) so that the next wave can start.

Any stop (crash, interrupt, STOP) leaves the wave open; `$SS wave-start <spec>` reports exactly how to
resume it.

## Step 5: Completion

```
$SS complete <spec> && { $SS phase <spec> executed; $SS hook <spec> spec_complete completed; }
$SS trace <spec> --write                 # requirement -> task -> test -> doc matrix, gaps listed
$SS exec-end <spec>
```

If the spec changed screens and a browser tool is available, look at each changed screen at 1440, 820 and 390 px and compare it
with the drawings, if the spec has any. Save the screenshots in `evidence/screenshots/`. Otherwise say "not checked in a browser" in your report.

Fix doc gaps from the trace with one more incremental documenter pass. Then add the owner sign-off item
(the owner answers it when they review; `/spec-ship` requires it):
`$SS decide <spec> add --kind open_question --area other --text "Accept <spec> as built (traceability.md)?" --recommended "accept"`.

Print `$SS status <spec>` and `$SS timing <spec>`, and suggest `/spec-ship` (or `/spec-accept` for a
full acceptance run, `/spec-security-audit` for high-risk specs).

If the invocation is single-iteration (`/spec-exec`, `/spec-quick`, or `--max-iterations` reached),
still run `$SS exec-end <spec>` before stopping and report `$SS status <spec>`.

## Several specs at once

`$SS workspace <spec>` gives a spec its own worktree, branch `spec/<spec>`, database prefix and reserved migration number
(settings in its `init.sh`); `$SS workspace --list` shows them. Run each spec in its own session inside its workspace.
Never run two specs in one checkout at the same time.

## Dry run

With `--dry-run`: print `$SS batch` and `$SS summary` (do not run `wave-start`), estimate ~8k tokens per task, and stop. Do not dispatch anything.
