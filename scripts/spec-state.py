#!/usr/bin/env python3
"""spec-state: deterministic state operations for spec-engine.

Everything an orchestrating LLM used to do by hand (hashing, topological sort,
JSON edits, grep-based wiring checks, quality gates) lives here so it is done
the same way every time. Stdlib only; python3 >= 3.9.

Usage: spec-state.py <command> [spec] [options]   (run with -h for the list)
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
SPECS_DIR = Path(".claude/specs")
SPEC_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}[a-z0-9]?$")
TASK_HEAD_RE = re.compile(r"^###\s+(T-[A-Za-z0-9]+)\s*:\s*(.*)$")
FIELD_RE = re.compile(r"^-\s+\*\*([A-Za-z ]+)\*\*\s*:\s*(.*)$")
PHASES = ["spec", "validated", "executed", "accepted", "audited", "documented", "released", "verified", "retro"]
PHASE_ORDER = {"spec": 1, "validated": 2, "executed": 3, "accepted": 4, "audited": 4,
               "documented": 5, "released": 6, "verified": 7, "retro": 8}
SOURCE_EXT = {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".py", ".go", ".rs", ".rb", ".java", ".kt", ".cs", ".vue", ".svelte"}
SKIP_DIRS = {"node_modules", ".git", "dist", "build", ".next", ".turbo", "vendor", "target", "coverage", ".claude", "__pycache__", ".venv", "venv"}
SECRET_PATTERNS = [
    ("aws-access-key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("github-token", re.compile(r"ghp_[A-Za-z0-9]{36}")),
    ("openai-style-key", re.compile(r"\bsk-[A-Za-z0-9]{32,}")),
    ("slack-token", re.compile(r"xox[abp]-[A-Za-z0-9-]{10,}")),
]
SECRET_FILES = re.compile(r"(^|/)(\.env(\..*)?|.*\.(pem|key|p12|pfx))$")


# ---------------------------------------------------------------- helpers

def die(msg: str, code: int = 1) -> None:
    print(f"spec-state: {msg}", file=sys.stderr)
    sys.exit(code)


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else ""


def git(*args: str, check: bool = False) -> str:
    r = subprocess.run(["git", *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        die(f"git {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout.strip()


def list_specs() -> list[str]:
    if not SPECS_DIR.is_dir():
        return []
    return sorted(p.name for p in SPECS_DIR.iterdir() if p.is_dir() and not p.name.startswith("."))


def resolve_spec(name: str | None) -> str:
    if name:
        if not SPEC_NAME_RE.match(name):
            die(f"invalid spec name '{name}'")
        if not (SPECS_DIR / name).is_dir():
            die(f"spec not found: {SPECS_DIR / name}")
        return name
    specs = list_specs()
    if len(specs) == 1:
        return specs[0]
    if not specs:
        die("no specs found in .claude/specs/ (run /spec <name> first)")
    die("multiple specs found, pass a name: " + ", ".join(specs))
    return ""  # unreachable


def spec_dir(name: str) -> Path:
    return SPECS_DIR / name


def load_state(name: str) -> dict:
    p = spec_dir(name) / "state.json"
    if not p.exists():
        die(f"missing {p}")
    try:
        return json.loads(p.read_text())
    except json.JSONDecodeError as e:
        die(f"{p} is not valid JSON: {e}")
    return {}


def save_state(name: str, state: dict) -> None:
    p = spec_dir(name) / "state.json"
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n")
    tmp.replace(p)  # atomic on POSIX


def get_path(obj: dict, dotted: str):
    cur = obj
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def set_path(obj: dict, dotted: str, value) -> None:
    parts = dotted.split(".")
    cur = obj
    for part in parts[:-1]:
        cur = cur.setdefault(part, {})
    cur[parts[-1]] = value


def append_log(state: dict, event: str, **fields) -> None:
    entry = {"timestamp": now(), "event": event}
    entry.update({k: v for k, v in fields.items() if v is not None})
    state.setdefault("audit_log", []).append(entry)


def plugin_version() -> str:
    try:
        return json.loads((PLUGIN_ROOT / ".claude-plugin/plugin.json").read_text())["version"]
    except Exception:
        return "unknown"


def split_list(value: str) -> list[str]:
    value = value.strip().strip("`")
    if not value or value.lower() in {"none", "n/a", "-"}:
        return []
    return [v.strip().strip("`") for v in re.split(r"[,\n]", value) if v.strip().strip("`")]


# ---------------------------------------------------------------- tasks.md

def parse_tasks_md(name: str) -> dict[str, dict]:
    """Parse tasks.md into {task_id: {title, fields..., line}}. Order preserved."""
    p = spec_dir(name) / "tasks.md"
    if not p.exists():
        die(f"missing {p}")
    tasks: dict[str, dict] = {}
    cur: dict | None = None
    for lineno, line in enumerate(p.read_text().splitlines(), 1):
        m = TASK_HEAD_RE.match(line)
        if m:
            tid = m.group(1)
            if tid in tasks:
                die(f"tasks.md: duplicate task id {tid} (line {lineno})")
            cur = {"id": tid, "title": m.group(2).strip(), "line": lineno, "fields": {}}
            tasks[tid] = cur
            continue
        if cur is None:
            continue
        if line.startswith("## "):
            cur = None
            continue
        f = FIELD_RE.match(line)
        if f:
            cur["fields"][f.group(1).strip().lower()] = f.group(2).strip()
    return tasks


def task_deps(t: dict) -> list[str]:
    return [d for d in split_list(t["fields"].get("dependencies", "")) if d.upper().startswith("T-")]


def task_files(t: dict) -> list[str]:
    return split_list(t["fields"].get("files", ""))


def compute_waves(tasks: dict[str, dict]) -> dict[str, int]:
    """Kahn's algorithm. Dies on dangling deps or cycles."""
    deps = {tid: task_deps(t) for tid, t in tasks.items()}
    for tid, ds in deps.items():
        for d in ds:
            if d not in tasks:
                die(f"{tid} depends on unknown task {d}")
    indeg = {tid: len(ds) for tid, ds in deps.items()}
    succ: dict[str, list[str]] = {tid: [] for tid in tasks}
    for tid, ds in deps.items():
        for d in ds:
            succ[d].append(tid)
    wave: dict[str, int] = {}
    frontier = [tid for tid, n in indeg.items() if n == 0]
    level = 0
    while frontier:
        nxt = []
        for tid in frontier:
            wave[tid] = level
            for s in succ[tid]:
                indeg[s] -= 1
                if indeg[s] == 0:
                    nxt.append(s)
        frontier = nxt
        level += 1
    if len(wave) != len(tasks):
        die("circular dependency among: " + ", ".join(sorted(set(tasks) - set(wave))))
    return wave


def rewrite_task_field(name: str, tid: str, field: str, value: str) -> None:
    """Update one `- **Field**: value` line inside a task block in tasks.md."""
    p = spec_dir(name) / "tasks.md"
    lines = p.read_text().splitlines(keepends=True)
    inside = False
    for i, line in enumerate(lines):
        m = TASK_HEAD_RE.match(line)
        if m:
            inside = m.group(1) == tid
            continue
        if inside and line.startswith("## "):
            break
        if inside:
            f = FIELD_RE.match(line.rstrip("\n"))
            if f and f.group(1).strip().lower() == field.lower():
                lines[i] = f"- **{f.group(1).strip()}**: {value}\n"
                break
    p.write_text("".join(lines))


# ---------------------------------------------------------------- commands

SPEC_FILES = ("state.json", "init.sh", "requirements.md", "design.md", "tasks.md", "decisions.json", "decisions.md")


def cmd_init(a) -> None:
    name = a.spec
    if not SPEC_NAME_RE.match(name):
        die(f"invalid spec name '{name}'")
    d = spec_dir(name)
    mine = [f for f in SPEC_FILES if (d / f).exists()]
    if mine and not a.force:
        die(f"{d} already has {', '.join(mine)} (use --force to overwrite)")
    d.mkdir(parents=True, exist_ok=True)
    for sub in ("evidence/screenshots", "evidence/reviews", "evidence/tests", "handoffs"):
        (d / sub).mkdir(parents=True, exist_ok=True)
    subs = {"{{SPEC_NAME}}": name, "{{ISO_TIMESTAMP}}": now(), "{{PLUGIN_VERSION}}": plugin_version(),
            "{{FEATURE_NAME}}": name}
    files = ["state.json", "init.sh"] + ([] if a.quick else ["requirements.md", "design.md", "tasks.md"])
    for f in files:
        text = (PLUGIN_ROOT / "templates" / f).read_text()
        for k, v in subs.items():
            text = text.replace(k, v)
        (d / f).write_text(text)
    os.chmod(d / "init.sh", 0o755)
    state = load_state(name)
    state["quick_mode"] = bool(a.quick)
    if a.parent:
        resolve_spec(a.parent)
        state["parent_spec"] = a.parent
    state["reproducibility"]["git_sha_start"] = git("rev-parse", "HEAD") or None
    append_log(state, "spec_initialized", quick=bool(a.quick))
    save_state(name, state)
    print(f"initialized {d}")
    off = init_var(a.parent, "gates_off") if a.parent else ""
    gates = [f"{n}:{c}" for n, c in gates_from_init(a.parent)] if a.parent else []
    if off:
        with (d / "init.sh").open("a") as fh:
            fh.write(f"\n# from parent spec {a.parent}\ngates_off={shlex.quote(off)}\n")
        print(f"gates switched off, as in {a.parent}: {off}")
        return
    origin = f"from parent spec {a.parent}" if gates else "auto-detected by spec-state"
    try:
        gates = gates or detect_gates()
    except (json.JSONDecodeError, OSError):
        gates = []  # unreadable package.json: reported as missing gates below
    if gates:
        write_gates(name, gates, origin)
        print(f"gates ({origin}): " + ", ".join(g.split(":", 1)[0] for g in gates))
    else:
        print(NO_GATES.format(name=name))


def cmd_get(a) -> None:
    v = get_path(load_state(resolve_spec(a.spec)), a.path)
    print(json.dumps(v) if not isinstance(v, str) else v)


def cmd_set(a) -> None:
    name = resolve_spec(a.spec)
    state = load_state(name)
    try:
        value = json.loads(a.value)
    except json.JSONDecodeError:
        value = a.value  # bare string
    set_path(state, a.path, value)
    save_state(name, state)


def cmd_log(a) -> None:
    name = resolve_spec(a.spec)
    state = load_state(name)
    append_log(state, a.event, task_id=a.task, wave=a.wave, details=a.details)
    save_state(name, state)


def cmd_progress(a) -> None:
    name = resolve_spec(a.spec)
    line = f"[{dt.datetime.now().strftime('%H:%M:%S')}] ▸ {a.event} │ {a.details}"
    print(line)
    with (spec_dir(name) / "progress.log").open("a") as fh:
        fh.write(line + "\n")


def cmd_phase(a) -> None:
    name = resolve_spec(a.spec)
    if a.new not in PHASE_ORDER:
        die(f"unknown phase '{a.new}' (one of {', '.join(PHASES)})")
    state = load_state(name)
    state["phase"] = a.new
    append_log(state, "phase_advanced", details=a.new)
    save_state(name, state)
    print(f"phase: {a.new}")


def cmd_phase_gate(a) -> None:
    name = resolve_spec(a.spec)
    state = load_state(name)
    cur = state.get("phase") or "spec"
    if PHASE_ORDER.get(cur, 0) < PHASE_ORDER[a.required]:
        print(f"Phase gate: requires phase '{a.required}', current phase is '{cur}'.")
        sys.exit(1)
    print(f"phase gate ok ({cur} >= {a.required})")


def cmd_integrity(a) -> None:
    name = resolve_spec(a.spec)
    state = load_state(name)
    d = spec_dir(name)
    current = {f"{f}_sha256": sha256(d / f"{f}.md") for f in ("requirements", "design", "tasks")}
    stored = state.setdefault("integrity", {})
    changed = [k for k, v in current.items() if stored.get(k) and stored.get(k) != v]
    sections = spec_sections(name)
    old_sec = stored.get("sections") or {}
    sec_changed = sorted([k for k, v in sections.items() if old_sec and old_sec.get(k) != v] +
                         [k for k in old_sec if k not in sections], key=str)
    if a.update:
        stored.update(current)
        stored["sections"] = sections
        stored["computed_at"] = now()
        if changed:
            append_log(state, "integrity_updated", details="changed: " + ", ".join(sec_changed or changed))
        save_state(name, state)
        print("integrity updated")
        return
    if a.sections:
        print(json.dumps({"baseline": bool(old_sec), "changed": sec_changed,
                          "affected": affected_sections(name, sec_changed) if sec_changed else []}, indent=2))
        return
    if changed:
        print("integrity MISMATCH: " + ", ".join(changed))
        if sec_changed:
            print("changed sections: " + ", ".join(sec_changed))
            aff = affected_sections(name, sec_changed)
            if aff:
                print("sections that refer to them: " + ", ".join(aff))
        sys.exit(1)
    print("integrity ok")


def cmd_drift(a) -> None:
    name = resolve_spec(a.spec)
    state = load_state(name)
    sha = get_path(state, "reproducibility.git_sha_start")
    files = get_path(state, "reproducibility.referenced_codebase_files") or []
    if not sha or not files:
        print("drift check skipped (no baseline sha or no referenced files)")
        return
    out = git("diff", "--name-only", f"{sha}..HEAD", "--", *files)
    if out:
        print("DRIFT: referenced files changed since spec was written:\n" + out)
        sys.exit(1)
    print("no drift")


def cmd_sync_tasks(a) -> None:
    """tasks.md is the source for structure; state.json keeps runtime fields."""
    name = resolve_spec(a.spec)
    state = load_state(name)
    tasks = parse_tasks_md(name)
    if not tasks:
        die("tasks.md has no '### T-x:' headings")
    waves = compute_waves(tasks)
    stories = parse_stories(name)
    old = state.get("tasks") or {}
    new_tasks: dict[str, dict] = {}
    for tid, t in tasks.items():
        prev = old.get(tid, {})
        wired_decl = t["fields"].get("wired", "pending").lower()
        wire_into = t["fields"].get("wire into", "").strip().lower()
        default_wired = "n/a" if (wire_into == "n/a" or wired_decl == "n/a") else "pending"
        new_tasks[tid] = {
            "title": t["title"],
            "status": prev.get("status", "pending"),
            "wave": waves[tid],
            "wired": prev.get("wired", default_wired),
            "failures": prev.get("failures", 0),
            "files": task_files(t),
            "dependencies": task_deps(t),
            "risk": task_risk(t, stories, bool(state.get("quick_mode"))),
        }
        for keep in ("decomposed", "summary", "wiring"):
            if prev.get(keep):
                new_tasks[tid][keep] = prev[keep]
    max_wave = max(waves.values())
    state["tasks"] = new_tasks
    state["waves"] = [{"wave": w, "tasks": [tid for tid, tw in waves.items() if tw == w]} for w in range(max_wave + 1)]
    # keep tasks.md Wave fields honest
    for tid, w in waves.items():
        if tasks[tid]["fields"].get("wave", "").strip() != str(w):
            rewrite_task_field(name, tid, "Wave", str(w))
        if "wired" in tasks[tid]["fields"] and tasks[tid]["fields"]["wired"].strip().lower() != new_tasks[tid]["wired"]:
            rewrite_task_field(name, tid, "Wired", new_tasks[tid]["wired"])
    # referenced codebase files (existing files only) for drift detection
    referenced = sorted({f for t in new_tasks.values() for f in t["files"] if Path(f).exists()})
    state.setdefault("reproducibility", {})["referenced_codebase_files"] = referenced
    if state.get("execution", {}).get("budget_cap") is None:
        # ponytail: measured ~150-250k new tokens (incl. cache writes) per task in a fresh headless wave session
        state.setdefault("execution", {})["budget_cap"] = len(new_tasks) * 250000
    append_log(state, "tasks_synced", details=f"{len(new_tasks)} tasks, {max_wave + 1} waves")
    save_state(name, state)
    overlaps = same_wave_overlaps(new_tasks)
    print(f"synced {len(new_tasks)} tasks across {max_wave + 1} waves")
    for w, f, ids in overlaps:
        print(f"note: wave {w} tasks {', '.join(ids)} share file {f} (they will run sequentially)")


def same_wave_overlaps(tasks: dict[str, dict]) -> list[tuple[int, str, list[str]]]:
    seen: dict[tuple[int, str], list[str]] = {}
    for tid, t in tasks.items():
        for f in t.get("files", []):
            seen.setdefault((t["wave"], f), []).append(tid)
    return [(w, f, ids) for (w, f), ids in seen.items() if len(ids) > 1]


# <NNNN>, NNNN_x, XXXX-x, *.ts, {{name}}; route segments such as [id], [...slug], (group) and $id are real names
PLACEHOLDER_RE = re.compile(r"[<>*?]|\{\{|(?<![A-Za-z0-9])([NX])\1{2,}(?![A-Za-z0-9])")


def cmd_validate(a) -> None:
    """Structural checks between tasks.md and state.json. Exit 1 on any error."""
    name = resolve_spec(a.spec)
    state = load_state(name)
    tasks = parse_tasks_md(name)
    errors: list[str] = []
    st_tasks = state.get("tasks") or {}
    for tid in tasks:
        if tid not in st_tasks:
            errors.append(f"{tid} in tasks.md but not in state.json (run sync-tasks)")
    for tid in st_tasks:
        if tid not in tasks:
            errors.append(f"{tid} in state.json but not in tasks.md (run sync-tasks)")
    waves = compute_waves(tasks)
    for tid, w in waves.items():
        if tid in st_tasks and st_tasks[tid].get("wave") != w:
            errors.append(f"{tid}: state.json wave {st_tasks[tid].get('wave')} != computed {w}")
        if tasks[tid]["fields"].get("wave", "").strip() not in ("", str(w)):
            errors.append(f"{tid}: tasks.md Wave {tasks[tid]['fields']['wave']} != computed {w}")
    for tid, t in tasks.items():
        for req in ("status", "wave", "dependencies", "covers", "files", "description", "acceptance criteria"):
            if req not in t["fields"]:
                errors.append(f"{tid}: missing field '{req}'")
        if not task_files(t):
            errors.append(f"{tid}: Files field is empty")
        if st_tasks.get(tid, {}).get("status") not in ("completed", "skipped", "decomposed"):
            errors += [f"{tid}: Files entry '{f}' is a placeholder or pattern; write the exact path (for a migration, the next free number)"
                       for f in task_files(t) if PLACEHOLDER_RE.search(f)]
        wire = t["fields"].get("wire into", "").strip()
        if wire and wire.lower() != "n/a":
            target = wire.split("—")[0].split(" - ")[0].strip().strip("`")
            if target and target not in task_files(t):
                errors.append(f"{tid}: Wire into target '{target}' is not in its Files list")
    errors += schema_order_errors(tasks, waves, get_path(state, "parallel.schema_patterns"))
    errors += decision_ref_errors(name)
    if errors:
        print("\n".join("ERROR: " + e for e in errors))
        sys.exit(1)
    print(f"structure ok: {len(tasks)} tasks, {max(waves.values()) + 1 if waves else 0} waves")


def cmd_deps(a) -> None:
    """Cross-spec dependencies from '## Depends On'. Dependency must be phase >= executed."""
    name = resolve_spec(a.spec)
    visiting: list[str] = []

    def parse(n: str) -> list[str]:
        p = spec_dir(n) / "requirements.md"
        if not p.exists():
            return []
        deps, inside = [], False
        for line in p.read_text().splitlines():
            if line.startswith("## "):
                inside = line.strip() == "## Depends On"
                continue
            if inside:
                m = re.match(r"^-\s+([a-z0-9][a-z0-9._-]*)\s*$", line.strip())
                if m:
                    deps.append(m.group(1))
        return deps

    def walk(n: str) -> list[str]:
        if n in visiting:
            die("circular spec dependency: " + " -> ".join(visiting + [n]))
        visiting.append(n)
        problems = []
        for d in parse(n):
            if not SPEC_NAME_RE.match(d):
                problems.append(f"invalid dependency name '{d}'")
                continue
            if not (spec_dir(d) / "state.json").exists():
                problems.append(f"dependency '{d}' not found")
                continue
            ph = load_state(d).get("phase") or "spec"
            if PHASE_ORDER.get(ph, 0) < PHASE_ORDER["executed"]:
                problems.append(f"dependency '{d}' is at phase '{ph}', needs 'executed'")
            problems += walk(d)
        visiting.pop()
        return problems

    problems = walk(name)
    if problems:
        print("\n".join("Dependency gate: " + p for p in problems))
        sys.exit(1)
    print("dependencies ok")


