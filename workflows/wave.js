export const meta = {
  name: 'spec-wave',
  description: 'Run one spec wave: implement, review and fix each task on its own, all tasks of a group at once',
  phases: [{ title: 'Implement', detail: 'one implementer per task; groups run in order, tasks in a group run in parallel' }, { title: 'Review', detail: 'one reviewer per task as soon as it is implemented; low risk is skipped' }, { title: 'Fix', detail: 'one debugger per task with findings, then a second look' }],
}

// args (built by the orchestrator from spec-state):
// { spec, wave, groups: [[taskId]], sequential: [taskId],
//   tasks: { [id]: { block, files: [], wireInto } },   // block = the task's section of tasks.md
//   summary, manifest, lessons, fullSpec,                // strings; fullSpec may be ""
//   runDir,                                              // absolute path of the spec's run/ folder
//   root, pre, cli, designPath, isolation }              // main checkout, pre-wave commit, spec-state command, design.md,
//                                                        // 'worktree' | 'shared'. Without `pre` (args of 3.2.0) tasks are only implemented

const RESULT = {
  type: 'object',
  properties: {
    task: { type: 'string' },
    failed: { type: 'boolean', description: 'true if the task could not be completed' },
    committed: { type: 'boolean', description: 'true if `git commit` succeeded in your checkout' },
    branch: { type: 'string', description: 'output of `git branch --show-current`' },
    worktree: { type: 'string', description: 'output of `git rev-parse --show-toplevel`' },
    files_changed: { type: 'array', items: { type: 'string' } },
    tests_run: { type: 'string', description: 'test command and its summary line' },
    wiring_evidence: { type: 'string', description: 'grep command and output that shows the import chain, or why n/a' },
    not_created: { type: 'array', items: { type: 'object', properties: { file: { type: 'string' }, why: { type: 'string' } }, required: ['file', 'why'] }, description: 'files the task declares that you rightly did not create' },
    no_change: { type: 'string', description: 'only if the code already meets every criterion and you changed nothing: the proof, criterion by criterion' },
    not_run: { type: 'array', items: { type: 'string' }, description: 'tests or commands you should have run but did not, with the reason; empty if none. The full test suite is not your job: do not list it' },
    not_checked: { type: 'array', items: { type: 'string' }, description: 'criteria or behaviour you did not verify (for example: not looked at in a browser); empty if none' },
    red_until: { type: 'array', items: { type: 'object', properties: { file: { type: 'string' }, task: { type: 'string' }, why: { type: 'string' } }, required: ['file', 'task', 'why'] }, description: 'files whose tests or types must stay red until a LATER task of the spec is done' },
    out_of_scope: { type: 'array', items: { type: 'string' }, description: 'OUT-OF-SCOPE / SIGNATURE BREAK notes for the orchestrator' },
    incomplete: { type: 'boolean', description: 'true if you ran out of turns; what is left is in the partial file' },
    notes: { type: 'string', description: 'first line: one-line summary of what was delivered (path and symbol); later waves see it' },
  },
  required: ['task', 'failed', 'committed', 'files_changed', 'not_run', 'not_checked'],
}

const REVIEW = {
  type: 'object',
  properties: {
    verdict: { type: 'string', enum: ['APPROVED', 'REJECTED'], description: 'REJECTED only for issues that must be fixed before the commit' },
    report: { type: 'string', description: 'findings with severity, file:line and fix; one line if there are none' },
    critical: { type: 'array', items: { type: 'object', properties: { title: { type: 'string' }, file: { type: 'string' }, fix: { type: 'string' } }, required: ['title', 'file', 'fix'] } },
    counts: { type: 'object', properties: { critical: { type: 'integer' }, high: { type: 'integer' }, medium: { type: 'integer' } }, required: ['critical', 'high', 'medium'] },
    findings: { type: 'array', description: 'every finding, also LOW ones; empty if none', items: { type: 'object', properties: { severity: { type: 'string', enum: ['CRITICAL', 'HIGH', 'MEDIUM', 'LOW'] }, title: { type: 'string', description: 'the fault in general words, so that it helps with other tasks too' }, where: { type: 'string' }, fix: { type: 'string' } }, required: ['severity', 'title', 'where', 'fix'] } },
  },
  required: ['verdict', 'report', 'critical', 'counts', 'findings'],
}

