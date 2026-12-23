# spec-engine

A Claude Code plugin for spec-driven development. Features go through a structured pipeline from
requirements to release, with wave-based parallel execution, deterministic quality gates, grep-verified
wiring, and a feedback loop of lessons.

Inspired by [Kiro](https://kiro.dev)'s spec workflow and descended from
[spec-driven-plugin](https://github.com/habib0x0/spec-driven-plugin).

```
/spec <name>   Requirements (EARS) -> Design -> Threat model -> Human gate -> Tasks (wave DAG)
/spec-validate EARS, traceability, codebase accuracy (auto-fix)
/spec-loop     per wave: parallel implementers -> gates (diff mode) -> wiring grep -> Opus review -> commit
/spec-accept   /spec-security-audit  /spec-ship (docs, release, smoke test, retro)
```

## Install

```bash
claude plugin install spec-engine@<marketplace>     # from a marketplace that lists this repo
# or, for local development, add this directory as a marketplace in `/plugin` and install from it
```

Requires `python3` (3.9+, stdlib only) and `git`.

## Quick start

```
/spec user-authentication     # interactive; approve the design at the human gate
/spec-validate
/spec-loop                    # or /spec-exec for one wave, /spec-team for a tester per task
/spec-security-audit
/spec-accept
/spec-ship --tag             # docs + release notes + tag + retro in one go (add --url to smoke-test a deploy)
```

Small change? `/spec-quick "fix the login button alignment on mobile"` creates a tasks-only spec and
runs it with the same gates and wiring verification.

## Commands

| Command | Description |
|---------|-------------|
| `/spec <name> [--consensus]` | Create a spec: interactive requirements, STRIDE threat model, mandatory design gate, task DAG |
| `/spec-quick <description>` | Tasks-only spec for 1-3 files, executed immediately |
| `/spec-brainstorm [idea]` | Explore an idea; optional domain-expert consultants (Opus) |
| `/spec-import <file>` | Convert a PRD/RFC/design doc into spec format |
| `/spec-refine` / `/spec-tasks` | Change requirements with impact analysis / regenerate tasks |
| `/spec-validate [--no-fix]` | Validate; auto-fix spec files against the real codebase |
| `/spec-exec` | Execute one wave batch |
| `/spec-loop [--dry-run] [--max-iterations N] [--no-parallel]` | Execute all waves autonomously |
| `/spec-team` | `/spec-loop` plus an independent tester per task |
| `/spec-status` / `/spec-dashboard [--deep] [--deps]` / `/spec-session` | Progress for one spec / all specs / guided mode |
| `/spec-accept` | Acceptance with traceability matrix and wiring audit |
| `/spec-security-audit [--comprehensive]` | 15-phase security audit, posture score |
| `/spec-ship [--tag] [--release] [--url] [--force]` | Docs, release (blocked by CRITICAL findings), optional smoke test, retrospective, in one run |
| `/spec-docs` / `/spec-release` / `/spec-verify --url` / `/spec-retro` | The same four steps individually |

## How it works

### The state CLI

`scripts/spec-state.py` does every deterministic step so it is done the same way every time:
spec scaffolding, SHA256 integrity, Kahn wave assignment from `tasks.md`, parallel-group planning by
file ownership, structural validation, drift detection, phase and dependency gates, quality gates in
diff mode with evidence files, secret scan, grep-based wiring verification, import manifests, token
accounting, lifecycle hooks, status and dashboard rendering. Skills and agents only orchestrate and
judge. `tasks.md` is the human-readable source of structure; `state.json` is derived from it and holds
runtime fields.

```
python3 scripts/spec-state.py -h
```

### Execution core

`/spec-exec`, `/spec-loop`, `/spec-team` and `/spec-quick` all follow
[`references/execution-core.md`](references/execution-core.md):

1. Preflight: phase gate, cross-spec dependencies, drift, structure, integrity, gate detection.
2. `wave-start`: refuses to run with uncommitted non-spec files, splits the current wave's pending
   tasks into parallel groups (disjoint `Files`; `shared_files` and failed tasks sequential), and
   writes the complete Workflow input to `run/wave-N-args.json` (task blocks, one-line summaries of
   finished tasks, import manifest of earlier waves by path and symbol).
3. Implementers (Sonnet) run in isolated worktrees with only their task, their file boundaries and that
   context.
4. `wave-finish`: merges branches in task order (a conflict fails only that task), reports shared-file
   edits nobody owns (never reverts them), checks declared files, runs post-merge commands, the gates (lint, typecheck, test,
   secret scan) in diff mode and `verify-wired`. Idempotent: the debugger fixes what it reports (2
   attempts) and it runs again.
   Before that, each task was already reviewed on its own right after it was implemented, and fixed if rejected.
5. One Opus review per wave with high-risk stories, covering quality, architecture, cross-task consistency and security.
   CRITICAL findings dispatch the debugger. In team mode a tester verifies each task first.
6. `wave-commit`: one commit per wave with state.json in it. `wave-close` does 4, 6 and the next `wave-start` in one. Stuck tasks (3 failures) are decomposed
   once, then skipped. Any interruption leaves the wave open; `wave-start` says how to finish it or
   `wave-rollback` it.

`spec-state timing <spec>` shows wall time per phase and wave and tokens and time per agent, from the
audit log and the dispatches every skill records with `tokens-add --phase --agent --seconds`.

### Risk tiers, schema first, CI parity

Every user story carries `**Risk**: high|normal|low` (high: money, auth, personal data, integrations,
destructive migrations; normal: UI or endpoints that write; low: read-only UI, settings, text). Tasks
inherit the highest tier of the stories they cover. The threat model covers only high and normal
stories (at most 10 criteria per high story, 3 per normal one). The per-wave review is deep for high
tasks and standard for normal ones; low tasks get gates, test-lint and wiring only, and a wave of only
low tasks skips the review. `risk --record` puts the tiers in the decision log for the owner.
`quick_mode` now means "every story is low".

`validate` fails a `tasks.md` in which a migration, schema or shared-contract task depends on feature
tasks or runs after feature tasks for the same story, and names the task to move.

`test-lint` (also run by `wave-finish`) catches what usually only fails in CI: hard-coded database URLs
and ports, literal seeded UUIDs, tests that read rows they never create, partly fake clocks, real waits
under fake timers, and server-only modules (DB drivers, `fs`) reachable from `'use client'` files
through any chain of imports. `ci-local` runs the run-steps of `.github/workflows/*.yml` locally with the
workflow's environment (`--port-map 5432:5434` for local service ports, `--skip` for provisioning
steps); other CI systems get a clear "unsupported CI" message. `/spec-ship` opens a PR only after it passes.

### Incremental validation, docs and acceptance

`integrity` keeps a fingerprint per story, design section and task. `integrity --sections` reports the
changed sections and the ones that refer to them, and `/spec-validate` and `/spec-refine --section` send
only those to the validator and planner. During execution a documenter updates `docs/` after each wave
with user-facing changes. At completion `trace --write` produces `traceability.md` (story -> tasks ->
tests -> docs, with gaps), and the owner sign-off is an open question in the decision log. `/spec-ship`
accepts a spec at `executed` when the trace has no gaps and the sign-off is approved.

### Decision log

Owner decisions (`OD-n`), planner defaults (`PD-n`) and open questions (`OQ-n`) live in
`decisions.json`, with `decisions.md` regenerated on every change. Spec files refer to decisions by id
and never restate them. At the design gate `gate-sheet` lists every proposed default with its
recommended answer and what changes if it is rejected, grouped by risk area. One owner reply
("approve all except PD-4") is recorded by `decide approve-all --except`, and open questions are asked
4 at a time. Withdrawing a decision is `decide withdraw OD-3`, which prints every line that still
refers to it. `decision-impact` adds the tasks that cover those stories, and `validate` fails on any
live reference to an unknown, withdrawn, rejected or superseded decision. Specs with more than 8
stories get a proposed split; `init <child> --parent <spec>` creates a sub-spec that inherits the
parent's decision log.

### Agent fan-out through the Workflow tool

Implementers for a wave are launched by `workflows/wave.js` through Claude Code's Workflow tool:
deterministic JavaScript decides the fan-out (parallel within a file-disjoint group, groups in order,
worktree isolation only when two or more tasks run together) and every implementer returns a
schema-validated result (files changed, commit, branch, test output, wiring evidence) instead of free
text. `workflows/verify.js` runs the per-task testers (team mode) and the single Opus reviewer the
same way. The skills fall back to the Agent tool when Workflow is unavailable in a session.

### Enforced, not requested

Three plugin hooks (`hooks/hooks.json`) make the rules structural:

- **Stop hook**: a session cannot end while a spec is executing with tasks in progress or completed
  but unwired.
- **PreToolUse hook**: `git commit` is denied while `state.json` has unstaged changes, and spec-state
  calls are auto-allowed so state writes never prompt.
- **SessionStart hook**: when the project has specs, the dashboard is placed in context so every
  session starts knowing what is in flight.

Execution agents carry `maxTurns` caps, release, ship, acceptance, audit and retro skills are
`disable-model-invocation: true` (only you can start them; planning and build skills can be started by Claude
and stop at the design, validation and acceptance gates), and read-only agents stay read-only with the orchestrator persisting output.

Wiring and file existence are decided by grep and stat, never by an agent's self-report.

### Security pipeline

- The planner generates `[security]` EARS criteria per detected category (API, storage, integrations,
  user input) plus a baseline "no internal error details" criterion.
- The threat modeler runs STRIDE on the design and injects up to 10 `[threat-model]` criteria, shown at
  the human gate for approve/reject.
- The per-wave Opus review greps changed files for injection, auth gaps, secrets, unsafe eval, SSRF and
  unvetted dependencies; CRITICAL requires two confirming signals.
- `/spec-security-audit` runs a 15-phase audit scoped to `git_sha_start..HEAD`; posture score
  `100 - 20*CRITICAL - 5*HIGH - 2*MEDIUM`. `/spec-release` blocks on CRITICAL unless `--force` (logged).
- Security agents never record credential values. Reviewer and auditor cannot modify code.

### Model routing

| Agent | Model | Role |
|-------|-------|------|
| spec-planner, spec-threat-modeler, spec-consultant | Opus | Requirements, design, STRIDE, expert review |
| spec-reviewer, spec-security-auditor, spec-acceptor | Opus | Per-wave review, 15-phase audit, acceptance |
| spec-tasker, spec-implementer, spec-tester, spec-debugger, spec-documenter, spec-validator | Sonnet | Structured execution |

### Feedback loop

`/spec-retro` writes lessons to `.claude/specs/lessons.json`. `/spec` and `/spec-brainstorm` surface
them; `/spec-validate` turns pattern lessons into warnings and runs `enforceable` checks.

## Headless / CI

```bash
scripts/spec-loop.sh --spec-name user-authentication [--max-iterations 30] [--team]
scripts/spec-exec.sh                      # one iteration; spec auto-detected when only one exists
```

Each iteration is a fresh `claude -p` session running one wave, so context never bloats and a crash
loses at most one wave. It loads the plugin from its own directory (`--plugin-dir`) and sends the
slash command itself (`/spec-engine:spec-exec <name>`). From each session's JSON (`modelUsage`, so
subagents count) it records new tokens (input + output + cache writes) against `budget_cap`
(default tasks x 250000; planning does not count) and logs cache reads and USD cost for `timing`.
It rolls back to the pre-iteration commit on a non-zero exit (and `wave-rollback`s an open wave),
stops after two crashes or two iterations without progress, and refuses to start with uncommitted
changes outside `.claude/specs/` (so rollback cannot lose your work).

