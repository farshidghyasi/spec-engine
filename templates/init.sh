#!/bin/bash
# init.sh - Project configuration for spec-engine execution
#
# Read by `scripts/spec-state.py` (gates, run-gates, hook). Uncomment and
# customize for your stack. `spec-state detect-gates` fills this in
# automatically for Node, Python, Rust, Go and Makefile projects.

# ==============================================================================
# QUALITY GATES
# ==============================================================================
# Array of "name:command". All gates run at the same time after every wave, and a gate that passed is
# not run again while no file changed. If your gates disturb each other (same port, same build folder):
# gates_serial=1
# A gate named "integration" only runs post-wave (smoke test), never per task.
#
# gates=("lint:npm run lint" "typecheck:npx tsc --noEmit" "test:npm test")
# gates=("lint:ruff check ." "typecheck:mypy ." "test:pytest")
# gates=("lint:golangci-lint run" "test:go test ./..." "integration:./scripts/smoke.sh")
#
# Without gates wave-finish reports a PROBLEM. To work without them on purpose, give the reason:
# gates_off="documentation only"
#
# TEST FILES IN GROUPS (recommended when the test gate takes longer than a minute)
# With test_files_cmd every wave runs only the tests related to its change (changed test files and those that
# name a changed file), in groups at the same time. The "test" gate waits for the last wave, where everything runs.
# Files that fail run once more alone; what passes then is reported as UNSTABLE, never as a pass.
# test_files_cmd="npx vitest run"          # gets the test files as arguments
# test_groups=8                            # default: half the CPU cores, at most 8
# test_setup='createdb -T app_clean "$SPEC_TEST_DB" && export TEST_DATABASE_URL="postgresql:///$SPEC_TEST_DB"'
# test_teardown='dropdb --if-exists "$SPEC_TEST_DB"'
# test_alone='performance|benchmark'       # regex: run after the groups, not next to them
# test_ignore='^e2e/'                      # regex: never run by this (browser tests)
# test_always='^tests/architecture/'       # regex: run in every wave
# last_gates="test build e2e"              # gates that wait for the last wave (default with test_files_cmd: test)
#
# OWN WORKSPACE PER SPEC (spec-state workspace <spec>)
# migrations="drizzle"                     # folder with numbered migrations: reserves the next free number
# workspace_copy=".env.local"              # files git does not carry over
# workspace_setup="npm ci"
#
# Legacy single variables are still accepted: lint_cmd, typecheck_cmd, test_cmd, integration_cmd

# ==============================================================================
# EXECUTION CONTROLS
# ==============================================================================
# Token budget enforced by scripts/spec-loop.sh (reads real usage from `claude -p`).
# Defaults to tasks x 50000 when unset; also stored in state.json.execution.budget_cap.
# budget_cap=500000

# ==============================================================================
# LIFECYCLE HOOKS (optional, best-effort, 30s timeout)
# ==============================================================================
# hook_on_wave_start=""      # args: spec_name, wave_number
# hook_on_task_complete=""   # args: spec_name, task_id, status
# hook_on_spec_complete=""   # args: spec_name, final_status
#
# Example: hook_on_spec_complete="bash .claude/hooks/slack.sh"