def current_wave_index(state: dict) -> int:
    return int(get_path(state, "execution.current_wave") or 0)


def compute_batch(name: str, state: dict, no_parallel: bool) -> dict:
    """Pending tasks of the current wave, partitioned into parallel groups by file ownership.
    Advances execution.current_wave past finished waves (saved)."""
    tasks = state.get("tasks") or {}
    if not tasks:
        die("no tasks in state.json (run sync-tasks)")
    terminal = {"completed", "skipped", "decomposed"}
    while True:
        w = current_wave_index(state)
        in_wave = {tid: t for tid, t in tasks.items() if t.get("wave") == w}
        max_wave = max(t.get("wave", 0) for t in tasks.values())
        if not in_wave and w > max_wave:
            return {"done": True}
        pending = {tid: t for tid, t in in_wave.items()
                   if t.get("status") not in terminal or (t["status"] == "completed" and t.get("wired") == "pending")}
        if pending:
            break
        state["execution"]["current_wave"] = w + 1
        save_state(name, state)
    shared = set(get_path(state, "parallel.shared_files") or [])
    max_par = 1 if no_parallel else int(get_path(state, "parallel.max_parallel_agents") or 8)
    sequential = [tid for tid, t in pending.items() if shared & set(t.get("files", [])) or t.get("failures", 0) >= 1]
    groups: list[list[str]] = []
    owned: list[set[str]] = []
    for tid, t in pending.items():
        if tid in sequential:
            continue
        files = set(t.get("files", []))
        placed = False
        for g, o in zip(groups, owned):
            if len(g) < max_par and not (o & files):
                g.append(tid)
                o |= files
                placed = True
                break
        if not placed:
            groups.append([tid])
            owned.append(set(files))
    return {"done": False, "wave": current_wave_index(state), "groups": groups,
            "sequential": sequential, "max_parallel": max_par}


def cmd_batch(a) -> None:
    name = resolve_spec(a.spec)
    b = compute_batch(name, load_state(name), a.no_parallel)
    print(json.dumps(b) if b["done"] else json.dumps(b, indent=2))


def cmd_set_task(a) -> None:
    name = resolve_spec(a.spec)
    state = load_state(name)
    t = (state.get("tasks") or {}).get(a.task)
    if t is None:
        die(f"unknown task {a.task}")
    if a.status:
        t["status"] = a.status
        rewrite_task_field(name, a.task, "Status", a.status)
    if a.wired:
        t["wired"] = a.wired
        rewrite_task_field(name, a.task, "Wired", a.wired)
    if a.fail:
        t["failures"] = t.get("failures", 0) + 1
    if a.tokens:
        t["tokens_used"] = t.get("tokens_used", 0) + a.tokens
    append_log(state, "task_updated", task_id=a.task, wave=t.get("wave"),
               details=f"status={t['status']} wired={t['wired']} failures={t.get('failures', 0)}")
    save_state(name, state)
    print(f"{a.task}: status={t['status']} wired={t['wired']} failures={t.get('failures', 0)}")


def cmd_check_files(a) -> None:
    name = resolve_spec(a.spec)
    state = load_state(name)
    t = (state.get("tasks") or {}).get(a.task)
    if t is None:
        die(f"unknown task {a.task}")
    missing = [f for f in t.get("files", []) if not Path(f).exists()]
    oversized = []
    for f in t.get("files", []):
        p = Path(f)
        if p.is_file():
            n = sum(1 for _ in p.open(errors="ignore"))
            if n > a.max_lines:
                oversized.append(f"{f} ({n} lines)")
    for o in oversized:
        print(f"OVERSIZED: {o} (limit {a.max_lines})")
    if missing:
        print("MISSING: " + ", ".join(missing))
        sys.exit(1)
    print(f"{a.task}: all {len(t.get('files', []))} declared files exist")


EXPORT_RES = {
    "js": [re.compile(r"export\s+(?:default\s+)?(?:async\s+)?(?:function\*?|class|const|let|var|interface|type|enum|abstract\s+class)\s+([A-Za-z_$][\w$]*)"),
           re.compile(r"export\s*\{([^}]+)\}")],
    "py": [re.compile(r"^(?:def|class)\s+([A-Za-z]\w*)", re.M)],
    "go": [re.compile(r"^func\s+(?:\([^)]*\)\s*)?([A-Z]\w*)", re.M), re.compile(r"^type\s+([A-Z]\w*)", re.M)],
    "rs": [re.compile(r"pub\s+(?:async\s+)?(?:fn|struct|enum|trait|type|const|static)\s+([A-Za-z_]\w*)")],
}


def extract_exports(path: Path) -> list[str]:
    ext = path.suffix
    kind = "js" if ext in {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".vue", ".svelte"} else \
           "py" if ext == ".py" else "go" if ext == ".go" else "rs" if ext == ".rs" else None
    if kind is None or not path.is_file():
        return []
    text = path.read_text(errors="ignore")
    names: list[str] = []
    for rx in EXPORT_RES[kind]:
        for m in rx.finditer(text):
            g = m.group(1)
            if rx.pattern.startswith("export\\s*\\{"):
                for part in g.split(","):
                    nm = part.strip().split(" as ")[-1].strip()
                    if nm and nm != "default":
                        names.append(nm)
            else:
                names.append(g)
    return sorted({n for n in names if n and not n.startswith("_")})


ENTRY_CONFIGS = ("pyproject.toml", "setup.cfg", "setup.py", "package.json", "Cargo.toml", "Procfile")


def entry_point_hits(path: Path, names: list[str]) -> dict[str, list[str]]:
    """Names used as program entry points: `module:name` in packaging config, the defining file's own
    `if __name__ == "__main__":` block, or a package.json bin/main/exports pointing at the file."""
    hits: dict[str, list[str]] = {}
    mod = ".".join(path.with_suffix("").parts)
    for cfg in ENTRY_CONFIGS:
        p = Path(cfg)
        if not p.is_file():
            continue
        text = p.read_text(errors="ignore")
        for nm in names:
            if re.search(rf"{re.escape(mod)}\s*:\s*{re.escape(nm)}\b", text):
                hits.setdefault(nm, []).append(f"{cfg} ({mod}:{nm})")
        if cfg == "package.json" and re.search(rf"[\"']\.?/?{re.escape(str(path))}[\"']", text):
            for nm in names:
                hits.setdefault(nm, []).append(f"{cfg} (entry file {path})")
    if path.suffix == ".py" and path.is_file():
        src = path.read_text(errors="ignore")
        m = re.search(r"^if __name__ == ['\"]__main__['\"]:\s*\n((?:[ \t]+.*\n?)+)", src, re.M)
        if m:
            for nm in names:
                if re.search(rf"\b{re.escape(nm)}\s*\(", m.group(1)):
                    hits.setdefault(nm, []).append(f"{path} (__main__ block)")
    return hits


NEXT_ENTRY_RE = re.compile(
    r"(^|/)app/(.+/)?(page|layout|template|default|loading|error|global-error|not-found|forbidden|unauthorized|route|sitemap|robots"
    r"|manifest|icon|apple-icon|opengraph-image|twitter-image)\.(tsx?|jsx?|mjs)$"
    r"|(^|/)pages/.+\.(tsx?|jsx?|mjs)$|(^|/)(middleware|proxy|instrumentation|instrumentation-client)\.(ts|js|mjs)$")


def is_framework_entry(f: str, extra: list[str] | None = None) -> bool:
    """Files a framework loads by path, so nothing imports them: Next.js routes (only when the nearest
    package.json depends on next) and the project's own `parallel.entry_patterns` regexes."""
    if any(re.search(rx, f) for rx in extra or []):
        return True
    if not NEXT_ENTRY_RE.search(f):
        return False
    for d in Path(f).parents:
        pkg = d / "package.json"
        if pkg.is_file():
            return bool(re.search(r'"next"\s*:', pkg.read_text(errors="ignore")))
    return False


def is_test_path(p: Path) -> bool:
    s = str(p)
    return bool(re.search(r"(^|/)(tests?|__tests__|spec)(/|$)|\.(test|spec)\.[a-z]+$|_test\.(py|go)$|^test_.*\.py$", s))


def source_files(root: Path = Path(".")) -> list[Path]:
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fn in filenames:
            p = Path(dirpath) / fn
            if p.suffix in SOURCE_EXT:
                out.append(p)
    return out


def cmd_verify_wired(a) -> None:
    """Grep the codebase for usage of the task's exports outside its own files and tests."""
    name = resolve_spec(a.spec)
    state = load_state(name)
    tasks = state.get("tasks") or {}
    if a.task:
        ids = a.task
    elif a.all:
        ids = [tid for tid, t in tasks.items() if t.get("status") == "completed"]
    else:
        ids = [tid for tid, t in tasks.items() if t.get("wave") == current_wave_index(state)]
    report = [f"# Wiring Evidence ({now()})", ""]
    failed = []
    all_sources = source_files()
    for tid in ids:
        t = tasks.get(tid)
        if t is None:
            die(f"unknown task {tid}")
        if t.get("wired") == "n/a":
            report.append(f"## {tid}: wired=n/a (declared, skipped)")
            continue
        exports: dict[str, list[str]] = {}
        for f in t.get("files", []):
            p = Path(f)
            if p.is_file() and not is_test_path(p):
                ex = extract_exports(p)
                if ex:
                    exports[f] = ex
        hits: dict[str, list[str]] = {}
        # ponytail: usage anywhere outside the defining file (and tests) counts, including the
        # task's own "Wire into" file; reachability from the app entry point is the reviewer's job.
        for f, names in exports.items():
            for nm, where in entry_point_hits(Path(f), names).items():
                hits.setdefault(nm, []).extend(where)
            defining = Path(f).resolve()
            for nm in names:
                rx = re.compile(r"\b" + re.escape(nm) + r"\b")
                for sp in all_sources:
                    if sp.resolve() == defining or is_test_path(sp):
                        continue
                    try:
                        for i, line in enumerate(sp.open(errors="ignore"), 1):
                            if rx.search(line):
                                hits.setdefault(nm, []).append(f"{sp}:{i}")
                                break
                    except OSError:
                        pass
        # a task that only delivers entry files is wired by the framework; other modules still need a usage
        entries = [f for f in t.get("files", []) if Path(f).is_file() and is_framework_entry(f, get_path(state, "parallel.entry_patterns"))]
        wired = bool(hits) or bool(entries and not set(exports) - set(entries))
        if a.apply:
            t["wiring"] = {"pass": wired, "checked_at": now(), "exports": exports,
                           "usages": {k: v[:3] for k, v in hits.items()}}
        report.append(f"## {tid}: {'PASS' if wired else 'FAIL'}")
        report.append(f"- exports: {json.dumps(exports)}")
        report.append(f"- usages outside task/tests: {json.dumps(hits)}")
        report += [f"- {f}: framework entry file, loaded by path" for f in entries]
        report.append("")
        if not exports and not entries:
            report.append("- note: no exports detected in declared files; mark wired=n/a if this is config/infra")
        if a.apply:
            new = "yes" if wired else "pending"
            if t.get("wired") != new:
                t["wired"] = new
                rewrite_task_field(name, tid, "Wired", new)
                append_log(state, "wired_verified" if wired else "wired_downgraded", task_id=tid,
                           details=(f"{len(hits)} exports used" if hits else "framework entry file") if wired else "0 usages found")
        if not wired:
            failed.append(tid)
    if a.apply:
        save_state(name, state)
    print("\n".join(report))
    if failed:
        print(f"WIRING FAIL: {', '.join(failed)}")
        sys.exit(1)


def manifest_text(state: dict) -> str:
    """Import manifest: exports from files of completed tasks (for agent prompts)."""
    seen = set()
    out = ["== Import Manifest (from completed tasks) =="]
    for tid, t in (state.get("tasks") or {}).items():
        if t.get("status") != "completed":
            continue
        for f in t.get("files", []):
            if f in seen:
                continue
            seen.add(f)
            p = Path(f)
            if p.is_file() and not is_test_path(p):
                ex = extract_exports(p)
                if ex:
                    out.append(f"{f}  ({tid})")
                    out += [f"  -> {nm}" for nm in ex]
    return "\n".join(out)


def cmd_manifest(a) -> None:
    print(manifest_text(load_state(resolve_spec(a.spec))))


def summary_text(name: str, state: dict) -> str:
    tasks = state.get("tasks") or {}
    done = [t for t in tasks.values() if t["status"] == "completed"]
    out = [f"spec={name} phase={state.get('phase')} wave={current_wave_index(state)} "
           f"tasks={len(done)}/{len(tasks)} completed"]
    for tid, t in tasks.items():
        line = f"  {tid} w{t['wave']} {t['status']} wired={t['wired']} fails={t.get('failures', 0)} files={','.join(t.get('files', []))}"
        if t.get("summary"):
            line += f"  -- {t['summary']}"
        out.append(line)
    return "\n".join(out)


def cmd_summary(a) -> None:
    name = resolve_spec(a.spec)
    print(summary_text(name, load_state(name)))


def cmd_complete(a) -> None:
    state = load_state(resolve_spec(a.spec))
    tasks = state.get("tasks") or {}
    open_ = [tid for tid, t in tasks.items()
             if t.get("status") not in {"completed", "skipped", "decomposed"}
             or (t.get("status") == "completed" and t.get("wired") not in {"yes", "n/a"})]
    red = get_path(state, "execution.known_red") or {}
    if red and not open_:
        print("incomplete: still red on purpose: " + ", ".join(red))
        sys.exit(1)
    if open_ or not tasks:
        print("incomplete: " + (", ".join(open_) if open_ else "no tasks"))
        sys.exit(1)
    print("complete")


def gates_from_init(name: str) -> list[tuple[str, str]]:
    init = spec_dir(name) / "init.sh"
    if not init.exists():
        return []
    script = f"""set -a; source {json.dumps(str(init))} >/dev/null 2>&1 || true
if [ -n "${{gates+x}}" ]; then for g in "${{gates[@]}}"; do printf '%s\\n' "$g"; done
else
  [ -n "${{lint_cmd:-}}" ] && echo "lint:$lint_cmd"
  [ -n "${{typecheck_cmd:-}}" ] && echo "typecheck:$typecheck_cmd"
  [ -n "${{test_cmd:-}}" ] && echo "test:$test_cmd"
  [ -n "${{integration_cmd:-}}" ] && echo "integration:$integration_cmd"
fi; true"""
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    out = []
    for line in r.stdout.splitlines():
        if ":" in line:
            n, c = line.split(":", 1)
            out.append((n.strip(), c.strip()))
    return out


def init_var(name: str, var: str) -> str:
    init = spec_dir(name) / "init.sh"
    if not init.exists():
        return ""
    r = subprocess.run(["bash", "-c", f"source {json.dumps(str(init))} >/dev/null 2>&1; printf '%s' \"${{{var}:-}}\""],
                       capture_output=True, text=True)
    return r.stdout.strip()


def cmd_gates(a) -> None:
    for n, c in gates_from_init(resolve_spec(a.spec)):
        print(f"{n}:{c}")


def detect_gates() -> list[str]:
    g: list[str] = []
    if Path("package.json").exists():
        scripts = json.loads(Path("package.json").read_text()).get("scripts", {})
        if "lint" in scripts:
            g.append("lint:npm run lint")
        if "typecheck" in scripts:
            g.append("typecheck:npm run typecheck")
        elif Path("tsconfig.json").exists():
            g.append("typecheck:npx tsc --noEmit --incremental --tsBuildInfoFile node_modules/.cache/spec-engine.tsbuildinfo")
        if "test" in scripts:
            g.append("test:npm test")
    elif Path("pyproject.toml").exists() or Path("setup.py").exists():
        txt = Path("pyproject.toml").read_text() if Path("pyproject.toml").exists() else ""
        g.append("lint:ruff check ." if "ruff" in txt or shutil.which("ruff") else "lint:python -m pyflakes .")
        if "mypy" in txt:
            g.append("typecheck:mypy .")
        g.append("test:pytest" if "pytest" in txt or shutil.which("pytest") else "test:python -m unittest")
    elif Path("Cargo.toml").exists():
        g += ["lint:cargo clippy -- -D warnings", "typecheck:cargo check", "test:cargo test"]
    elif Path("go.mod").exists():
        if shutil.which("golangci-lint"):
            g.append("lint:golangci-lint run")
        g += ["typecheck:go vet ./...", "test:go test ./..."]
    elif Path("Makefile").exists():
        mk = Path("Makefile").read_text()
        for tgt in ("lint", "test"):
            if re.search(rf"^{tgt}:", mk, re.M):
                g.append(f"{tgt}:make {tgt}")
    return g


NO_GATES = ("no quality gates configured or detected. Add gates=(\"test:<command>\") to .claude/specs/{name}/init.sh, run "
            "spec-state detect-gates {name}, or switch them off on purpose with gates_off=\"<reason>\" in that file")


def write_gates(name: str, gates: list[str], origin: str) -> None:
    init = spec_dir(name) / "init.sh"
    init.write_text(init.read_text().rstrip("\n") + f"\n\n# {origin}\ngates=({' '.join(shlex.quote(g) for g in gates)})\n")


def cmd_detect_gates(a) -> None:
    name = resolve_spec(a.spec)
    existing = gates_from_init(name)
    if existing and not a.force:
        print("gates already configured: " + ", ".join(n for n, _ in existing))
        return
    g = detect_gates()
    if not g:
        print("no quality gates detected; edit init.sh to add gates=(...)")
        return
    write_gates(name, g, "auto-detected by spec-state")
    print("configured gates: " + ", ".join(g))


def count_errors(output: str) -> int:
    return sum(1 for line in output.splitlines() if re.search(r"\berror\b|\bFAIL(ED|ING)?\b|✗", line, re.I))


def run_gate(cmd: str, timeout: int) -> tuple[int, str, float]:
    """Exit code, output and seconds. A timeout kills the whole process group and is exit 124."""
    t0 = dt.datetime.now()
    p = subprocess.Popen(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace", start_new_session=True)
    try:
        out, _ = p.communicate(timeout=timeout)
        rc = p.returncode
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, signal.SIGKILL)
        out, rc = p.communicate()[0] + f"\nerror: timed out after {timeout}s", 124
    return rc, out or "", (dt.datetime.now() - t0).total_seconds()