const shared = args.isolation === 'shared'
const ids = [...args.groups.flat(), ...(args.sequential || [])]
const diffFile = id => `${args.runDir}/wave-${args.wave}-${id}.diff`
const where = args.root ? `The project's main checkout is ${args.root}. You may start in another folder: check with pwd first and use absolute paths.` : ''

const rules = args.rules ? `\n## Rules of this project (they win over the task text)\n${args.rules}` : ''

function implPrompt(id, isParallel) {
  const t = args.tasks[id]
  return [
    `# Spec ${args.spec}, wave ${args.wave}: implement ${id}`,
    where && (isParallel && !shared
      ? `${where} You work in your own git worktree, not in that checkout; never edit files there.`
      : `${where} Work in that checkout.`),
    '', '## State summary', args.summary,
    '', '## Your task (the only one you implement)', t.block,
    rules,
    '', '## File boundaries',
    `You MUST only create or modify these files: ${t.files.join(', ')}.`,
    isParallel
      ? 'Other implementers are working in parallel on other files. Do NOT touch any other file, do NOT run formatters, do NOT change existing function signatures (add-only). Record anything you needed outside your boundary in out_of_scope.'
      : 'You run alone; you may touch other files if the task genuinely needs it, but list every such file in out_of_scope.',
    `Wire into: ${t.wireInto || 'n/a'}`,
    '', '## Import manifest (use EXACTLY these names and paths)', args.manifest || '(no completed tasks yet)',
    args.lessons ? `\n## Lessons from past specs\n${args.lessons}` : '',
    args.news ? `\n## Found by reviewers in earlier waves; do not repeat\n${args.news}` : '',
    args.fullSpec ? `\n## Full spec context\n${args.fullSpec}` : '',
    '', '## When done',
    '1. Run the tests you wrote and paste the summary line in tests_run.',
    'Files you deleted belong in files_changed. A declared file you rightly did not create belongs in not_created, with the reason; without it the task fails.',
    '2. Grep for the import chain from the app entry point to your code; paste it in wiring_evidence.',
    isParallel && shared ? '3. Do NOT commit, stage, stash or switch branches: other tasks work in the same checkout. Report committed: false; the orchestrator commits.' : `3. Commit in your current checkout: git add ${t.files.join(' ')} && git commit -m "feat: ${id}".`,
    '4. Report branch (`git branch --show-current`) and worktree (`git rev-parse --show-toplevel`).',
    args.pre ? `5. Save your diff for the reviewer as the very last step: cd ${args.root} && ${args.cli} task-diff ${args.spec} ${id} --checkout "<your worktree path>" --files <files_changed ...>` : '',
    'Do NOT edit .claude/specs/*/state.json or the Status/Wired lines in tasks.md; the orchestrator records them.',
  ].join('\n')
}

function implOpts(id, isParallel) {
  const o = { label: `impl:${id}`, phase: 'Implement', agentType: 'spec-engine:spec-implementer', schema: RESULT }
  if (isParallel && !shared) o.isolation = 'worktree'
  return o
}

