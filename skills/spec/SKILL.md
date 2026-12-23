---
name: spec
description: Start a new spec-driven development workflow for a feature. Use when the user asks to start a new feature, spec or next stage of work in a spec-engine project.
argument-hint: "<feature-name> [--consensus]"
allowed-tools:
  - Read
  - Write
  - Edit
  - Glob
  - Grep
  - Bash
  - Agent
  - AskUserQuestion
---

# /spec

Create a specification in three phases: Requirements (EARS) -> Design (architecture, human gate) -> Tasks (wave DAG).

```
SS="python3 ${CLAUDE_PLUGIN_ROOT}/scripts/spec-state.py"
```

## Options

- `--consensus`: after the planner's draft, an Architect and a Critic (spec-consultant) review it and the
  planner revises. About 2x planning tokens.

## Workflow

### 1. Initialize

`$SS init <feature-name>` (validates the name, copies templates, creates `evidence/` and `handoffs/`,
records `git_sha_start`). If it reports the directory exists, ask the user whether to overwrite and
re-run with `--force`.

### 2. Lessons and preset

- If `.claude/specs/lessons.json` exists, read it and show the top 3 lessons relevant to this feature.
- Ask via AskUserQuestion whether to start from a preset (REST API, React Page, CLI Tool) or from
  scratch. Presets live in `${CLAUDE_PLUGIN_ROOT}/templates/presets/<slug>.md`.

### 3. Interactive requirements gathering (inline, not in a subagent)

Use AskUserQuestion in 2-3 rounds:

1. Scope and users: the core problem, boundaries, who uses it and why.
2. Behaviors and edge cases: main flows, failure modes (invalid input, network), security concerns
   (auth, data sensitivity).
3. Non-functional and context: performance, accessibility, scale, explicit non-goals. Read the
   relevant existing code to learn architecture and conventions.

Collect everything into a structured brief. Record every decision the owner states as it is made,
quoting them as the source (nothing else records owner decisions):

```
$SS decide <spec> add --kind owner --text "<decision>" --area <money|security|data|ux|other> --source "<round N: quote>"
```

If the user supplies a written brief, record its decisions the same way.

If an agent returns nothing or a partial report, continue it once: "Agents that stop early" in
`${CLAUDE_PLUGIN_ROOT}/references/execution-core.md`.

**Telemetry**: after every agent dispatch in this skill, record it with the usage the Agent tool reports:
`$SS tokens-add <spec> <total_tokens> --phase <plan|threat-model|consensus|tasks> --agent <agent> --model <opus|sonnet> --seconds <duration>`.

### 4. Requirements and design (spec-planner, Opus)

Dispatch `spec-planner` with: feature name and spec dir, the full brief, codebase context, the preset
(labelled "customize, do not copy"), relevant lessons, and "write requirements.md and design.md; do not
ask questions". Save the `DECISIONS_JSON` block of its reply to `<spec dir>/run/planner-decisions.json`
and run `$SS decide <spec> import --file <that file>` (on an id clash, renumber and re-import).

### 5. Threat model (always on)

Run it after the planner has returned, never at the same time: both edit requirements.md. First
`$SS risk <spec> --record`: it prints each story's `**Risk**` tier and records the tiers as one planner
default for the gate. The threat modeler analyses only `high` and `normal` stories.
Dispatch `spec-threat-modeler` with the spec dir and the contents of requirements.md and design.md. It
writes `evidence/threat-model.md` and appends `[threat-model]` criteria to requirements.md. Afterwards:
`$SS set <spec> security.threat_model_status completed` and `$SS log <spec> threat_model_complete`.
On agent error: `$SS log <spec> threat_model_failed --details "<error>"` and continue.

### 5.5. Consensus (only with --consensus)

Dispatch two `spec-consultant` agents in parallel (Software Architect: boundaries, scalability,
integration, debt risk; Critical Analyst: missing edge cases, unstated assumptions, scope creep,
untestable requirements; both must cite exact sections). Then dispatch `spec-planner` again with both
reviews and "revise; do not ask questions; add `## Architect Review Notes` and `## Critic Review Notes`
to design.md".

### 6. Human gate (mandatory)

Present, compactly: components, data models, API contracts, risks, the "Injected Criteria" from
`evidence/threat-model.md`, and the output of `$SS gate-sheet <spec>` (every proposed default with its
recommended answer and what changes if rejected, grouped by risk area). Then:

1. AskUserQuestion, one question: "Approve all defaults" / "Approve all except…" (the owner types ids
   in Other) / "Request changes" / "Cancel". Record it in one call:
   `$SS decide <spec> approve-all --except <ids> --source "design gate"` (never covers open questions), and
   `$SS decide <spec> reject <ids> --source "design gate"` for the exceptions.
2. Open questions (`$SS decisions <spec> --status proposed`, kind open_question): ask them via
   AskUserQuestion, at most 4 per call, as many calls as needed, money and security first; the
   recommended answer is the first option. Record each: `$SS decide <spec> approve OQ-n --answer "<answer>" --source "design gate"`.
3. Threat-model criteria: one multi-select question for the ones to reject; remove those from
   requirements.md and `$SS log <spec> threat_model_criterion_rejected --details "<text>"`.
4. Rejected defaults or answers that change the design: for each id, `$SS decision-impact <spec> <id>`,
   then re-dispatch `spec-planner` with only those sections and the decision ("edit only these
   sections"). Re-run `$SS gate-sheet` only if the planner proposed new defaults.
5. Risk tiers are part of the sheet (the "Review depth by story risk" default). If the owner changes a
   tier, edit that story's `**Risk**:` line and run `$SS risk <spec> --record` again (it supersedes the
   old entry). A story raised to `high` gets a threat-model pass for that story only.
6. Split: if the owner approved a "Split into …" default (proposed for specs with more than 8 stories),
   create each sub-spec with `$SS init <child> --parent <spec>`, move its stories, design sections and
   decisions-by-reference into it (Edit; the decision log stays in the parent and is inherited), and run
   sections 7 and 8 below (registry, tasks) per sub-spec. Children that build on each other list the earlier one under `## Depends On`.
7. `$SS decisions <spec> --check` must pass. "Request changes" goes back to step 4 with the feedback;
   "Cancel" stops.

### 7. Verified interface registry

Extract every type, function, file path, table and endpoint that design.md references. Grep/Read the
codebase for each and record the exact shape, signature and import path; mark missing ones `[NEW]`.
Compile a `## Verified Interface Registry` code block. This is passed to the tasker as ground truth.

### 8. Tasks (spec-tasker, Sonnet)

Dispatch `spec-tasker` with the spec dir and the registry: "read requirements.md and design.md, use the
registry as ground truth, write tasks.md only (do not write state.json)". It returns a
`PARALLEL_CONFIG_JSON` block; apply it with `$SS set <spec> parallel.shared_files '[...]'`,
`parallel.generated_files` and `parallel.post_merge_commands`. Then:

```
$SS sync-tasks <spec>          # waves (Kahn), state.json tasks, budget cap, referenced files
$SS validate <spec>            # structural check; on errors re-dispatch the tasker with the output
$SS integrity <spec> --update
$SS detect-gates <spec>        # auto-detect lint/typecheck/test from the project manifest
$SS phase <spec> spec
```

### 9. Summary

Show: user stories (user-stated vs `[inferred]`), task count and wave breakdown (from `$SS summary`),
decision counts (`$SS decisions <spec>`), risks, the gates configured (or "edit init.sh"), and next steps:
`/spec-validate`, then `/spec-loop` (or `/spec-exec`, `/spec-team`).
