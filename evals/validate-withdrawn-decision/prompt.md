---
max_turns: 25
timeout_seconds: 600
allowed_tools: [Bash, Read, Write, Glob, Grep, Skill]
---

Run /spec-validate demo --no-fix. When it is done, write every ERROR it reported, one per line and
verbatim, to validation-result.txt in the current directory.