// An agent that hits maxTurns (or dies) gives null or throws. It gets one continuation, which starts from the
// partial results the first run saved; a second silence is reported by the caller of this function.
const partialFile = label => `${args.runDir || `.claude/specs/${args.spec}/run`}/wave-${args.wave}-partial-${label.replace(':', '-')}.md`
async function untilReported(prompt, opts) {
  const file = partialFile(opts.label)
  const run = (p, o) => agent(p, o).catch(e => { log(`${o.label} stopped: ${e.message}`); return null })
  const first = await run(`${prompt}\n\nPartial file (absolute path, overwrite an old one): ${file}`, opts)
  if (first && !first.incomplete) return first
  log(`${opts.label} stopped without a full report; continuing it once`)
  const again = await run([
    `You continue an earlier run of this task that stopped before it reported. Read its partial results first: ${file}`,
    first ? `Its last report: ${JSON.stringify(first)}` : 'It left no report. If the partial file is missing, check the checkout for finished work before you start.',
    'Do only what is left. If the partial file names another checkout, bring that work into yours first (its commits, and `git -C <path> diff HEAD | git apply`, plus untracked files); change nothing there.',
    '', prompt, '', `Partial file: ${file}`,
  ].join('\n'), { ...opts, label: `${opts.label}:continue` })
  return again || first
}

async function implement(id, isParallel) {
  const r = await untilReported(implPrompt(id, isParallel), implOpts(id, isParallel))
  if (!r) return { task: id, failed: true, committed: false, files_changed: [], notes: `agent stopped twice without a report; partial results: ${partialFile(`impl:${id}`)}` }
  return { ...r, task: id, failed: r.failed || !!r.incomplete }
}

// The checkout a task's code lives in: its own worktree, or the main one.
const checkout = r => r.worktree || args.root
const saveDiff = (id, r) => `cd ${args.root} && ${args.cli} task-diff ${args.spec} ${id} --checkout "${checkout(r)}"` +
  ((r.files_changed || []).length ? ` --files ${r.files_changed.map(f => `"${f}"`).join(' ')}` : '')

async function reviewTask(id, r, earlier) {
  const prompt = [
    `# Spec ${args.spec}, wave ${args.wave}: review task ${id}${earlier ? ' again after a fix' : ''}`,
    `${where} The code of this task is in ${checkout(r)}; read files there, by absolute path.`,
    `Depth: ${args.tasks[id].risk === 'high' ? 'DEEP (money, auth, personal data or integrations): read every changed line, trace data flow and authorization.' : 'normal.'}`,
    '## Task', args.tasks[id].block, rules,
    `## Diff of this task (a file, Read it): ${diffFile(id)}`,
    `If it is missing or empty, read the changed files instead: ${(r.files_changed || []).join(', ')}`,
    `## Design (a file, Read only the sections this task needs): ${args.designPath}`,
    '## Files the other tasks of this wave change', ids.filter(x => x !== id).map(x => `${x}: ${args.tasks[x].files.join(', ')}`).join('\n') || '(none)',
    'Look for cross-task mistakes: a signature, name or type that a sibling defines or uses differently. Those files may not be finished; report a mismatch you can see, not missing code.',
    r.no_change ? 'The implementer changed NOTHING and says the code already meets the criteria. Check each criterion in the code yourself; REJECT if one is not met.' : '',
    '## Implementer report', JSON.stringify({ not_run: r.not_run, not_checked: r.not_checked, no_change: r.no_change, not_created: r.not_created, tests_run: r.tests_run, wiring_evidence: r.wiring_evidence, out_of_scope: r.out_of_scope, notes: r.notes }),
    earlier ? `## Findings of the first review: check that each is fixed and that the fix broke nothing\n${earlier.report}` : '',
    'Wiring is checked by spec-state after the merge; do not reject for missing wiring evidence. REJECT only for what must be fixed before the commit.',
  ].join('\n\n')
  const opts = { label: `review:${id}${earlier ? ':again' : ''}`, phase: 'Review', agentType: 'spec-engine:spec-reviewer', schema: REVIEW }
  const once = o => agent(prompt, o).catch(e => { log(`${o.label} stopped: ${e.message}`); return null })
  return await once(opts) || await once({ ...opts, label: `${opts.label}:retry` }) ||
    { verdict: 'NO_REVIEW', report: 'the reviewer returned nothing twice; this task was NOT reviewed', critical: [], counts: { critical: 0, high: 0, medium: 0 } }
}

