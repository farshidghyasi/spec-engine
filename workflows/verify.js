export const meta = {
  name: 'spec-verify',
  description: 'Team mode: an independent spec-tester per implemented task, then one spec-reviewer over the whole wave',
  phases: [{ title: 'Test', detail: 'one tester per task, in parallel' }, { title: 'Review', detail: 'one Opus reviewer for the wave' }],
}

// args: { spec, wave, tasks: { [id]: { block, handoff, risk } }, ids: [taskId], diff, wiringEvidence, design, team: boolean }
// risk (from the story tiers): high -> deep review; normal -> normal review; low -> no tester, no reviewer
// (gates, test-lint and wiring in wave-finish already cover it).

const TEST = {
  type: 'object',
  properties: {
    task: { type: 'string' },
    verdict: { type: 'string', enum: ['VERIFIED', 'WIRING_FAIL', 'FUNCTIONAL_FAIL'] },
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

let tests = []
if (args.team && reviewed.length) {
  tests = (await parallel(reviewed.map(id => () => agent([
    `# Spec ${args.spec}, wave ${args.wave}: verify ${id}`,
    '## Task', args.tasks[id].block,
    '## Implementer handoff', args.tasks[id].handoff || '(none)',
    '## Wiring evidence from spec-state', args.wiringEvidence,
    'Follow your Step 0 (independent wiring check) then functional and error-path testing. Return the structured result.',
  ].join('\n\n'), { label: `test:${id}`, phase: 'Test', agentType: 'spec-engine:spec-tester', schema: TEST })))).filter(Boolean)
  log(`tests: ${tests.filter(t => t.verdict === 'VERIFIED').length}/${reviewed.length} verified`)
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
  '## design.md', args.design,
  '## Diff for the wave', args.diff,
  'Run the full checklist (wiring, security, quality, architecture, cross-task). Return the structured result; `report` must be the complete markdown report.',
].join('\n\n'), { label: `review:wave-${args.wave}`, phase: 'Review', agentType: 'spec-engine:spec-reviewer', schema: REVIEW })

return { tests, review }