def cmd_run_gates(a) -> None:
    """Run gates from init.sh in diff mode, all at once unless init.sh sets gates_serial. A gate that exited 0
    on exactly these files (tree id) with the same command is not run again. Writes evidence/tests/wave-N-<gate>.txt."""
    name = resolve_spec(a.spec)
    state = load_state(name)
    gates = gates_from_init(name)
    qg = state.setdefault("quality_gates", {})
    qg["gates"] = [f"{n}:{c}" for n, c in gates]
    baseline = qg.setdefault("baseline_errors", {}) or {}
    evid = spec_dir(name) / "evidence" / "tests"
    evid.mkdir(parents=True, exist_ok=True)
    label = "baseline" if a.baseline else f"wave-{a.wave if a.wave is not None else current_wave_index(state)}"
    failures: list[str] = []
    if not gates:
        off = init_var(name, "gates_off")
        print(f"gates switched off (init.sh): {off}" if off else "gates: MISSING. " + NO_GATES.format(name=name))
        append_log(state, "gates_skipped", details=f"gates_off: {off}" if off else "no gates configured")
        if not off and not a.baseline and not a.only:
            failures.append("no gates configured")
    todo = [(n, c) for n, c in gates if not (a.only and n not in a.only) and not (n == "integration" and not a.integration)]
    cpath = run_dir(name) / "gate-cache.json"
    try:
        cache = json.loads(cpath.read_text())
    except (OSError, ValueError):
        cache = {}
    late = set((init_var(name, "last_gates") or ("test" if init_var(name, "test_files_cmd") else "")).split())
    final = not a.defer or last_wave(state)
    later = [n for n, _ in todo if n in late and not final]
    if later:
        print(f"{', '.join(later)}: deferred to the last wave")
    todo = [(n, c) for n, c in todo if n not in later]
    red = open_red(state)
    if init_var(name, "test_files_cmd") and not a.baseline and not a.only and not (final and any(n == "test" for n, _ in todo)):
        base = get_path(state, "execution.pre_wave_sha") or get_path(state, "reproducibility.git_sha_start")
        picked = [f for f in (all_tests(name) if final else related_tests(name, changed_since(base))) if f not in red]
        if picked:
            todo.append(("tests", " ".join(picked)))
        else:
            print("tests: no test file is related to this change")

    def job(n: str, c: str) -> tuple[int, str, float]:
        if n != "tests" or (n, c) in gates:
            return run_gate(c, a.timeout)
        t0 = dt.datetime.now()
        status, out = run_test_files(name, state, c.split(" "), a.timeout)
        return {"PASS": 0, "FAIL": 1, "UNSTABLE": 75}[status], out, (dt.datetime.now() - t0).total_seconds()

    tree = snapshot_tree() if todo else ""
    hit = {(n, c): cache[f"{n}:{c}"] for n, c in todo if not (a.baseline or a.no_cache) and cache.get(f"{n}:{c}", {}).get("tree") == tree}
    with ThreadPoolExecutor(1 if init_var(name, "gates_serial") else max(1, len(todo))) as pool:
        jobs = {(n, c): pool.submit(job, n, c) for n, c in todo if (n, c) not in hit}
    clean = bool(jobs) and snapshot_tree() == tree  # a gate that rewrites files proves nothing about them
    for n, c in todo:
        if (n, c) in hit:
            print(f"{n}: PASS (same files as at {hit[n, c]['at']}, not run again)")
            append_log(state, "gate_passed", wave=a.wave, details=f"{n}: same tree {tree[:12]}")
            continue
        rc, out, secs = jobs[n, c].result()
        cache.pop(f"{n}:{c}", None)
        if rc == 0 and clean:
            cache[f"{n}:{c}"] = {"tree": tree, "at": now()}
        (evid / f"{label}-{n}.txt").write_text(f"$ {c}\nexit={rc} seconds={secs:.1f}\n\n{out}")
        # -1: it failed but printed nothing countable (crash, killed, missing command). Never "0 errors"
        errs = (count_errors(out) or -1) if rc != 0 else 0
        if a.baseline:
            baseline[n] = errs
            print(f"{n}: baseline {errs} errors (exit {rc})")
            continue
        if n == "tests" and (n, c) not in gates and rc == 75:
            print(f"tests: UNSTABLE, not a clean pass ({out.splitlines()[-1].split(': ', 1)[-1]})")
            append_log(state, "tests_unstable", wave=a.wave, details=out.splitlines()[-1])
            continue
        if rc != 0 and red and errs > 0:
            left = [x for x in out.splitlines() if not any(re.search(re.escape(f) + r"(\(|:)\d", x) for f in red)]
            if len(left) < len(out.splitlines()) and not count_errors("\n".join(x for x in left if not re.match(r"\s*(npm (error|ERR!)|ELIFECYCLE|\[ELIFECYCLE\])", x))):
                print(f"{n}: PASS ({errs} errors, all in files that are red on purpose)")
                append_log(state, "gate_passed", wave=a.wave, details=f"{n}: {errs} errors red on purpose")
                continue
        base = baseline.get(n)
        ok = rc == 0 or (base is not None and (0 < errs <= base or errs == base == -1))
        print(f"{n}: {'PASS' if ok else 'FAIL'} (exit {rc}, errors {errs}, baseline {base}, {secs:.0f}s)")
        append_log(state, "gate_passed" if ok else "gate_failed", wave=a.wave, details=f"{n}: {errs} errors (baseline {base})")
        if not ok:
            failures.append(n)
    if jobs:
        cpath.write_text(json.dumps(cache, indent=2) + "\n")
    # built-in secret scan on changed files
    changed = a.changed or []
    found = []
    for f in changed:
        p = Path(f)
        if SECRET_FILES.search(f):
            found.append(f"{f}: sensitive filename")
            continue
        if p.is_file() and p.stat().st_size < 2_000_000:
            for i, line in enumerate(p.open(errors="ignore"), 1):
                for pname, rx in SECRET_PATTERNS:
                    if rx.search(line):
                        found.append(f"{f}:{i}: {pname}")
    if found:
        (evid / f"{label}-secrets.txt").write_text("\n".join(found) + "\n")
        print("secret-scan: FAIL\n  " + "\n  ".join(found))
        append_log(state, "gate_failed", wave=a.wave, details="secret-scan: " + "; ".join(found))
        failures.append("secret-scan")
    elif changed:
        print(f"secret-scan: PASS ({len(changed)} files)")
    qg["baseline_errors"] = baseline
    if not failures and not a.baseline and gates:
        qg["last_regression_pass"] = now()
    save_state(name, state)
    if failures:
        print("GATES FAILED: " + ", ".join(failures))
        sys.exit(1)


# ---------------------------------------------------------------- tests in groups, red on purpose

TEST_FILE_RE = re.compile(r"\.(test|spec)\.[a-z]+$|_(test|spec)\.(py|go|rb|exs)$|(^|/)test_[^/]*\.py$")
FINAL_STATUSES = {"completed", "skipped", "decomposed"}


def open_red(state: dict) -> dict:
    """Files that are red on purpose and not due yet: the task that turns them green is still to come."""
    ex, tasks = state.get("execution") or {}, state.get("tasks") or {}
    batch = set(ex.get("current_batch") or [])
    return {f: r for f, r in (ex.get("known_red") or {}).items()
            if r["task"] in tasks and r["task"] not in batch and tasks[r["task"]].get("status") not in FINAL_STATUSES}


def last_wave(state: dict) -> bool:
    batch = set(get_path(state, "execution.current_batch") or [])
    return all(tid in batch or t.get("status") in FINAL_STATUSES for tid, t in (state.get("tasks") or {}).items())


def cmd_known_red(a) -> None:
    """List, add or remove files whose tests or types are red until a later task is done."""
    name = resolve_spec(a.spec)
    state = load_state(name)
    red = state.setdefault("execution", {}).setdefault("known_red", {})
    if a.add:
        t = (state.get("tasks") or {}).get(a.task or "")
        if t is None or t.get("status") in FINAL_STATUSES or a.task in (state["execution"].get("current_batch") or []):
            die("--task must name a task that is still to come: it has to turn the file green")
        if not (a.why or "").strip():
            die("--why is missing: say what makes the file red until then")
        for f in a.add:
            if not Path(f).is_file():
                die(f"no such file: {f}")
            red[f] = {"task": a.task, "why": a.why.strip()}
            append_log(state, "known_red_added", task_id=a.task, details=f"{f}: {a.why.strip()}")
    for f in a.remove or []:
        red.pop(f, None)
    if a.add or a.remove:
        save_state(name, state)
    print("\n".join(f"{f}: red until {r['task']} ({r['why']})" for f, r in red.items()) or "nothing is red on purpose")


def stem(f: str) -> str:
    return re.sub(r"(/index)?\.[A-Za-z]+$", "", f)


def related_tests(name: str, changed: list[str]) -> list[str]:
    """Changed test files, and test files that name a changed file. Every test file is read once.
    A test that reaches the change only through other modules is not found; the last wave runs everything."""
    tests = all_tests(name)
    code = {stem(f) for f in changed if Path(f).suffix in SOURCE_EXT and not TEST_FILE_RE.search(f)}
    names = {k.split("/", 1)[1] if k.startswith("src/") else k for k in code}
    parts = [re.escape(k) if "/" in k else "(?:/|(?:import|from) )" + re.escape(k) for k in sorted(names, key=len, reverse=True)]
    parts += [re.escape(k.replace("/", ".")) for k in names if "/" in k]  # python modules
    rx = re.compile(r"(?<![\w-])(?:" + "|".join(parts) + r")(?![\w-])") if parts else None
    always = init_var(name, "test_always")
    out = []
    for t in tests:
        if t in changed or (always and re.search(always, t)):
            out.append(t)
            continue
        try:
            text = Path(t).read_text(errors="ignore")
        except OSError:
            continue
        near = (stem(os.path.normpath(os.path.join(os.path.dirname(t), s + ("" if Path(s).suffix in SOURCE_EXT else ".x"))))
                for s in IMPORT_RE.findall(text) if s.startswith("."))
        if (rx and rx.search(text)) or any(n in code for n in near):
            out.append(t)
    return out


def all_tests(name: str) -> list[str]:
    skip = init_var(name, "test_ignore")
    files = git_run("ls-files", "-co", "--exclude-standard", "-z").stdout.split("\0")
    return sorted({f for f in files if TEST_FILE_RE.search(f) and not f.startswith(NOT_CODE) and Path(f).is_file()
                   and not (skip and re.search(skip, f))})


def test_prefix(name: str, state: dict) -> str:
    return get_path(state, "execution.workspace.db_prefix") or re.sub(r"\W+", "_", name.lower())[:30] + "_"


def run_test_files(name: str, state: dict, files: list[str], timeout: int) -> tuple[str, str]:
    """PASS | UNSTABLE | FAIL and the output. Groups run at the same time, each with its own $SPEC_TEST_DB.
    Failed files run once more, alone: what passes then is unstable, which is never reported as a pass."""
    cmd = init_var(name, "test_files_cmd")
    setup, teardown = init_var(name, "test_setup"), init_var(name, "test_teardown")
    solo = init_var(name, "test_alone")
    alone = [f for f in files if solo and re.search(solo, f)]
    rest = [f for f in files if f not in alone]
    n = max(1, min(int(init_var(name, "test_groups") or min(8, max(1, (os.cpu_count() or 4) // 2))), len(rest)))
    prefix = f"{test_prefix(name, state)}t{os.getpid()}_"

    def run(tag: str, fs: list[str]) -> tuple[int, str]:
        env = f"export SPEC_TEST_DB={shlex.quote(prefix + tag)} SPEC_TEST_GROUP={shlex.quote(tag)}\n"
        try:
            rc, out, _ = run_gate(env + (f"{setup}\n[ $? -eq 0 ] || {{ echo 'error: test_setup failed'; exit 97; }}\n" if setup else "")
                                  + f"{cmd} {' '.join(shlex.quote(f) for f in fs)}", timeout)
        finally:
            if teardown:
                run_gate(env + teardown, 120)
        return rc, re.sub(r"\x1b\[[0-9;]*m", "", out)

    groups = [(str(i), rest[i::n]) for i in range(n) if rest[i::n]]
    with ThreadPoolExecutor(max(1, len(groups))) as pool:
        got = list(pool.map(lambda g: (g, *run(*g)), groups))
    if alone:
        got.append((("alone", alone), *run("alone", alone)))
    text = "\n".join(f"== group {g[0]}: {len(g[1])} files, exit {rc}\n{out}" for g, rc, out in got)
    bad = [(g, rc, out) for g, rc, out in got if rc != 0]
    if not bad:
        return "PASS", text
    if any(rc == 97 for _, rc, _ in bad):
        return "FAIL", text
    again: list[list[str]] = []
    suspects: set[str] = set()
    for (_, fs), _, out in bad:
        red = [line for line in out.splitlines() if re.search(r"\bFAIL(ED|URE)?\b|✗|✖|❯|\berror\b", line, re.I)]
        named = [f for f in fs if any(f in line for line in red)]
        # the rest of the group runs again too: a failure that no line ties to a file must not get lost
        suspects |= set(named or fs)
        again += [[f] for f in named or fs] + ([[f for f in fs if f not in named]] if named and len(named) < len(fs) else [])
    if len(again) > 12:
        return "FAIL", text + "\nerror: too many failing files for chance; not run again"
    failed = []
    for i, fs in enumerate(again):
        rc, out = run(f"r{i}", fs)
        text += f"\n== again, alone: {' '.join(fs)}: exit {rc}\n{out}"
        if rc != 0:
            failed.append(fs)
    if failed:
        return "FAIL", text + "\n" + "\n".join(f"FAILED: {f}" for fs in failed for f in fs)
    return "UNSTABLE", text + "\nUNSTABLE (failed in a group, passed alone): " + " ".join(sorted(suspects))


def cmd_run_tests(a) -> None:
    """Run test files the way init.sh says, on their own database. Without files: those related to the change."""
    name = resolve_spec(a.spec)
    if not init_var(name, "test_files_cmd"):
        die(f"set test_files_cmd in {spec_dir(name) / 'init.sh'}, e.g. test_files_cmd=\"npx vitest run\"")
    state = load_state(name)
    base = get_path(state, "execution.pre_wave_sha") or get_path(state, "reproducibility.git_sha_start")
    files = a.files or (all_tests(name) if a.all else related_tests(name, changed_since(base)))
    red = [] if a.files else [f for f in files if f in open_red(state)]
    files = [f for f in files if f not in red]
    if a.list or not files:
        print("\n".join(files) or "no related test files")
        return
    status, out = run_test_files(name, state, files, a.timeout)
    print(out if len(out) < 20000 else out[:4000] + "\n[...]\n" + out[-16000:])
    print(f"tests: {status} ({len(files)} files" + (f", {len(red)} red on purpose left out" if red else "") + ")")
    sys.exit(1 if status == "FAIL" else 0)


# ---------------------------------------------------------------- one workspace per spec

def cmd_workspace(a) -> None:
    """A checkout of its own for a spec: worktree, branch, database prefix and a reserved migration number."""
    import fcntl  # only here: missing on Windows
    common = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir"))
    reg_path = common / "spec-engine-workspaces.json"
    with (common / "spec-engine-workspaces.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # two sessions must not reserve the same number
        reg = json.loads(reg_path.read_text()) if reg_path.exists() else {}
        branches = set(git("branch", "--format=%(refname:short)").splitlines())
        reg = {n: w for n, w in reg.items() if Path(w["path"]).exists() or w["branch"] in branches}
        if a.list:
            print("\n".join(f"{n}: {w['path']}  branch {w['branch']}  databases {w['db_prefix']}*"
                            + (f"  migration {w['migration']}" if w.get("migration") else "") for n, w in reg.items()) or "no workspaces")
            return
        name = resolve_spec(a.spec)
        top = Path(git("rev-parse", "--show-toplevel"))
        if name in reg:
            die(f"{name} already has a workspace: {reg[name]['path']} (branch {reg[name]['branch']})")
        if get_path(load_state(name), "execution.current_batch"):
            die("a wave is open in this checkout; finish it first")
        path = Path(a.dir).resolve() if a.dir else top.parent / f"{top.name}-{name}"
        branch = a.branch or f"spec/{name}"
        if path.exists():
            die(f"{path} already exists")
        ws = {"path": str(path), "branch": branch, "db_prefix": re.sub(r"\W+", "_", name.lower())[:30] + "_", "migration": ""}
        folder = init_var(name, "migrations")
        if folder:
            roots = [line[9:] for line in git("worktree", "list", "--porcelain").splitlines() if line.startswith("worktree ")]
            used = [m.group(1) for r in roots for f in (Path(r) / folder).glob("*") if (m := re.match(r"(\d+)", f.name))]
            used += [w["migration"] for w in reg.values() if w.get("migration")]
            if not any(len(u) > 6 for u in used):  # longer ones are timestamps, which do not collide
                ws["migration"] = str(max((int(u) for u in used), default=0) + 1).zfill(max((len(u) for u in used), default=4))
        r = git_run("worktree", "add", *([] if branch in branches else ["-b", branch]), str(path), *([branch] if branch in branches else []))
        if r.returncode != 0:
            die(f"git worktree add failed: {r.stderr.strip()}")
        reg[name] = ws
        reg_path.write_text(json.dumps(reg, indent=2) + "\n")
    sd = path / spec_dir(name)
    shutil.copytree(spec_dir(name), sd, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".executing"))  # also what is not committed yet
    for f in ("lessons.json", "rules.md"):
        if (SPECS_DIR / f).exists():
            shutil.copy2(SPECS_DIR / f, path / SPECS_DIR / f)
    state = json.loads((sd / "state.json").read_text())
    state.setdefault("execution", {})["workspace"] = ws
    append_log(state, "workspace_created", details=json.dumps(ws))
    (sd / "state.json").write_text(json.dumps(state, indent=2) + "\n")
    print(f"workspace of {name}: {path}\nbranch: {branch}\ndatabases: {ws['db_prefix']}*" + (f"\nmigration number: {ws['migration']} (reserved)" if ws["migration"] else ""))
    for f in init_var(name, "workspace_copy").split():
        if (top / f).is_file():
            (path / f).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(top / f, path / f)
            print(f"copied: {f}")
    setup = init_var(name, "workspace_setup")
    if setup:
        rc, out, _ = run_gate(f"cd {shlex.quote(str(path))} && {setup}", 1800)
        print(f"setup: exit {rc}\n" + "\n".join(out.splitlines()[-5:]))
        if rc != 0:
            sys.exit(1)
    print(f"Work on {name} only there from now on: cd {path}")


def cmd_hook(a) -> None:
    name = resolve_spec(a.spec)
    cmd = init_var(name, f"hook_on_{a.event}")
    if not cmd:
        return
    try:
        r = subprocess.run(["bash", "-c", cmd + ' "$@"', "spec-hook", name, *a.args],
                           capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            print(f"[hook:{a.event}] exit {r.returncode}: {r.stderr.strip()[:300]}", file=sys.stderr)
    except subprocess.TimeoutExpired:
        print(f"[hook:{a.event}] timed out after 30s", file=sys.stderr)


def cmd_tokens_add(a) -> None:
    name = resolve_spec(a.spec)
    state = load_state(name)
    ex = state.setdefault("execution", {})
    ex["total_tokens"] = int(ex.get("total_tokens") or 0) + a.n
    if a.phase in (None, "execute", "review", "verify", "debug"):
        # the budget cap is for execution; planning, validation and shipping are reported by `timing`
        ex["exec_tokens"] = int(ex.get("exec_tokens") or 0) + a.n
    ex["iteration"] = int(ex.get("iteration") or 0) + (1 if a.iteration else 0)
    if a.cost_usd:
        ex["total_cost_usd"] = round(float(ex.get("total_cost_usd") or 0) + a.cost_usd, 4)
    ex["last_iteration_at"] = now()
    ex.setdefault("started_at", ex["last_iteration_at"])
    if a.phase or a.agent:
        rec = {"at": now(), "phase": a.phase, "agent": a.agent, "model": a.model, "wave": a.wave,
               "tokens": a.n, "seconds": a.seconds, "cache_read": a.cache_read, "cost_usd": a.cost_usd}
        ex.setdefault("dispatches", []).append({k: v for k, v in rec.items() if v is not None})
    save_state(name, state)
    print(f"total_tokens={ex['total_tokens']}")


def cmd_budget_ok(a) -> None:
    state = load_state(resolve_spec(a.spec))
    cap = get_path(state, "execution.budget_cap")
    ex = state.get("execution") or {}
    # older states have no exec_tokens; their total_tokens was execution-only
    used = int(ex["exec_tokens"] if "exec_tokens" in ex else ex.get("total_tokens") or 0)
    if cap and used >= int(cap):
        print(f"budget exceeded: {used} >= {cap}")
        sys.exit(1)
    print(f"budget ok: {used}/{cap if cap else 'unlimited'}")


def cmd_open_batch(a) -> None:
    """Tasks in execution.current_batch that are not finalized. Exit 1 if any (used by the Stop hook)."""
    state = load_state(resolve_spec(a.spec))
    tasks = state.get("tasks") or {}
    open_ = []
    for tid in get_path(state, "execution.current_batch") or []:
        t = tasks.get(tid, {})
        if t.get("status") == "in_progress" or (t.get("status") == "completed" and t.get("wired") == "pending"):
            open_.append(f"{tid}({t.get('status')},wired={t.get('wired')})")
    print(", ".join(open_))
    sys.exit(1 if open_ else 0)


def cmd_exec_start(a) -> None:
    name = resolve_spec(a.spec)
    (spec_dir(name) / ".executing").write_text(f"{os.getpid()} {now()}\n")
    state = load_state(name)
    state.setdefault("execution", {}).setdefault("started_at", now())
    append_log(state, "execution_started")
    save_state(name, state)


def cmd_exec_end(a) -> None:
    name = resolve_spec(a.spec)
    marker = spec_dir(name) / ".executing"
    if marker.exists():
        marker.unlink()
    state = load_state(name)
    # an open wave (current_batch) is kept so `wave-start` can offer to finish or roll it back
    append_log(state, "execution_ended", details="open wave kept: " + ", ".join(get_path(state, "execution.current_batch") or [])
               if get_path(state, "execution.current_batch") else None)
    save_state(name, state)


# ---------------------------------------------------------------- wave runner

def git_run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], capture_output=True, text=True)


NOT_CODE = (".claude/specs/", ".claude/worktrees/")  # bookkeeping and agent checkouts, never wave work


def dirty_files(cwd: str = ".") -> list[str]:
    """Uncommitted paths (tracked changes and untracked files), bookkeeping excluded."""
    out = git_run("-C", cwd, "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all").stdout
    return [e[3:] for e in out.split("\0") if e and not e[3:].startswith(NOT_CODE)]


def changed_since(base: str | None) -> list[str]:
    """Paths that differ between `base` and the working tree, committed or not."""
    out = git_run("diff", "--name-only", "--no-renames", "-z", base).stdout if base else ""
    return sorted({p for p in out.split("\0") if p and not p.startswith(NOT_CODE)} | set(dirty_files()))


def snapshot_tree(cwd: str = ".") -> str:
    """Tree id of the working tree as it is now (untracked files included), built in a throwaway index
    so the user's index is not touched."""
    real = Path(cwd) / git_run("-C", cwd, "rev-parse", "--git-path", "index").stdout.strip()
    with tempfile.TemporaryDirectory() as td:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(td) / "index")}
        if real.is_file():
            shutil.copy2(real, env["GIT_INDEX_FILE"])  # keeps git's stat cache: only changed files are hashed

        def run(*args: str) -> str:
            r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, env=env)
            if r.returncode != 0:
                die(f"cannot snapshot the working tree: git {args[0]}: {r.stderr.strip()}")
            return r.stdout.strip()

        dirs = [d.rstrip("/") for d in NOT_CODE]
        run("add", "-A", "--", ".", *[f":(exclude){d}" for d in dirs])
        run("rm", "-r", "-q", "--cached", "--ignore-unmatch", "--", *dirs)
        return run("write-tree")


def save_patch(path: Path, base: str, files: list[str] | None = None, cwd: str = ".") -> bool:
    """Write everything that differs from `base` (optionally only `files`) to `path` as a binary-safe
    patch for `git apply`. An existing patch with other content is kept under a numbered name."""
    paths = [f":(top,literal){f}" for f in files] if files else [".", *[f":(exclude){d.rstrip('/')}" for d in NOT_CODE]]
    r = subprocess.run(["git", "-C", cwd, "diff", "--binary", "--no-ext-diff", "--no-color", base, snapshot_tree(cwd),
                        "--", *paths], capture_output=True)
    if r.returncode != 0:
        die(f"cannot save {path}: {r.stderr.decode(errors='replace').strip()}")
    if not r.stdout:
        return False
    if path.exists() and path.read_bytes() != r.stdout:
        n = 1
        while path.with_name(f"{path.stem}.{n}.patch").exists():
            n += 1
        path.rename(path.with_name(f"{path.stem}.{n}.patch"))
    path.write_bytes(r.stdout)
    return True


def inside(f: str, paths) -> bool:
    """f is one of `paths` or lies in a directory named there."""
    return any(f == p or f.startswith(p.rstrip("/") + "/") for p in paths if p.strip("/"))


def task_paths(state: dict, tid: str) -> set[str]:
    """Files a task owns (tasks.md), reported in the last wave-finish, or brought in with its branch."""
    ex = state["execution"]
    return set(state["tasks"][tid].get("files", [])).union(*((ex.get(k) or {}).get(tid, []) for k in ("reported", "merged_files")))


def wave_paths(state: dict, ids: list[str]) -> set[str]:
    """Everything that belongs to the open wave: task files, kept shared files, post-merge output."""
    ex = state["execution"]
    return set().union(*(task_paths(state, tid) for tid in ids), ex.get("kept_shared") or [], ex.get("post_merge_outputs") or {})


def unexpected_dirty(state: dict) -> list[str]:
    """Uncommitted files that block a new wave. Code left out for a task that will be retried does not."""
    tasks = state.get("tasks") or {}
    left = get_path(state, "execution.left_out") or {}
    terminal = {"completed", "skipped", "decomposed"}
    retry = {f for tid, fs in left.items() if tid in tasks and tasks[tid].get("status") not in terminal for f in fs}
    by = {f: tid for tid, fs in left.items() for f in fs}
    return [f"{f} (left by {by[f]})" if f in by else f for f in dirty_files() if f not in retry]


def cmd_check_clean(a) -> None:
    dirty = unexpected_dirty(load_state(resolve_spec(a.spec)))
    if a.tracked:
        new = set(git_run("ls-files", "-z", "--others", "--exclude-standard").stdout.split("\0"))
        dirty = [d for d in dirty if d not in new]
    if dirty:
        print("\n".join(dirty))
        sys.exit(1)


def cmd_clear_failed(a) -> None:
    """Undo the uncommitted code a failed task left behind (after it was skipped or split). Saves a patch first."""
    name = resolve_spec(a.spec)
    state = load_state(name)
    left = get_path(state, "execution.left_out") or {}
    if a.task not in left:
        die(f"{a.task} left no uncommitted code")
    dirty = set(dirty_files())
    files = [f for f in left[a.task] if f in dirty]
    patch = run_dir(name) / f"wave-{state['tasks'].get(a.task, {}).get('wave', current_wave_index(state))}-{a.task}.patch"
    if files:
        if not save_patch(patch, "HEAD", files):
            die(f"could not save {patch}; nothing was undone")
        for f in files:
            if git_run("cat-file", "-e", f"HEAD:{f}").returncode == 0:
                git_run("checkout", "HEAD", "--", f":(top,literal){f}")
            else:
                Path(f).unlink()
    del left[a.task]
    append_log(state, "failed_code_cleared", task_id=a.task, details=", ".join(files))
    save_state(name, state)
    print(f"undone: {', '.join(files) or '-'}" + (f"\nsaved in {patch} (git apply restores it)" if files else ""))


def commit_paths(name: str, msg: str, files: list[str], drop: list[str], pre: str | None) -> str:
    """Commit exactly `files` plus this spec's bookkeeping, with `drop` as it was in `pre` (the working
    tree keeps the present content). Built in a throwaway index, so whatever other
    people or sessions have staged stays staged and out of the commit. Returns an error text or ''."""
    d = str(spec_dir(name))
    real = Path(git_run("rev-parse", "--git-path", "index").stdout.strip())
    with tempfile.TemporaryDirectory() as td:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(td) / "index")}
        if real.is_file():
            shutil.copy2(real, env["GIT_INDEX_FILE"])

        def run(*args: str) -> subprocess.CompletedProcess:
            return subprocess.run(["git", *args], capture_output=True, text=True, env=env)

        steps = [("read-tree", "--reset", "HEAD")]
        if files:
            steps.append(("add", "-A", "--", *[f":(top,literal){f}" for f in files]))
        if drop:
            steps.append(("reset", "-q", pre or "HEAD", "--", *[f":(top,literal){f}" for f in drop]))
        for s in steps:
            r = run(*s)
            if r.returncode != 0:
                return r.stderr.strip()
        run("add", "-u", "--", d)
        # run/ holds per-wave scratch (args duplicate the spec text). Fails harmlessly when .claude is gitignored
        run("add", "-A", "--", d, *[f":(exclude){d}/{x}" for x in ("run", ".executing", ".lock")])
        if run("write-tree").stdout == git_run("rev-parse", "HEAD^{tree}").stdout:
            return ""  # nothing to commit
        r = run("commit", "-q", "-m", msg)
        if r.returncode != 0:
            return (r.stdout + r.stderr).strip() or "git commit failed"
    git_run("reset", "-q", "--", d, *[f":(top,literal){f}" for f in files + drop])  # the real index follows for these paths only
    return ""


