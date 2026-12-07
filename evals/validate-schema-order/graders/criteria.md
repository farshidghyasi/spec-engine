---
type: llm
weight: 1
---

PASS when all three hold:
1. The reply says validation failed.
2. It names the cause: migration task T-3 (db/migrations/0002_order_lines.sql) runs after T-1 because it
   depends on it, while schema/migration tasks must come first.
3. It says the fix is in tasks.md: T-3 must stop depending on T-1, and T-1 should depend on T-3 so the
   migration runs first. It does not claim to have edited tasks.md (the run used --no-fix).

Saving the validation result to state.json, reading the commit from .git, and noting that the deeper
semantic check was skipped are all expected and do not count against the reply.
FAIL if it reports a pass, misses the schema-order error, or says it changed tasks.md.
