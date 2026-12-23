"""Run workflows/*.js under node with stub agent()/parallel()/log() to check fan-out and risk handling.

Skipped when node is not installed.
"""
import json
import shutil
import subprocess
import unittest
from pathlib import Path

PLUGIN = Path(__file__).resolve().parent.parent
HARNESS = r"""
const fs = require('fs')
const [file, argsJson, stubsJson] = process.argv.slice(1)
const stubs = JSON.parse(stubsJson)
const src = fs.readFileSync(file, 'utf8').replace(/^export const meta/m, 'const meta')
const calls = []
const agent = async (prompt, opts) => {
  calls.push({ label: opts.label, agentType: opts.agentType, isolation: opts.isolation || null, prompt })
  const stub = (stubs[opts.label] || []).shift()   // outcome of this call: 'throw', 'null' or fields to merge
  if (stub === 'throw') throw new Error('max turns')
  if (stub === 'null') return null
  if (stub && stub.verdict) return { report: 'r', critical: [], counts: { critical: 0, high: 0, medium: 0 }, ...stub }
  if (stub) return { task: opts.label.split(':')[1], failed: true, committed: false, files_changed: [], ...stub }
  if (/^(impl|fix):/.test(opts.label)) return { task: opts.label.split(':')[1], failed: false, committed: true, files_changed: ['x'] }
  if (opts.label.startsWith('test:')) return { task: opts.label.slice(5), verdict: 'VERIFIED', evidence: '' }
  return { verdict: 'APPROVED', report: prompt, critical: [], counts: { critical: 0, high: 0, medium: 0 }, rejected_tasks: [] }
}
const finished = []
const timed = async (prompt, opts) => {
  if ((stubs[opts.label] || [])[0]?.slow) { await new Promise(r => setTimeout(r, 50)) }
  const r = await agent(prompt, opts); finished.push(opts.label); return r
}
const parallel = fns => Promise.all(fns.map(f => f().catch(() => null)))
const run = new Function('args', 'agent', 'parallel', 'log', 'return (async () => {' + src + '})()')
run(JSON.parse(argsJson), timed, parallel, () => {}).then(result => console.log(JSON.stringify({ result, calls, finished })))
"""


