---
name: spec-ship
description: Ship an accepted spec in one go — docs, release artifacts (security gate), optional smoke test, retrospective
argument-hint: "[spec-name] [--tag] [--release] [--version-bump patch|minor|major] [--url <url>] [--force]"
disable-model-invocation: true
allowed-tools:
  - Read
  - Write
  - Glob
  - Grep
  - Bash
  - Agent
---

# /spec-ship

Everything after execution, without stopping between steps. Runs the four tail skills in order and
records each phase, so `/spec-docs`, `/spec-release`, `/spec-verify` and `/spec-retro` remain usable on
their own but are no longer required.

```
SS="python3 ${CLAUDE_PLUGIN_ROOT}/scripts/spec-state.py"
```

## Procedure

1. `$SS phase-gate <spec> executed`. If the phase is `executed` (no `/spec-accept` run), the lightweight
   acceptance must hold instead: `$SS trace <spec> --write --strict` passes, and the owner sign-off
   open question ("Accept <spec> as built") is approved (`$SS decisions <spec> --status approved`).
   Otherwise stop and name what is missing.
2. **Docs**: docs are written per wave during execution. Run `$SS trace <spec>`; if it lists doc gaps,
   follow `${CLAUDE_PLUGIN_ROOT}/skills/spec-docs/SKILL.md` for those stories only. Then
   `$SS phase <spec> documented`.
2.5. **CI parity**: `$SS ci-local <spec>` (add `--port-map <ci>:<local>` when local services listen on
   other ports, `--skip '<regex>'` for steps that only provision the CI machine). It runs the
   project's GitHub Actions steps with the CI environment. On failure, dispatch `spec-debugger` with the
   output (max 2 attempts), commit the fix, and re-run; still failing stops the run before release and
   before any PR. Exit 2 (unsupported or no CI) is reported and does not block.
3. **Release**: follow the Workflow in `${CLAUDE_PLUGIN_ROOT}/skills/spec-release/SKILL.md`, passing
   through `--tag`, `--release`, `--version-bump`, `--force` (phase -> `released`). The security gate
   applies unchanged: CRITICAL findings stop here unless `--force`, and the override is logged.
   If the gate stops the run, report it and do not continue to steps 4-5.
4. **Verify** (only with `--url`): follow `${CLAUDE_PLUGIN_ROOT}/skills/spec-verify/SKILL.md`
   (phase -> `verified`). A FAIL is reported but does not block the retrospective.
5. **Retro**: follow `${CLAUDE_PLUGIN_ROOT}/skills/spec-retro/SKILL.md` (phase -> `retro`).
6. If no PR exists for the branch and ci-local passed (or was unsupported), `gh pr create --fill`.
7. Print `$SS status <spec>` and `$SS timing <spec>`, and list the artifacts written: `docs/`, `release.md`,
   `verification.md` (if any), `retro.md`, and the lessons appended to `.claude/specs/lessons.json`.

Never call AskUserQuestion. The only decision in this command is the security gate, and it is
expressed through `--force`.

## Agents that stop early

If an agent returns nothing or a partial report, continue it once: "Agents that stop early" in
`${CLAUDE_PLUGIN_ROOT}/references/execution-core.md`.

## Telemetry

After each agent dispatch, record what the Agent/Workflow tool reported:
`python3 ${CLAUDE_PLUGIN_ROOT}/scripts/spec-state.py tokens-add <spec> <tokens> --phase ship --agent <agent> --model <opus|sonnet> --seconds <duration>`.
`spec-state timing <spec>` reads these back.
