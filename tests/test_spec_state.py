"""End-to-end checks for scripts/spec-state.py against a throwaway git repo.

Run: python3 -m unittest discover -s tests
"""
import json
import os
import shutil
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
        self.assertEqual(st["execution"]["budget_cap"], 750000)
        self.assertIn("- **Wave**: 1", Path(".claude/specs/demo/tasks.md").read_text())
        self.assertIn("### T-1: Shared types\n\n- **Status**: pending\n- **Wave**: 0\n- **Wired**: n/a", Path(".claude/specs/demo/tasks.md").read_text())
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
        self.assertIn("## T-2: PASS", out)  # wiring evidence for the reviewer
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
        self.ss("wave-commit", "demo", "--force", "--fail", "T-3")
        self.assertEqual(self.state()["tasks"]["T-3"]["failures"], 2)

    # ------------------------------------------------------------ wave-finish never discards work

    def open_wave(self, shared=(), gates='gates=("test:true")'):
        """Committed demo spec with wave 0 (T-1, src/types.ts) open. Returns the run dir."""
        subprocess.run(["git", "config", "user.email", "t@t"], check=True)
        subprocess.run(["git", "config", "user.name", "t"], check=True)
        self.make_spec()
        init = Path(".claude/specs/demo/init.sh")
        init.write_text(init.read_text() + f"\n{gates}\n")
        self.ss("set", "demo", "parallel.shared_files", json.dumps(list(shared)))
        Path("package.json").write_text('{"name": "x"}\n')
        self.commit_all("spec")
        self.ss("wave-start", "demo")
        return Path(".claude/specs/demo/run")

    def result(self, tid, files, **kw):
        return {"task": tid, "failed": False, "committed": False, "branch": "", "worktree": str(self.root.resolve()),
                "files_changed": files, "notes": f"{tid} done", **kw}

    def write_types(self, root="."):
        (Path(root) / "src").mkdir(exist_ok=True)
        (Path(root) / "src/types.ts").write_text("export interface Greeting { text: string }\n")

    def test_wave_finish_keeps_unowned_shared_file_edits_and_asks(self):
        run = self.open_wave(shared=["package.json", "jest.setup.ts"])
        self.write_types()
        Path("package.json").write_text('{"name": "x", "fix": "finished work"}\n')
        Path("jest.setup.ts").write_text("// new shared file\n")
        (run / "wave-0-results.json").write_text(json.dumps([self.result("T-1", ["src/types.ts", "package.json"])]))
        r = self.ss("wave-finish", "demo", ok=False)
        self.assertIn("finished work", Path("package.json").read_text())  # the edit is still in the tree
        self.assertEqual(r.returncode, 1)
        self.assertIn("PROBLEMS", r.stdout)
        self.assertIn("package.json (reported by T-1)", r.stdout)
        self.assertIn("jest.setup.ts", r.stdout)
        self.assertIn("--keep-shared", r.stdout)
        self.assertNotIn("dispatch spec-debugger", r.stdout)  # a decision, not a bug
        patch = (run / "wave-0-shared.patch").read_text()
        self.assertIn("finished work", patch)
        self.assertIn("new shared file", patch)
        # one file is kept, the other reverted by hand; the decision survives a plain re-run
        os.remove("jest.setup.ts")
        self.ss("wave-finish", "demo", "--keep-shared", "package.json")
        self.ss("wave-finish", "demo")
        self.assertIn("finished work", Path("package.json").read_text())

    def test_post_merge_output_is_not_a_foreign_edit(self):
        run = self.open_wave(shared=["package-lock.json"])
        self.ss("set", "demo", "parallel.post_merge_commands", '["echo lock > package-lock.json"]')
        self.write_types()
        (run / "wave-0-results.json").write_text(json.dumps([self.result("T-1", ["src/types.ts"])]))
        self.ss("wave-finish", "demo")
        self.ss("wave-finish", "demo")  # the regenerated lock file must not be flagged on a re-run

    def add_worktree(self, branch):
        parent = tempfile.TemporaryDirectory()
        self.addCleanup(parent.cleanup)
        wt = Path(parent.name) / branch
        subprocess.run(["git", "worktree", "add", "-q", "-b", branch, str(wt)], check=True)
        return wt

    def test_wave_finish_keeps_worktree_with_uncommitted_work(self):
        run = self.open_wave()
        wt = self.add_worktree("impl-T-1")
        self.write_types(wt)
        (run / "wave-0-results.json").write_text(json.dumps([self.result("T-1", ["src/types.ts"], branch="impl-T-1", worktree=str(wt))]))
        r = self.ss("wave-finish", "demo", ok=False)
        self.assertTrue((wt / "src/types.ts").exists())
        self.assertIn(str(wt), r.stdout)
        self.assertEqual(self.state()["tasks"]["T-1"]["status"], "in_progress")
        self.assertIn("Greeting", (run / "wave-0-T-1.patch").read_text())
        # committing it there and re-running finishes the task
        subprocess.run(["git", "-C", str(wt), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(wt), "commit", "-q", "-m", "T-1"], check=True)
        self.assertIn("merged: T-1", self.ss("wave-finish", "demo").stdout)
        self.assertFalse(wt.exists())

    def test_wave_finish_saves_stray_files_before_removing_a_worktree(self):
        run = self.open_wave()
        wt = self.add_worktree("impl-T-1")
        self.write_types(wt)
        subprocess.run(["git", "-C", str(wt), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(wt), "commit", "-q", "-m", "T-1"], check=True)
        (wt / "scratch.txt").write_text("stray notes\n")
        (run / "wave-0-results.json").write_text(json.dumps(
            [self.result("T-1", ["src/types.ts"], committed=True, branch="impl-T-1", worktree=str(wt))]))
        self.assertIn("wave-0-T-1.patch", self.ss("wave-finish", "demo").stdout)
        self.assertIn("stray notes", (run / "wave-0-T-1.patch").read_text())
        self.assertFalse(wt.exists())

    def test_wave_rollback_saves_a_patch_first(self):
        run = self.open_wave()
        self.write_types()
        Path("package.json").write_text('{"name": "edited"}\n')
        out = self.ss("wave-rollback", "demo").stdout
        self.assertFalse(Path("src/types.ts").exists())
        patch = run / "wave-0-rollback.patch"
        self.assertIn(str(patch), out)
        subprocess.run(["git", "apply", str(patch)], check=True)  # everything comes back
        self.assertIn("edited", Path("package.json").read_text())
        self.assertIn("Greeting", Path("src/types.ts").read_text())

    # ------------------------------------------------------------ wave-commit needs a passed finish

    def head(self):
        return subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout

    def test_wave_commit_refuses_without_a_passed_finish(self):
        run = self.open_wave()
        self.write_types()
        head, before = self.head(), self.state()
        self.assertEqual(self.ss("wave-finish", "demo", ok=False).returncode, 1)  # results file missing
        r = self.ss("wave-commit", "demo", ok=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("wave-finish", r.stderr)
        self.assertEqual((self.head(), self.state()), (head, before))  # nothing booked, nothing committed
        (run / "wave-0-results.json").write_text(json.dumps([self.result("T-1", ["src/types.ts"])]))
        self.ss("wave-finish", "demo")
        self.ss("wave-commit", "demo")
        self.assertEqual(self.state()["tasks"]["T-1"]["status"], "completed")

    def test_wave_commit_refuses_when_the_tree_changed_after_finish(self):
        run = self.open_wave()
        self.write_types()
        (run / "wave-0-results.json").write_text(json.dumps([self.result("T-1", ["src/types.ts"])]))
        self.ss("wave-finish", "demo")
        Path(".claude/specs/demo/evidence/reviews/wave-0.md").write_text("ok\n")  # bookkeeping does not count
        Path("src/types.ts").write_text("export interface Greeting { broken\n")
        r = self.ss("wave-commit", "demo", ok=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("src/types.ts", r.stderr)
        self.write_types()  # back to the state that passed
        self.ss("wave-commit", "demo")

    def test_wave_commit_after_a_failed_finish_needs_force(self):
        run = self.open_wave(gates='gates=("test:false")')
        self.write_types()
        (run / "wave-0-results.json").write_text(json.dumps([self.result("T-1", ["src/types.ts"])]))
        self.ss("wave-finish", "demo", ok=False)
        self.assertNotEqual(self.ss("wave-commit", "demo", "--fail", "T-1", ok=False).returncode, 0)
        self.ss("wave-commit", "demo", "--force", "--fail", "T-1")
        st = self.state()
        self.assertEqual(st["tasks"]["T-1"]["status"], "failed")
        self.assertIn("wave_commit_forced", [e["event"] for e in st["audit_log"]])

    # ------------------------------------------------------------ wave-commit stages only the wave's files

    def committed(self):
        out = subprocess.run(["git", "show", "--name-only", "--format=", "-z", "HEAD"], capture_output=True, text=True).stdout
        return {f for f in out.split("\0") if f and not f.startswith(".claude/")}

    def test_wave_commit_leaves_foreign_files_alone(self):
        run = self.open_wave(shared=["package.json"])
        self.write_types()
        Path("src/app").mkdir()
        Path("src/app/[id] ü.ts").write_text("export const x = 1\n")  # reported, not declared; awkward name
        Path("package.json").write_text('{"name": "kept"}\n')
        Path("other-session.ts").write_text("half done\n")
        Path("staged-by-other.ts").write_text("staged\n")
        subprocess.run(["git", "add", "staged-by-other.ts"], check=True)
        (run / "wave-0-results.json").write_text(json.dumps([self.result("T-1", ["src/types.ts", "src/app/[id] ü.ts", "gone.ts"])]))
        r = self.ss("wave-finish", "demo", "--keep-shared", "package.json")
        self.assertIn("other-session.ts", r.stdout)  # named before the commit, while it can still be decided
        r = self.ss("wave-commit", "demo")
        self.assertEqual(self.committed(), {"src/types.ts", "src/app/[id] ü.ts", "package.json"})
        self.assertIn("other-session.ts", r.stdout)
        self.assertIn("staged-by-other.ts", r.stdout)
        status = subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True).stdout.splitlines()
        self.assertEqual(sorted(status), ["?? .claude/specs/demo/run/", "?? other-session.ts", "A  staged-by-other.ts"])

    def test_wave_commit_include_adds_named_files(self):
        run = self.open_wave()
        self.write_types()
        Path("helper.ts").write_text("export const h = 1\n")
        (run / "wave-0-results.json").write_text(json.dumps([self.result("T-1", ["src/types.ts"])]))
        self.ss("wave-finish", "demo")
        self.ss("wave-commit", "demo", "--include", "helper.ts")
        self.assertEqual(self.committed(), {"src/types.ts", "helper.ts"})

    def test_failed_git_commit_books_nothing(self):
        run = self.open_wave()
        self.write_types()
        (run / "wave-0-results.json").write_text(json.dumps([self.result("T-1", ["src/types.ts"])]))
        self.ss("wave-finish", "demo")
        hook = Path(".git/hooks/pre-commit")
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        before = self.state()
        self.assertNotEqual(self.ss("wave-commit", "demo", ok=False).returncode, 0)
        self.assertEqual(self.state(), before)
        hook.unlink()
        self.ss("wave-commit", "demo")

    # ------------------------------------------------------------ code of failed tasks

    def open_wave_1(self):
        """Wave 1 (T-2, T-3) open: T-2 done in the main tree, T-3 merged from its branch but unwired."""
        run = self.open_wave()
        self.write_types()
        (run / "wave-0-results.json").write_text(json.dumps([self.result("T-1", ["src/types.ts"])]))
        self.ss("wave-finish", "demo")
        self.ss("wave-commit", "demo")
        self.ss("wave-start", "demo")
        wt = self.add_worktree("impl-T-3")
        (wt / "src/util.ts").write_text("export const half = 1;\n")
        (wt / "src/extra.ts").write_text("export const undeclared = 1;\n")  # neither declared nor reported
        subprocess.run(["git", "-C", str(wt), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(wt), "commit", "-q", "-m", "T-3"], check=True)
        Path("src/service.ts").write_text("export function greet(): string { return 'hi' }\n")
        Path("src/app.ts").write_text("import { greet } from './service';\nconsole.log(greet());\n")
        Path("tests").mkdir()
        Path("tests/service.test.ts").write_text("// test\n")
        (run / "wave-1-results.json").write_text(json.dumps([
            self.result("T-2", ["src/service.ts", "src/app.ts"]),
            self.result("T-3", ["src/util.ts"], committed=True, branch="impl-T-3", worktree=str(wt))]))
        self.assertIn("wiring failed: T-3", self.ss("wave-finish", "demo", ok=False).stdout)
        return run

    def tracked(self):
        return set(subprocess.run(["git", "ls-tree", "-r", "--name-only", "HEAD"], capture_output=True, text=True).stdout.split("\n"))

    def test_wave_commit_leaves_out_failed_code_and_the_retry_continues(self):
        run = self.open_wave_1()
        out = self.ss("wave-commit", "demo", "--force", "--fail", "T-3").stdout
        self.assertIn("src/service.ts", self.tracked())
        self.assertNotIn("src/util.ts", self.tracked())  # although its branch had been merged
        self.assertNotIn("src/extra.ts", self.tracked())
        self.assertTrue(Path("src/util.ts").exists())  # still there for the retry
        self.assertIn("src/util.ts", out)
        self.assertIn("half", (run / "wave-1-T-3.patch").read_text())
        # its files do not block the retry; other dirt still does
        self.ss("check-clean", "demo")
        Path("stray.txt").write_text("x")
        r = self.ss("wave-start", "demo", ok=False)
        self.assertIn("stray.txt", r.stdout)
        self.assertNotIn("src/util.ts", r.stdout)
        os.remove("stray.txt")
        self.ss("wave-start", "demo")
        Path("src/app.ts").write_text(Path("src/app.ts").read_text() + "import { half } from './util';\nconsole.log(half);\n")
        (run / "wave-1-results.json").write_text(json.dumps([self.result("T-3", ["src/util.ts", "src/extra.ts", "src/app.ts"])]))
        self.ss("wave-finish", "demo")
        self.ss("wave-commit", "demo")
        self.assertIn("src/util.ts", self.tracked())
        self.assertEqual(self.state()["execution"]["left_out"], {})

    def test_failed_code_is_committed_only_on_request(self):
        self.open_wave_1()
        self.ss("wave-commit", "demo", "--force", "--fail", "T-3", "--include-failed")
        self.assertIn("src/util.ts", self.tracked())
        self.ss("check-clean", "demo")

    def test_left_out_code_of_a_skipped_task_blocks_until_cleared(self):
        run = self.open_wave_1()
        self.ss("wave-commit", "demo", "--force", "--fail", "T-3")
        self.ss("set-task", "demo", "T-3", "--status", "skipped")
        r = self.ss("check-clean", "demo", ok=False)
        self.assertIn("src/util.ts (left by T-3)", r.stdout)
        Path("src/util.ts").write_text("export const half = 2;\n")
        self.ss("clear-failed", "demo", "T-3")
        self.assertFalse(Path("src/util.ts").exists())
        self.assertIn("half = 2", (run / "wave-1-T-3.patch").read_text())
        self.ss("check-clean", "demo")

    # ------------------------------------------------------------ telemetry

    def test_tokens_add_records_dispatches_and_timing_reports_them(self):
        self.make_spec()
        self.ss("tokens-add", "demo", "1200", "--phase", "plan", "--agent", "spec-planner", "--model", "opus", "--seconds", "300")
        self.ss("tokens-add", "demo", "800", "--phase", "execute", "--agent", "spec-implementer", "--wave", "0", "--seconds", "90")
        self.ss("log", "demo", "wave_started", "--wave", "0")
        self.ss("log", "demo", "wave_completed", "--wave", "0")
        self.ss("phase", "demo", "validated")
        self.ss("set", "demo", "execution.budget_cap", "1000")
        self.ss("budget-ok", "demo")  # planning tokens do not count against the execution cap
        st = self.state()
        self.assertEqual(st["execution"]["total_tokens"], 2000)
        self.assertEqual(st["execution"]["exec_tokens"], 800)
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

    # ------------------------------------------------------------ risk, schema order, sections

    REQS = ("# Requirements\n\n## User Stories\n\n### US-1: Refunds\n\n**Risk**: high\n\n1. WHEN refund THE SYSTEM SHALL reverse\n\n"
            "### US-2: Saved views\n\n**Risk**: low\n\n1. WHEN saving THE SYSTEM SHALL store\n\n## Out of Scope\n")

    def test_risk_tiers_flow_to_tasks_and_decision_log(self):
        self.ss("init", "demo")
        Path(".claude/specs/demo/requirements.md").write_text(self.REQS)
        Path(".claude/specs/demo/tasks.md").write_text(TASKS_MD)
        self.ss("sync-tasks", "demo")
        st = self.state()
        self.assertEqual([st["tasks"][t]["risk"] for t in ("T-1", "T-2", "T-3")], ["high", "high", "low"])
        out = self.ss("risk", "demo", "--record").stdout
        self.assertIn("US-1   high", out)
        self.assertIn("recorded as PD-1", out)
        self.assertIn("already recorded", self.ss("risk", "demo", "--record").stdout)
        req = Path(".claude/specs/demo/requirements.md")
        req.write_text(req.read_text().replace("**Risk**: low", "**Risk**: normal"))  # owner override at the gate
        self.assertIn("supersedes PD-1", self.ss("risk", "demo", "--record").stdout)
        ds = {d["id"]: d for d in json.loads(self.ss("decisions", "demo", "--json").stdout)}
        self.assertEqual(ds["PD-1"]["status"], "superseded")
        self.assertIn("US-2 normal", ds["PD-2"]["text"])
        self.ss("set", "demo", "quick_mode", "true")
        self.ss("sync-tasks", "demo")
        self.assertEqual(self.state()["tasks"]["T-1"]["risk"], "low")

    def test_schema_tasks_must_come_first(self):
        self.ss("init", "demo")
        late = TASKS_MD.replace("- **Files**: src/util.ts", "- **Files**: db/migrations/0002_orders.sql")
        Path(".claude/specs/demo/tasks.md").write_text(late.replace("- **Covers**: US-2", "- **Covers**: US-1"))
        self.ss("sync-tasks", "demo")
        r = self.ss("validate", "demo", ok=False)
        self.assertIn("T-3 changes schema/contract file(s) db/migrations/0002_orders.sql but runs in wave 1, after T-1. "
                      "Schema tasks must run first: remove its dependency on T-1 and make T-1 depend on T-3 instead.", r.stdout)
        self.assertEqual(r.stdout.count("ERROR"), 1)
        ok = late.replace("### T-3: Orphan util\n\n- **Status**: pending\n- **Wave**: 0\n- **Wired**: pending\n- **Dependencies**: T-1",
                          "### T-3: Orphan util\n\n- **Status**: pending\n- **Wave**: 0\n- **Wired**: pending\n- **Dependencies**: none")
        Path(".claude/specs/demo/tasks.md").write_text(ok)
        self.ss("sync-tasks", "demo")
        self.ss("validate", "demo")

    def test_integrity_reports_changed_sections_and_their_referrers(self):
        self.ss("init", "demo")
        d = Path(".claude/specs/demo")
        (d / "requirements.md").write_text(self.REQS)
        (d / "design.md").write_text("# Design\n\n## Refund service\n\nCovers: US-1\n\n## Views\n\nCovers: US-2\n")
        (d / "tasks.md").write_text(TASKS_MD)
        self.ss("sync-tasks", "demo")
        self.ss("integrity", "demo", "--update")
        self.assertEqual(json.loads(self.ss("integrity", "demo", "--sections").stdout)["changed"], [])
        (d / "requirements.md").write_text(self.REQS.replace("SHALL store", "SHALL store per user"))
        sec = json.loads(self.ss("integrity", "demo", "--sections").stdout)
        self.assertEqual(sec["changed"], ["US-2"])
        self.assertEqual(sec["affected"], ["T-3", "design:Views"])
        r = self.ss("integrity", "demo", ok=False)
        self.assertIn("changed sections: US-2", r.stdout)

    # ------------------------------------------------------------ CI parity

    def test_test_lint_catches_each_ci_failure_class(self):
        self.make_spec()
        Path("tests").mkdir()
        Path("src/db").mkdir(parents=True)
        Path("src/ui").mkdir(parents=True)
        fx = {
            "tests/port.test.ts": "const db = connect('postgres://app:app@localhost:5434/app')\n",
            "tests/hostport.test.ts": "const url = `http://127.0.0.1:5434`\n",
            "tests/ids.test.ts": "const userId = '3f1c2a9e-1b2c-4d5e-8f90-123456789abc'\n",
            "tests/rows.test.ts": "import { db } from '../src/db/client'\nconst order = await db.query.orders.findFirst()\nexpect(order).toBeDefined()\n",
            "tests/clock.test.ts": "vi.useFakeTimers({ toFake: ['Date'] })\n",
            "tests/wait.test.ts": "jest.useFakeTimers()\nawait new Promise(r => setTimeout(r, 10))\n",
            "src/db/client.ts": "import { Pool } from 'pg'\nexport const pool = new Pool()\n",
            "src/shared.ts": "export { pool } from './db/client'\nexport const fmt = 1\n",
            "src/ui/Cart.tsx": "'use client'\nimport { fmt } from '@/shared'\n",
            "tests/good.test.ts": "const db = connect(process.env.DATABASE_URL)\nconst o = await db.insert(orders)\nawait db.query.orders.findFirst()\n",
            "src/ui/Safe.tsx": "'use client'\nimport React from 'react'\n",
        }
        for f, body in fx.items():
            Path(f).write_text(body)
        r = self.ss("test-lint", "demo", "--files", *fx, ok=False)
        for f, rule in [("port", "hardcoded-db-url"), ("hostport", "hardcoded-db-port"), ("ids", "hardcoded-seeded-id"),
                        ("rows", "depends-on-existing-rows"), ("clock", "partial-fake-clock"),
                        ("wait", "real-wait-under-fake-timers")]:
            self.assertIn(f"tests/{f}.test.ts", r.stdout)
            self.assertIn(rule, r.stdout)
        self.assertIn("src/ui/Cart.tsx: server-import-in-client: src/ui/Cart.tsx -> src/shared.ts -> src/db/client.ts -> pg", r.stdout)
        self.assertNotIn("good.test.ts", r.stdout)
        self.assertNotIn("Safe.tsx", r.stdout)
        self.ss("test-lint", "demo", "--files", "tests/good.test.ts", "src/ui/Safe.tsx")

    WORKFLOW = """name: ci
on: [push]
env:
  NODE_ENV: test
jobs:
  test:
    runs-on: ubuntu-latest
    env:
      DATABASE_URL: postgres://ci:ci@localhost:5432/ci
      TOKEN: ${{ secrets.TOKEN }}
    steps:
      - uses: actions/checkout@v4
      - name: Check env
        run: |
          test "$NODE_ENV" = test
          echo "$DATABASE_URL" > ci-url.txt
      - name: Uses step env
        env:
          EXTRA: "yes"  # quoted
        run: test "$EXTRA" = yes && test "$CI" = true
      - run: python -c "import sys; assert sys.version_info >= (3, 9)"
      - run: exit 3
      - run: echo never > never.txt
"""

    def test_ci_local_runs_workflow_steps_with_ci_env(self):
        self.make_spec()
        Path(".github/workflows").mkdir(parents=True)
        Path(".github/workflows/ci.yml").write_text(self.WORKFLOW)
        out = self.ss("ci-local", "demo", "--dry-run").stdout
        self.assertIn("skip 1: uses actions/checkout@v4", out)
        self.assertIn("would run 2: Check env", out)
        self.assertIn("secrets.TOKEN", out)
        self.assertIn("skip 2: Check env (--skip)", self.ss("ci-local", "demo", "--dry-run", "--skip", "^Check").stdout)
        r = self.ss("ci-local", "demo", "--port-map", "5432:5434", ok=False)
        self.assertEqual(Path("ci-url.txt").read_text().strip(), "postgres://ci:ci@localhost:5434/ci")
        self.assertIn("step 5", r.stdout)
        self.assertIn("exit 3", r.stdout)
        self.assertFalse(Path("never.txt").exists())
        self.assertTrue(Path(".claude/specs/demo/evidence/tests/ci-local-ci-test.txt").exists())
        Path(".github/workflows/ci.yml").write_text(self.WORKFLOW.replace("      - run: exit 3\n", ""))
        self.ss("ci-local", "demo")
        os.remove(".github/workflows/ci.yml")
        Path(".gitlab-ci.yml").write_text("test:\n  script: [true]\n")
        r = self.ss("ci-local", "demo", ok=False)
        self.assertEqual(r.returncode, 2)
        self.assertIn("unsupported CI: .gitlab-ci.yml", r.stdout)

    def test_ci_local_reports_unreachable_service(self):
        self.make_spec()
        Path(".github/workflows").mkdir(parents=True)
        Path(".github/workflows/ci.yml").write_text(
            "jobs:\n  t:\n    services:\n      postgres:\n        image: postgres:16\n        ports:\n          - 1:5432\n"
            "    steps:\n      - run: true\n")
        r = self.ss("ci-local", "demo", ok=False)
        self.assertIn("service postgres not reachable on localhost:1", r.stdout)

    # ------------------------------------------------------------ traceability, sub-specs

    def test_trace_matrix_and_gaps(self):
        self.ss("init", "demo")
        Path(".claude/specs/demo/requirements.md").write_text(self.REQS + "\n### US-3: Orphan\n\n1. x\n")
        Path(".claude/specs/demo/tasks.md").write_text(TASKS_MD)
        self.ss("sync-tasks", "demo")
        Path("src").mkdir()
        Path("tests").mkdir()
        Path("src/service.ts").write_text("export function greetUser() {}\n")
        Path("docs").mkdir()
        Path("docs/guide.md").write_text("Call greetUser to greet.\n")
        self.ss("set-task", "demo", "T-2", "--status", "completed", "--wired", "yes")
        self.ss("set-task", "demo", "T-1", "--status", "completed")
        out = self.ss("trace", "demo", "--write").stdout
        self.assertIn("| US-1 | high | T-1✓, T-2✓ | tests/service.test.ts | docs/guide.md |", out)
        self.assertIn("US-3: no task covers it", out)
        self.assertIn("US-2: tasks not done and wired: T-3", out)
        self.assertTrue(Path(".claude/specs/demo/traceability.md").exists())
        self.assertEqual(self.ss("trace", "demo", "--strict", ok=False).returncode, 1)

    def test_sub_spec_inherits_parent_decisions(self):
        self.ss("init", "pos")
        self.ss("decide", "pos", "add", "--text", "VAT included")  # OD-1 in the parent
        self.ss("init", "pos-refunds", "--parent", "pos")
        self.assertEqual(self.ss("decide", "pos-refunds", "add", "--text", "Refund within 30 days").stdout.strip(), "OD-2")
        self.ss("decide", "pos-refunds", "add", "--kind", "planner_default", "--text", "x")
        Path(".claude/specs/pos-refunds/requirements.md").write_text("Per OD-1 and OD-2\n")
        self.ss("decisions", "pos-refunds", "--check")
        self.assertIn("Inherited from pos: 1 approved decisions (OD-1)", self.ss("gate-sheet", "pos-refunds").stdout)
        self.ss("decide", "pos", "withdraw", "OD-1")
        r = self.ss("decisions", "pos-refunds", "--check", ok=False)
        self.assertIn("withdrawn decision OD-1", r.stdout)

    def test_migrate_decisions_from_old_tables(self):
        self.make_spec()
        self.ss("phase", "demo", "validated")
        Path(".claude/specs/demo/requirements.md").write_text(
            "# R\n\n## Owner decisions\n\n| ID | Decision | Status |\n|----|----------|--------|\n"
            "| OD-1 | Prices include VAT | approved |\n| ~~OD-2~~ | ~~Orders can be confidential~~ | withdrawn |\n"
            "\n## Planner defaults\n\n- **PD-1**: Soft-delete orders\n- PD-2 — Lists keep filters\n"
            "\n## Open questions\n\n| OQ-1 | Who can void? | open |\n| OD-3 |  |\n"
            "\n### US-1: Orders\n\n1. WHEN x (OD-1) THE SYSTEM SHALL y\n")
        out = self.ss("migrate-decisions", "demo", "--dry-run").stdout
        self.assertIn("would import 5: OD-1, OD-2, PD-1, PD-2, OQ-1", out)
        self.assertIn("could not parse", out)
        self.assertIn("OD-3", out)
        self.assertFalse(Path(".claude/specs/demo/decisions.json").exists())
        self.ss("migrate-decisions", "demo")
        ds = {d["id"]: d for d in json.loads(self.ss("decisions", "demo", "--json").stdout)}
        self.assertEqual({k: v["status"] for k, v in ds.items()},
                         {"OD-1": "approved", "OD-2": "withdrawn", "PD-1": "approved", "PD-2": "approved", "OQ-1": "proposed"})
        self.assertEqual(ds["OD-2"]["text"], "Orders can be confidential")
        self.assertIn("requirements.md:7", ds["OD-1"]["source"])
        self.assertIn("already in decisions.json", self.ss("migrate-decisions", "demo").stdout)
        self.ss("decisions", "demo", "--check", ok=False)  # OD-3 is referenced but undefined

    def test_schema_patterns_are_configurable(self):
        self.ss("init", "demo")
        late = TASKS_MD.replace("- **Files**: src/util.ts", "- **Files**: src/entities/order.entity.ts")
        Path(".claude/specs/demo/tasks.md").write_text(late.replace("- **Covers**: US-2", "- **Covers**: US-1"))
        self.ss("sync-tasks", "demo")
        self.ss("validate", "demo")  # not a schema path by default
        self.ss("set", "demo", "parallel.schema_patterns", '["\\\\.entity\\\\.ts$"]')
        self.assertIn("T-3 changes schema/contract file(s) src/entities/order.entity.ts but runs in wave 1", self.ss("validate", "demo", ok=False).stdout)

    def test_ci_local_matrix_first_combination(self):
        self.make_spec()
        Path(".github/workflows").mkdir(parents=True)
        Path(".github/workflows/ci.yml").write_text(
            "jobs:\n  t:\n    strategy:\n      matrix:\n        node: [20, 22]\n        db: ['pg']\n"
            "    env:\n      LABEL: node-${{ matrix.node }}\n    defaults:\n      run:\n        working-directory: sub\n"
            "    steps:\n      - run: echo \"$LABEL ${{ matrix.db }}\" > out.txt\n      - run: echo ${{ secrets.X }}\n")
        Path("sub").mkdir()
        out = self.ss("ci-local", "demo").stdout
        self.assertIn("matrix: node=20, db=pg", out)
        self.assertEqual(Path("sub/out.txt").read_text().strip(), "node-20 pg")
        self.assertIn("skip 2", out)
        self.assertIn("secrets.X", out)

    def test_entry_points_count_as_wired(self):
        self.ss("init", "demo")
        tasks = TASKS_MD.replace("- **Files**: src/util.ts", "- **Files**: app/cli.py").replace(
            "- **Files**: src/types.ts", "- **Files**: app/server.py")
        Path(".claude/specs/demo/tasks.md").write_text(tasks)
        self.ss("sync-tasks", "demo")
        Path("app").mkdir()
        Path("app/cli.py").write_text("def main():\n    return 0\n\ndef helper():\n    pass\n")
        Path("app/server.py").write_text("def serve():\n    pass\n\nif __name__ == '__main__':\n    serve()\n")
        Path("pyproject.toml").write_text('[project.scripts]\ndemo = "app.cli:main"\n')
        for tid in ("T-1", "T-3"):
            self.ss("set-task", "demo", tid, "--status", "completed", "--wired", "pending")
        out = self.ss("verify-wired", "demo", "T-1", "T-3", "--apply").stdout
        self.assertIn("pyproject.toml (app.cli:main)", out)
        self.assertIn("app/server.py (__main__ block)", out)
        st = self.state()
        self.assertEqual((st["tasks"]["T-1"]["wired"], st["tasks"]["T-3"]["wired"]), ("yes", "yes"))

    # ------------------------------------------------------------ framework entry files

    def wired_for(self, files, **contents):
        """verify-wired for T-3 owning `files` (created with one export each); returns (wired, output)."""
        Path(".claude/specs/demo/tasks.md").write_text(TASKS_MD.replace("- **Files**: src/util.ts", "- **Files**: " + ", ".join(files)))
        self.ss("sync-tasks", "demo")
        for i, f in enumerate(files):
            Path(f).parent.mkdir(parents=True, exist_ok=True)
            Path(f).write_text(contents.get(f"f{i}", f"export function Thing{i}() {{}}\n"))
        self.ss("set-task", "demo", "T-3", "--status", "completed", "--wired", "pending")
        out = self.ss("verify-wired", "demo", "T-3", "--apply", ok=False).stdout
        return self.state()["tasks"]["T-3"]["wired"], out

    def test_next_route_files_count_as_wired(self):
        self.ss("init", "demo")
        Path("package.json").write_text('{"dependencies": {"next": "15.0.0"}}')
        for f in ("src/app/(shop)/orders/[id]/page.tsx", "app/layout.tsx", "src/app/api/orders/route.ts", "src/pages/about.tsx", "middleware.ts"):
            wired, out = self.wired_for([f])
            self.assertEqual(wired, "yes", f)
            self.assertIn("framework entry file", out)
        self.assertEqual(self.wired_for(["app/x/page.tsx"], f0="export default () => null\n")[0], "yes")  # anonymous export

    def test_entry_file_does_not_hide_an_orphan_module(self):
        self.ss("init", "demo")
        Path("package.json").write_text('{"dependencies": {"next": "15.0.0"}}')
        self.assertEqual(self.wired_for(["app/a/page.tsx", "src/orphan.ts"])[0], "pending")
        self.assertEqual(self.wired_for(["app/a/page.tsx", "src/orphan.ts"], f0="import { Thing1 } from '@/orphan'\n")[0], "yes")

    def test_entry_patterns_need_next_or_configuration(self):
        self.ss("init", "demo")
        self.assertEqual(self.wired_for(["src/pages/about.tsx"])[0], "pending")  # no Next.js here: pages are imported by a router
        self.ss("set", "demo", "parallel.entry_patterns", '["^src/pages/.*\\\\.tsx$"]')
        self.assertEqual(self.wired_for(["src/pages/about.tsx"])[0], "yes")


    # ------------------------------------------------------------ placeholders in Files

    def validate_files(self, files):
        Path(".claude/specs/demo/tasks.md").write_text(TASKS_MD.replace("- **Files**: src/util.ts", f"- **Files**: {files}"))
        self.ss("sync-tasks", "demo")
        return self.ss("validate", "demo", ok=False)

    def test_validate_rejects_placeholders_in_files(self):
        self.ss("init", "demo")
        for f in ("docs/<NNNN>_x.md", "docs/NNNN_x.md", "docs/XXXX-x.md", "src/*.ts", "src/{{name}}.ts", "src/<feature>/a.ts"):
            r = self.validate_files(f"src/util.ts, {f}")
            self.assertEqual(r.returncode, 1, f)
            self.assertIn(f"T-3: Files entry '{f}'", r.stdout)
        for f in ("app/[id]/page.tsx", "app/[...slug]/page.tsx", "app/[[...all]]/page.tsx", "app/(shop)/@modal/page.tsx",
                  "docs/0042_x.md", "src/XXLButton.tsx", "routes/$id.tsx"):
            self.assertEqual(self.validate_files(f).returncode, 0, f)

    def test_placeholders_of_finished_tasks_do_not_block_a_running_spec(self):
        self.ss("init", "demo")
        self.assertEqual(self.validate_files("docs/<NNNN>_x.md").returncode, 1)
        self.ss("set-task", "demo", "T-3", "--status", "completed")
        self.ss("validate", "demo")


    # ------------------------------------------------------------ depends-on-existing-rows

    def rows_flagged(self, body, name="tests/x.test.tsx"):
        Path(name).parent.mkdir(parents=True, exist_ok=True)
        Path(name).write_text(body)
        return "depends-on-existing-rows" in self.ss("test-lint", "demo", "--files", name, ok=False).stdout

    def test_rows_rule_ignores_labels_comments_and_files_without_a_database(self):
        self.make_spec()
        Path("src/db").mkdir(parents=True)
        Path("src/db/client.ts").write_text("import { Pool } from 'pg'\nexport const db = new Pool()\n")
        self.assertFalse(self.rows_flagged("test('x', async () => { await user.click(screen.getByLabelText('Select row a')) })\n"))
        self.assertFalse(self.rows_flagged("// select the first row\nawait user.click(el)\n"))
        self.assertFalse(self.rows_flagged("await page.select('#a', 'b')\nconst q = z.object({}).select(x)\n"))  # no database import
        db = "import { db } from '../src/db/client'\n"
        self.assertFalse(self.rows_flagged(db + "// then select one: db.query.orders.findFirst()\n/* SELECT * FROM a */\nit('Select row a', () => {})\n"))
        self.assertFalse(self.rows_flagged("import type { Pool } from 'pg'\nconst a = list.findMany()\n"))
        self.assertFalse(self.rows_flagged("def test_a():\n    click('Select row a')\n", "tests/test_a.py"))

    def test_rows_rule_still_catches_real_reads(self):
        self.make_spec()
        Path("src/db").mkdir(parents=True)
        Path("src/db/client.ts").write_text("import { Pool } from 'pg'\nexport const db = new Pool()\n")
        for imp in ("import { db } from '../src/db/client'\n", "import { db } from '@/db/client'\n", "const { Pool } = require('pg')\n",
                    "import { PrismaClient } from '@prisma/client'\n"):
            for read in ("await db.query.orders.findFirst()", "await db.select().from(orders)", "await db.query('SELECT * FROM orders')",
                         "await db.query(\n  `select id from orders`)", "await db.execute(sql`select 1 from orders`)", "await sql<Row[]>`SELECT * FROM a`",
                         "await prisma.$queryRaw`SELECT 1 FROM a`"):
                self.assertTrue(self.rows_flagged(imp + read + "\n"), imp + read)
        self.assertTrue(self.rows_flagged("import psycopg2\ncur.execute('SELECT * FROM orders')\n", "tests/test_b.py"))
        self.assertTrue(self.rows_flagged('from app.db import conn\nconn.execute("""\n  SELECT * FROM orders""")\n', "tests/test_c.py"))
        self.assertFalse(self.rows_flagged("import { db } from '@/db/client'\nawait db.insert(o)\nawait db.query('SELECT * FROM o')\n"))


    # ------------------------------------------------------------ debugger attempts

    def test_only_debugger_runs_count_as_attempts(self):
        run = self.open_wave(gates='gates=("test:false")')
        self.write_types()
        (run / "wave-0-results.json").write_text(json.dumps([self.result("T-1", ["src/types.ts"])]))
        for _ in range(4):  # repeated after bookkeeping fixes
            out = self.ss("wave-finish", "demo", ok=False).stdout
            self.assertIn("attempt 1/2", out)
            self.assertNotIn("STOP", out)
        self.assertIn("wave-finish demo --after-debugger", out)  # the printed command does the counting
        self.assertIn("attempt 2/2", self.ss("wave-finish", "demo", "--after-debugger", ok=False).stdout)
        self.assertIn("attempt 2/2", self.ss("wave-finish", "demo", ok=False).stdout)
        self.assertIn("STOP: 2 debugger attempts used", self.ss("wave-finish", "demo", "--after-debugger", ok=False).stdout)
        self.ss("wave-commit", "demo", "--force", "--fail", "T-1")
        self.ss("wave-start", "demo")
        self.assertEqual(self.state()["execution"]["debugger_runs"], 0)

    def test_open_wave_of_an_older_version_starts_counting_at_zero(self):
        run = self.open_wave(gates='gates=("test:false")')
        self.write_types()
        (run / "wave-0-results.json").write_text(json.dumps([self.result("T-1", ["src/types.ts"])]))
        p = Path(".claude/specs/demo/state.json")
        st = self.state()
        st["execution"].pop("debugger_runs", None)
        st["execution"]["finish_attempts"] = 3
        p.write_text(json.dumps(st))
        self.assertIn("attempt 1/2", self.ss("wave-finish", "demo", ok=False).stdout)


    # ------------------------------------------------------------ gates on init

    def test_init_detects_gates(self):
        Path("package.json").write_text(json.dumps({"scripts": {"lint": "eslint .", "test": "jest"}}))
        self.assertIn("lint, test", self.ss("init", "demo").stdout)
        self.assertEqual(self.ss("gates", "demo").stdout.split("\n")[:2], ["lint:npm run lint", "test:npm test"])

    def test_init_survives_a_broken_manifest(self):
        Path("package.json").write_text("{ nope")
        self.assertIn("no quality gates", self.ss("init", "demo").stdout)

    def test_child_spec_inherits_the_parents_gates(self):
        Path("package.json").write_text(json.dumps({"scripts": {"test": "jest"}}))
        self.ss("init", "pos")
        init = Path(".claude/specs/pos/init.sh")
        init.write_text(init.read_text() + "\ngates=('test:echo \"$HOME\" `x` it'\"'\"'s' 'lint:true')\n")
        self.ss("init", "pos-a", "--parent", "pos")
        self.assertEqual(self.ss("gates", "pos-a").stdout, self.ss("gates", "pos").stdout)
        init.write_text("gates_off='docs only'\n")
        self.ss("init", "pos-b", "--parent", "pos")
        self.assertIn("docs only", self.ss("run-gates", "pos-b").stdout)

    def test_missing_gates_are_a_problem_unless_switched_off(self):
        run = self.open_wave(gates="")
        self.write_types()
        (run / "wave-0-results.json").write_text(json.dumps([self.result("T-1", ["src/types.ts"])]))
        r = self.ss("wave-finish", "demo", ok=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("no quality gates", r.stdout)
        self.assertIn("gates_off", r.stdout)
        self.assertNotIn("dispatch spec-debugger", r.stdout)
        self.ss("run-gates", "demo", "--only", "none", "--changed", "src/types.ts")  # secret scan alone (/spec-accept)
        init = Path(".claude/specs/demo/init.sh")
        init.write_text(init.read_text() + '\ngates_off="prototype, no tests yet"\n')
        self.assertIn("prototype, no tests yet", self.ss("wave-finish", "demo").stdout)


    def test_wave_args_name_the_run_dir_absolutely(self):
        run = self.open_wave()  # agents in worktrees save partial results there
        self.assertEqual(json.loads((run / "wave-0-args.json").read_text())["runDir"], str(run.resolve()))


    # ------------------------------------------------------------ gates that fail without a countable error

    def test_gate_that_fails_silently_is_not_a_pass(self):
        self.make_spec()
        init = Path(".claude/specs/demo/init.sh")
        base = init.read_text()

        def gate(cmd, *args, ok=True):
            init.write_text(base + f"\ngates=('test:{cmd}')\n")
            return self.ss("run-gates", "demo", *args, ok=ok)

        gate("true", "--baseline")
        self.assertIn("test: FAIL", gate("exit 1", "--wave", "0", ok=False).stdout)  # clean before, silent failure now
        gate("echo error a; echo error b; exit 1", "--baseline")
        self.assertIn("test: FAIL", gate("exit 137", "--wave", "0", ok=False).stdout)  # 2 known errors before, a crash now
        gate("echo error a; exit 1", "--wave", "0")  # fewer errors than the baseline still pass
        gate("exit 1", "--baseline")
        gate("exit 1", "--wave", "0")  # it failed the same silent way before the spec started
        self.assertIn("test: FAIL", gate("echo error a; exit 1", "--wave", "0", ok=False).stdout)


    # ------------------------------------------------------------ fast gates

    def set_gates(self, *gates, extra=""):
        self.ss("init", "demo")
        init = Path(".claude/specs/demo/init.sh")
        init.write_text(init.read_text() + "\ngates=(" + " ".join(f"'{g}'" for g in gates) + f")\n{extra}\n")

    def test_gates_run_at_the_same_time(self):
        # each gate waits for the other's file: this only passes when both run together
        wait = "for i in $(seq 100); do test -e {0} && exit 0; sleep 0.05; done; exit 1"
        self.set_gates("a:touch .git/a; " + wait.format(".git/b"), "b:touch .git/b; " + wait.format(".git/a"))
        out = self.ss("run-gates", "demo", "--wave", "0").stdout
        self.assertLess(out.index("a: PASS"), out.index("b: PASS"))  # reported in the configured order

    def test_gates_can_be_kept_serial(self):
        self.set_gates("a:sleep 0.2; touch .git/a", "b:test -e .git/a", extra="gates_serial=1")
        self.ss("run-gates", "demo", "--wave", "0")

    def test_gate_is_skipped_only_on_the_same_tree_and_command(self):
        self.set_gates("test:echo x >> .git/runs", "bad:echo x >> .git/bad; echo error; exit 1")
        runs = lambda f="runs": len(Path(f".git/{f}").read_text().split())
        Path("a.ts").write_text("1")
        self.ss("run-gates", "demo", "--wave", "0", ok=False)
        out = self.ss("run-gates", "demo", "--wave", "0", ok=False).stdout
        self.assertIn("test: PASS (same files as", out)
        self.assertEqual((runs(), runs("bad")), (1, 2))  # a failure is never remembered
        Path("a.ts").write_text("2")  # untracked file changed
        self.ss("run-gates", "demo", "--wave", "0", ok=False)
        self.assertEqual(runs(), 2)
        self.ss("run-gates", "demo", "--wave", "0", "--no-cache", ok=False)
        self.assertEqual(runs(), 3)
        init = Path(".claude/specs/demo/init.sh")
        init.write_text(init.read_text().replace("echo x >> .git/runs", "echo x  >> .git/runs"))
        self.ss("run-gates", "demo", "--wave", "0", ok=False)
        self.assertEqual(runs(), 4)

    def test_gate_that_changes_files_is_not_remembered(self):
        self.set_gates("fmt:echo x >> formatted.ts")
        self.ss("run-gates", "demo", "--wave", "0")
        self.assertNotIn("same files", self.ss("run-gates", "demo", "--wave", "0").stdout)

    def test_gate_timeout_is_a_failure(self):
        self.set_gates("slow:sleep 5")
        self.assertIn("slow: FAIL", self.ss("run-gates", "demo", "--wave", "0", "--timeout", "1", ok=False).stdout)


    def test_gates_with_the_same_name_do_not_hide_each_other(self):
        self.set_gates("test:echo error; exit 1", "test:true")
        for _ in range(2):
            out = self.ss("run-gates", "demo", "--wave", "0", ok=False).stdout
            self.assertIn("test: FAIL", out)
            self.assertIn("GATES FAILED", out)


    # ------------------------------------------------------------ one pipeline per task

    def test_task_diff_writes_only_the_tasks_change(self):
        run = self.open_wave()
        wargs = json.loads((run / "wave-0-args.json").read_text())
        self.assertEqual(wargs["root"], str(self.root.resolve()))
        self.assertEqual(wargs["isolation"], "worktree")
        self.assertIn("spec-state.py", wargs["cli"])
        self.write_types()
        Path("sibling.ts").write_text("other task\n")
        out = self.ss("task-diff", "demo", "T-1").stdout.strip()  # shared checkout: only files of the task
        self.assertEqual(out, str((run / "wave-0-T-1.diff").resolve()))
        self.assertIn("Greeting", Path(out).read_text())
        self.assertNotIn("other task", Path(out).read_text())
        self.ss("task-diff", "demo", "T-1", "--files", "sibling.ts")
        self.assertIn("other task", Path(out).read_text())
        wt = self.add_worktree("impl-T-1")
        (wt / "extra.ts").write_text("undeclared\n")  # own worktree: everything in it
        self.ss("task-diff", "demo", "T-1", "--checkout", str(wt))
        self.assertIn("undeclared", Path(out).read_text())
        self.assertNotIn("Greeting", Path(out).read_text())
        self.assertEqual([p.name for p in run.glob("*.diff")], ["wave-0-T-1.diff"])

    def test_wave_finish_stores_task_reviews_and_names_rejections(self):
        run = self.open_wave()
        self.write_types()
        (run / "wave-0-results.json").write_text(json.dumps([self.result("T-1", ["src/types.ts"],
            review={"verdict": "REJECTED", "report": "## T-1\nleaks data", "critical": [], "counts": {"critical": 0, "high": 1, "medium": 0}})]))
        self.assertIn("REVIEW: T-1 REJECTED", self.ss("wave-finish", "demo").stdout)
        self.assertIn("leaks data", Path(".claude/specs/demo/evidence/reviews/wave-0-tasks.md").read_text())


    def test_a_file_the_task_deletes_is_not_missing(self):
        run = self.open_wave()
        self.write_types()
        Path("src/old.ts").write_text("export const old = 1\n")
        self.commit_all("old file")
        pre = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        self.ss("set", "demo", "execution.pre_wave_sha", pre)
        self.ss("set", "demo", "tasks.T-1.files", '["src/types.ts", "src/old.ts"]')
        Path("src/old.ts").unlink()
        res = run / "wave-0-results.json"
        # deleted but not reported: still a failure, nobody said it was meant
        res.write_text(json.dumps([self.result("T-1", ["src/types.ts"])]))
        self.assertIn("declared files missing: src/old.ts", self.ss("wave-finish", "demo").stdout)
        self.ss("set-task", "demo", "T-1", "--status", "in_progress")
        res.write_text(json.dumps([self.result("T-1", ["src/types.ts", "src/old.ts"])]))
        r = self.ss("wave-finish", "demo")
        self.assertIn("failed: -", r.stdout)
        self.assertIn("deleted: src/old.ts", r.stdout)
        self.ss("wave-commit", "demo")
        self.assertEqual(subprocess.run(["git", "ls-files", "src/old.ts"], capture_output=True, text=True).stdout, "")

    def test_a_file_left_out_on_purpose_needs_a_reason(self):
        run = self.open_wave()
        self.write_types()
        self.ss("set", "demo", "tasks.T-1.files", '["src/types.ts", "src/extra.ts"]')
        res = run / "wave-0-results.json"
        res.write_text(json.dumps([self.result("T-1", ["src/types.ts"], not_created=[{"file": "src/extra.ts", "why": ""}])]))
        self.assertIn("declared files missing: src/extra.ts", self.ss("wave-finish", "demo").stdout)
        self.ss("set-task", "demo", "T-1", "--status", "in_progress")
        res.write_text(json.dumps([self.result("T-1", ["src/types.ts"], not_created=[{"file": "src/extra.ts", "why": "types.ts has it"}])]))
        r = self.ss("wave-finish", "demo")
        self.assertIn("failed: -", r.stdout)
        self.assertIn("not created: src/extra.ts (types.ts has it)", r.stdout)

    def test_rows_rule_follows_test_helpers_one_level(self):
        self.make_spec()
        for d in ("e2e/helpers", "tests", "src"):
            Path(d).mkdir(parents=True, exist_ok=True)
        Path("e2e/helpers/event.ts").write_text('import { db } from "@/db"\nexport const signedEvent = () => db.insert(events).values({})\n')
        Path("e2e/helpers/read.ts").write_text('export const count = () => db.select().from(events)\n')
        Path("src/service.ts").write_text('export const createdBy = () => db.insert(events)\n')
        body = 'import {{ db }} from "@/db"\nimport {{ x }} from "{}"\ntest("a", async () => {{ await x(); await db.select().from(events) }})\n'
        found = {}
        for n, imp in (("helper", "../e2e/helpers/event"), ("reader", "../e2e/helpers/read"), ("code", "../src/service")):
            Path(f"tests/{n}.test.ts").write_text(body.format(imp))
            found[n] = "depends-on-existing-rows" in self.ss("test-lint", "demo", "--files", f"tests/{n}.test.ts", ok=False).stdout
        # production code that writes proves nothing about the rows this test reads
        self.assertEqual(found, {"helper": False, "reader": True, "code": True})

    def test_server_actions_and_type_imports_are_fine_in_client_files(self):
        self.make_spec()
        Path("src").mkdir(exist_ok=True)
        Path("src/db.ts").write_text('import { Pool } from "pg"\nexport type Row = {}\nexport const db = new Pool()\n')
        Path("src/actions.ts").write_text('"use server"\nimport { db } from "./db"\nexport async function save() { return db }\n')
        Path("src/helper.ts").write_text('import { db } from "./db"\nexport const h = db\n')
        Path("src/ok.tsx").write_text('"use client"\nimport { save } from "./actions"\nimport type { Row } from "./db"\nexport const B = save\n')
        Path("src/bad.tsx").write_text('"use client"\nimport { h } from "./helper"\nexport const B = h\n')
        self.assertNotIn("server-import", self.ss("test-lint", "demo", "--files", "src/ok.tsx", ok=False).stdout)
        self.assertIn("src/bad.tsx: server-import-in-client", self.ss("test-lint", "demo", "--files", "src/bad.tsx", ok=False).stdout)

    def test_init_accepts_a_folder_without_spec_files(self):
        Path(".claude/specs/demo/run").mkdir(parents=True)
        Path(".claude/specs/demo/run/registry.md").write_text("facts\n")
        self.ss("init", "demo")
        self.assertEqual(Path(".claude/specs/demo/run/registry.md").read_text(), "facts\n")
        for f in ("requirements.md", "design.md", "tasks.md", "decisions.json"):  # one file of a spec is enough to refuse
            shutil.rmtree(".claude/specs/demo")
            Path(".claude/specs/demo").mkdir()
            Path(f".claude/specs/demo/{f}").write_text("mine\n")
            self.assertEqual(self.ss("init", "demo", ok=False).returncode, 1, f)
            self.assertEqual(Path(f".claude/specs/demo/{f}").read_text(), "mine\n")


    def test_a_task_that_only_deletes_needs_no_wiring(self):
        run = self.open_wave()
        Path("src").mkdir()
        Path("src/types.ts").write_text("export const old = 1\n")
        self.commit_all("old file")
        pre = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        self.ss("set", "demo", "execution.pre_wave_sha", pre)
        self.ss("set-task", "demo", "T-1", "--wired", "pending")
        Path("src/types.ts").unlink()
        (run / "wave-0-results.json").write_text(json.dumps([self.result("T-1", ["src/types.ts"])]))
        self.ss("wave-finish", "demo")
        self.assertEqual(self.state()["tasks"]["T-1"]["wired"], "n/a")

    def test_a_task_without_changes_needs_a_reason_and_a_review(self):
        run = self.open_wave()
        self.write_types()
        self.commit_all("already there")
        res = run / "wave-0-results.json"
        ok = {"verdict": "APPROVED", "report": "criteria hold", "critical": [], "counts": {}}
        for kw, passes in (({}, False), ({"no_change": "already there"}, False),
                           ({"no_change": "already there", "review": {**ok, "verdict": "NO_REVIEW"}}, False), ({"review": ok}, False),
                           ({"no_change": "already there", "review": ok}, True)):
            self.ss("set-task", "demo", "T-1", "--status", "in_progress")
            res.write_text(json.dumps([self.result("T-1", [], **kw)]))
            out = self.ss("wave-finish", "demo", ok=False).stdout
            self.assertEqual("failed: -" in out, passes, f"{kw}\n{out}")
        self.assertIn("T-1 needed no change: already there", out)


    RUNNER = """import os, pathlib, sys
bad = 0
for f in sys.argv[1:]:
    text = pathlib.Path(f).read_text()
    with open('.git/runs', 'a') as fh: fh.write(f"{os.environ['SPEC_TEST_DB']} {f}\\n")
    if 'RED' in text or ('CROWD' in text and len(sys.argv) > 2):
        bad = 1
        if 'QUIET' not in text: print('FAIL', f)
sys.exit(bad)
"""

    def groups_spec(self, extra="", groups=2):
        """Wave 0 open; tests/ has files that name src/types.ts and one that does not."""
        run = self.open_wave(gates=f"""gates=("lint:true" "test:touch .git/full-suite")
test_files_cmd="python3 .git/runner.py"
test_groups={groups}
test_setup='echo "+ $SPEC_TEST_DB" >> .git/dbs'
test_teardown='echo "- $SPEC_TEST_DB" >> .git/dbs'
{extra}""")
        Path(".git/runner.py").write_text(self.RUNNER)
        Path("tests").mkdir()
        Path("tests/other.test.ts").write_text("import x from '../src/other'\n")
        Path("tests/a.test.ts").write_text("import { G } from '../src/types'\n")
        Path("tests/b.test.ts").write_text("import { G } from '@/types'\n")
        Path("tests/typeset.test.ts").write_text("import { G } from '@/types-old'\n")
        self.commit_all("tests")
        head = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        self.ss("set", "demo", "execution.pre_wave_sha", head)
        self.write_types()
        self.results = run / "wave-0-results.json"
        ok = {"verdict": "APPROVED", "report": "fine", "critical": [], "findings": [], "counts": {}}
        self.results.write_text(json.dumps([self.result("T-1", ["src/types.ts"], review=ok)]))
        return run

    def test_related_tests_run_in_groups_with_their_own_database(self):
        self.groups_spec()
        self.assertEqual(self.ss("run-tests", "demo", "--list").stdout.split(), ["tests/a.test.ts", "tests/b.test.ts"])
        out = self.ss("wave-finish", "demo").stdout
        self.assertIn("test: deferred to the last wave", out)
        self.assertIn("tests: PASS", out)
        self.assertFalse(Path(".git/full-suite").exists())
        runs = [x.split() for x in Path(".git/runs").read_text().splitlines()]
        self.assertEqual(sorted(f for _, f in runs), ["tests/a.test.ts", "tests/b.test.ts"])
        self.assertEqual(len({db for db, _ in runs}), 2)
        dbs = Path(".git/dbs").read_text().splitlines()
        self.assertEqual(sorted(x[2:] for x in dbs if x[0] == "+"), sorted(x[2:] for x in dbs if x[0] == "-"))
        self.ss("run-gates", "demo")  # asked for by hand: nothing is deferred
        self.assertTrue(Path(".git/full-suite").exists())

    def test_the_last_wave_runs_everything(self):
        self.groups_spec()
        for t in ("T-2", "T-3"):
            self.ss("set-task", "demo", t, "--status", "completed", "--wired", "yes")
        for t in self.state()["tasks"]:
            if t != "T-1":
                self.ss("set-task", "demo", t, "--status", "completed", "--wired", "yes")
        self.assertNotIn("deferred", self.ss("wave-finish", "demo").stdout)
        self.assertTrue(Path(".git/full-suite").exists())

    def test_unstable_tests_are_never_a_pass_and_real_failures_stay(self):
        self.groups_spec(groups=1)
        a, b = Path("tests/a.test.ts"), Path("tests/b.test.ts")
        clean = a.read_text()
        a.write_text(clean + "// CROWD\n")
        r = self.ss("run-tests", "demo")
        self.assertIn("tests: UNSTABLE", r.stdout)
        out = self.ss("wave-finish", "demo").stdout
        self.assertIn("tests: UNSTABLE, not a clean pass (tests/a.test.ts)", out)
        self.assertNotIn("tests: PASS", out)
        self.assertIn("UNSTABLE", self.ss("wave-finish", "demo").stdout)  # not remembered as passed
        # one file fails by chance and names itself, the other really fails without naming itself
        b.write_text(b.read_text() + "// RED QUIET\n")
        r = self.ss("run-tests", "demo", ok=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAILED: tests/b.test.ts", r.stdout)

    def test_failed_test_setup_is_a_failure(self):
        self.groups_spec(extra="test_setup='false'")
        r = self.ss("run-tests", "demo", ok=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("test_setup failed", r.stdout)
        self.assertFalse(Path(".git/runs").exists())

    def test_known_red_is_left_out_until_its_task(self):
        self.groups_spec()
        a = Path("tests/a.test.ts")
        a.write_text(a.read_text() + "// RED\n")
        self.assertIn("gates failed", self.ss("wave-finish", "demo", ok=False).stdout)
        for bad in (["--task", "T-1", "--why", "x"], ["--task", "T-99", "--why", "x"], ["--task", "T-2"]):
            self.assertEqual(self.ss("known-red", "demo", "--add", str(a), *bad, ok=False).returncode, 1, bad)
        self.ss("known-red", "demo", "--add", str(a), "--task", "T-2", "--why", "needs greet")
        self.ss("wave-finish", "demo")
        self.assertNotIn(str(a), Path(".git/runs").read_text().splitlines()[-1])
        self.ss("wave-commit", "demo", "--include", str(a))
        self.ss("wave-start", "demo")  # T-2 is in this wave: the file must be green now
        self.assertIn(str(a), self.ss("run-tests", "demo", "--files", str(a), "--list").stdout)
        Path("src/service.ts").write_text("export const greet = 1\n")
        a.write_text("import { greet } from '../src/service'\n// RED\n")
        init = Path(".claude/specs/demo/init.sh")
        init.write_text(init.read_text() + '\ngates=("lint:true")\n')  # without a full "test" gate the last wave runs all files
        r = self.ss("run-gates", "demo", "--defer", ok=False)
        self.assertIn("tests: FAIL", r.stdout)
        self.ss("set", "demo", "execution.current_batch", "[]")
        for t in self.state()["tasks"]:
            self.ss("set-task", "demo", t, "--status", "completed", "--wired", "yes")
        r = self.ss("complete", "demo", ok=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("still red on purpose: tests/a.test.ts", r.stdout)

    def test_known_red_covers_type_errors_of_that_file_only(self):
        self.groups_spec()
        Path("src/caller.ts").write_text("greet(1)\n")
        init = Path(".claude/specs/demo/init.sh")
        init.write_text(init.read_text() + '\ngates=("types:cat .git/tsc; false")\ntest_files_cmd=""\n')
        self.ss("known-red", "demo", "--add", "src/caller.ts", "--task", "T-2", "--why", "signature changes")
        Path(".git/tsc").write_text("src/caller.ts(1,2): error TS2554: Expected 2\nnpm error code 2\n")
        self.assertIn("types: PASS (2 errors, all in files that are red on purpose)", self.ss("run-gates", "demo").stdout)
        Path(".git/tsc").write_text("src/caller.ts(1,2): error TS2554: Expected 2\nsrc/new.ts(1,2): error TS1\n")
        self.assertIn("types: FAIL", self.ss("run-gates", "demo", "--no-cache", ok=False).stdout)

    def workflow_output(self, **review):
        """What the Workflow tool leaves on disk, with the review of T-1 changed."""
        res = json.loads(self.results.read_text())
        res[0]["review"].update(review)
        out = Path(".git/wf.output")
        out.write_text(json.dumps({"summary": "s", "result": res, "totalTokens": 1234}))
        self.results.unlink()
        return str(out)

    def test_wave_close_commits_and_opens_the_next_wave(self):
        run = self.groups_spec()
        out = self.workflow_output()
        r = self.ss("wave-close", "demo", "--results", out)
        self.assertLessEqual(len(r.stdout.splitlines()), 20)
        self.assertIn("wave 0", r.stdout.splitlines()[0])
        self.assertIn("wave 1:", r.stdout)
        st = self.state()
        self.assertEqual(st["tasks"]["T-1"]["status"], "completed")
        self.assertEqual(st["execution"]["current_batch"], ["T-2", "T-3"])
        self.assertEqual(st["execution"]["total_tokens"], 1234)
        self.assertTrue((run / "wave-1-args.json").exists())

    def test_wave_close_stops_on_problems_and_open_reviews(self):
        self.groups_spec()
        head = lambda: subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout
        before = head()
        out = self.workflow_output(verdict="REJECTED")
        r = self.ss("wave-close", "demo", "--results", out, ok=False)
        self.assertEqual((r.returncode, head()), (2, before))
        self.assertIn("T-1 REJECTED", r.stdout)
        a = Path("tests/a.test.ts")
        clean = a.read_text()
        a.write_text(clean + "// RED\n")
        r = self.ss("wave-close", "demo", "--reviewed", ok=False)
        self.assertEqual((r.returncode, head()), (1, before))
        self.assertIn("NEXT:", r.stdout)
        self.assertLessEqual(len(r.stdout.splitlines()), 20)
        a.write_text(clean)
        self.ss("wave-close", "demo", "--reviewed", "--no-start")
        self.assertNotEqual(head(), before)
        self.assertEqual(self.state()["execution"]["current_batch"], [])
        self.assertEqual(self.state()["execution"]["total_tokens"], 1234)  # booked once

    def test_wave_close_keeps_the_wave_review_for_high_risk(self):
        self.groups_spec()
        self.ss("set", "demo", "tasks.T-1.risk", "high")
        r = self.ss("wave-close", "demo", ok=False)
        self.assertEqual(r.returncode, 2)
        self.assertIn("High risk needs the wave review: T-1", r.stdout)
        res = json.loads(self.results.read_text())
        del res[0]["review"]
        self.results.write_text(json.dumps(res))
        self.assertIn("T-1 NO_REVIEW", self.ss("wave-close", "demo", ok=False).stdout)

    def test_rules_and_review_findings_reach_the_next_wave(self):
        run = self.groups_spec()
        Path(".claude/specs/rules.md").write_text("- Money is cents.\n")
        Path(".claude/specs/demo/rules.md").write_text("- Only shadcn parts.\n")
        find = [{"severity": "HIGH", "title": "errors swallowed", "where": "a", "fix": "b"}, {"severity": "HIGH", "title": "Errors  swallowed", "where": "c", "fix": "d"},
                {"severity": "LOW", "title": "naming", "where": "a", "fix": "b"}]
        self.ss("wave-close", "demo", "--results", self.workflow_output(findings=find))
        args = json.loads((run / "wave-1-args.json").read_text())
        self.assertEqual(args["news"], "- [HIGH] errors swallowed")
        for part in ("Money is cents", "Only shadcn parts", "run-tests demo --files"):
            self.assertIn(part, args["rules"])

    def test_finish_shows_what_was_not_run_or_checked(self):
        self.groups_spec()
        res = json.loads(self.results.read_text())
        res[0].update(not_run=["e2e: no browser"], not_checked=["390 px layout"], red_until=[{"file": "tests/a.test.ts", "task": "T-2", "why": "greet"}])
        self.results.write_text(json.dumps(res))
        out = self.ss("wave-finish", "demo").stdout
        self.assertIn("not run T-1: e2e: no browser", out)
        self.assertIn("not checked T-1: 390 px layout", out)
        self.assertIn("known-red demo --add tests/a.test.ts --task T-2", out)

    def test_workspaces_do_not_share_branch_database_or_migration(self):
        self.open_wave()
        self.ss("wave-rollback", "demo")
        Path("drizzle").mkdir()
        Path("drizzle/0041_x.sql").write_text("select 1;\n")
        Path(".env.local").write_text("A=1\n")
        Path(".gitignore").write_text(".env.local\n")
        for n in ("one", "two"):
            self.ss("init", n)
            init = Path(f".claude/specs/{n}/init.sh")
            init.write_text(init.read_text() + '\nmigrations=drizzle\nworkspace_copy=".env.local"\nworkspace_setup="touch ready"\n')
        self.commit_all("specs")
        Path(".claude/specs/one/design.md").write_text("not committed yet\n")
        got = {}
        for n in ("one", "two"):
            d = Path(tempfile.mkdtemp()) / n
            self.addCleanup(shutil.rmtree, d.parent, True)
            self.ss("workspace", n, "--dir", str(d))
            got[n] = json.loads((d / f".claude/specs/{n}/state.json").read_text())["execution"]["workspace"]
            self.assertTrue((d / "ready").exists() and (d / ".env.local").exists())
        self.assertEqual([got[n]["migration"] for n in got], ["0042", "0043"])
        self.assertEqual([got[n]["branch"] for n in got], ["spec/one", "spec/two"])
        self.assertEqual([got[n]["db_prefix"] for n in got], ["one_", "two_"])
        self.assertEqual((Path(got["one"]["path"]) / ".claude/specs/one/design.md").read_text(), "not committed yet\n")
        self.assertEqual(self.ss("workspace", "one", ok=False).returncode, 1)
        self.assertIn("migration 0043", self.ss("workspace", "--list").stdout)


if __name__ == "__main__":
    unittest.main()