def file_sig(f: str) -> str:
    return sha256(Path(f)) if Path(f).is_file() else "absent"


def tid_key(tid: str):
    n = tid.split("-", 1)[-1]
    return (0, int(n), "") if n.isdigit() else (1, 0, n)


def task_block(name: str, tid: str) -> str:
    lines = (spec_dir(name) / "tasks.md").read_text().splitlines()
    out: list[str] = []
    for line in lines:
        m = TASK_HEAD_RE.match(line)
        if out and (m or line.startswith("## ")):
            break
        if out or (m and m.group(1) == tid):
            out.append(line)
    return "\n".join(out).strip()


def run_dir(name: str) -> Path:
    d = spec_dir(name) / "run"
    d.mkdir(exist_ok=True)
    return d


def self_cmd(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(Path(__file__).resolve()), *args], capture_output=True, text=True)


def resume_hint(name: str) -> str:
    return f"resume: python3 {Path(__file__).resolve()} wave-start {name}   (or /spec-exec {name})"


def review_news(name: str) -> str:
    """What reviewers found in the earlier waves, newest first, each once, at most 10 lines."""
    seen: dict[str, str] = {}
    files = sorted(run_dir(name).glob("wave-*-results.json"), key=lambda p: int(p.name.split("-")[1]) if p.name.split("-")[1].isdigit() else -1, reverse=True)
    for p in files:
        try:
            found = [f for r in load_results(p) for f in (r.get("review") or {}).get("findings") or []]
        except (ValueError, OSError, SystemExit):
            continue
        for f in found:
            title = " ".join(str(f.get("title") or "").split())[:160]
            if title and f.get("severity") != "LOW":
                seen.setdefault(title.lower(), f"- [{f.get('severity')}] {title}")
    return "\n".join(list(seen.values())[:10])


def cmd_wave_start(a) -> None:
    """Open the next wave: guard the tree, mark tasks in_progress, write the Workflow args JSON."""
    name = resolve_spec(a.spec)
    state = load_state(name)
    ex = state.setdefault("execution", {})
    if ex.get("current_batch"):
        res = run_dir(name) / f"wave-{current_wave_index(state)}-results.json"
        print(f"WAVE IN PROGRESS: wave {current_wave_index(state)} ({', '.join(ex['current_batch'])}).")
        print(f"  finish it:   spec-state wave-finish {name}" + ("" if res.exists() else f"  (first save the Workflow results to {res})"))
        print(f"  or undo it:  spec-state wave-rollback {name}")
        sys.exit(3)
    dirty = unexpected_dirty(state)
    if dirty and not a.allow_dirty:
        print("UNCOMMITTED FILES outside .claude/specs/ (commit or stash them first, or pass --allow-dirty):")
        print("\n".join("  " + d for d in dirty))
        if any("(left by T-" in d for d in dirty):
            print(f"undo what a skipped or split task left behind (a patch is kept): spec-state clear-failed {name} T-x")
        sys.exit(1)
    b = compute_batch(name, state, a.no_parallel)
    if b["done"]:
        print(json.dumps({"done": True}))
        return
    w = b["wave"]
    ids = [tid for g in b["groups"] for tid in g] + b["sequential"]
    ex["current_batch"] = ids
    ex["pre_wave_sha"] = git("rev-parse", "HEAD")
    ex.pop("finish_attempts", None)  # counter of older versions
    ex["debugger_runs"] = 0
    ex["kept_shared"], ex["post_merge_outputs"], ex["finish"], ex["reported"], ex["merged_files"] = [], {}, None, {}, {}
    tasks = state["tasks"]
    for tid in ids:
        tasks[tid]["status"] = "in_progress"
        rewrite_task_field(name, tid, "Status", "in_progress")
    append_log(state, "wave_started", wave=w, details=json.dumps({"groups": b["groups"], "sequential": b["sequential"]}))
    save_state(name, state)
    d = spec_dir(name)
    first = not any(t.get("status") == "completed" for t in tasks.values())
    retry = any(tasks[tid].get("failures", 0) for tid in ids)
    full = "\n\n".join((d / f).read_text() for f in ("requirements.md", "design.md") if (d / f).exists()) if first or retry else ""
    lessons = ""
    lp = SPECS_DIR / "lessons.json"
    if lp.exists():
        try:
            data = json.loads(lp.read_text())
            # ponytail: newest 3 high/medium lessons; relevance ranking if this proves too blunt
            picked = [x for x in data if x.get("severity") in ("high", "medium")][-3:]
            lessons = "\n".join(f"- [{x.get('category')}] {x.get('lesson')}" for x in picked)
        except (json.JSONDecodeError, AttributeError):
            pass
    rules = [p.read_text().strip() for p in (SPECS_DIR / "rules.md", d / "rules.md") if p.exists()]
    ws = ex.get("workspace") or {}
    if ws.get("migration"):
        rules.append(f"- A new migration of this spec has the reserved number {ws['migration']}, whatever other text says; a second one counts on from there.")
    if init_var(name, "test_files_cmd"):
        rules.append(f"- Run tests only like this, from the root of your checkout: python3 {Path(__file__).resolve()} run-tests {name} --files <test files>. "
                     "It gives every run its own database. Before you believe a failure, run that file alone.")
    red = open_red(state)
    if red:
        rules.append("- Red on purpose, do not fix or report: " + "; ".join(f"{f} until {x['task']} ({x['why']})" for f, x in red.items()))
    wargs = {
        "rules": "\n".join(rules), "news": review_news(name),
        "spec": name, "wave": w, "groups": b["groups"], "sequential": b["sequential"],
        "tasks": {tid: {"block": task_block(name, tid), "files": tasks[tid].get("files", []), "risk": tasks[tid].get("risk", "normal"),
                        "wireInto": parse_tasks_md(name)[tid]["fields"].get("wire into", "")} for tid in ids},
        "summary": summary_text(name, state), "manifest": manifest_text(state),
        "lessons": lessons, "fullSpec": full, "runDir": str(run_dir(name).resolve()),
        "root": str(Path(".").resolve()), "pre": ex["pre_wave_sha"], "cli": f"python3 {Path(__file__).resolve()}",
        "designPath": str((d / "design.md").resolve()), "isolation": get_path(state, "parallel.isolation") or "worktree",
    }
    out = run_dir(name) / f"wave-{w}-args.json"
    out.write_text(json.dumps(wargs, indent=2) + "\n")
    print(f"wave {w}: {len(ids)} tasks, groups={b['groups']} sequential={b['sequential']}")
    print(f"workflow args: {out}")
    print(f"save the Workflow result array to: {run_dir(name) / f'wave-{w}-results.json'}")


def cmd_task_diff(a) -> None:
    """Write the change of one task (or, without a task, of the whole wave) since the wave started to
    run/wave-N[-T-x].diff and print the path. In its own worktree everything counts; in the main checkout only its files."""
    name = resolve_spec(a.spec)
    state = load_state(name)
    pre = get_path(state, "execution.pre_wave_sha")
    if not pre:
        die("no wave in progress")
    files = None
    if a.task:
        if a.task not in state["tasks"]:
            die(f"unknown task {a.task}")
        if Path(a.checkout).resolve() == Path(".").resolve():
            files = sorted(set(state["tasks"][a.task].get("files", [])) | {f.removeprefix(str(Path(".").resolve()) + "/") for f in a.files or []})
    out = run_dir(name) / f"wave-{current_wave_index(state)}{'-' + a.task if a.task else ''}.diff"
    out.unlink(missing_ok=True)
    if not save_patch(out, pre, files, cwd=a.checkout):
        out.write_text("")
    print(out.resolve())


