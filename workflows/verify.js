export const meta = {
  name: 'spec-verify',
  description: 'Team mode: an independent spec-tester per implemented task, then one spec-reviewer over the whole wave',
  phases: [{ title: 'Test', detail: 'one tester per task, in parallel' }, { title: 'Review', detail: 'one Opus reviewer for the wave' }],
}

// args: { spec, wave, tasks: { [id]: { block, handoff, risk } }, ids: [taskId], diff, wiringEvidence, design, team: boolean,
//         runDir: absolute path of the spec's run/ folder, root: main checkout,
//         rules: project rules for every prompt (from the args file, may be missing),
//         diffPath, designPath: files to read instead of the texts diff and design,
//         taskReviews: true when wave.js already reviewed each task; then only a wave with high-risk stories is reviewed here }
// risk (from the story tiers): high -> deep review; normal -> normal review; low -> no tester, no reviewer
// (gates, test-lint and wiring in wave-finish already cover it).

const TEST = {
  type: 'object',
  properties: {
    task: { type: 'string' },
    verdict: { type: 'string', enum: ['VERIFIED', 'WIRING_FAIL', 'FUNCTIONAL_FAIL', 'NO_REPORT'], description: 'NO_REPORT: you ran out of turns before a verdict' },
    evidence: { type: 'string', description: 'commands run and their output summaries' },
    failures: { type: 'array', items: { type: 'string' } },
    test_files: { type: 'array', items: { type: 'string' } },
  },
  required: ['task', 'verdict', 'evidence'],
}

const REVIEW = {
  type: 'object',
  properties: {
    verdict: { type: 'string', enum: ['APPROVED', 'REJECTED'] },
    report: { type: 'string', description: 'full markdown report in the spec-reviewer format' },
    critical: { type: 'array', items: { type: 'object', properties: { title: { type: 'string' }, file: { type: 'string' }, fix: { type: 'string' } }, required: ['title', 'file', 'fix'] } },
    counts: { type: 'object', properties: { critical: { type: 'integer' }, high: { type: 'integer' }, medium: { type: 'integer' } }, required: ['critical', 'high', 'medium'] },
    rejected_tasks: { type: 'array', items: { type: 'string' } },
    human_review: { type: 'string' },
  },
  required: ['verdict', 'report', 'critical', 'counts', 'rejected_tasks'],
}

const riskOf = id => args.tasks[id].risk || 'normal'
const reviewed = args.ids.filter(id => riskOf(id) !== 'low')
const deep = args.ids.filter(id => riskOf(id) === 'high')

// An agent that hits maxTurns (or dies) gives null or throws. It gets one continuation, which starts from the
// partial results the first run saved; a second silence is reported by the caller of this function.
const partialFile = label => `${args.runDir || `.claude/specs/${args.spec}/run`}/wave-${args.wave}-partial-${label.replace(':', '-')}.md`
async function untilReported(prompt, opts) {
  const file = partialFile(opts.label)
  const run = (p, o) => agent(p, o).catch(e => { log(`${o.label} stopped: ${e.message}`); return null })
  const first = await run(`${prompt}\n\nPartial file (absolute path, overwrite an old one): ${file}`, opts)
  if (first && first.verdict !== 'NO_REPORT') return first
  log(`${opts.label} stopped without a full report; continuing it once`)
  const again = await run([
    `You continue an earlier run of this task that stopped before it reported. Read its partial results first: ${file}`,
    first ? `Its last report: ${JSON.stringify(first)}` : 'It left no report. If the partial file is missing, check the checkout for finished work before you start.',
    'Do only what is left. If the partial file names another checkout, bring that work into yours first (its commits, and `git -C <path> diff HEAD | git apply`, plus untracked files); change nothing there.',
    '', prompt, '', `Partial file: ${file}`,
  ].join('\n'), { ...opts, label: `${opts.label}:continue` })
  return again || first
}

let tests = []
if (args.team && reviewed.length) {
  tests = await parallel(reviewed.map(id => () => untilReported([
    `# Spec ${args.spec}, wave ${args.wave}: verify ${id}`,
    args.root ? `Work in the checkout ${args.root}; you may start in another folder, so use absolute paths.` : '',
    '## Task', args.tasks[id].block,
    args.rules ? `## Rules of this project (they win over the task text)\n${args.rules}` : '',
    '## Implementer handoff', args.tasks[id].handoff || '(none)',
    '## Wiring evidence from spec-state', args.wiringEvidence,
    'Follow your Step 0 (independent wiring check) then functional and error-path testing. Return the structured result.',
  ].join('\n\n'), { label: `test:${id}`, phase: 'Test', agentType: 'spec-engine:spec-tester', schema: TEST })
    .then(r => r ? { ...r, task: id } : { task: id, verdict: 'NO_REPORT', evidence: '', failures: [`tester stopped twice without a report; partial results: ${partialFile(`test:${id}`)}`] })))
  log(`tests: ${tests.filter(t => t.verdict === 'VERIFIED').length}/${reviewed.length} verified`)
}

if (args.taskReviews && reviewed.length && !deep.length) {
  log('every task was reviewed in wave.js and none is high risk: no wave review')
  return { tests, review: null }
}

if (!reviewed.length) {
  log('all tasks are low risk: review skipped')
  return { tests, review: { verdict: 'APPROVED', report: `# Wave ${args.wave} review\n\nSkipped: every task in the wave is low risk; gates, test-lint and wiring passed in wave-finish.\n`, critical: [], counts: { critical: 0, high: 0, medium: 0 }, rejected_tasks: [] } }
}

const review = await agent([
  `# Spec ${args.spec}, wave ${args.wave}: review`,
  '## Review depth',
  deep.length ? `Deep (high-risk stories: money, auth, personal data, integrations): ${deep.join(', ')}. Full checklist, read every changed line, trace data flow and authorization.` : 'No high-risk tasks.',
  `Normal: ${reviewed.filter(id => !deep.includes(id)).join(', ') || '-'}. Full checklist at normal depth.`,
  `Light (low risk, already gated): ${args.ids.filter(id => riskOf(id) === 'low').join(', ') || '-'}. Only flag CRITICAL issues you happen to see; do not review them in depth.`,
  '## Tasks in this wave', args.ids.map(id => `${args.tasks[id].block}\n- **Risk**: ${riskOf(id)}`).join('\n\n'),
  '## Wiring evidence', args.wiringEvidence,
  tests.length ? `## Tester results\n${JSON.stringify(tests, null, 2)}` : '',
  args.designPath ? `## design.md: Read ${args.designPath}` : `## design.md\n\n${args.design}`,
  args.diffPath ? `## Diff for the wave: Read ${args.diffPath}` : `## Diff for the wave\n\n${args.diff}`,
  args.taskReviews ? 'Each task was already reviewed on its own. Concentrate on the high-risk stories and on what only shows across tasks.' : '',
  'Run the full checklist (wiring, security, quality, architecture, cross-task). Return the structured result; `report` must be the complete markdown report.',
].join('\n\n'), { label: `review:wave-${args.wave}`, phase: 'Review', agentType: 'spec-engine:spec-reviewer', schema: REVIEW })

return { tests, review }
