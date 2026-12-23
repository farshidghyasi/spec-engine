---
name: spec-docs
description: Generate user-facing documentation from spec and implementation. Use when the user asks for documentation of an executed spec.
argument-hint: "[spec-name] [--output-dir <path>]"
allowed-tools:
  - Read
  - Write
  - Glob
  - Grep
  - Bash
  - Agent
---

# /spec-docs

```
SS="python3 ${CLAUDE_PLUGIN_ROOT}/scripts/spec-state.py"
```

1. `$SS phase-gate <spec> executed` (stop with the message on failure). Docs are normally written per
   wave during execution; this skill fills the gaps `$SS trace <spec>` lists, or regenerates them in full.
2. Output dir defaults to `.claude/specs/<spec>/docs/`.
3. Dispatch `spec-documenter` with the spec files and the output dir.
4. List the generated documents, then `$SS phase <spec> documented`.

## Agents that stop early

If an agent returns nothing or a partial report, continue it once: "Agents that stop early" in
`${CLAUDE_PLUGIN_ROOT}/references/execution-core.md`.

## Telemetry

After each agent dispatch, record what the Agent/Workflow tool reported:
`python3 ${CLAUDE_PLUGIN_ROOT}/scripts/spec-state.py tokens-add <spec> <tokens> --phase docs --agent <agent> --model <opus|sonnet> --seconds <duration>`.
`spec-state timing <spec>` reads these back.