def cmd_wave_finish(a) -> None:
    """Merge implementer branches, report shared-file edits nobody owns, run post-merge commands,
    gates and wiring. Never discards work. Idempotent: re-run it after each debugger fix."""
    name = resolve_spec(a.spec)
    state = load_state(name)
    ex = state.setdefault("execution", {})
    ids = ex.get("current_batch") or []
    if not ids:
        die("no wave in progress (run wave-start)")
    w = current_wave_index(state)
    pre = ex.get("pre_wave_sha")
    rpath = Path(a.results) if a.results else run_dir(name) / f"wave-{w}-results.json"
    if not rpath.exists():
        die(f"missing {rpath}: save the Workflow result array there first")
    ex["finish"] = None  # only a run that reaches the end without problems counts
    results = {r["task"]: r for r in load_results(rpath)}
    tasks = state["tasks"]
    here = git("branch", "--show-current")
    top = git("rev-parse", "--show-toplevel")
    ex["reported"] = {}
    for tid in ids:
        rep = results.get(tid) or {}
        roots = [str(Path(x).resolve()) + "/" for x in (rep.get("worktree"), top) if x]
        for f in rep.get("files_changed") or []:
            for root in roots:  # agents sometimes report absolute paths
                if f.startswith("/"):
                    f = str(Path(f).resolve()).removeprefix(root)
            ex["reported"].setdefault(tid, []).append(f.removeprefix("./"))
    failed, merged, notes = [], [], []
    decisions: list[str] = []  # problems the orchestrator decides; a debugger cannot fix them
    held: set[str] = set()     # tasks waiting for such a decision

    def fail(tid: str, why: str) -> None:
        tasks[tid]["status"] = "failed"
        tasks[tid]["failures"] = tasks[tid].get("failures", 0) + 1
        tasks[tid]["summary"] = f"FAILED: {why}"[:200]
        rewrite_task_field(name, tid, "Status", "failed")
        append_log(state, "task_failed", task_id=tid, wave=w, details=why[:300])
        failed.append(f"{tid} ({why[:120]})")

    # dependency order: same-wave tasks have no edges between them, so task-id order is used
    for tid in sorted(ids, key=tid_key):
        if tasks[tid].get("status") != "in_progress":
            continue
        r = results.get(tid)
        if r is None:
            fail(tid, "no implementer result")
            continue
        idle = (r.get("no_change") or "").strip() if not r.get("files_changed") else ""
        if idle and (r.get("review") or {}).get("verdict") not in ("APPROVED", "SKIPPED_LOW_RISK"):
            fail(tid, f"changed nothing ({idle}) and no reviewer confirmed that")
            continue
        if r.get("failed") or not (r.get("files_changed") or idle):
            fail(tid, r.get("notes") or "implementer reported failure or changed no files")
            continue
        if idle:
            notes.append(f"{tid} needed no change: {idle}")
        br, wt = r.get("branch") or "", r.get("worktree") or ""
        isolated = bool(br) and br != here and wt and Path(wt).resolve() != Path(top).resolve()
        if isolated and git_run("rev-parse", "--verify", "--quiet", br).returncode == 0:
            loose = dirty_files(wt) if Path(wt).is_dir() else []
            patch = run_dir(name) / f"wave-{w}-{tid}.patch"
            saved = bool(loose) and save_patch(patch, "HEAD", cwd=wt)
            tracked = set(git_run("-C", wt, "diff", "--name-only", "--no-renames", "-z", "HEAD").stdout.split("\0")) if loose else set()
            mine = tracked | set(tasks[tid].get("files", [])) | set(r.get("files_changed") or [])
            if loose and (not r.get("committed") or mine & set(loose)):
                held.add(tid)
                decisions.append(f"{tid}: uncommitted work in worktree {wt} ({', '.join(loose[:10])}); nothing was removed, "
                                 f"copy in {patch}.\n  Commit it there (git -C {wt} add ... && git -C {wt} commit) and re-run "
                                 f"wave-finish, or give the task up with wave-commit --force --fail {tid}.")
                continue
            if saved:
                notes.append(f"{tid}: stray files in its worktree saved to {patch}: {', '.join(loose[:10])}")
            was = git("rev-parse", "HEAD")
            m = git_run("merge", "--no-edit", br)
            if m.returncode != 0:
                git_run("merge", "--abort")
                fail(tid, f"merge conflict merging {br}; will re-run sequentially")
                append_log(state, "merge_failed", task_id=tid, wave=w, details=(m.stdout + m.stderr)[-300:])
                continue
            brought = [f for f in git_run("diff", "--name-only", "--no-renames", "-z", was, "HEAD").stdout.split("\0") if f]
            if brought:
                ex.setdefault("merged_files", {})[tid] = brought
            git_run("worktree", "remove", "--force", wt)
            git_run("branch", "-D", br)
            merged.append(tid)
        # non-isolated tasks may leave work uncommitted; wave-commit commits it
        summ = (r.get("notes") or "").strip().splitlines()
        tasks[tid]["summary"] = (summ[0] if summ else ", ".join(r.get("files_changed", [])))[:200]
        missing = [f for f in tasks[tid].get("files", []) if not Path(f).exists()]
        told = set(ex["reported"].get(tid, [])) | set((ex.get("merged_files") or {}).get(tid, []))
        gone = [f for f in missing if f in told and pre and git_run("cat-file", "-e", f"{pre}:{f}").returncode == 0]
        skipped = {x["file"]: x["why"].strip() for x in r.get("not_created") or [] if x.get("file") in missing and (x.get("why") or "").strip()}
        if gone:
            notes.append(f"{tid} deleted: {', '.join(gone)}")
            if len(gone) == len(tasks[tid]["files"]):  # nothing left that could be used
                tasks[tid]["wired"] = "n/a"
                rewrite_task_field(name, tid, "Wired", "n/a")
        if skipped:
            notes.append(f"{tid} not created: " + "; ".join(f"{f} ({why})" for f, why in skipped.items()))
        missing = [f for f in missing if f not in gone and f not in skipped]
        if missing:
            fail(tid, "declared files missing: " + ", ".join(missing))
    save_state(name, state)

    changed = changed_since(pre)
    owned = {f for tid in ids for f in tasks[tid].get("files", [])}
    shared = set(get_path(state, "parallel.shared_files") or [])
    ex["kept_shared"] = sorted(set(ex.get("kept_shared") or []) | set(a.keep_shared or []))
    outputs = ex.get("post_merge_outputs") or {}
    foreign = [f for f in changed if pre and f in shared - owned - set(ex["kept_shared"]) and outputs.get(f) != file_sig(f)]
    if foreign:
        patch = run_dir(name) / f"wave-{w}-shared.patch"
        save_patch(patch, pre, foreign)
        lines = []
        for f in foreign:
            by = [tid for tid in ids if f in (results.get(tid, {}).get("files_changed") or [])]
            lines.append(f"  {f} ({'reported by ' + ', '.join(by) if by else 'not reported by any task'})")
        decisions.append("shared files changed that no task in this wave owns. Nothing was reverted; copy in " + f"{patch}:\n"
                         + "\n".join(lines) + f"\n  Look at each diff (git diff {pre[:12]} -- <file>), then keep it: spec-state wave-finish {name} "
                         "--keep-shared <file> ...\n  or undo that edit yourself and re-run wave-finish.")
        append_log(state, "shared_file_foreign_edit", wave=w, details=", ".join(foreign))
    before = {f: file_sig(f) for f in shared | set(dirty_files())}
    problems: list[str] = []
    for c in get_path(state, "parallel.post_merge_commands") or []:
        r = subprocess.run(c, shell=True, capture_output=True, text=True, timeout=900)
        if r.returncode != 0:
            problems.append(f"post-merge command failed: {c}\n{(r.stdout + r.stderr)[-1500:]}")
    # files our own commands regenerate (lock files) belong to the wave and are not foreign edits on the next run
    if get_path(state, "parallel.post_merge_commands"):
        for f in (shared | set(dirty_files())) - set(foreign):
            if file_sig(f) != before.get(f):
                outputs[f] = file_sig(f)
    ex["post_merge_outputs"] = outputs
    save_state(name, state)

    live = [tid for tid in ids if tasks[tid].get("status") == "in_progress" and tid not in held]
    changed = [f for f in changed if Path(f).is_file()]
    found = lint_files(changed)
    if found:
        problems.append("test-lint (these fail in CI, not locally):\n" + "\n".join("  " + x for x in found))
    g = self_cmd("run-gates", name, "--wave", str(w), "--defer", *(["--changed", *changed] if changed else []))
    gate_out = g.stdout.strip()
    if "gates: MISSING." in gate_out:
        decisions.append(NO_GATES.format(name=name))
    if g.returncode != 0 and not gate_out.endswith("GATES FAILED: no gates configured"):
        problems.append(f"gates failed (evidence in {spec_dir(name) / 'evidence/tests'}):\n{gate_out}")
    wiring_fail, wiring_out = [], ""
    if live:
        wiring_out = self_cmd("verify-wired", name, *live, "--apply").stdout.strip()
        state = load_state(name)
        tasks = state["tasks"]
        wiring_fail = [tid for tid in live if tasks[tid].get("wired") == "pending"]
        if wiring_fail:
            problems.append("wiring failed: " + ", ".join(wiring_fail) +
                            " (see tasks.<id>.wiring in state.json and the task's 'Wire into' line)")
    ex = state.setdefault("execution", {})
    ex["debugger_runs"] = runs = int(ex.get("debugger_runs") or 0) + (1 if a.after_debugger else 0)
    ex["finish"] = {"ok": not problems and not decisions, "tree": snapshot_tree(), "at": now()}
    append_log(state, "wave_checked", wave=w, details=f"merged={merged} failed={len(failed)} problems={len(problems) + len(decisions)}")
    save_state(name, state)

    print(f"== wave {w} finish ==")
    print(f"merged: {', '.join(merged) or '-'}")
    print(f"failed: {'; '.join(failed) or '-'}")
    for n in notes:
        print(n)
    print(gate_out or "gates: none run")
    reviews = [(tid, results[tid]["review"]) for tid in ids if isinstance(results.get(tid, {}).get("review"), dict)]
    if reviews:
        md = spec_dir(name) / "evidence" / "reviews" / f"wave-{w}-tasks.md"
        md.parent.mkdir(parents=True, exist_ok=True)
        md.write_text(f"# Wave {w}: review per task\n\n" + "\n\n".join(f"## {tid}: {rv.get('verdict')}\n\n{rv.get('report', '')}" for tid, rv in reviews) + "\n")
        print("\nREVIEW: " + ", ".join(f"{tid} {rv.get('verdict')}" for tid, rv in reviews) + f"  ({md})")
    for tid in ids:
        for key, text in (("not_run", "not run"), ("not_checked", "not checked")):
            if (results.get(tid) or {}).get(key):
                print(f"{text} {tid}: " + "; ".join(results[tid][key]))
        for x in (results.get(tid) or {}).get("red_until") or []:
            if x.get("file") not in (ex.get("known_red") or {}):
                print(f"{tid} says {x.get('file')} stays red until {x.get('task')}: {x.get('why')}\n  If that is right: spec-state known-red {name} "
                      f"--add {x.get('file')} --task {x.get('task')} --why \"...\"")
    if wiring_out:
        print("\n" + wiring_out)
    loose = [f for f in dirty_files() if not inside(f, wave_paths(state, ids)) and f not in foreign]
    if loose:
        print("\nNOT PART OF THE WAVE (no task owns or reported them; wave-commit leaves them out unless you pass "
              "--include <file>):\n" + "\n".join("  " + f for f in loose))
    if not problems and not decisions:
        due = [f for f in ex.get("known_red") or {} if f not in open_red(state)]
        if due:  # their task is in this wave and everything passed with them
            for f in due:
                ex["known_red"].pop(f)
            save_state(name, state)
            print("no longer red on purpose: " + ", ".join(due))
        print(f"\nOK. NEXT: review the wave (workflows/verify.js), then: spec-state wave-commit {name} [--fail T-x ...]")
        return
    print("\nPROBLEMS:\n" + "\n\n".join(decisions + problems))
    if decisions:
        print("\nNEXT: settle the points above that need your decision first (no debugger for those)"
              + ("; then handle the other problems." if problems else f", then re-run: spec-state wave-finish {name}"))
    if not problems:
        sys.exit(1)
    if runs < 2:
        print(f"\nNEXT: dispatch spec-debugger with the problems above (attempt {runs + 1}/2), "
              f"then run: spec-state wave-finish {name} --after-debugger"
              f"\n      (fixed it without a debugger, e.g. bookkeeping: spec-state wave-finish {name})")
    else:
        bad = wiring_fail or live
        print(f"\nSTOP: 2 debugger attempts used. Commit what passes with: spec-state wave-commit {name} --force --fail {' '.join(bad)}"
              f"\n      or undo the wave with: spec-state wave-rollback {name}\n{resume_hint(name)}")
    sys.exit(1)


def load_results(path: Path) -> list[dict]:
    """Results of a wave: the plain array, or the output file the Workflow tool leaves (its `result`)."""
    raw = json.loads(path.read_text())
    if isinstance(raw, dict):
        raw = raw.get("result", raw.get("results"))
    if isinstance(raw, str):
        raw = json.loads(raw)
    if not isinstance(raw, list):
        die(f"{path} holds no result array")
    return [r for r in raw if isinstance(r, dict) and "task" in r]


def cmd_wave_close(a) -> None:
    """Results, merge, gates, tests, wiring, commit and the next wave in one go. Stops at the first thing that
    needs a decision. The full output is in run/wave-N-finish.txt; at most 20 lines are printed."""
    name = resolve_spec(a.spec)
    state = load_state(name)
    ex = state.setdefault("execution", {})
    ids = ex.get("current_batch") or []
    if not ids:
        die("no wave in progress (run wave-start)")
    w = current_wave_index(state)
    log = run_dir(name) / f"wave-{w}-finish.txt"
    lines: list[str] = []

    def stop(code: int, *more: str) -> None:
        out = [x[:220] for x in [*lines, *more] if x.strip()]
        print("\n".join(out if len(out) <= 20 else [*out[:19], f"[{len(out) - 19} more lines: {log}]"]))
        sys.exit(code)

    if a.results:
        src = Path(a.results)
        results = load_results(src)
        (run_dir(name) / f"wave-{w}-results.json").write_text(json.dumps(results, indent=1) + "\n")
        raw = json.loads(src.read_text())
        tokens = raw.get("totalTokens") if isinstance(raw, dict) else 0
        sha = sha256(src)
        # spec-loop.sh counts the whole session itself
        if tokens and ex.get("results_booked") != sha and not os.environ.get("SPEC_ENGINE_LOOP"):
            self_cmd("tokens-add", name, str(tokens), "--phase", "execute", "--agent", "workflow", "--wave", str(w))
            self_cmd("set", name, "execution.results_booked", sha)
    r = self_cmd("wave-finish", name, *(["--after-debugger"] if a.after_debugger else []), *(["--keep-shared", *a.keep_shared] if a.keep_shared else []))
    log.write_text(r.stdout + r.stderr)
    out = r.stdout.splitlines()
    if r.returncode != 0:
        at = next((i for i, x in enumerate(out) if x == "PROBLEMS:"), 0)
        nxt = next((i for i, x in enumerate(out) if x.startswith(("NEXT:", "STOP:"))), len(out))
        # the next step matters most, so it is never what gets cut
        body, tail = [x for x in [*out[at:nxt], *r.stderr.splitlines()] if x.strip()], out[nxt:nxt + 4]
        lines += [f"wave {w}: NOT CLOSED (all output: {log})", *body[:12], *([f"[{len(body) - 12} more lines]"] if len(body) > 12 else []), *tail]
        stop(r.returncode)
    lines += [x for x in out if re.match(r"failed: T|T-\S+ (deleted|not created|needed no change)|\S+: (UNSTABLE|deferred)|NOT PART|  \S+$|(not run|not checked) ", x)]
    results = {x["task"]: x for x in load_results(run_dir(name) / f"wave-{w}-results.json")}
    tasks, fail = load_state(name)["tasks"], set(a.fail or [])
    live = [t for t in ids if tasks[t].get("status") == "in_progress" and t not in fail]
    rv = {t: (results.get(t) or {}).get("review") or {} for t in live}
    if not a.reviewed:
        bad = [f"{t} {rv[t].get('verdict') or 'NO_REVIEW'}" for t in live if tasks[t].get("risk") != "low"
               and (rv[t].get("critical") or rv[t].get("verdict") not in ("APPROVED", "SKIPPED_LOW_RISK", "SKIPPED_LIGHT"))]
        if bad:
            stop(2, f"wave {w}: NOT COMMITTED. Review not settled: {', '.join(bad)} ({spec_dir(name) / 'evidence/reviews' / f'wave-{w}-tasks.md'})",
                 f"NEXT: fix or review it, then: spec-state wave-close {name} --reviewed [--fail T-x]")
        high = [t for t in live if tasks[t].get("risk") == "high"]
        if high:
            stop(2, f"wave {w}: checks passed, NOT COMMITTED. High risk needs the wave review: {', '.join(high)}",
                 f"NEXT: workflows/verify.js (execution-core step 4), then: spec-state wave-close {name} --reviewed [--fail T-x]")
    c = self_cmd("wave-commit", name, *(["--fail", *sorted(fail)] if fail else []), *(["--include", *a.include] if a.include else []))
    if c.returncode != 0:
        stop(c.returncode, f"wave {w}: NOT COMMITTED", *(c.stdout + c.stderr).splitlines())
    lines.insert(0, c.stdout.splitlines()[0])
    lines += [x for x in c.stdout.splitlines()[1:] if x.startswith(("code of failed", "committed although"))]
    if a.no_start:
        stop(0, f"NEXT: spec-state wave-start {name}")
    n = self_cmd("wave-start", name)
    stop(n.returncode, *(n.stdout + n.stderr).splitlines())


def cmd_wave_commit(a) -> None:
    """Finalize the open wave: completed / failed per task, clear the batch, one git commit."""
    name = resolve_spec(a.spec)
    state = load_state(name)
    ex = state.setdefault("execution", {})
    ids = ex.get("current_batch") or []
    if not ids:
        die("no wave in progress")
    w = current_wave_index(state)
    fin = ex.get("finish") or {}
    why = ""
    if not fin:
        why = "wave-finish has not completed for this wave"
    elif not fin.get("ok"):
        why = "the last wave-finish reported problems"
    else:
        tree = snapshot_tree()
        if tree != fin["tree"]:
            files = git_run("diff-tree", "-r", "--name-only", fin["tree"], tree).stdout.split("\n")
            why = "files changed after the last wave-finish: " + ", ".join(f for f in files[:15] if f)
    if why and not a.force:
        die(f"not committed: {why}.\n  Run: spec-state wave-finish {name}\n  To commit anyway: spec-state wave-commit {name} --force [--fail T-x ...]")
    if why:
        append_log(state, "wave_commit_forced", wave=w, details=why)
    tasks = state["tasks"]
    keep = {f: (spec_dir(name) / f).read_bytes() for f in ("state.json", "tasks.md")}  # restored if git refuses the commit
    pre = ex.get("pre_wave_sha")
    forced = set(a.fail or [])
    done, bad = [], []
    for tid in sorted(ids, key=tid_key):
        t = tasks[tid]
        if t.get("status") != "in_progress":
            if t.get("status") == "failed":
                bad.append(tid)
            continue
        if tid in forced or t.get("wired") not in ("yes", "n/a"):
            t["status"] = "failed"
            t["failures"] = t.get("failures", 0) + 1
            bad.append(tid)
        else:
            t["status"] = "completed"
            done.append(tid)
        rewrite_task_field(name, tid, "Status", t["status"])
        append_log(state, "task_updated", task_id=tid, wave=w, details=f"status={t['status']} wired={t.get('wired')}")
    # what the finished tasks need is committed; the rest of a failed task's code stays in the tree, uncommitted
    good = wave_paths(state, ids if a.include_failed else done) | set(a.include or [])
    files = [f for f in dirty_files() if inside(f, good)]
    left = {tid: fs for tid, fs in (ex.get("left_out") or {}).items() if tid not in ids}
    notes, changed = [], changed_since(pre)
    for tid in bad:
        own = [f for f in changed if inside(f, task_paths(state, tid))]
        out = [f for f in own if not inside(f, good)]
        if out:
            left[tid] = out
            patch = run_dir(name) / f"wave-{w}-{tid}.patch"
            save_patch(patch, pre or "HEAD", out)
            notes.append(f"code of failed {tid} left out, still in the working tree: {', '.join(out)}\n  copy: {patch}")
        both = [f for f in own if f in files or f in changed and f not in out]
        if both:
            notes.append(f"committed although {tid} failed ({'--include-failed' if a.include_failed else 'a finished task needs the same file'}): {', '.join(both)}")
    drop = sorted({f for fs in left.values() for f in fs if f in changed} - set(files))
    ex["left_out"] = left
    ex["current_batch"] = []
    ex["pre_wave_sha"] = ex["finish"] = None
    ex["reported"], ex["merged_files"] = {}, {}
    ex["debugger_runs"] = 0
    append_log(state, "wave_completed", wave=w, details=f"completed={done} failed={bad}")
    save_state(name, state)
    nxt = compute_batch(name, load_state(name), False)  # advances current_wave; must land in this commit
    msg = f"spec({name}): wave {w} — {', '.join(done) or 'no tasks completed'}" + (f" (failed: {', '.join(bad)})" if bad else "")
    err = commit_paths(name, msg, files, drop, pre)
    if err:
        for f, body in keep.items():
            (spec_dir(name) / f).write_bytes(body)
        die(f"git commit failed, the wave is still open: {err}")
    print("\n".join([msg, *notes]))
    known = {f for fs in left.values() for f in fs}
    rest = [f for f in dirty_files() if f not in known]
    if rest:
        print("left uncommitted (not reported or owned by a task of this wave):\n" + "\n".join("  " + f for f in rest))
    print("all tasks finished: run spec-state complete " + name if nxt["done"] else f"next: spec-state wave-start {name}")


def cmd_wave_rollback(a) -> None:
    """Undo the open wave: hard reset to the pre-wave commit, keep state.json, tasks back to pending."""
    name = resolve_spec(a.spec)
    state = load_state(name)
    ex = state.setdefault("execution", {})
    ids, pre = ex.get("current_batch") or [], ex.get("pre_wave_sha")
    if not ids or not pre:
        die("no wave in progress")
    w = current_wave_index(state)
    patches = []
    patch = run_dir(name) / f"wave-{w}-rollback.patch"
    if save_patch(patch, pre):
        patches.append(patch)
    # only worktrees this wave's implementers reported; never guess at other worktrees
    res = run_dir(name) / f"wave-{current_wave_index(state)}-results.json"
    if res.exists():
        raw = json.loads(res.read_text())
        for r in (raw.get("results", raw) if isinstance(raw, dict) else raw):
            wt, br = (r.get("worktree"), r.get("branch")) if isinstance(r, dict) else (None, None)
            if wt and Path(wt).resolve() != Path(git("rev-parse", "--show-toplevel")).resolve():
                patch = run_dir(name) / f"wave-{w}-{r.get('task')}-rollback.patch"
                if Path(wt).is_dir() and save_patch(patch, pre, cwd=wt):
                    patches.append(patch)
                git_run("worktree", "remove", "--force", wt)
                if br:
                    git_run("branch", "-D", br)
    git_run("reset", "-q", "--hard", pre)
    owned = sorted({f for tid in ids for f in state["tasks"][tid].get("files", [])})
    if owned:  # an empty pathspec would clean the whole tree
        git_run("clean", "-fq", "--", *owned)
    for tid in ids:
        state["tasks"][tid]["status"] = "pending"
        rewrite_task_field(name, tid, "Status", "pending")
    ex["current_batch"], ex["pre_wave_sha"], ex["debugger_runs"], ex["finish"] = [], None, 0, None
    append_log(state, "wave_rolled_back", wave=w, details=f"reset to {pre}")
    save_state(name, state)
    print(f"wave {w} rolled back to {pre}; tasks {', '.join(ids)} are pending")
    if patches:
        print("the undone work is saved (restore with git apply): " + ", ".join(map(str, patches)))
    print(resume_hint(name))


# ---------------------------------------------------------------- telemetry

def cmd_timing(a) -> None:
    """Where did the time go: phases and waves from the audit log, agents from execution.dispatches."""
    name = resolve_spec(a.spec)
    state = load_state(name)

    def ts(x: str) -> dt.datetime:
        return dt.datetime.fromisoformat(x)

    def fmt(sec: float) -> str:
        sec = int(sec)
        return f"{sec // 3600}h{sec % 3600 // 60:02d}m" if sec >= 3600 else f"{sec // 60}m{sec % 60:02d}s"

    log = state.get("audit_log") or []
    print(f"== Timing: {name} ==\n\nPhases (time until the phase was reached):")
    prev = state.get("created_at")
    for e in log:
        if e.get("event") == "phase_advanced" and prev:
            print(f"  {e.get('details'):<12} {fmt((ts(e['timestamp']) - ts(prev)).total_seconds()):>8}")
            prev = e["timestamp"]
    starts: dict = {}
    print("\nWaves:")
    for e in log:
        if e.get("event") == "wave_started":
            starts[e.get("wave")] = e["timestamp"]
        elif e.get("event") in ("wave_completed", "wave_rolled_back") and e.get("wave") in starts:
            print(f"  wave {e['wave']:<3} {fmt((ts(e['timestamp']) - ts(starts.pop(e['wave']))).total_seconds()):>8}  {e['event']}")
    ds = get_path(state, "execution.dispatches") or []
    ex = state.get("execution") or {}
    print(f"\nAgent dispatches: {len(ds)}   new tokens: {ex.get('total_tokens') or 0} "
          f"(execution {ex.get('exec_tokens', ex.get('total_tokens') or 0)}, cap {ex.get('budget_cap') or 'none'})"
          + (f"   cost: ${ex['total_cost_usd']:.2f}" if ex.get("total_cost_usd") else ""))
    for key in ("phase", "agent"):
        agg: dict = {}
        for d in ds:
            k = d.get(key) or "-"
            n, tok, sec, usd = agg.get(k, (0, 0, 0.0, 0.0))
            agg[k] = (n + 1, tok + d.get("tokens", 0), sec + (d.get("seconds") or 0), usd + (d.get("cost_usd") or 0))
        if agg:
            print(f"\n  by {key}:")
            for k, (n, tok, sec, usd) in sorted(agg.items(), key=lambda kv: -kv[1][2]):
                print(f"    {k:<22} n={n:<4} tokens={tok:<10} time={fmt(sec)}" + (f"  ${usd:.2f}" if usd else ""))
    slow = sorted(ds, key=lambda d: -(d.get("seconds") or 0))[:5]
    if slow:
        print("\n  slowest:")
        for d in slow:
            print(f"    {fmt(d.get('seconds') or 0):>8}  {d.get('agent')} ({d.get('phase')}"
                  f"{', wave ' + str(d['wave']) if d.get('wave') is not None else ''}) tokens={d.get('tokens')}")


