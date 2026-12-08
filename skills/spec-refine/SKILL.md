---
name: spec-refine
description: Refine requirements or design with change impact analysis. Use when the user wants to change the requirements or design of an existing spec.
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

# /spec-refine Command

Update requirements or design for an existing spec with change impact analysis.

## Usage

```
/spec-refine [spec-name] [--section US-n|"design:<heading>"|T-n ...] [--input <file>]
```

- `--section`: re-plan only these sections. The planner gets exactly those sections and edits them in
  place; afterwards `$SS integrity <spec> --sections` lists what changed and what refers to it, and only
  those go to the tasker and validator.
- `--input <file>`: new material (sample file, changed answer). Record what it establishes as a
  decision first (Step 2.5), then re-plan only the sections `decision-impact` names.

## Workflow

### Step 1: Understand Changes

Ask the user what they want to change via AskUserQuestion:
- Which requirements are changing?
- Are requirements being added, modified, or removed?
- Has the design approach changed?

### Step 2: Change Impact Analysis

Before applying any changes:

1. For each requirement being changed:
   - Find design components with `Covers: US-X` referencing it
   - Find tasks with `Covers: US-X` referencing it
   - Check task completion status in state.json

2. Present impact report:
```
## Change Impact Analysis

### Modifying US-3: User profile editing
- Design components affected: ProfileService, ProfileController
- Tasks affected: T-5 (completed), T-8 (pending)
- Impact: HIGH — 1 completed task may need rework

### Adding US-7: Password reset via SMS
- New design components needed: SMSService
- New tasks estimated: ~3
- Impact: LOW — additive, no existing tasks affected
```

3. Ask user to approve the impact before proceeding.

### Step 2.5: Decisions

When the change is a decision (withdrawn, reversed, answered differently, or new input such as a
sample file that settles an open question), record it first, then scope the edit from the log:

```
$SS decide <spec> withdraw OD-n --note "<why>" --source "<quote>"     # or reject / supersede PD-n --text "<new>"
$SS decision-impact <spec> OD-n                                       # the exact lines, stories and tasks to touch
```

Pass only those sections to the planner with "edit only these sections with Edit; report the ids you
changed". New input that is not a decision is recorded as one: `$SS decide <spec> add --kind owner
--text "<what the input establishes>" --source "<file or quote>"`. Finish with `$SS decisions <spec> --check`.

### Step 3: Apply Changes

- Delegate to spec-planner agent for requirement/design changes (Edit in place; never a full rewrite)
- Delegate to spec-tasker agent for task regeneration
- Tell the tasker which completed task IDs must keep their IDs and Files unless their requirement changed

### Step 4: Sync State

```
SS="python3 ${CLAUDE_PLUGIN_ROOT}/scripts/spec-state.py"
$SS sync-tasks <spec>          # keeps status of unchanged task IDs
$SS integrity <spec> --update
$SS phase <spec> spec          # changed specs must be re-validated
```
Mark affected completed tasks with `$SS set-task <spec> T-X --status needs-review`.

### Step 4.5: Show Spec Diff

After changes are applied and before the change log:

1. Run `git diff -- .claude/specs/<name>/requirements.md .claude/specs/<name>/design.md .claude/specs/<name>/tasks.md` to capture what changed
2. Present the diff to the user in a code block:

   ```
   ## Spec Changes

   ```diff
   --- a/.claude/specs/auth-system/requirements.md
   +++ b/.claude/specs/auth-system/requirements.md
   @@ -45,6 +45,12 @@
    ### US-3: User profile editing
   +
   +#### Acceptance Criteria (EARS Notation)
   +
   +1. WHEN user submits profile update with valid phone number
   +   THE SYSTEM SHALL save the phone number and send verification SMS
   ```

   This makes it easy to see exactly what the refine operation changed, especially when multiple requirements and design components are affected.

**Note:** If git is not available or the spec files aren't tracked, skip this step silently.

### Step 5: Add Change Log Entry

Append to a `## Change Log` section at the bottom of requirements.md:

```
### Change [date]
- Modified: US-3 (updated profile fields)
- Added: US-7 (password reset via SMS)
- Impact: T-5 needs rework, 3 new tasks added
```

## Telemetry

After each agent dispatch, record what the Agent/Workflow tool reported:
`python3 ${CLAUDE_PLUGIN_ROOT}/scripts/spec-state.py tokens-add <spec> <tokens> --phase plan --agent <agent> --model <opus|sonnet> --seconds <duration>`.
`spec-state timing <spec>` reads these back.
