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
const [file, argsJson] = process.argv.slice(1)
const src = fs.readFileSync(file, 'utf8').replace(/^export const meta/m, 'const meta')
const calls = []
const agent = async (prompt, opts) => {
  calls.push({ label: opts.label, agentType: opts.agentType, isolation: opts.isolation || null, prompt })
  if (opts.label.startsWith('impl:')) return { task: opts.label.slice(5), failed: false, committed: true, files_changed: ['x'] }
  if (opts.label.startsWith('test:')) return { task: opts.label.slice(5), verdict: 'VERIFIED', evidence: '' }
  return { verdict: 'APPROVED', report: prompt, critical: [], counts: { critical: 0, high: 0, medium: 0 }, rejected_tasks: [] }
}
const parallel = fns => Promise.all(fns.map(f => f()))
const run = new Function('args', 'agent', 'parallel', 'log', 'return (async () => {' + src + '})()')
run(JSON.parse(argsJson), agent, parallel, () => {}).then(result => console.log(JSON.stringify({ result, calls })))
"""


@unittest.skipUnless(shutil.which("node"), "node not installed")
class WorkflowTest(unittest.TestCase):
    def run_wf(self, name, args):
        r = subprocess.run(["node", "-e", HARNESS, str(PLUGIN / "workflows" / name), json.dumps(args)],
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
