# Quality Gates Reference

Gates run after every wave via `spec-state run-gates`. They are deterministic: no AI judgment decides
pass or fail, and the raw output is persisted to `evidence/tests/` for acceptance.

## Configuration (`init.sh`)

```bash
gates=("lint:npm run lint" "typecheck:npx tsc --noEmit" "test:npm test" "integration:node scripts/smoke.js")
```

- Any gate name works; `lint`, `typecheck`, `test` are conventional.
- A gate named `integration` is skipped by the normal run and executed only with
  `run-gates --only integration --integration` after the whole wave merged (smoke test).
- `spec-state detect-gates` writes this array from `package.json` scripts, `pyproject.toml`,
  `Cargo.toml`, `go.mod` or a `Makefile`.
- Legacy variables `lint_cmd`, `typecheck_cmd`, `test_cmd`, `integration_cmd` are still read.

## Speed

- Gates run at the same time. `gates_serial=1` in `init.sh` runs them one by one, for gates that share a port,
  a database or a build folder.
- A gate that exited 0 is skipped while nothing changed: same command and same git tree id of the working tree
  (HEAD, diff and untracked files). Failures, passes with known errors and gates that change files are never
  remembered. Git-ignored files (`.env`, `node_modules`) and services are not part of the id; after
  changing those use `run-gates --no-cache`.
- `detect-gates` sets up incremental `tsc`. ESLint's `--cache` is not set by default: with type-aware rules it
  misses errors caused by changes in other files. Add it to the gate command if you use no such rules.

## Related tests, unstable tests, red on purpose

With `test_files_cmd` in `init.sh` (all settings are explained there) `wave-finish` adds a gate `tests`:

- It runs the changed test files and those that name a changed source file, in groups at the same time.
  `test_setup` gives each group its own database, for example a Postgres `CREATE DATABASE x TEMPLATE clean`.
  A test that reaches the change only through other modules is **not** found; the last wave runs all tests.
- `last_gates` (default `test`) wait for the last wave: the one after which no task is open. `run-gates` called by
  hand defers nothing.
- Failed files run once more alone, up to 12 runs. Pass: `UNSTABLE`, logged, never remembered as passed and does not block
  the wave. Fail: the gate fails. With more failures nothing is repeated.
- Agents run tests with `run-tests <spec> --files ...`, which gives every run its own database. The prompts say so.
- `known-red <spec> --add <file> --task T-x --why "..."` names a file whose tests or type errors stay red until a later
  task. It is left out until the wave of that task, then it must be green and leaves the list. `complete`
  refuses while the list is not empty.

## Diff mode (baseline-aware)

Projects with pre-existing failures must not block on them. `spec-state run-gates --baseline` runs
every gate once before execution starts and records the error count per gate in
`state.json.quality_gates.baseline_errors`. Later runs fail a gate only when it exits non-zero **and**
its error count exceeds the baseline. `scripts/spec-loop.sh` records the baseline automatically;
in-session orchestration does it in execution-core Step 0.
A gate that fails without printing a countable error (crash, killed, missing command) is recorded as -1 and
passes only if the baseline failed the same way.

Error count = lines matching `error`, `FAIL`, `FAILED`, `FAILING` or `✗` (case-insensitive).
That is a heuristic; when a tool supports file arguments or JSON output and you need precision,
make the gate command itself scope to changed files.

## Secret scan

Built into `run-gates --changed <files>`: filenames `.env*`, `*.pem`, `*.key`, `*.p12`, `*.pfx`, and
content patterns for AWS keys, private keys, GitHub tokens, OpenAI-style keys and Slack tokens.
Findings are written as `path:line:pattern` only, never the matched value.

## Pipeline per wave

```
run-gates (lint, typecheck, test, secret scan)  --fail-->  spec-debugger (max 2)  --still failing-->  task rollback, failures += 1
verify-wired --apply (grep evidence)            --fail-->  spec-debugger (max 2)  --still failing-->  failures += 1
run-gates --only integration --integration      --fail-->  wave rollback to pre-wave SHA, re-run sequentially
spec-reviewer (Opus; quality + security)        --CRITICAL--> spec-debugger (max 2) --unresolved--> logged, release blocked
```

## Failure tiers

1. **Retry**: debugger fixes, gate re-runs (2 attempts).
2. **Task rollback**: `git checkout <pre_wave_sha> -- <task files>`, `set-task --status failed --fail`.
3. **Wave rollback**: `git reset --hard <pre_wave_sha>` when the integration gate fails or 3+ tasks
   in a wave fail; the wave re-runs with `batch --no-parallel`.
4. **Auto-skip / decompose**: a task with 3 failures is split once by the tasker; if a sub-task fails
   3 times it is skipped and logged. Execution never pauses for a human; review the audit log afterwards.