# ---------------------------------------------------------------- decision log

DECISION_PREFIX = {"owner": "OD", "planner_default": "PD", "open_question": "OQ"}
DECISION_STATUSES = ["proposed", "approved", "rejected", "withdrawn", "superseded"]
DECISION_INACTIVE = {"rejected", "withdrawn", "superseded"}
DECISION_AREAS = ["money", "security", "data", "ux", "other"]
DECISION_REF = re.compile(r"\b(?:OD|PD|OQ)-\d+\b")
INHERITED: list[dict] = []  # parent's decisions while a sub-spec's log is edited (keeps ids unique)
DECISION_FILES = ["requirements.md", "design.md", "tasks.md", "evidence/threat-model.md"]


def load_decisions(name: str) -> list[dict]:
    p = spec_dir(name) / "decisions.json"
    if not p.exists():
        return []
    try:
        return json.loads(p.read_text()).get("decisions", [])
    except json.JSONDecodeError as e:
        die(f"{p} is not valid JSON: {e}")
    return []


def render_decisions(name: str, ds: list[dict]) -> str:
    out = [f"# Decisions: {name}", "", "_Generated from decisions.json by spec-state. Do not edit; "
           "use `spec-state decide`._", ""]
    groups = [("Approved", lambda d: d["status"] == "approved"), ("Proposed", lambda d: d["status"] == "proposed"),
              ("Rejected, withdrawn or superseded", lambda d: d["status"] in DECISION_INACTIVE)]
    for title, pred in groups:
        sel = [d for d in ds if pred(d)]
        if not sel:
            continue
        out += [f"## {title}", ""]
        for d in sel:
            ident = f"~~{d['id']}~~" if d["status"] in DECISION_INACTIVE else d["id"]
            meta = [d["kind"].replace("_", " "), d["status"]]
            if d.get("decided_by"):
                meta.append(f"by {d['decided_by']} {d.get('decided_at', '')[:10]}")
            if d.get("area"):
                meta.append(d["area"])
            out.append(f"- **{ident}** ({'; '.join(meta)}): {d['text']}")
            for label, key in (("Answer", "resolution"), ("Recommended", "recommended"), ("If rejected", "consequence"),
                               ("Rationale", "rationale"), ("Source", "source"), ("Supersedes", "supersedes"),
                               ("Superseded by", "superseded_by")):
                if d.get(key):
                    out.append(f"  - {label}: {d[key]}")
        out.append("")
    return "\n".join(out)


def save_decisions(name: str, ds: list[dict]) -> None:
    d = spec_dir(name)
    tmp = d / "decisions.json.tmp"
    tmp.write_text(json.dumps({"version": 1, "decisions": ds}, indent=2) + "\n")
    tmp.replace(d / "decisions.json")
    (d / "decisions.md").write_text(render_decisions(name, ds))


def new_decision(ds: list[dict], kind: str, fields: dict, by: str | None, source: str | None) -> dict:
    if kind not in DECISION_PREFIX:
        die(f"--kind must be one of {', '.join(DECISION_PREFIX)}")
    prefix = DECISION_PREFIX[kind]
    did = fields.get("id")
    if did:
        if not re.fullmatch(rf"{prefix}-\d+", did):
            die(f"id {did} does not match kind {kind} ({prefix}-n)")
        if any(x["id"] == did for x in ds):
            die(f"decision {did} already exists")
    else:
        n = max([int(x["id"].split("-")[1]) for x in ds + INHERITED if x["id"].startswith(prefix + "-")] + [0]) + 1
        did = f"{prefix}-{n}"
    if not fields.get("text"):
        die("decision text is required")
    area = fields.get("area") or "other"
    if area not in DECISION_AREAS:
        die(f"--area must be one of {', '.join(DECISION_AREAS)}")
    status = fields.get("status") or ("approved" if kind == "owner" else "proposed")
    if status not in DECISION_STATUSES:
        die(f"status must be one of {', '.join(DECISION_STATUSES)}")
    by = by or ("owner" if kind == "owner" else "planner")
    d = {"id": did, "kind": kind, "status": status, "text": fields["text"], "area": area}
    for k in ("rationale", "recommended", "consequence", "supersedes"):
        if fields.get(k):
            d[k] = fields[k]
    d["source"] = fields.get("source") or source or ""
    d["decided_by"], d["decided_at"] = (by, now()) if status != "proposed" else ("", "")
    d["history"] = [{"at": now(), "status": status, "by": by}]
    ds.append(d)
    return d


def cmd_decide(a) -> None:
    name = resolve_spec(a.spec)
    INHERITED[:] = parent_decisions(name)
    ds = load_decisions(name)
    byid = {d["id"]: d for d in ds}
    state = load_state(name)
    by = a.by or "owner"

    def setstatus(d: dict, status: str, note: str | None = None) -> None:
        d["status"], d["decided_by"], d["decided_at"] = status, by, now()
        if a.source:
            d["source"] = a.source
        if a.answer:
            d["resolution"] = a.answer
        d.setdefault("history", []).append({k: v for k, v in
                                            {"at": now(), "status": status, "by": by, "note": note or a.note}.items() if v})
        append_log(state, f"decision_{status}", details=d["id"])

    def get(did: str) -> dict:
        if did not in byid:
            die(f"unknown decision {did}")
        return byid[did]

    act = a.action
    fields = {"text": a.text, "rationale": a.rationale, "recommended": a.recommended, "consequence": a.consequence,
              "area": a.area, "status": a.status, "source": a.source}
    if act == "add":
        d = new_decision(ds, a.kind or "owner", fields, a.by, a.source)
        append_log(state, "decision_added", details=d["id"])
        print(d["id"])
    elif act == "import":
        if not a.file:
            die("import needs --file <json list>")
        items = json.loads(Path(a.file).read_text())
        items = items.get("decisions", items) if isinstance(items, dict) else items
        made = [new_decision(ds, it.get("kind", ""), it, it.get("decided_by"), it.get("source"))["id"] for it in items]
        append_log(state, "decisions_imported", details=", ".join(made))
        print("imported: " + ", ".join(made))
    elif act in ("approve", "reject", "withdraw"):
        if not a.ids:
            die(f"{act} needs at least one decision id")
        status = {"approve": "approved", "reject": "rejected", "withdraw": "withdrawn"}[act]
        if act == "approve" and not a.answer:
            unanswered = [did for did in a.ids if get(did)["kind"] == "open_question"]
            if unanswered:
                die(f"open question(s) {', '.join(unanswered)} need --answer")
        for did in a.ids:
            setstatus(get(did), status)
        print(f"{status}: {', '.join(a.ids)}")
    elif act == "approve-all":
        skip = set(a.except_ or [])
        unknown = skip - set(byid)
        if unknown:
            die("unknown decision(s) in --except: " + ", ".join(sorted(unknown)))
        # open questions need an explicit answer, so approve-all never covers them
        sel = [d for d in ds if d["status"] == "proposed" and d["id"] not in skip and d["kind"] != "open_question"
               and (not a.kind or d["kind"] == a.kind)]
        for d in sel:
            setstatus(d, "approved", "approve-all")
        print(f"approved {len(sel)}: {', '.join(d['id'] for d in sel) or '-'}" + (f"; left proposed: {', '.join(sorted(skip))}" if skip else ""))
    elif act == "supersede":
        if len(a.ids or []) != 1:
            die("supersede needs exactly one decision id")
        old = get(a.ids[0])
        fields["supersedes"] = old["id"]
        d = new_decision(ds, a.kind or old["kind"], fields, a.by, a.source)
        old["superseded_by"] = d["id"]
        setstatus(old, "superseded", f"superseded by {d['id']}")
        print(d["id"])
    save_decisions(name, ds)
    save_state(name, state)
    if act in ("withdraw", "reject", "supersede"):
        for did in a.ids:
            hits = decision_refs(name, did)
            if hits:
                print(f"\n{did} is still referenced; edit these places (spec-state decision-impact {name} {did}):")
                print("\n".join("  " + h for h in hits))


def decision_refs(name: str, did: str) -> list[str]:
    """file:line [enclosing heading] for every live (not struck-through) reference to did."""
    rx = re.compile(rf"\b{re.escape(did)}\b")
    hits = []
    for rel in DECISION_FILES:
        p = spec_dir(name) / rel
        if not p.exists():
            continue
        head = ""
        for i, line in enumerate(p.read_text().splitlines(), 1):
            if line.startswith("#"):
                head = line.lstrip("#").strip()
            if rx.search(line) and f"~~{did}~~" not in line:
                hits.append(f"{rel}:{i} [{head[:70]}] {line.strip()[:100]}")
    return hits


def cmd_decision_impact(a) -> None:
    name = resolve_spec(a.spec)
    d = {x["id"]: x for x in load_decisions(name)}.get(a.id)
    if d is None:
        die(f"unknown decision {a.id}")
    print(f"{d['id']} ({d['kind']}, {d['status']}): {d['text']}")
    hits = decision_refs(name, a.id)
    print("\nReferenced at:" if hits else "\nNot referenced in any spec file.")
    print("\n".join("  " + h for h in hits))
    stories = sorted({m for h in hits for m in re.findall(r"\bUS-\d+\b", h)}, key=tid_key)
    if stories and (spec_dir(name) / "tasks.md").exists():
        cov = [f"{tid} ({t['fields'].get('status', '?')})" for tid, t in parse_tasks_md(name).items()
               if set(re.findall(r"\bUS-\d+\b", t["fields"].get("covers", ""))) & set(stories)]
        print(f"\nStories {', '.join(stories)} are covered by tasks: {', '.join(cov) or '-'}")


def parent_decisions(name: str) -> list[dict]:
    """Decisions a sub-spec inherits from its parent (state.parent_spec), read-only."""
    parent = get_path(load_state(name), "parent_spec")
    if not parent or not (SPECS_DIR / parent).is_dir():
        return []
    return load_decisions(parent)


def decision_ref_errors(name: str) -> list[str]:
    own = load_decisions(name)
    ds = {d["id"]: d for d in parent_decisions(name) + own}  # a child's own id wins over the parent's
    if not ds:
        return []
    errs = []
    for rel in DECISION_FILES:
        p = spec_dir(name) / rel
        if not p.exists():
            continue
        for i, line in enumerate(p.read_text().splitlines(), 1):
            for did in DECISION_REF.findall(line):
                if f"~~{did}~~" in line:
                    continue
                if did not in ds:
                    errs.append(f"{rel}:{i}: references unknown decision {did}")
                elif ds[did]["status"] in DECISION_INACTIVE:
                    errs.append(f"{rel}:{i}: references {ds[did]['status']} decision {did} "
                                f"(edit it, or strike it through as ~~{did}~~)")
    return errs


MIGRATE_ROW_RE = re.compile(r"^\s*(?:\|\s*|[-*]\s+)(?:~~)?\**((?:OD|PD|OQ)-\d+)\**(?:~~)?\**\s*(?:\||:|—|-)\s*(.+)$")
MIGRATE_STATUS = {"approved": "approved", "accepted": "approved", "decided": "approved", "resolved": "approved",
                  "answered": "approved", "rejected": "rejected", "withdrawn": "withdrawn", "superseded": "superseded",
                  "proposed": "proposed", "open": "proposed", "pending": "proposed"}


def cmd_migrate_decisions(a) -> None:
    """Best-effort import of OD/PD/OQ tables and bullets from an older spec's markdown into decisions.json."""
    name = resolve_spec(a.spec)
    ds = load_decisions(name)
    have = {d["id"] for d in ds}
    phase = load_state(name).get("phase")
    made, skipped, unparsed = [], [], []
    for rel in ("requirements.md", "design.md", "evidence/brief.md", "evidence/threat-model.md"):
        p = spec_dir(name) / rel
        if not p.exists():
            continue
        for i, line in enumerate(p.read_text().splitlines(), 1):
            ids = DECISION_REF.findall(line)
            if not ids:
                continue
            m = MIGRATE_ROW_RE.match(line)
            if not m:
                # a reference in prose, not a definition; only report lines that look like definitions
                if re.match(r"^\s*(\||[-*]\s)", line) and line.strip().split()[0].strip("|-*~ ") in ids:
                    unparsed.append(f"{rel}:{i}: {line.strip()[:100]}")
                continue
            did = m.group(1)
            if did in have:
                skipped.append(did)
                continue
            cells = [c.strip().strip("*").strip() for c in m.group(2).strip().strip("|").split("|")] if line.lstrip().startswith("|") else [m.group(2).strip()]
            text = next((c for c in cells if c and c.lower() not in MIGRATE_STATUS), "")
            if not text or set(text) <= set("-: "):
                unparsed.append(f"{rel}:{i}: {line.strip()[:100]}")
                continue
            low = line.lower()
            status = next((MIGRATE_STATUS[c.lower()] for c in cells if c.lower() in MIGRATE_STATUS), None)
            if "~~" in line or "withdrawn" in low:
                status = "withdrawn"
            kind = {"OD": "owner", "PD": "planner_default", "OQ": "open_question"}[did[:2]]
            if status is None:
                # past the design gate, unanswered defaults were accepted by proceeding
                status = "approved" if kind == "owner" or (kind == "planner_default" and phase) else "proposed"
            extra = [c for c in cells if c and c != text and c.lower() not in MIGRATE_STATUS]
            d = new_decision(ds, kind, {"id": did, "text": text.replace("~~", ""), "status": status,
                                        "source": f"migrated from {rel}:{i}"}, "owner (migrated)" if status != "proposed" else None, None)
            if extra:
                d["rationale"] = " | ".join(extra)[:500]
            have.add(did)
            made.append(did)
    if made and not a.dry_run:
        save_decisions(name, ds)
        state = load_state(name)
        append_log(state, "decisions_migrated", details=", ".join(made))
        save_state(name, state)
    print(f"{'would import' if a.dry_run else 'imported'} {len(made)}: {', '.join(made) or '-'}")
    if skipped:
        print(f"already in decisions.json: {', '.join(sorted(set(skipped)))}")
    if unparsed:
        print("could not parse (add these with `decide add`):\n" + "\n".join("  " + u for u in unparsed))


def cmd_decisions(a) -> None:
    name = resolve_spec(a.spec)
    ds = load_decisions(name)
    if a.check:
        errs = decision_ref_errors(name)
        open_q = [d["id"] for d in ds if d["kind"] == "open_question" and d["status"] == "proposed"]
        print("\n".join("ERROR: " + e for e in errs) or "decision references ok")
        if open_q:
            print("open questions without an answer: " + ", ".join(open_q))
        sys.exit(1 if errs else 0)
    if a.render:
        save_decisions(name, ds)
    sel = [d for d in ds if not a.status or d["status"] == a.status]
    if a.json:
        print(json.dumps(sel, indent=2))
        return
    for d in sel:
        print(f"{d['id']:<6} {d['status']:<10} {d['area']:<8} {d['text'][:100]}")
    if not sel:
        print("no decisions" + (f" with status {a.status}" if a.status else ""))


def cmd_gate_sheet(a) -> None:
    """One-page design-gate sheet: proposed defaults and open questions grouped by risk area."""
    name = resolve_spec(a.spec)
    ds = [d for d in load_decisions(name) if d["status"] == "proposed"]
    if not ds:
        print("Nothing to decide: no proposed decisions.")
        return
    pd = sum(1 for d in ds if d["kind"] != "open_question")
    oq = len(ds) - pd
    print(f"# Design gate: {name}\n\n{pd} defaults (pre-approved below) and {oq} open questions.\n")
    inherited = [d for d in parent_decisions(name) if d["status"] == "approved"]
    if inherited:
        print(f"Inherited from {get_path(load_state(name), 'parent_spec')}: {len(inherited)} approved decisions "
              f"({', '.join(d['id'] for d in inherited)}); change them in the parent.\n")
    for area in DECISION_AREAS:
        sel = [d for d in ds if d.get("area", "other") == area]
        if not sel:
            continue
        print(f"## {area}{'  (high risk: read these)' if area in ('money', 'security') else ''}\n")
        for d in sel:
            box = "[?]" if d["kind"] == "open_question" else "[x]"
            print(f"- {box} **{d['id']}** {d['text']}")
            if d.get("recommended"):
                print(f"  - recommended: {d['recommended']}")
            if d.get("consequence"):
                print(f"  - if rejected: {d['consequence']}")
        print()
    print("Reply \"approve all\" or \"approve all except PD-n, ...\"; open questions [?] are asked next.")


# ---------------------------------------------------------------- stories, risk, sections

STORY_HEAD_RE = re.compile(r"^###\s+(US-\d+)\s*:?\s*(.*)$")
RISK_LINE_RE = re.compile(r"^\*\*Risk\*\*\s*:\s*(high|normal|low)\b", re.I)
RISK_ORDER = {"low": 0, "normal": 1, "high": 2}


def parse_stories(name: str) -> dict[str, dict]:
    """{US-n: {title, risk, text}} from requirements.md. Untagged stories are 'normal'."""
    p = spec_dir(name) / "requirements.md"
    if not p.exists():
        return {}
    stories: dict[str, dict] = {}
    cur = None
    for line in p.read_text().splitlines():
        m = STORY_HEAD_RE.match(line)
        if m:
            cur = stories[m.group(1)] = {"title": m.group(2).strip(), "risk": "normal", "lines": [line]}
            continue
        if cur is None:
            continue
        if line.startswith("## ") or (line.startswith("### ") and not STORY_HEAD_RE.match(line)):
            cur = None
            continue
        cur["lines"].append(line)
        r = RISK_LINE_RE.match(line.strip())
        if r:
            cur["risk"] = r.group(1).lower()
    for s in stories.values():
        s["text"] = "\n".join(s.pop("lines")).strip()
    return stories


def task_stories(t: dict) -> list[str]:
    return re.findall(r"\bUS-\d+\b", t["fields"].get("covers", ""))


def task_risk(t: dict, stories: dict[str, dict], quick: bool) -> str:
    if quick:
        return "low"  # ponytail: quick_mode is kept only as "every story is low risk"
    tiers = [stories[s]["risk"] for s in task_stories(t) if s in stories]
    return max(tiers, key=RISK_ORDER.get) if tiers else "normal"


def cmd_risk(a) -> None:
    """Risk tier per story and per task; --record logs the tiers as one planner default for the gate."""
    name = resolve_spec(a.spec)
    stories = parse_stories(name)
    if not stories:
        die("requirements.md has no '### US-n' stories")
    summary = ", ".join(f"{sid} {s['risk']}" for sid, s in stories.items())
    for sid, s in stories.items():
        print(f"{sid:<6} {s['risk']:<7} {s['title'][:80]}")
    state = load_state(name)
    tasks = state.get("tasks") or {}
    if tasks:
        by = {r: [tid for tid, t in tasks.items() if t.get("risk") == r] for r in ("high", "normal", "low")}
        print("\ntasks: " + "; ".join(f"{r}: {', '.join(ids) or '-'}" for r, ids in by.items()))
    if a.record:
        ds = load_decisions(name)
        text = f"Review depth by story risk: {summary}"
        cur = [d for d in ds if d["text"].startswith("Review depth by story risk:") and d["status"] not in DECISION_INACTIVE]
        if cur and cur[-1]["text"] == text:
            print(f"\nrisk tiers already recorded as {cur[-1]['id']}")
            return
        d = new_decision(ds, "planner_default", {
            "text": text, "area": "security", "recommended": "as listed",
            "consequence": "high: full threat model and Opus review; normal: threat model, light review; low: gates and wiring only",
            "supersedes": cur[-1]["id"] if cur else None}, "planner", "risk detection")
        if cur:
            cur[-1]["status"], cur[-1]["superseded_by"] = "superseded", d["id"]
        save_decisions(name, ds)
        print(f"\nrecorded as {d['id']}" + (f" (supersedes {cur[-1]['id']})" if cur else ""))


SECTION_SPLIT = {"requirements.md": re.compile(r"^###\s+(US-\d+)"), "design.md": re.compile(r"^##\s+(.+?)\s*$"),
                 "tasks.md": re.compile(r"^###\s+(T-[A-Za-z0-9]+)")}


