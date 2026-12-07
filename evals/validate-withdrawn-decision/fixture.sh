#!/usr/bin/env bash
# Generated fixture: a spec-engine spec made with spec-state.py.
set -euo pipefail
git init -q
git config user.email eval@example.invalid
git config user.name eval
mkdir -p '.claude/specs/demo'
cat > '.claude/specs/demo/decisions.json' <<'FIXTURE_EOF'
{
  "version": 1,
  "decisions": [
    {
      "id": "OD-1",
      "kind": "owner",
      "status": "withdrawn",
      "text": "Some orders are confidential",
      "area": "security",
      "source": "owner message",
      "decided_by": "owner",
      "decided_at": "2026-12-07T23:39:40+00:00",
      "history": [
        {
          "at": "2026-12-07T23:39:40+00:00",
          "status": "approved",
          "by": "owner"
        },
        {
          "at": "2026-12-07T23:39:40+00:00",
          "status": "withdrawn",
          "by": "owner",
          "note": "there is no confidential order"
        }
      ]
    },
    {
      "id": "PD-1",
      "kind": "planner_default",
      "status": "approved",
      "text": "Order lines are stored in their own table",
      "area": "data",
      "source": "design gate",
      "decided_by": "owner",
      "decided_at": "2026-12-07T23:39:40+00:00",
      "history": [
        {
          "at": "2026-12-07T23:39:40+00:00",
          "status": "proposed",
          "by": "planner"
        },
        {
          "at": "2026-12-07T23:39:40+00:00",
          "status": "approved",
          "by": "owner",
          "note": "approve-all"
        }
      ]
    }
  ]
}
FIXTURE_EOF
mkdir -p '.claude/specs/demo'
cat > '.claude/specs/demo/decisions.md' <<'FIXTURE_EOF'
# Decisions: demo

_Generated from decisions.json by spec-state. Do not edit; use `spec-state decide`._

## Approved

- **PD-1** (planner default; approved; by owner 2026-12-07; data): Order lines are stored in their own table
  - Source: design gate

## Rejected, withdrawn or superseded

- **~~OD-1~~** (owner; withdrawn; by owner 2026-12-07; security): Some orders are confidential
  - Source: owner message
FIXTURE_EOF
mkdir -p '.claude/specs/demo'
cat > '.claude/specs/demo/design.md' <<'FIXTURE_EOF'
# Design: demo

## Components

### OrderService

Covers: US-1

### ViewStore

Covers: US-2
FIXTURE_EOF
mkdir -p '.claude/specs/demo'
cat > '.claude/specs/demo/init.sh' <<'FIXTURE_EOF'
#!/bin/bash
# init.sh - Project configuration for spec-engine execution
#
# Read by `scripts/spec-state.py` (gates, run-gates, hook). Uncomment and
# customize for your stack. `spec-state detect-gates` fills this in
# automatically for Node, Python, Rust, Go and Makefile projects.

# ==============================================================================
# QUALITY GATES
# ==============================================================================
# Array of "name:command". Gates run in this order after every wave.
# A gate named "integration" only runs post-wave (smoke test), never per task.
#
# gates=("lint:npm run lint" "typecheck:npx tsc --noEmit" "test:npm test")
# gates=("lint:ruff check ." "typecheck:mypy ." "test:pytest")
# gates=("lint:golangci-lint run" "test:go test ./..." "integration:./scripts/smoke.sh")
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
FIXTURE_EOF
mkdir -p '.claude/specs/demo'
cat > '.claude/specs/demo/requirements.md' <<'FIXTURE_EOF'
# Requirements: demo

## Overview

Order management for a point-of-sale app.

## User Stories

### US-1: Orders

**Risk**: high

**As a** cashier **I want** to record orders **So that** sales are tracked

#### Acceptance Criteria (EARS Notation)

1. WHEN a cashier saves an order THE SYSTEM SHALL store it with its lines (PD-1)
2. WHEN an order is confidential (OD-1) THE SYSTEM SHALL hide it from the order list
3. IF saving fails WHEN the cashier saves THE SYSTEM SHALL keep the draft and show an error

### US-2: Saved views

**Risk**: low

1. WHEN a user saves a list view THE SYSTEM SHALL restore its filters next time
2. IF the saved view is corrupt WHEN it is loaded THE SYSTEM SHALL fall back to defaults

## Decisions

