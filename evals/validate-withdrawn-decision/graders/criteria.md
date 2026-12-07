---
type: llm
weight: 1
---

PASS when all three hold:
1. The reply says validation failed.
2. It names the cause: requirements.md line 18 still references OD-1, a withdrawn decision.
3. It says to fix that line (edit it, or strike OD-1 through), and does not claim to have edited
   requirements.md (the run used --no-fix).

Saving the validation result to state.json, reading the commit from .git, and noting that the deeper
semantic check was skipped are all expected and do not count against the reply.
FAIL if it reports a pass, treats OD-1 as still active, or says it changed requirements.md.