def spec_sections(name: str) -> dict[str, str]:
    """{section id: sha256} per story, design `##` section and task. Text before the first id is '<file>:head'."""
    out: dict[str, str] = {}
    for fname, rx in SECTION_SPLIT.items():
        p = spec_dir(name) / fname
        if not p.exists():
            continue
        cur, buf = f"{fname}:head", []
        for line in p.read_text().splitlines():
            m = rx.match(line)
            if m:
                out[cur] = hashlib.sha256("\n".join(buf).encode()).hexdigest()
                cur = m.group(1) if fname != "design.md" else f"design:{m.group(1)}"
                buf = []
            buf.append(line)
        out[cur] = hashlib.sha256("\n".join(buf).encode()).hexdigest()
    return out


def affected_sections(name: str, changed: list[str]) -> list[str]:
    """Sections that refer to changed ones: design sections and tasks citing a changed story, tasks citing
    a changed design section's stories, and every task in a changed story's Covers."""
    stories = {c for c in changed if c.startswith("US-")}
    d = spec_dir(name) / "design.md"
    out: set[str] = set()
    if d.exists():
        cur = None
        for line in d.read_text().splitlines():
            m = SECTION_SPLIT["design.md"].match(line)
            if m:
                cur = f"design:{m.group(1)}"
            elif cur and cur in changed:
                stories |= set(re.findall(r"\bUS-\d+\b", line))
        cur = None
        for line in d.read_text().splitlines():
            m = SECTION_SPLIT["design.md"].match(line)
            if m:
                cur = f"design:{m.group(1)}"
            elif cur and set(re.findall(r"\bUS-\d+\b", line)) & stories:
                out.add(cur)
    if (spec_dir(name) / "tasks.md").exists():
        for tid, t in parse_tasks_md(name).items():
            if set(task_stories(t)) & stories:
                out.add(tid)
    return sorted(out - set(changed), key=str)


# ---------------------------------------------------------------- schema first

SCHEMA_FILE_RE = re.compile(
    r"(^|/)(migrations?|alembic|drizzle|prisma|db/schema|schema)(/|$)|(^|/)schema\.[a-z]+$|\.prisma$|\.sql$"
    r"|(^|/)(contracts?|shared/types)(/|\.)|(^|/)models\.py$")


def schema_order_errors(tasks: dict[str, dict], waves: dict[str, int], extra: list[str] | None = None) -> list[str]:
    """Schema, migration and shared-contract tasks must come first: they may only depend on other such
    tasks, and no earlier-wave task may build on the same story before them. `extra` adds project regexes
    (state parallel.schema_patterns)."""
    rxs = [SCHEMA_FILE_RE] + [re.compile(x) for x in extra or []]

    def schema_file(f: str) -> bool:
        return any(rx.search(f) for rx in rxs)

    is_schema = {tid: any(schema_file(f) for f in task_files(t)) for tid, t in tasks.items()}
    errs = []
    for tid, t in tasks.items():
        if not is_schema[tid] or waves[tid] == 0:
            continue
        files = [f for f in task_files(t) if schema_file(f)]
        blockers = [d for d in task_deps(t) if not is_schema.get(d)]
        early = [o for o, ot in tasks.items() if waves[o] < waves[tid] and not is_schema[o]
                 and set(task_stories(ot)) & set(task_stories(t))]
        if not blockers and not early:
            continue
        fix = []
        if blockers:
            fix.append(f"remove its dependency on {', '.join(blockers)}")
        if early:
            fix.append(f"make {', '.join(early)} depend on {tid} instead")
        errs.append(f"{tid} changes schema/contract file(s) {', '.join(files)} but runs in wave {waves[tid]}, after "
                    f"{', '.join(sorted(set(blockers) | set(early), key=tid_key))}. Schema tasks must run first: "
                    + " and ".join(fix) + ".")
    return errs


# ---------------------------------------------------------------- test-lint

CLIENT_MARK_RE = re.compile(r"""^\s*['"]use client['"]""", re.M)
SERVER_ONLY_MODULES = re.compile(r"^(node:)?(fs|fs/promises|child_process|net|tls|pg|postgres|mysql2?|better-sqlite3|sqlite3|"
                                 r"mongodb|mongoose|ioredis|redis|@prisma/client|drizzle-orm/(node-postgres|postgres-js|mysql2|better-sqlite3)|"
                                 r"server-only|@neondatabase/serverless)$")
IMPORT_RE = re.compile(r"""(?:import\s[^'"]*?from\s*|import\s*\(\s*|require\s*\(\s*|export\s[^'"]*?from\s*|import\s+)['"]([^'"]+)['"]""")
TYPE_IMPORT_RE = re.compile(r"(import|export)\s+type\b(?!\s*(,|from\b))")
USE_SERVER_RE = re.compile(r"""(\s|//[^\n]*\n|/\*.*?\*/)*['"]use server['"]""", re.S)
LINT_RULES = [
    ("hardcoded-db-url", re.compile(r"\b(postgres(ql)?|mysql|mongodb(\+srv)?|redis)://[^\s'\"`]+"),
     "hard-coded database URL; read process.env.DATABASE_URL (CI sets its own)"),
    ("hardcoded-db-port", re.compile(r"\b(localhost|127\.0\.0\.1):(543\d|3306|3307|27017|6379)\b"),
     "hard-coded database host:port; CI maps services to different ports, read DATABASE_URL"),
    ("hardcoded-seeded-id", re.compile(r"""['"][0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}['"]""", re.I),
     "literal UUID in a test; seeded ids differ in CI, create the row in the test and use its id"),
    ("partial-fake-clock", re.compile(r"useFakeTimers\s*\(\s*\{[^)]*toFake", re.S),
     "partly fake clock (toFake); fake all timers or none"),
]
DB_MODULE_RE = re.compile(r"^(pg|postgres|mysql2?|better-sqlite3|sqlite3|mongodb|mongoose|knex|kysely|typeorm|sequelize|drizzle-orm|@prisma/client|"
                          r"@neondatabase/serverless|@vercel/postgres|@supabase/supabase-js)(/|$)"
                          r"|(^|/)(db|database|prisma|drizzle|knex)(/|\.|$)")  # a driver/ORM, or the project's own db module
PY_DB_IMPORT_RE = re.compile(r"^\s*(?:from|import)\s+(?:[\w.]*\.)?(psycopg2?|asyncpg|sqlalchemy|sqlite3|pymysql|MySQLdb|pymongo|peewee|db|database)\b"
                             r"|^\s*from\s+django\.db\b", re.M)
# ponytail: a token regex, not a parser; a quote inside a regex literal can hide code up to the end of that line
STRING = {"js": r"""'(?:\\.|[^'\\\n])*'|"(?:\\.|[^"\\\n])*"|`(?:\\.|[^`\\])*`""",
          "py": r"""\"{3}.*?\"{3}|'{3}.*?'{3}|'(?:\\.|[^'\\\n])*'|"(?:\\.|[^"\\\n])*\""""}
COMMENT = {"js": r"//[^\n]*|/\*.*?\*/", "py": r"#[^\n]*"}
DB_READ_RE = re.compile(r"\b(findFirst|findUnique|findMany|selectFrom)\b|\.select\(|\.selectDistinct\(|\.query\.\w+\.find")
# raw SQL counts only where it is handed to the database: sql`...`, $queryRaw`...`, .query("..."), .execute("""...""")
RAW_SQL_RE = re.compile(r"(?:\bsql\b|\$queryRaw(?:Unsafe)?|\.(?:query|execute|raw|unsafe|prepare|fetch|fetchrow|fetchval|scalars?))"
                        r"\s*(?:<[^`(]*>)?\s*\(?\s*(?:(?:sql|text)\s*\(?\s*)?[rf]?[\"'`]+\s*(?:select|with)\s", re.I)
DB_WRITE_RE = re.compile(r"\b(insert|create|createMany|upsert|seed|INSERT\s|factory|fixture)", re.I)

TEST_HELPER_RE = re.compile(r"(^|/)(e2e|cypress|playwright|test-?utils?|testing)/|(^|/|[.-])(factor(y|ies)|fixtures?|seeds?)([./-]|$)", re.I)


def resolve_import(src: Path, spec: str) -> Path | None:
    if spec.startswith("."):
        base = (src.parent / spec)
    elif spec.startswith("@/") or spec.startswith("~/"):
        base = (Path("src") if Path("src").is_dir() else Path(".")) / spec[2:]
    else:
        return None
    for cand in (base, *[base.with_name(base.name + e) for e in (".ts", ".tsx", ".js", ".jsx", ".mjs")],
                 *[base / f"index{e}" for e in (".ts", ".tsx", ".js", ".jsx")]):
        if cand.is_file():
            return cand
    return None


def server_import_chain(start: Path, depth: int = 6) -> list[str] | None:
    """Import chain from a client file to a server-only module, following relative and @/ imports."""
    seen, frontier = {start.resolve()}, [(start, [str(start)])]
    for _ in range(depth):
        nxt = []
        for f, chain in frontier:
            try:
                text = f.read_text(errors="ignore")
            except OSError:
                continue
            for m in IMPORT_RE.finditer(text):
                spec = m.group(1)
                if TYPE_IMPORT_RE.match(m.group(0)):
                    continue  # erased at compile time
                if SERVER_ONLY_MODULES.match(spec):
                    return chain + [spec]
                r = resolve_import(f, spec)
                if r and r.resolve() not in seen:
                    seen.add(r.resolve())
                    if USE_SERVER_RE.match(r.read_text(errors="ignore")):
                        continue  # server actions: the client gets a stub, not the module
                    nxt.append((r, chain + [str(r)]))
        frontier = nxt
    return None


def reads_database(p: Path, text: str) -> bool:
    """The file imports a database client and reads through it, in code (not in labels, comments or test names)."""
    kind = "py" if p.suffix == ".py" else "js"
    tokens = re.compile(f"(?P<c>{COMMENT[kind]})|(?P<s>{STRING[kind]})", re.S)
    live = tokens.sub(lambda m: " " if m.group("c") else m.group(0), text)  # comments removed
    code = tokens.sub(lambda m: " " if m.group("c") else '""', text)          # and string contents too
    if kind == "py":
        imports = bool(PY_DB_IMPORT_RE.search(live))
    else:
        specs = [m.group(1) for m in IMPORT_RE.finditer(live) if not TYPE_IMPORT_RE.match(m.group(0))]
        imports = any(DB_MODULE_RE.search(s) for s in specs)
    return imports and bool(DB_READ_RE.search(code) or RAW_SQL_RE.search(live))


def helper_writes(p: Path, text: str) -> bool:
    """A test helper this file imports directly creates rows. Production code does not count: that it can
    write says nothing about the rows the test reads."""
    # ponytail: one level, and any write in the helper file counts, also one this test does not call
    for spec in IMPORT_RE.findall(text):
        h = resolve_import(p, spec)
        rel = os.path.relpath(h) if h else ""
        if rel and (is_test_path(Path(rel)) or TEST_HELPER_RE.search(rel)) and DB_WRITE_RE.search(h.read_text(errors="ignore")):
            return True
    return False


def lint_files(files: list[str]) -> list[str]:
    out = []
    for f in files:
        p = Path(f)
        if not p.is_file() or p.suffix not in SOURCE_EXT:
            continue
        text = p.read_text(errors="ignore")
        if is_test_path(p):
            for i, line in enumerate(text.splitlines(), 1):
                for rule, rx, msg in LINT_RULES[:3]:
                    if rx.search(line) and "DATABASE_URL" not in line:
                        out.append(f"{f}:{i}: {rule}: {msg}")
            if LINT_RULES[3][1].search(text):
                out.append(f"{f}: {LINT_RULES[3][0]}: {LINT_RULES[3][2]}")
            if re.search(r"useFakeTimers", text) and re.search(r"new Promise\([^)]*setTimeout", text):
                out.append(f"{f}: real-wait-under-fake-timers: awaits a real setTimeout while timers are faked")
            if reads_database(p, text) and not DB_WRITE_RE.search(text) and not helper_writes(p, text):
                out.append(f"{f}: depends-on-existing-rows: reads the database but never creates its own rows")
        elif CLIENT_MARK_RE.search(text):
            chain = server_import_chain(p)
            if chain:
                out.append(f"{f}: server-import-in-client: {' -> '.join(chain)}")
    return out


def cmd_test_lint(a) -> None:
    """Catch the CI-only failure classes locally (DB ports/URLs, seeded ids, existing rows, clocks, server imports)."""
    name = resolve_spec(a.spec)
    files = a.files
    if not files:
        base = get_path(load_state(name), "execution.pre_wave_sha") or get_path(load_state(name), "reproducibility.git_sha_start")
        files = sorted(set((git("diff", "--name-only", base) if base else "").splitlines()) | set(dirty_files()))
    found = lint_files(files)
    if found:
        print("TEST-LINT FAIL\n" + "\n".join("  " + x for x in found))
        sys.exit(1)
    print(f"test-lint ok ({len(files)} files)")


# ---------------------------------------------------------------- ci-local

def parse_yaml(text: str):
    """Minimal YAML for CI workflows: block maps/lists, scalars, | and > blocks, [a, b] flow lists, comments.
    ponytail: not a YAML implementation; anchors, multi-docs and flow maps are unsupported."""
    lines = []
    for raw in text.splitlines():
        if raw.strip().startswith("#") or not raw.strip():
            lines.append((None, raw))
            continue
        lines.append((len(raw) - len(raw.lstrip(" ")), raw))

    def scalar(v: str):
        v = v.strip()
        q = re.match(r"""^(['"])(.*?)\1\s*(#.*)?$""", v)
        if q:
            return q.group(2)
        v = re.sub(r"\s+#.*$", "", v).strip()
        if v.startswith("[") and v.endswith("]"):
            return [scalar(x) for x in v[1:-1].split(",") if x.strip()]
        return v

    pos = 0

    def block_text(indent: int, fold: bool) -> str:
        nonlocal pos
        body, ind = [], None
        while pos < len(lines):
            n, raw = lines[pos]
            if n is not None and n <= indent:
                break
            if n is not None and ind is None:
                ind = n
            body.append(raw[ind:] if ind is not None and len(raw) >= ind else "")
            pos += 1
        while body and not body[-1].strip():
            body.pop()
        return (" ".join(b for b in body) if fold else "\n".join(body)) + "\n"

    def parse(indent: int):
        nonlocal pos
        while pos < len(lines) and lines[pos][0] is None:
            pos += 1
        if pos >= len(lines):
            return None
        n, raw = lines[pos]
        if raw.lstrip().startswith("- ") or raw.strip() == "-":
            out = []
            while pos < len(lines):
                n, raw = lines[pos]
                if n is None:
                    pos += 1
                    continue
                if n < indent or not (raw.lstrip().startswith("- ") or raw.strip() == "-") or n != indent:
                    break
                item = raw.lstrip()[2:] if raw.strip() != "-" else ""
                if not item.strip():
                    pos += 1
                    out.append(parse(n + 1))
                elif re.match(r"^[\w.-]+\s*:(\s|$)", item):
                    # "- key: v" starts a map whose keys sit at n + 2
                    lines[pos] = (n + 2, " " * (n + 2) + item)
                    out.append(parse(n + 2))
                else:
                    pos += 1
                    out.append(scalar(item))
            return out
        out = {}
        while pos < len(lines):
            n, raw = lines[pos]
            if n is None:
                pos += 1
                continue
            if n < indent or n != indent:
                break
            m = re.match(r"^\s*([^:#]+?|\"[^\"]+\"|'[^']+')\s*:(?:\s+(.*))?$", raw)
            if not m:
                break
            key, val = scalar(m.group(1)), (m.group(2) or "").strip()
            pos += 1
            if val in ("|", "|-", "|+", ">", ">-", ">+"):
                out[key] = block_text(n, val.startswith(">"))
            elif val and not val.startswith("#"):
                out[key] = scalar(val)
            else:
                while pos < len(lines) and lines[pos][0] is None:
                    pos += 1
                out[key] = parse(lines[pos][0]) if pos < len(lines) and lines[pos][0] > n else None
        return out

    return parse(0)


EXPR_RE = re.compile(r"\$\{\{\s*([^}]+?)\s*\}\}")


def ci_expand(text: str, env: dict, matrix: dict) -> tuple[str, list[str]]:
    """Substitute ${{ env.X }} and ${{ matrix.X }}; anything else (secrets, github, steps) is left and reported."""
    left = []

    def sub(m):
        expr = m.group(1)
        if expr.startswith("env.") and expr[4:] in env:
            return env[expr[4:]]
        if expr.startswith("matrix.") and expr[7:] in matrix:
            return str(matrix[expr[7:]])
        left.append(expr)
        return m.group(0)

    return EXPR_RE.sub(sub, text), left


def ci_env(*layers, matrix: dict | None = None) -> tuple[dict, list[str]]:
    env, unresolved = {}, []
    for layer in layers:
        for k, v in (layer or {}).items():
            v, left = ci_expand(str(v), env, matrix or {})
            unresolved += [f"{k}: ${{{{ {x} }}}}" for x in left]
            env[str(k)] = v
    return env, unresolved


def ci_matrix(job: dict) -> dict:
    """First combination of strategy.matrix (lists take their first value; include/exclude ignored)."""
    # ponytail: one combination only; loop over the product if a project needs every cell locally
    m = (job.get("strategy") or {}).get("matrix") or {}
    if not isinstance(m, dict):
        return {}
    return {k: (v[0] if isinstance(v, list) and v else v) for k, v in m.items() if k not in ("include", "exclude")}


def cmd_ci_local(a) -> None:
    """Run the project's GitHub Actions run-steps locally with the CI environment."""
    name = resolve_spec(a.spec)
    wfs = sorted(Path(".github/workflows").glob("*.y*ml")) if not a.workflow else [Path(a.workflow)]
    if not wfs:
        other = [f for f in (".gitlab-ci.yml", ".circleci/config.yml", "Jenkinsfile", "azure-pipelines.yml",
                             "bitbucket-pipelines.yml", ".travis.yml") if Path(f).exists()]
        print(f"unsupported CI: {', '.join(other)} (ci-local reads .github/workflows/*.yml only); run its steps by hand"
              if other else "no CI configuration found (.github/workflows/*.yml); nothing to run")
        sys.exit(2)
    evid = spec_dir(name) / "evidence" / "tests"
    evid.mkdir(parents=True, exist_ok=True)
    port_map = dict(pm.split(":", 1) for pm in a.port_map or [])
    shim_path = ""
    if not shutil.which("python"):
        # actions/setup-python puts `python` on PATH; locally there may be only python3
        shim = Path(tempfile.mkdtemp(prefix="ci-local-"))
        (shim / "python").symlink_to(sys.executable)
        shim_path = str(shim)
        print(f"note: no `python` on PATH; using {sys.executable} for it")
    failed, ran = [], 0
    for wf in wfs:
        doc = parse_yaml(wf.read_text()) or {}
        for job_id, job in (doc.get("jobs") or {}).items():
            if a.job and job_id not in a.job or not isinstance(job, dict):
                continue
            matrix = ci_matrix(job)
            if matrix:
                print(f"[{job_id}] matrix: {', '.join(f'{k}={v}' for k, v in matrix.items())} (first combination)")
            env, unresolved = ci_env(doc.get("env"), job.get("env"), matrix=matrix)
            for sname, svc in (job.get("services") or {}).items():
                for pm in (svc or {}).get("ports") or []:
                    host = str(pm).split(":")[0]
                    local = port_map.get(host, host)
                    with socket.socket() as s:
                        s.settimeout(0.5)
                        up = s.connect_ex(("127.0.0.1", int(local))) == 0
                    print(f"[{job_id}] service {sname}: CI port {host} -> localhost:{local} {'up' if up else 'NOT REACHABLE'}")
                    if not up:
                        failed.append(f"{wf.name}:{job_id}: service {sname} not reachable on localhost:{local} "
                                      f"(start it, or --port-map {host}:<local port>)")
            for k, v in list(env.items()):
                for host, local in port_map.items():
                    env[k] = re.sub(rf"(localhost|127\.0\.0\.1):{host}\b", rf"\1:{local}", env[k])
            log = [f"# {wf.name} / {job_id}"]
            for i, step in enumerate(job.get("steps") or [], 1):
                if not isinstance(step, dict):
                    continue
                label = step.get("name") or (step.get("run") or step.get("uses") or "").splitlines()[0][:60]
                if "run" not in step:
                    print(f"[{job_id}] skip {i}: uses {step.get('uses')}")
                    continue
                senv, un = ci_env(env, step.get("env"), matrix=matrix)
                unresolved += un
                cmd, left = ci_expand(str(step["run"]), senv, matrix)
                if a.skip and (re.search(a.skip, cmd) or re.search(a.skip, str(step.get("name", "")))):
                    print(f"[{job_id}] skip {i}: {label} (--skip)")
                    continue
                if left:
                    print(f"[{job_id}] skip {i}: {label} (needs {', '.join(sorted(set(left)))})")
                    continue
                if a.dry_run:
                    print(f"[{job_id}] would run {i}: {label}")
                    continue
                print(f"[{job_id}] run {i}: {label}")
                ran += 1
                r = subprocess.run(["bash", "-eo", "pipefail", "-c", cmd], capture_output=True, text=True,
                                   env={**os.environ, "CI": "true", "GITHUB_ACTIONS": "true", **senv,
                                        "PATH": (shim_path + os.pathsep if shim_path else "") + os.environ.get("PATH", "")},
                                   cwd=step.get("working-directory") or (job.get("defaults") or {}).get("run", {}).get("working-directory") or None,
                                   timeout=a.timeout)
                log.append(f"$ {cmd}\nexit={r.returncode}\n{(r.stdout + r.stderr)[-20000:]}")
                if r.returncode != 0:
                    failed.append(f"{wf.name}:{job_id}: step {i} '{label}' exit {r.returncode}\n{(r.stdout + r.stderr)[-1500:]}")
                    break  # later steps of the job depend on this one
            if unresolved:
                print(f"[{job_id}] unresolved (secrets/matrix are not simulated): {'; '.join(sorted(set(unresolved)))}")
            if not a.dry_run:
                (evid / f"ci-local-{wf.stem}-{job_id}.txt").write_text("\n\n".join(log) + "\n")
    state = load_state(name)
    append_log(state, "ci_local_failed" if failed else "ci_local_passed", details=f"{ran} steps; " + "; ".join(f.splitlines()[0] for f in failed))
    save_state(name, state)
    if failed:
        print("\nCI-LOCAL FAIL\n" + "\n\n".join(failed))
        sys.exit(1)
    print(f"\nci-local ok ({ran} steps run)")


