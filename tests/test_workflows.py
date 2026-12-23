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
  if (stub) return { task: opts.label.split(':')[1], failed: true, committed: false, files_changed: [], ...stub }
  if (opts.label.startsWith('impl:')) return { task: opts.label.slice(5), failed: false, committed: true, files_changed: ['x'] }
  if (opts.label.startsWith('test:')) return { task: opts.label.slice(5), verdict: 'VERIFIED', evidence: '' }
  return { verdict: 'APPROVED', report: prompt, critical: [], counts: { critical: 0, high: 0, medium: 0 }, rejected_tasks: [] }
}
const parallel = fns => Promise.all(fns.map(f => f().catch(() => null)))
const run = new Function('args', 'agent', 'parallel', 'log', 'return (async () => {' + src + '})()')
run(JSON.parse(argsJson), agent, parallel, () => {}).then(result => console.log(JSON.stringify({ result, calls })))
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