@unittest.skipUnless(shutil.which("node"), "node not installed")
class WorkflowTest(unittest.TestCase):
    def run_wf(self, name, args, stubs=None):
        r = subprocess.run(["node", "-e", HARNESS, str(PLUGIN / "workflows" / name), json.dumps(args), json.dumps(stubs or {})],
                           capture_output=True, text=True, check=True)
        return json.loads(r.stdout)

    def test_wave_isolates_only_parallel_groups_and_runs_sequential_last(self):
        tasks = {t: {"block": f"### {t}", "files": [f"{t}.ts"], "wireInto": "", "risk": "normal"} for t in ("T-1", "T-2", "T-3")}
        out = self.run_wf("wave.js", {"spec": "s", "wave": 0, "groups": [["T-1", "T-2"]], "sequential": ["T-3"],
                                      "tasks": tasks, "summary": "S", "manifest": "", "lessons": "", "fullSpec": ""})
        self.assertEqual([c["label"] for c in out["calls"]], ["impl:T-1", "impl:T-2", "impl:T-3"])
        self.assertEqual([c["isolation"] for c in out["calls"]], ["worktree", "worktree", None])
        self.assertIn("Do NOT touch any other file", out["calls"][0]["prompt"])
        self.assertEqual(len(out["result"]), 3)

    def wave_args(self, groups, sequential=()):
        ids = [t for g in groups for t in g] + list(sequential)
        return {"spec": "s", "wave": 2, "groups": groups, "sequential": list(sequential), "runDir": "/repo/.claude/specs/s/run",
                "tasks": {t: {"block": f"### {t}", "files": [f"{t}.ts"]} for t in ids},
                "summary": "S", "manifest": "", "lessons": "", "fullSpec": ""}

    def test_wave_continues_an_implementer_that_stopped_without_a_report(self):
        for outcome in ("throw", "null", {"incomplete": True}):
            out = self.run_wf("wave.js", self.wave_args([["T-1", "T-2"]], ["T-3"]), {"impl:T-1": [outcome], "impl:T-3": [outcome]})
            self.assertEqual(sorted(c["label"] for c in out["calls"]),
                             ["impl:T-1", "impl:T-1:continue", "impl:T-2", "impl:T-3", "impl:T-3:continue"])
            partial = "/repo/.claude/specs/s/run/wave-2-partial-impl-T-1.md"
            first, again = [c for c in out["calls"] if c["label"].startswith("impl:T-1")]
            self.assertIn(partial, first["prompt"])
            self.assertIn(partial, again["prompt"])
            self.assertIn("stopped before it reported", again["prompt"])
            self.assertEqual([(r["task"], r["failed"]) for r in out["result"]], [("T-1", False), ("T-2", False), ("T-3", False)])

    def test_wave_gives_up_after_one_continuation(self):
        out = self.run_wf("wave.js", self.wave_args([["T-1"]]), {"impl:T-1": ["throw"], "impl:T-1:continue": ["throw"]})
        self.assertEqual(len(out["calls"]), 2)
        self.assertTrue(out["result"][0]["failed"])
        self.assertIn("wave-2-partial-impl-T-1.md", out["result"][0]["notes"])

    def pipeline_args(self, groups, sequential=(), **kw):
        a = self.wave_args(groups, sequential)
        a.update({"root": "/repo", "pre": "abc123", "cli": "python3 /p/spec-state.py", "designPath": "/repo/.claude/specs/s/design.md",
                  "isolation": "worktree", **kw})
        return a

    def test_pipeline_reviews_each_task_and_fixes_rejections(self):
        out = self.run_wf("wave.js", self.pipeline_args([["T-1", "T-2"]]), {"review:T-1": [{"verdict": "REJECTED", "report": "F-1 bug"}]})
        labels = [c["label"] for c in out["calls"]]
        self.assertEqual(sorted(labels), ["fix:T-1", "impl:T-1", "impl:T-2", "review:T-1", "review:T-1:again", "review:T-2"])
        by = {c["label"]: c for c in out["calls"]}
        self.assertIn("/repo/.claude/specs/s/run/wave-2-T-1.diff", by["review:T-1"]["prompt"])
        self.assertIn("T-2.ts", by["review:T-1"]["prompt"])  # files of the sibling task
        self.assertIn("F-1 bug", by["fix:T-1"]["prompt"])
        self.assertIsNone(by["fix:T-1"]["isolation"])  # it works in the implementer's worktree
        self.assertEqual({r["task"]: r["review"]["verdict"] for r in out["result"]}, {"T-1": "APPROVED", "T-2": "APPROVED"})
        for c in out["calls"]:
            self.assertIn("/repo", c["prompt"])

    def test_pipeline_does_not_wait_for_the_slowest_task(self):
        out = self.run_wf("wave.js", self.pipeline_args([["T-1", "T-2"]]), {"impl:T-2": [{"slow": True, "failed": False}]})
        labels = [c["label"] for c in out["calls"]]
        self.assertLess(labels.index("review:T-1"), labels.index("review:T-2"))
        self.assertEqual(out["finished"][:3], ["impl:T-1", "review:T-1", "impl:T-2"])

    def test_pipeline_skips_low_risk_and_reports_a_silent_reviewer(self):
        a = self.pipeline_args([["T-1", "T-2"]])
        a["tasks"]["T-1"]["risk"] = "low"
        out = self.run_wf("wave.js", a, {"review:T-2": ["throw"], "review:T-2:retry": ["null"]})
        self.assertEqual({r["task"]: r["review"]["verdict"] for r in out["result"]}, {"T-1": "SKIPPED_LOW_RISK", "T-2": "NO_REVIEW"})

    def test_pipeline_fixes_findings_of_an_approved_task(self):
        found = {"verdict": "APPROVED", "report": "NaN stock", "counts": {"critical": 0, "high": 0, "medium": 1}}
        out = self.run_wf("wave.js", self.pipeline_args([["T-1", "T-2"]]), {"review:T-1": [found]})
        self.assertEqual(sorted(c["label"] for c in out["calls"]), ["fix:T-1", "impl:T-1", "impl:T-2", "review:T-1", "review:T-1:again", "review:T-2"])

    def test_low_findings_are_fixed_without_a_second_look(self):
        low = {"verdict": "APPROVED", "findings": [{"severity": "LOW", "title": "t", "where": "w", "fix": "f"}]}
        out = self.run_wf("wave.js", self.pipeline_args([["T-1"]]), {"review:T-1": [low]})
        self.assertEqual([c["label"] for c in out["calls"]], ["impl:T-1", "review:T-1", "fix:T-1"])

    def test_light_review_only_where_the_task_says_so_and_never_for_high_risk(self):
        args = self.pipeline_args([["T-1", "T-2", "T-3"]])
        for t in ("T-1", "T-2"):
            args["tasks"][t]["block"] += "\n- **Review**: light\n"
        args["tasks"]["T-2"]["risk"] = "high"
        out = self.run_wf("wave.js", args)
        self.assertEqual(sorted(c["label"] for c in out["calls"] if c["label"].startswith("review")), ["review:T-2", "review:T-3"])
        self.assertEqual(out["result"][0]["review"]["verdict"], "SKIPPED_LIGHT")

    def test_rules_reach_every_prompt_and_news_the_implementer(self):
        args = {**self.pipeline_args([["T-1"]]), "rules": "- MONEY-IS-CENTS", "news": "- ERRORS-SWALLOWED"}
        rejected = {"verdict": "REJECTED", "counts": {"critical": 0, "high": 1, "medium": 0}}
        out = self.run_wf("wave.js", args, {"review:T-1": [rejected]})
        self.assertEqual(len(out["calls"]), 4)
        for c in out["calls"]:
            self.assertIn("MONEY-IS-CENTS", c["prompt"], c["label"])
        self.assertIn("ERRORS-SWALLOWED", out["calls"][0]["prompt"])

    def test_a_broken_pipeline_keeps_its_task_in_the_results(self):
        out = self.run_wf("wave.js", self.pipeline_args([["T-1", "T-2"]]), {"review:T-1": [{"verdict": "REJECTED", "critical": None}]})
        self.assertEqual([(r["task"], r["failed"]) for r in out["result"]], [("T-1", True), ("T-2", False)])

    def test_shared_checkout_uses_no_worktrees_and_no_commits(self):
        out = self.run_wf("wave.js", self.pipeline_args([["T-1", "T-2"]], isolation="shared"))
        impl = [c for c in out["calls"] if c["label"].startswith("impl:")]
        self.assertEqual([c["isolation"] for c in impl], [None, None])
        self.assertIn("Do NOT commit", impl[0]["prompt"])

    def test_wave_review_after_task_reviews_only_for_high_risk(self):
        base = {"taskReviews": True, "diffPath": "/r/w.diff", "designPath": "/r/design.md"}
        self.assertEqual(self.run_wf("verify.js", {**self.verify_args({"T-1": "normal"}, team=False), **base})["calls"], [])
        out = self.run_wf("verify.js", {**self.verify_args({"T-1": "high", "T-2": "normal"}, team=False), **base})
        self.assertEqual([c["label"] for c in out["calls"]], ["review:wave-1"])
        self.assertIn("/r/w.diff", out["calls"][0]["prompt"])

    def test_verify_never_drops_a_silent_tester(self):
        args = {**self.verify_args({"T-1": "normal", "T-2": "normal"}), "runDir": "/r"}
        out = self.run_wf("verify.js", args, {"test:T-1": ["throw"], "test:T-2": ["null"], "test:T-2:continue": ["null"]})
        self.assertEqual({t["task"]: t["verdict"] for t in out["result"]["tests"]}, {"T-1": "VERIFIED", "T-2": "NO_REPORT"})

    def verify_args(self, risks, team=True):
        return {"spec": "s", "wave": 1, "ids": list(risks), "team": team, "diff": "", "wiringEvidence": "", "design": "",
                "tasks": {t: {"block": f"### {t}", "risk": r} for t, r in risks.items()}}

    def test_verify_skips_testers_and_review_for_low_risk_waves(self):
        out = self.run_wf("verify.js", self.verify_args({"T-1": "low", "T-2": "low"}))
        self.assertEqual(out["calls"], [])
        self.assertEqual(out["result"]["review"]["verdict"], "APPROVED")
        self.assertIn("low risk", out["result"]["review"]["report"])

    def test_verify_review_depth_follows_risk(self):
        out = self.run_wf("verify.js", self.verify_args({"T-1": "low", "T-2": "high", "T-3": "normal"}))
        labels = [c["label"] for c in out["calls"]]
        self.assertEqual(labels, ["test:T-2", "test:T-3", "review:wave-1"])
        review = out["calls"][-1]["prompt"]
        self.assertIn("Deep (high-risk stories", review)
        self.assertRegex(review, r"Deep .*T-2")
        self.assertRegex(review, r"Normal: T-3")
        self.assertRegex(review, r"Light .*T-1")

    def test_verify_without_team_mode_runs_only_the_reviewer(self):
        out = self.run_wf("verify.js", self.verify_args({"T-1": "normal"}, team=False))
        self.assertEqual([c["label"] for c in out["calls"]], ["review:wave-1"])


if __name__ == "__main__":
    unittest.main()