# ---------------------------------------------------------------- traceability

def cmd_trace(a) -> None:
    """Requirement -> task -> test -> doc matrix from tasks.md, state.json and the docs folders."""
    name = resolve_spec(a.spec)
    state = load_state(name)
    stories = parse_stories(name)
    md_tasks = parse_tasks_md(name) if (spec_dir(name) / "tasks.md").exists() else {}
    st_tasks = state.get("tasks") or {}
    docs = [p for root in (Path("docs"), spec_dir(name) / "docs") if root.is_dir() for p in root.rglob("*.md")]
    doc_text = {p: p.read_text(errors="ignore") for p in docs}
    rows, gaps = [], []
    for sid, s in stories.items():
        tids = [tid for tid, t in md_tasks.items() if sid in task_stories(t)]
        done = [tid for tid in tids if st_tasks.get(tid, {}).get("status") == "completed"
                and st_tasks[tid].get("wired") in ("yes", "n/a")]
        tests = sorted({f for tid in tids for f in st_tasks.get(tid, {}).get("files", []) if is_test_path(Path(f))})
        names = {n for tid in tids for f in st_tasks.get(tid, {}).get("files", []) if not is_test_path(Path(f))
                 for n in extract_exports(Path(f))}
        hit = sorted(str(p) for p, txt in doc_text.items() if sid in txt or (s["title"] and s["title"] in txt)
                     or any(re.search(rf"\b{re.escape(n)}\b", txt) for n in names if len(n) > 3))
        rows.append(f"| {sid} | {s['risk']} | {', '.join(f'{t}{chr(10003) if t in done else chr(8230)}' for t in tids) or '-'} "
                    f"| {', '.join(tests) or '-'} | {', '.join(hit) or '-'} |")
        if not tids:
            gaps.append(f"{sid}: no task covers it")
        elif len(done) < len(tids):
            gaps.append(f"{sid}: tasks not done and wired: {', '.join(t for t in tids if t not in done)}")
        if tids and not tests:
            gaps.append(f"{sid}: no test file in its tasks")
        if tids and not hit and s["risk"] != "low":
            gaps.append(f"{sid}: not mentioned in any docs/*.md")
    out = [f"# Traceability: {name}", "", f"_Generated by spec-state trace at {now()}._", "",
           "| Story | Risk | Tasks (✓ done+wired) | Tests | Docs |", "|---|---|---|---|---|", *rows, ""]
    out += ["## Gaps", ""] + [f"- {g}" for g in gaps] if gaps else ["No gaps."]
    text = "\n".join(out) + "\n"
    if a.write:
        (spec_dir(name) / "traceability.md").write_text(text)
    print(text)
    if gaps and a.strict:
        sys.exit(1)


def spec_row(name: str) -> dict:
    d = spec_dir(name)
    st = json.loads((d / "state.json").read_text()) if (d / "state.json").exists() else {}
    tasks = st.get("tasks") or {}
    done = sum(1 for t in tasks.values() if t.get("status") == "completed")
    sec = get_path(st, "security.posture_score")
    return {
        "spec": name,
        "phase": st.get("phase") or ("quick" if st.get("quick_mode") else "spec"),
        "req": (d / "requirements.md").exists() and "### US-" in (d / "requirements.md").read_text(),
        "design": (d / "design.md").exists() and re.search(r"^## (Components|Architecture)", (d / "design.md").read_text(), re.M) is not None,
        "tasks": bool(tasks),
        "valid": get_path(st, "validation.status") == "pass",
        "sec": sec,
        "exec": f"{done}/{len(tasks)}" if tasks else "—",
        "accepted": get_path(st, "acceptance.status") == "accepted",
        "docs": any((d / "docs").glob("*")) if (d / "docs").exists() else False,
        "released": (d / "release.md").exists() and (d / "release.md").read_text().strip() != "",
        "retro": (d / "retro.md").exists(),
    }


def cmd_dashboard(a) -> None:
    specs = list_specs()
    if not specs:
        print("No specs found in .claude/specs/. Run /spec <name> to create one.")
        return
    rows = [spec_row(s) for s in specs]
    rows.sort(key=lambda r: (-PHASE_ORDER.get(r["phase"], 0), r["spec"]))
    y, n = "✅", "❌"
    print("| Spec | Phase | Req | Design | Tasks | Valid | Sec | Exec | Accepted | Docs | Rel | Retro |")
    print("|------|-------|-----|--------|-------|-------|-----|------|----------|------|-----|-------|")
    for r in rows:
        sec = f"{y} {r['sec']}" if r["sec"] is not None else n
        print(f"| {r['spec']} | {r['phase']} | {y if r['req'] else n} | {y if r['design'] else n} | {y if r['tasks'] else n} | "
              f"{y if r['valid'] else n} | {sec} | {r['exec']} | {y if r['accepted'] else n} | {y if r['docs'] else n} | "
              f"{y if r['released'] else n} | {y if r['retro'] else n} |")
    print(f"\n{len(rows)} specs")


def cmd_status(a) -> None:
    name = resolve_spec(a.spec)
    state = load_state(name)
    tasks = state.get("tasks") or {}
    total = len(tasks)
    done = [tid for tid, t in tasks.items() if t.get("status") == "completed"]
    pct = int(100 * len(done) / total) if total else 0
    bar = "#" * (pct // 5) + "-" * (20 - pct // 5)
    print(f"== Spec Status: {name} ==\n")
    print(f"Phase: {state.get('phase') or 'spec'}   Progress: [{bar}] {len(done)}/{total} ({pct}%)\n")
    wired = sum(1 for t in tasks.values() if t.get("status") == "completed" and t.get("wired") in {"yes", "n/a"})
    print(f"Wired: {wired} of {len(done)} completed tasks   Current wave: {current_wave_index(state)}")
    waves = state.get("waves") or []
    for w in waves:
        ids = w.get("tasks", [])
        c = sum(1 for tid in ids if tasks.get(tid, {}).get("status") == "completed")
        print(f"  Wave {w['wave']}: {c}/{len(ids)}  {' '.join(ids)}")
    ex = state.get("execution", {})
    print(f"\nExecution tokens: {ex.get('exec_tokens', ex.get('total_tokens', 0))} / cap {ex.get('budget_cap') or 'none'}"
          f"   all phases: {ex.get('total_tokens', 0)}" + (f" (${ex['total_cost_usd']:.2f})" if ex.get("total_cost_usd") else "")
          + f"   Iterations: {ex.get('iteration', 0)}")
    gates = gates_from_init(name)
    print("Gates: " + (", ".join(f"{n} ({c})" for n, c in gates) if gates else "not configured (edit init.sh)"))
    sec = state.get("security") or {}
    print(f"Security: posture={sec.get('posture_score', 'not audited')} threat_model={sec.get('threat_model_status', 'pending')} "
          f"findings={sec.get('findings', {})}")
    stuck = [f"{tid} ({t.get('failures')} failures)" for tid, t in tasks.items() if t.get('failures', 0) >= 2]
    if stuck:
        print("Attention: " + ", ".join(stuck))
    val = state.get("validation") or {}
    print(f"Validation: {val.get('status', 'never run')}   Acceptance: {get_path(state, 'acceptance.status') or 'none'}")


def cmd_list(a) -> None:
    for s in list_specs():
        print(s)


# ---------------------------------------------------------------- main

def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="spec-state", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add(cmd_name, fn, spec=True, help=""):
        p = sub.add_parser(cmd_name, help=help)
        if spec:
            p.add_argument("spec", nargs="?", help="spec name (auto-detected if only one)")
        p.set_defaults(fn=fn)
        return p

    p = add("init", cmd_init, spec=False, help="create spec dir from templates"); p.add_argument("spec"); p.add_argument("--quick", action="store_true"); p.add_argument("--force", action="store_true"); p.add_argument("--parent", help="sub-spec of this spec: inherits its decision log")
    p = add("get", cmd_get, help="read a dotted path from state.json"); p.add_argument("path")
    p = add("set", cmd_set, help="write a dotted path in state.json (value parsed as JSON, else string)"); p.add_argument("path"); p.add_argument("value")
    p = add("log", cmd_log, help="append an audit_log entry"); p.add_argument("event"); p.add_argument("--task"); p.add_argument("--wave", type=int); p.add_argument("--details")
    p = add("progress", cmd_progress, help="print + append a progress.log line"); p.add_argument("event"); p.add_argument("details", nargs="?", default="")
    p = add("phase", cmd_phase, help="set lifecycle phase"); p.add_argument("new")
    p = add("phase-gate", cmd_phase_gate, help="exit 1 unless phase >= required"); p.add_argument("required", choices=PHASES)
    p = add("integrity", cmd_integrity, help="check (or --update) SHA256 of spec files and of each story/design section/task"); p.add_argument("--update", action="store_true"); p.add_argument("--sections", action="store_true", help="JSON: changed sections and the sections that refer to them")
    add("drift", cmd_drift, help="exit 1 if referenced codebase files changed since git_sha_start")
    add("sync-tasks", cmd_sync_tasks, help="parse tasks.md -> state.json tasks/waves (Kahn)")
    add("validate", cmd_validate, help="structural checks between tasks.md and state.json")
    add("deps", cmd_deps, help="cross-spec dependency gate (## Depends On)")
    p = add("batch", cmd_batch, help="pending tasks of current wave as parallel groups (JSON)"); p.add_argument("--no-parallel", action="store_true")
    p = add("set-task", cmd_set_task, help="update task status/wired/failures"); p.add_argument("task"); p.add_argument("--status"); p.add_argument("--wired", choices=["yes", "pending", "n/a"]); p.add_argument("--fail", action="store_true"); p.add_argument("--tokens", type=int)
    p = add("check-files", cmd_check_files, help="verify declared files exist; warn on oversized"); p.add_argument("task"); p.add_argument("--max-lines", type=int, default=500)
    p = add("verify-wired", cmd_verify_wired, help="grep for usages of task exports; --apply updates wired"); p.add_argument("task", nargs="*"); p.add_argument("--apply", action="store_true", help="update wired and store results in tasks.<id>.wiring"); p.add_argument("--all", action="store_true", help="all completed tasks, not just the current wave")
    add("manifest", cmd_manifest, help="import manifest of exports from completed tasks")
    add("summary", cmd_summary, help="compact state summary for agent prompts")
    add("complete", cmd_complete, help="exit 0 if all tasks completed and wired")
    add("gates", cmd_gates, help="list gates from init.sh")
    p = add("detect-gates", cmd_detect_gates, help="auto-detect gates and write to init.sh"); p.add_argument("--force", action="store_true")
    p = add("run-gates", cmd_run_gates, help="run gates in diff mode, persist evidence"); p.add_argument("--wave", type=int); p.add_argument("--baseline", action="store_true"); p.add_argument("--no-cache", action="store_true", help="run gates again although they passed on these files"); p.add_argument("--only", nargs="*"); p.add_argument("--defer", action="store_true", help="leave last_gates and unrelated tests to the last wave"); p.add_argument("--integration", action="store_true"); p.add_argument("--changed", nargs="*"); p.add_argument("--timeout", type=int, default=900)
    p = add("hook", cmd_hook, help="run hook_on_<event> from init.sh (30s timeout)"); p.add_argument("event", choices=["wave_start", "task_complete", "spec_complete"]); p.add_argument("args", nargs="*")
    p = add("tokens-add", cmd_tokens_add, help="add tokens to execution.total_tokens"); p.add_argument("n", type=int); p.add_argument("--iteration", action="store_true"); p.add_argument("--phase", help="record a dispatch: plan|threat-model|tasks|validate|execute|review|docs|..."); p.add_argument("--agent"); p.add_argument("--model"); p.add_argument("--wave", type=int); p.add_argument("--seconds", type=float); p.add_argument("--cache-read", type=int, help="cache-read tokens (recorded, not budgeted)"); p.add_argument("--cost-usd", type=float)
    add("budget-ok", cmd_budget_ok, help="exit 1 if total_tokens >= budget_cap")
    add("open-batch", cmd_open_batch, help="exit 1 if current_batch has unfinished tasks")
    add("exec-start", cmd_exec_start, help="mark spec as executing (enables hook gates)")
    add("exec-end", cmd_exec_end, help="clear executing marker")
    p = add("wave-start", cmd_wave_start, help="open the next wave: dirty-tree guard, tasks in_progress, write run/wave-N-args.json"); p.add_argument("--no-parallel", action="store_true"); p.add_argument("--allow-dirty", action="store_true")
    p = add("task-diff", cmd_task_diff, help="write the diff of a task (or of the wave) to run/ and print the path"); p.add_argument("task", nargs="?"); p.add_argument("--checkout", default=".", help="worktree the task was done in"); p.add_argument("--files", nargs="*", help="files changed besides the declared ones")
    p = add("wave-finish", cmd_wave_finish, help="merge worktrees, post-merge cmds, gates, wiring (idempotent; re-run after fixes)"); p.add_argument("--results", help="Workflow result JSON (default run/wave-N-results.json)"); p.add_argument("--after-debugger", action="store_true", help="a spec-debugger ran since the last wave-finish (counts one of its 2 attempts)"); p.add_argument("--keep-shared", nargs="*", metavar="FILE", help="accept these edits to parallel.shared_files that no task of the wave owns")
    p = add("wave-close", cmd_wave_close, help="wave-finish, wave-commit and wave-start in one, short output; stops when something needs a decision"); p.add_argument("--results", metavar="FILE", help="output file of the Workflow tool, or a result array (default run/wave-N-results.json)"); p.add_argument("--after-debugger", action="store_true"); p.add_argument("--keep-shared", nargs="*", metavar="FILE"); p.add_argument("--include", nargs="*", metavar="FILE"); p.add_argument("--fail", nargs="*", metavar="T-x"); p.add_argument("--reviewed", action="store_true", help="the open review points of this wave are settled"); p.add_argument("--no-start", action="store_true", help="do not open the next wave")
    p = add("run-tests", cmd_run_tests, help="run test files in groups, each on its own database (default: tests related to the change)"); p.add_argument("--files", nargs="*"); p.add_argument("--all", action="store_true"); p.add_argument("--list", action="store_true", help="only print the files"); p.add_argument("--timeout", type=int, default=900)
    p = add("known-red", cmd_known_red, help="files that are red on purpose until a later task is done"); p.add_argument("--add", nargs="*", metavar="FILE"); p.add_argument("--task"); p.add_argument("--why"); p.add_argument("--remove", nargs="*", metavar="FILE")
    p = add("workspace", cmd_workspace, help="own worktree, branch, database prefix and migration number for a spec"); p.add_argument("--dir"); p.add_argument("--branch"); p.add_argument("--list", action="store_true")
    p = add("wave-commit", cmd_wave_commit, help="finalize the open wave and git commit it"); p.add_argument("--include", nargs="*", metavar="FILE", help="also commit these files that no task owns or reported"); p.add_argument("--include-failed", action="store_true", help="commit the code of failed tasks too"); p.add_argument("--fail", nargs="*", help="task ids to mark failed (e.g. reviewer-rejected)"); p.add_argument("--force", action="store_true", help="commit although the last wave-finish did not pass on this tree (logged)")
    p = add("check-clean", cmd_check_clean, help="exit 1 and list uncommitted files that block the next wave"); p.add_argument("--tracked", action="store_true", help="ignore untracked files")
    p = add("clear-failed", cmd_clear_failed, help="undo the uncommitted code of a skipped or split task (saves a patch)"); p.add_argument("task")
    add("wave-rollback", cmd_wave_rollback, help="reset to the pre-wave commit; batch tasks back to pending")
    add("timing", cmd_timing, help="time and tokens per phase, wave and agent")
    p = add("decide", cmd_decide, spec=False, help="change the decision log: add|import|approve|reject|withdraw|approve-all|supersede")
    p.add_argument("spec"); p.add_argument("action", choices=["add", "import", "approve", "reject", "withdraw", "approve-all", "supersede"]); p.add_argument("ids", nargs="*")
    p.add_argument("--kind", choices=list(DECISION_PREFIX)); p.add_argument("--text"); p.add_argument("--rationale"); p.add_argument("--source", help="brief, gate, or a quote from the user")
    p.add_argument("--by", help="owner (default for status changes) or planner"); p.add_argument("--area", choices=DECISION_AREAS); p.add_argument("--status", choices=DECISION_STATUSES)
    p.add_argument("--recommended"); p.add_argument("--consequence", help="what changes if rejected"); p.add_argument("--answer", help="resolution of an open question")
    p.add_argument("--note"); p.add_argument("--except", dest="except_", nargs="*", default=[]); p.add_argument("--file", help="import: JSON list of decisions")
    p = add("decisions", cmd_decisions, help="list the decision log; --check validates references in spec files"); p.add_argument("--status", choices=DECISION_STATUSES); p.add_argument("--json", action="store_true"); p.add_argument("--check", action="store_true"); p.add_argument("--render", action="store_true", help="regenerate decisions.md")
    p = add("migrate-decisions", cmd_migrate_decisions, help="best-effort import of OD/PD/OQ tables from an older spec"); p.add_argument("--dry-run", action="store_true")
    p = add("decision-impact", cmd_decision_impact, spec=False, help="where a decision is referenced, and the tasks covering those stories"); p.add_argument("spec"); p.add_argument("id")
    add("gate-sheet", cmd_gate_sheet, help="one-page design-gate sheet of proposed decisions by risk area")
    p = add("risk", cmd_risk, help="risk tier per story (**Risk**: in requirements.md) and per task"); p.add_argument("--record", action="store_true", help="record the tiers in the decision log")
    p = add("test-lint", cmd_test_lint, help="catch CI-only test failures locally (default: files changed since the wave/spec start)"); p.add_argument("--files", nargs="*", default=[])
    p = add("ci-local", cmd_ci_local, help="run .github/workflows run-steps locally with the CI env"); p.add_argument("--workflow"); p.add_argument("--job", nargs="*"); p.add_argument("--port-map", nargs="*", help="CI:local, e.g. 5432:5434"); p.add_argument("--dry-run", action="store_true"); p.add_argument("--timeout", type=int, default=1800); p.add_argument("--skip", help="regex: skip steps whose name or command matches (e.g. 'apt-get|Install')")
    p = add("trace", cmd_trace, help="requirement -> task -> test -> doc matrix"); p.add_argument("--write", action="store_true", help="write traceability.md"); p.add_argument("--strict", action="store_true", help="exit 1 on gaps")
    add("status", cmd_status, help="human-readable status")
    add("dashboard", cmd_dashboard, spec=False, help="table of all specs")
    add("list", cmd_list, spec=False, help="list spec names")

    a = ap.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