function fixTask(id, r, review, isParallel) {
  return untilReported([
    `# Spec ${args.spec}, wave ${args.wave}: fix the review findings of ${id}`,
    `${where} The code of this task is in ${checkout(r)}. Work only there: absolute paths, and \`git -C ${checkout(r)}\`.`,
    '## Task', args.tasks[id].block, rules,
    '## Findings', review.report, (review.findings || []).length ? JSON.stringify(review.findings, null, 1) : '', review.critical.length ? JSON.stringify(review.critical, null, 2) : '',
    `Fix all of these findings, LOW ones too, and nothing else. You may change: ${[...new Set([...args.tasks[id].files, ...(r.files_changed || [])])].join(', ')}. Run the task's tests. If a finding is wrong, say why in notes.`,
    isParallel && shared ? 'Do NOT commit, stage, stash or switch branches.' : `Commit there: git -C ${checkout(r)} commit.`,
    `Then update the diff: ${saveDiff(id, r)}`,
  ].join('\n\n'), { label: `fix:${id}`, phase: 'Fix', agentType: 'spec-engine:spec-debugger', schema: RESULT })
}

// implement -> review -> fix -> second look; no task waits for another one
async function runTask(id, isParallel) {
  const r = await implement(id, isParallel)
  if (r.failed || !args.pre) return r
  if (args.tasks[id].risk === 'low') return { ...r, review: { verdict: 'SKIPPED_LOW_RISK', report: 'low risk: gates, test-lint and wiring only', critical: [], counts: { critical: 0, high: 0, medium: 0 } } }
  // only the owner may mark a task light; high risk is always reviewed
  if (args.tasks[id].risk !== 'high' && !r.no_change && /^\s*-?\s*\*\*Review\*\*:\s*light\b/im.test(args.tasks[id].block)) {
    return { ...r, review: { verdict: 'SKIPPED_LIGHT', report: 'marked "Review: light": gates, tests and wiring only', critical: [], findings: [], counts: { critical: 0, high: 0, medium: 0 } } }
  }
  const review = await reviewTask(id, r)
  // reviewers approve tasks with real but "not blocking" bugs; those are cheapest to fix now
  const { critical, high, medium } = review.counts
  const serious = review.verdict === 'REJECTED' || critical || high || medium
  if (!serious && !(review.findings || []).length) return { ...r, review }
  const fix = await fixTask(id, r, review, isParallel)
  if (!fix || fix.failed || fix.incomplete) return { ...r, review: { ...review, report: `${review.report}\n\n(the fix did not finish: ${fix ? fix.notes || 'no reason given' : 'no report'})` } }
  const fixed = { ...r, committed: isParallel && shared ? false : fix.committed, files_changed: [...new Set([...(r.files_changed || []), ...(fix.files_changed || [])])] }
  // LOW findings only: the gates and tests of wave-finish check the fix, no second look
  if (!serious) return { ...fixed, review: { ...review, report: `${review.report}\n\n(LOW findings fixed, not reviewed again: ${fix.notes || ''})` } }
  const again = await reviewTask(id, fixed, review)
  return { ...fixed, review: { ...again, findings: [...(review.findings || []), ...(again.findings || [])], report: `${again.report}\n\n### First review (fixed since)\n${review.report}` } }
}

const results = []
for (const group of args.groups) {
  // groups share files with each other (or exceed the parallel limit), so they run in order
  const got = await parallel(group.map(id => () => runTask(id, group.length > 1)))
  results.push(...got.map((r, i) => r || { task: group[i], failed: true, committed: false, files_changed: [], notes: 'the pipeline of this task broke off; look for its worktree with git worktree list' }))
  log(`group done: ${group.join(', ')}`)
}
for (const id of args.sequential || []) results.push(await runTask(id, false))
return results