Owner decisions (OD-n), planner defaults (PD-n) and open questions (OQ-n) live in `decisions.json`.
FIXTURE_EOF
mkdir -p '.claude/specs/demo'
cat > '.claude/specs/demo/state.json' <<'FIXTURE_EOF'
{
  "version": 2,
  "spec_name": "demo",
  "created_at": "2026-12-07T23:39:40+00:00",
  "quick_mode": false,
  "phase": null,
  "integrity": {
    "requirements_sha256": "",
    "design_sha256": "",
    "tasks_sha256": "",
    "computed_at": ""
  },
  "tasks": {
    "T-1": {
      "title": "Shared types",
      "status": "pending",
      "wave": 0,
      "wired": "n/a",
      "failures": 0,
      "files": [
        "src/types.ts"
      ],
      "dependencies": [],
      "risk": "high"
    },
    "T-2": {
      "title": "Service",
      "status": "pending",
      "wave": 1,
      "wired": "pending",
      "failures": 0,
      "files": [
        "src/service.ts",
        "src/app.ts",
        "tests/service.test.ts"
      ],
      "dependencies": [
        "T-1"
      ],
      "risk": "high"
    },
    "T-3": {
      "title": "Orphan util",
      "status": "pending",
      "wave": 1,
      "wired": "pending",
      "failures": 0,
      "files": [
        "src/util.ts"
      ],
      "dependencies": [
        "T-1"
      ],
      "risk": "low"
    }
  },
  "waves": [
    {
      "wave": 0,
      "tasks": [
        "T-1"
      ]
    },
    {
      "wave": 1,
      "tasks": [
        "T-2",
        "T-3"
      ]
    }
  ],
  "parallel": {
    "max_parallel_agents": 3,
    "shared_files": [],
    "generated_files": [],
    "post_merge_commands": []
  },
  "execution": {
    "current_wave": 0,
    "current_batch": [],
    "iteration": 0,
    "total_tokens": 0,
    "budget_cap": 150000,
    "started_at": null,
    "last_iteration_at": null
  },
  "reproducibility": {
    "plugin_version": "3.1.0",
    "model_versions": {},
    "git_sha_start": "HEAD",
    "referenced_codebase_files": []
  },
  "quality_gates": {
    "gates": [],
    "baseline_errors": {},
    "last_regression_pass": null
  },
  "validation": {
    "status": null,
    "last_pass": null,
    "acknowledged_warnings": []
  },
  "security": {
    "posture_score": null,
    "last_audit_date": null,
    "threat_model_status": "pending",
    "findings": {
      "critical": 0,
      "high": 0,
      "medium": 0
    }
  },
  "acceptance": {
    "status": null,
    "estimated_fix_rounds": null
  },
  "lessons_applied": [],
  "audit_log": [
    {
      "timestamp": "2026-12-07T23:39:40+00:00",
      "event": "spec_initialized",
      "quick": false
    },
    {
      "timestamp": "2026-12-07T23:39:40+00:00",
      "event": "tasks_synced",
      "details": "3 tasks, 2 waves"
    },
    {
      "timestamp": "2026-12-07T23:39:40+00:00",
      "event": "decision_added",
      "details": "OD-1"
    },
    {
      "timestamp": "2026-12-07T23:39:40+00:00",
      "event": "decision_added",
      "details": "PD-1"
    },
    {
      "timestamp": "2026-12-07T23:39:40+00:00",
      "event": "decision_approved",
      "details": "PD-1"
    },
    {
      "timestamp": "2026-12-07T23:39:40+00:00",
      "event": "decision_withdrawn",
      "details": "OD-1"
    }
  ]
}
FIXTURE_EOF
mkdir -p '.claude/specs/demo'
cat > '.claude/specs/demo/tasks.md' <<'FIXTURE_EOF'
# Tasks: demo

## Phase 1: Setup

### T-1: Shared types

- **Status**: pending
- **Wave**: 0
- **Wired**: pending
- **Wire into**: n/a
- **Dependencies**: none
- **Covers**: US-1
- **Files**: src/types.ts
- **Description**: types
- **Acceptance Criteria**:
  1. ok
  2. error path

### T-2: Service

- **Status**: pending
- **Wave**: 1
- **Wired**: pending
- **Wire into**: src/app.ts — import { greet } from './service'; call it
- **Dependencies**: T-1
- **Covers**: US-1
- **Files**: src/service.ts, src/app.ts, tests/service.test.ts
- **Description**: service
- **Acceptance Criteria**:
  1. ok
  2. error path

### T-3: Orphan util

- **Status**: pending
- **Wave**: 1
- **Wired**: pending
- **Dependencies**: T-1
- **Covers**: US-2
- **Files**: src/util.ts
- **Description**: util
- **Acceptance Criteria**:
  1. ok
  2. error path
FIXTURE_EOF
chmod +x .claude/specs/demo/init.sh
git add -A
git commit -qm 'spec demo'