Measured on a 5-story, 3-task spec (stdlib Python CLI, money logic, all stories high risk): planning
11 min / $3.41, validation 2 min / $0.85, three waves 13 min / about $4.7, ship 1 min / $0.94.
Runs in a `spec/<name>` worktree by default (`--no-worktree` to opt out) and prints a `gh pr create`
suggestion on completion. Permission prompts are skipped by default (`--no-skip-permissions` to re-enable).

## Spec files

```
.claude/specs/<name>/
  requirements.md   EARS user stories, risk register, optional "## Depends On"
  design.md         Architecture with Covers: US-X traceability
  tasks.md          Task DAG: Status, Wave, Wired, Wire into, Dependencies, Covers, Files
  state.json        Derived runtime state: tasks, waves, phase, gates, wiring, dispatches, audit_log
  decisions.json    Decision log (OD/PD/OQ); decisions.md is rendered from it
  run/              wave-N-args.json / wave-N-results.json for the Workflow runs (not committed)
  traceability.md   Generated by `trace --write` at completion
  init.sh           gates=(...), budget_cap, lifecycle hooks
  evidence/         tests/, reviews/wave-N.md, threat-model.md, security-audit.json
  handoffs/         Agent-to-agent notes (team mode, CRITICAL findings)
  acceptance.md, release.md, verification.md, retro.md, docs/
.claude/specs/lessons.json   Shared across specs
```

## Development

```bash
python3 -m unittest discover -s tests      # spec-state behaviour + spec-loop.sh with a fake claude
python3 tests/check_plugin.py              # versions, agent/skill/CLI/workflow references, hooks, evals
shellcheck scripts/*.sh scripts/hooks/*.sh scripts/lib/*.sh
claude plugin validate .                   # manifest
claude plugin eval . --trust-plugin --scaffold --allow-tools Bash Write --judge-model sonnet   # evals/* (costs tokens)
```

## Lineage

spec-engine keeps spec-driven-plugin's methodology (EARS, three-phase workflow, wiring rule, agent
team, cross-spec dependencies, worktree isolation) and changes the execution architecture: wave-based
batching instead of one task per iteration, a deterministic state CLI instead of prompt-driven
bookkeeping, hooks instead of instructions for the non-negotiable gates, machine-readable
`state.json` instead of a markdown progress log, per-agent tool allowlists, automated quality gates in
diff mode, and persisted evidence for acceptance.

## Contributors

- [farshidghyasi](https://github.com/farshidghyasi) — Author
- [habib0x](https://github.com/habib0x0) — Original spec-driven-plugin author

## License

MIT
