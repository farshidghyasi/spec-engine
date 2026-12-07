"""End-to-end checks for scripts/spec-state.py against a throwaway git repo.

Run: python3 -m unittest discover -s tests
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PLUGIN = Path(__file__).resolve().parent.parent
CLI = PLUGIN / "scripts" / "spec-state.py"

TASKS_MD = """# Tasks: demo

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
- **Wave**: 0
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
- **Wave**: 0
- **Wired**: pending
- **Dependencies**: T-1
- **Covers**: US-2
- **Files**: src/util.ts
- **Description**: util
- **Acceptance Criteria**:
  1. ok
  2. error path
"""


class SpecStateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.old = os.getcwd()
        os.chdir(self.root)
        subprocess.run(["git", "init", "-q"], check=True)
        subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init"], check=True)

    def tearDown(self):
        os.chdir(self.old)
        self.tmp.cleanup()

    def ss(self, *args, ok=True):
        r = subprocess.run([sys.executable, str(CLI), *args], capture_output=True, text=True)
        if ok:
            self.assertEqual(r.returncode, 0, f"{args}\n{r.stdout}\n{r.stderr}")
        return r

    def state(self, name="demo"):
        return json.loads(Path(f".claude/specs/{name}/state.json").read_text())

    def make_spec(self):
        self.ss("init", "demo")
        Path(".claude/specs/demo/tasks.md").write_text(TASKS_MD)
        self.ss("sync-tasks", "demo")

    def test_init_fills_placeholders_and_rejects_bad_names(self):
        self.ss("init", "demo")
        st = self.state()
        self.assertEqual(st["spec_name"], "demo")
        self.assertNotIn("{{", json.dumps(st))
        self.assertTrue(Path(".claude/specs/demo/evidence/tests").is_dir())
        self.assertNotIn("{{", Path(".claude/specs/demo/tasks.md").read_text().splitlines()[2])
        r = self.ss("init", "Bad Name", ok=False)
        self.assertNotEqual(r.returncode, 0)

    def test_sync_tasks_computes_waves_and_fixes_wave_fields(self):
        self.make_spec()
        st = self.state()
        self.assertEqual(st["tasks"]["T-1"]["wave"], 0)
        self.assertEqual(st["tasks"]["T-2"]["wave"], 1)
        self.assertEqual(st["tasks"]["T-3"]["wave"], 1)
        self.assertEqual(st["tasks"]["T-1"]["wired"], "n/a")
        self.assertEqual([w["tasks"] for w in st["waves"]], [["T-1"], ["T-2", "T-3"]])
        self.assertEqual(st["execution"]["budget_cap"], 150000)
        self.assertIn("- **Wave**: 1", Path(".claude/specs/demo/tasks.md").read_text())
        self.ss("validate", "demo")

    def test_cycle_and_dangling_dependency_are_errors(self):
        self.ss("init", "demo")
        bad = TASKS_MD.replace("- **Dependencies**: none", "- **Dependencies**: T-2", 1)
        Path(".claude/specs/demo/tasks.md").write_text(bad)
        r = self.ss("sync-tasks", "demo", ok=False)
        self.assertIn("circular", r.stderr)
        Path(".claude/specs/demo/tasks.md").write_text(TASKS_MD.replace("- **Dependencies**: T-1", "- **Dependencies**: T-9", 1))
        r = self.ss("sync-tasks", "demo", ok=False)
        self.assertIn("unknown task", r.stderr)

    def test_batch_groups_by_file_overlap_and_advances_waves(self):
        self.make_spec()
        b = json.loads(self.ss("batch", "demo").stdout)
        self.assertEqual(b["wave"], 0)
        self.assertEqual(b["groups"], [["T-1"]])
        self.ss("set-task", "demo", "T-1", "--status", "completed")
        b = json.loads(self.ss("batch", "demo").stdout)
        self.assertEqual(b["wave"], 1)
        self.assertEqual(b["groups"], [["T-2", "T-3"]])
        self.ss("set", "demo", "parallel.shared_files", '["src/app.ts"]')
        b = json.loads(self.ss("batch", "demo").stdout)
        self.assertEqual(b["sequential"], ["T-2"])
        self.assertEqual(b["groups"], [["T-3"]])
        r = self.ss("complete", "demo", ok=False)
        self.assertEqual(r.returncode, 1)

    def test_set_task_updates_tasks_md_and_audit_log(self):
        self.make_spec()
        self.ss("set-task", "demo", "T-2", "--status", "completed", "--wired", "yes", "--fail")
        st = self.state()
        self.assertEqual(st["tasks"]["T-2"]["failures"], 1)
        md = Path(".claude/specs/demo/tasks.md").read_text()
        self.assertIn("- **Status**: completed", md)
        self.assertIn("- **Wired**: yes", md)
        self.assertEqual(st["audit_log"][-1]["event"], "task_updated")
        self.assertIn("timestamp", st["audit_log"][-1])

    def test_verify_wired_detects_usage_and_downgrades(self):
        self.make_spec()
        Path("src").mkdir()
        Path("tests").mkdir()
        Path("src/types.ts").write_text("export interface Greeting { text: string }\n")
        Path("src/service.ts").write_text("export function greet(): string { return 'hi' }\n")
        Path("src/app.ts").write_text("import { greet } from './service';\nconsole.log(greet());\n")
        Path("src/util.ts").write_text("export const unused = 1;\n")
        Path("tests/service.test.ts").write_text("import { unused } from '../src/util';\n")  # tests don't count
        for t in ("T-1", "T-2", "T-3"):
            self.ss("set-task", "demo", t, "--status", "completed")
        self.ss("set-task", "demo", "T-3", "--wired", "yes")  # agent self-report, must be downgraded
        self.ss("set", "demo", "execution.current_wave", "1")
        r = self.ss("verify-wired", "demo", "--apply", ok=False)
        self.assertEqual(r.returncode, 1)
        st = self.state()
        self.assertEqual(st["tasks"]["T-2"]["wired"], "yes")
        self.assertEqual(st["tasks"]["T-3"]["wired"], "pending")
        self.assertFalse(st["tasks"]["T-3"]["wiring"]["pass"])
        self.assertIn("greet", st["tasks"]["T-2"]["wiring"]["usages"])
        self.assertIn("wired_downgraded", [e["event"] for e in st["audit_log"]])
        r = self.ss("complete", "demo", ok=False)
        self.assertIn("T-3", r.stdout)

    def test_check_files_and_manifest(self):
        self.make_spec()
        r = self.ss("check-files", "demo", "T-2", ok=False)
        self.assertIn("MISSING", r.stdout)
        Path("src").mkdir()
        Path("src/types.ts").write_text("export type Id = string;\nexport class Repo {}\n")
        self.ss("check-files", "demo", "T-1")
        self.ss("set-task", "demo", "T-1", "--status", "completed")
        out = self.ss("manifest", "demo").stdout
        self.assertIn("src/types.ts", out)
        self.assertIn("-> Id", out)
        self.assertIn("-> Repo", out)

    def test_integrity_phase_gate_and_deps(self):
        self.make_spec()
        self.ss("integrity", "demo", "--update")
        self.ss("integrity", "demo")
        Path(".claude/specs/demo/design.md").write_text("changed")
        r = self.ss("integrity", "demo", ok=False)
        self.assertIn("MISMATCH", r.stdout)
        r = self.ss("phase-gate", "demo", "validated", ok=False)
        self.assertIn("Phase gate", r.stdout)
        self.ss("phase", "demo", "validated")
        self.ss("phase-gate", "demo", "validated")
        self.ss("phase-gate", "demo", "spec")
        # cross-spec deps
        self.ss("init", "other")
        req = Path(".claude/specs/other/requirements.md")
        req.write_text(req.read_text() + "\n## Depends On\n\n- demo\n")
        r = self.ss("deps", "other", ok=False)
        self.assertIn("needs 'executed'", r.stdout)
        self.ss("phase", "demo", "executed")
        self.ss("deps", "other")

    def test_run_gates_diff_mode_and_secret_scan(self):
        self.make_spec()
        init = Path(".claude/specs/demo/init.sh")
        init.write_text(init.read_text() + '\ngates=("lint:echo error one; exit 1" "test:true")\n')
        self.assertEqual(self.ss("gates", "demo").stdout.strip().splitlines(), ["lint:echo error one; exit 1", "test:true"])
        self.ss("run-gates", "demo", "--baseline")
        self.assertEqual(self.state()["quality_gates"]["baseline_errors"]["lint"], 1)
        self.ss("run-gates", "demo", "--wave", "0")  # same error count as baseline -> pass
        self.assertTrue(Path(".claude/specs/demo/evidence/tests/wave-0-lint.txt").exists())
        init.write_text(init.read_text().replace("echo error one", "echo error one; echo error two"))
        r = self.ss("run-gates", "demo", "--wave", "0", ok=False)
        self.assertIn("GATES FAILED: lint", r.stdout)
        Path("leak.ts").write_text("const k = 'AKIAABCDEFGHIJKLMNOP';\n")
        r = self.ss("run-gates", "demo", "--wave", "0", "--only", "test", "--changed", "leak.ts", ok=False)
        self.assertIn("secret-scan", r.stdout)
        self.assertNotIn("AKIAABCDEFGHIJKLMNOP", Path(".claude/specs/demo/evidence/tests/wave-0-secrets.txt").read_text())

    def test_tokens_budget_and_exec_markers(self):
        self.make_spec()
        self.ss("set", "demo", "execution.budget_cap", "100")
        self.ss("tokens-add", "demo", "60", "--iteration")
        self.ss("budget-ok", "demo")
        self.ss("tokens-add", "demo", "60")
        r = self.ss("budget-ok", "demo", ok=False)
        self.assertIn("budget exceeded", r.stdout)
        self.assertEqual(self.state()["execution"]["iteration"], 1)
        self.ss("exec-start", "demo")
        self.assertTrue(Path(".claude/specs/demo/.executing").exists())
        self.ss("exec-end", "demo")
        self.assertFalse(Path(".claude/specs/demo/.executing").exists())

    def test_detect_gates_dashboard_status(self):
        self.make_spec()
        Path("package.json").write_text(json.dumps({"scripts": {"lint": "eslint .", "test": "jest"}}))
        Path("tsconfig.json").write_text("{}")
        out = self.ss("detect-gates", "demo").stdout
        self.assertIn("lint:npm run lint", out)
        self.assertIn("typecheck:npx tsc --noEmit", out)
        self.assertEqual(len(self.ss("gates", "demo").stdout.strip().splitlines()), 3)
        out = self.ss("dashboard").stdout
        self.assertIn("| demo |", out)
        out = self.ss("status", "demo").stdout
        self.assertIn("0/3", out)
        self.ss("hook", "demo", "wave_start", "0")  # no hook configured -> no-op

    def test_progress_and_log(self):
        self.make_spec()
        self.ss("progress", "demo", "Wave 0", "1 pending")
        self.assertIn("Wave 0", Path(".claude/specs/demo/progress.log").read_text())
        self.ss("log", "demo", "wave_started", "--wave", "0", "--details", "x")
        self.assertEqual(self.state()["audit_log"][-1]["wave"], 0)


    # ------------------------------------------------------------ wave runner

    def commit_all(self, msg):
        subprocess.run(["git", "add", "-A"], check=True)
        subprocess.run(["git", "commit", "-q", "-m", msg], check=True)

    def test_wave_runner_end_to_end(self):
        subprocess.run(["git", "config", "user.email", "t@t"], check=True)
        subprocess.run(["git", "config", "user.name", "t"], check=True)
        self.make_spec()
        init = Path(".claude/specs/demo/init.sh")
        init.write_text(init.read_text() + '\ngates=("test:true")\n')
        self.commit_all("spec")
        run = Path(".claude/specs/demo/run")

        Path("stray.txt").write_text("x")
        r = self.ss("wave-start", "demo", ok=False)
        self.assertIn("stray.txt", r.stdout)
        os.remove("stray.txt")

        # wave 0: T-1 runs in the main tree and leaves its work uncommitted (the T-4 failure mode)
        self.ss("wave-start", "demo")
        wargs = json.loads((run / "wave-0-args.json").read_text())
        self.assertEqual(wargs["groups"], [["T-1"]])
        self.assertIn("### T-1: Shared types", wargs["tasks"]["T-1"]["block"])
        self.assertNotIn("T-2", wargs["tasks"]["T-1"]["block"])
        self.assertTrue(wargs["fullSpec"])  # first wave carries the full spec
        self.assertEqual(self.state()["tasks"]["T-1"]["status"], "in_progress")
        self.assertEqual(self.ss("wave-start", "demo", ok=False).returncode, 3)  # resume detection
        Path("src").mkdir()
        Path("src/types.ts").write_text("export interface Greeting { text: string }\n")
        top = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True).stdout.strip()
        (run / "wave-0-results.json").write_text(json.dumps([{"task": "T-1", "failed": False, "committed": False,
            "branch": "", "worktree": top, "files_changed": ["src/types.ts"], "notes": "Greeting type"}]))
        self.ss("wave-finish", "demo")
        out = self.ss("wave-commit", "demo").stdout
        self.assertIn("wave 0 — T-1", out)
        status = subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True).stdout
        self.assertEqual(status, "?? .claude/specs/demo/run/\n")  # everything but the scratch dir is committed
        st = self.state()
        self.assertEqual(st["tasks"]["T-1"]["status"], "completed")
        self.assertEqual(st["tasks"]["T-1"]["summary"], "Greeting type")

        # wave 1: T-2 in its own worktree (merged), T-3 fails
        self.ss("wave-start", "demo")
        wargs = json.loads((run / "wave-1-args.json").read_text())
        self.assertEqual(wargs["groups"], [["T-2", "T-3"]])
        self.assertIn("Greeting type", wargs["summary"])
        self.assertIn("-> Greeting", wargs["manifest"])
        wt_parent = tempfile.TemporaryDirectory()
        wt = Path(wt_parent.name) / "wt-T2"
        subprocess.run(["git", "worktree", "add", "-q", "-b", "impl-T-2", str(wt)], check=True)
        (wt / "src/service.ts").write_text("export function greet(): string { return 'hi' }\n")
        (wt / "src/app.ts").write_text("import { greet } from './service';\nconsole.log(greet());\n")
        (wt / "tests").mkdir()
        (wt / "tests/service.test.ts").write_text("// test\n")
        subprocess.run(["git", "-C", str(wt), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(wt), "commit", "-q", "-m", "feat: T-2"], check=True)
        (run / "wave-1-results.json").write_text(json.dumps([
            {"task": "T-2", "failed": False, "committed": True, "branch": "impl-T-2", "worktree": str(wt),
             "files_changed": ["src/service.ts", "src/app.ts"], "notes": "greet service"},
            {"task": "T-3", "failed": True, "committed": False, "files_changed": [], "notes": "could not do it"}]))
        out = self.ss("wave-finish", "demo").stdout
        self.assertIn("merged: T-2", out)
        self.assertIn("T-3 (could not do it)", out)
        self.ss("wave-finish", "demo")  # idempotent re-run
        self.assertFalse(wt.exists())
        self.ss("wave-commit", "demo")
        st = self.state()
        self.assertEqual((st["tasks"]["T-2"]["status"], st["tasks"]["T-2"]["wired"]), ("completed", "yes"))
        self.assertTrue(st["tasks"]["T-2"]["wiring"]["pass"])
        self.assertEqual((st["tasks"]["T-3"]["status"], st["tasks"]["T-3"]["failures"]), ("failed", 1))
        self.assertEqual(st["execution"]["current_batch"], [])
        wt_parent.cleanup()

        # retry of T-3 is rolled back cleanly
        self.ss("wave-start", "demo")
        Path("src/util.ts").write_text("export const half = 1;\n")
        Path("src/types.ts").write_text("broken\n")
        self.ss("wave-rollback", "demo")
        self.assertFalse(Path("src/util.ts").exists())
        self.assertIn("Greeting", Path("src/types.ts").read_text())
        st = self.state()
        self.assertEqual(st["tasks"]["T-3"]["status"], "pending")
        self.assertIn("wave_rolled_back", [e["event"] for e in st["audit_log"]])

        # wiring failure is reported with a debugger instruction, then wave-commit --fail closes it
        self.ss("wave-start", "demo")
        Path("src/util.ts").write_text("export const half = 1;\n")
        (run / "wave-1-results.json").write_text(json.dumps([{"task": "T-3", "failed": False, "committed": False,
            "branch": "", "worktree": top, "files_changed": ["src/util.ts"]}]))
        r = self.ss("wave-finish", "demo", ok=False)
        self.assertIn("wiring failed: T-3", r.stdout)
        self.assertIn("spec-debugger", r.stdout)
        self.ss("wave-commit", "demo", "--fail", "T-3")
        self.assertEqual(self.state()["tasks"]["T-3"]["failures"], 2)

    # ------------------------------------------------------------ telemetry

    def test_tokens_add_records_dispatches_and_timing_reports_them(self):
        self.make_spec()
        self.ss("tokens-add", "demo", "1200", "--phase", "plan", "--agent", "spec-planner", "--model", "opus", "--seconds", "300")
        self.ss("tokens-add", "demo", "800", "--phase", "execute", "--agent", "spec-implementer", "--wave", "0", "--seconds", "90")
        self.ss("log", "demo", "wave_started", "--wave", "0")
        self.ss("log", "demo", "wave_completed", "--wave", "0")
        self.ss("phase", "demo", "validated")
        st = self.state()
        self.assertEqual(st["execution"]["total_tokens"], 2000)
        self.assertEqual(st["execution"]["dispatches"][0]["agent"], "spec-planner")
        out = self.ss("timing", "demo").stdout
        self.assertIn("validated", out)
        self.assertIn("wave 0", out)
        self.assertIn("spec-planner", out)
        self.assertLess(out.index("spec-planner"), out.index("spec-implementer"))  # slowest first

    # ------------------------------------------------------------ decision log

    def test_decision_log_gate_and_withdrawal(self):
        self.make_spec()
        d = Path(".claude/specs/demo")
        self.assertEqual(self.ss("decide", "demo", "add", "--text", "Orders can be confidential", "--source", "brief").stdout.strip(), "OD-1")
        Path("pd.json").write_text(json.dumps([
            {"kind": "planner_default", "text": "Refunds reverse the journal entry", "area": "money",
             "recommended": "reverse", "consequence": "manual journal edits"},
            {"kind": "planner_default", "id": "PD-2", "text": "List views remember filters", "area": "ux"},
            {"kind": "open_question", "text": "Max discount without manager?", "area": "money", "recommended": "10%"}]))
        self.assertIn("PD-1, PD-2, OQ-1", self.ss("decide", "demo", "import", "--file", "pd.json").stdout)
        self.assertNotEqual(self.ss("decide", "demo", "add", "--kind", "planner_default", "--text", "x", "--area", "nope", ok=False).returncode, 0)

        sheet = self.ss("gate-sheet", "demo").stdout
        self.assertLess(sheet.index("## money"), sheet.index("## ux"))
        self.assertIn("if rejected: manual journal edits", sheet)
        self.assertIn("[?] **OQ-1**", sheet)

        # one owner reply approves everything except PD-2; the open question is answered separately
        self.ss("decide", "demo", "approve-all", "--except", "PD-2", "--source", "design gate")
        self.assertEqual(json.loads(self.ss("decisions", "demo", "--json", "--status", "proposed").stdout)[1]["id"], "OQ-1")
        self.assertIn("need --answer", self.ss("decide", "demo", "approve", "OQ-1", ok=False).stderr)
        self.ss("decide", "demo", "approve", "OQ-1", "--answer", "5%", "--source", "design gate")
        ds = {x["id"]: x for x in json.loads(self.ss("decisions", "demo", "--json").stdout)}
        self.assertEqual(ds["PD-1"]["status"], "approved")
        self.assertEqual(ds["PD-1"]["decided_by"], "owner")
        self.assertTrue(ds["PD-1"]["decided_at"])
        self.assertEqual(ds["PD-2"]["status"], "proposed")
        self.assertEqual(ds["OQ-1"]["resolution"], "5%")
        self.assertIn("Answer: 5%", (d / "decisions.md").read_text())

        # spec files reference ids; withdrawing one names exactly the places to edit
        req = d / "requirements.md"
        req.write_text("# Requirements\n\n### US-1: Orders\n\n1. WHEN an order is confidential (OD-1) THE SYSTEM SHALL hide it\n"
                       "2. WHEN refunding (PD-1) THE SYSTEM SHALL reverse\n\n### US-2: Lists\n\n1. Filters per PD-2\n")
        self.ss("decisions", "demo", "--check")
        out = self.ss("decide", "demo", "withdraw", "OD-1", "--note", "there is no confidential order").stdout
        self.assertIn("requirements.md:5 [US-1: Orders]", out)
        out = self.ss("decision-impact", "demo", "OD-1").stdout
        self.assertIn("covered by tasks: T-1", out)
        self.assertIn("T-2", out)
        self.assertNotIn("T-3", out)  # covers US-2 only
        r = self.ss("validate", "demo", ok=False)
        self.assertIn("withdrawn decision OD-1", r.stdout)
        self.assertEqual(self.ss("decisions", "demo", "--check", ok=False).returncode, 1)
        req.write_text(req.read_text().replace("(OD-1)", "(~~OD-1~~)"))
        self.ss("validate", "demo")
        self.assertIn("~~OD-1~~", (d / "decisions.md").read_text())

        # supersede links both ways; unknown references fail validation
        new = self.ss("decide", "demo", "supersede", "PD-1", "--text", "Refunds post a credit note").stdout.splitlines()[0]
        self.assertEqual(new, "PD-3")
        ds = {x["id"]: x for x in json.loads(self.ss("decisions", "demo", "--json").stdout)}
        self.assertEqual((ds["PD-1"]["status"], ds["PD-1"]["superseded_by"], ds["PD-3"]["supersedes"]), ("superseded", "PD-3", "PD-1"))
        req.write_text(req.read_text().replace("(PD-1)", "(PD-3)") + "\nsee PD-9\n")
        self.assertIn("unknown decision PD-9", self.ss("validate", "demo", ok=False).stdout)

if __name__ == "__main__":
    unittest.main()
