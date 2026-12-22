import type { EngineInterface, Register } from 'claude-code'

import { CHECKPOINT_PROMPT, CONTEXT_BLOCK, HELP, OFF_LINE, OFF_NOTE, ON_NOTE, UNREADABLE_LINE, autoRecallArgv, autoRecallQuery, bounded, captureArgv, cliArgv, clip, contextText, detachedDigestArgv, failure, flat, freshHits, isManualOption, onLine, parseMemoryCommand, parseObject, parseRecall, parseStatus, parseStop, recallArgv, recallLines, recallTimeoutMs, rejection, remember, statusLines, statusText, stripFrontmatter, taskLines, tasksArgv, toolSpecs, withoutOwnSkills, wrapRecall } from './memory'
import type { Built, Fields, MemoryCommand, Status } from './memory'

const CAPSULE_TIMEOUT_MS = 5000
const STATUS_TIMEOUT_MS = 4000
const STOP_TIMEOUT_MS = 8000
const TOOL_TIMEOUT_MS = 8000
const DOCTOR_TIMEOUT_MS = 15_000
const AUTO_RECALL_TIMEOUT_MS = 1200
const END_RESERVE_MS = 300
const END_STOP_CEILING_MS = 1200
const END_LAUNCH_MS = 1000

type Outcome = { isOk: boolean; exitCode: number | undefined; stdout: string; stderr: string; timedOutMs?: number }

const isOnRef = { plugin: 'obsidian-memory', key: 'isOn' } as const
const OFF_DENIAL = 'obsidian-memory: vault memory is off for this session; the person types /vault to turn it on'

let isManual = false
let tools = new Map<string, { dispose: () => Promise<void> }>()
let cwd = ''
let project: string | undefined
let isLoaded = false
let hasAttention = false
let hasAutoDigest = false
let current: Status | undefined
const seen = new Set<string>()

const failed: Outcome = { isOk: false, exitCode: undefined, stdout: '', stderr: '' }

async function execute($: EngineInterface, argv: readonly string[], init: { timeoutMs: number; stdin?: string }): Promise<Outcome> {
  const startedAt = await $.clock.now().catch(() => undefined)
  try {
    const ran = await $.process.run(argv, init)
    return { isOk: ran.exitCode === 0 && !ran.isStdoutTruncated, exitCode: ran.exitCode, stdout: ran.stdout, stderr: ran.stderr }
  } catch {
    const endedAt = startedAt === undefined ? undefined : await $.clock.now().catch(() => undefined)
    return endedAt !== undefined && startedAt !== undefined && endedAt - startedAt >= init.timeoutMs ? { ...failed, timedOutMs: init.timeoutMs } : failed
  }
}

function runCli($: EngineInterface, args: readonly string[], init: { timeoutMs: number; stdin?: string }) {
  return execute($, cliArgv($.plugin.root, args), init)
}

async function attempt(work: () => Promise<unknown>) {
  try {
    await work()
  } catch {
    return
  }
}

function remembered(status: Status) {
  project = status.project
  hasAutoDigest = status.autoDigest
  hasAttention = status.attention.length > 0
  current = status
  isLoaded = true
}

async function loadStatus($: EngineInterface, timeoutMs: number): Promise<Status | undefined> {
  if (cwd === '') cwd = await $.session.cwd().catch(() => '')
  const outcome = await runCli($, ['status', '--json', ...(cwd === '' ? [] : ['--cwd', cwd])], { timeoutMs })
  return outcome.isOk ? parseStatus(outcome.stdout) : undefined
}

async function refreshStatus($: EngineInterface, timeoutMs = STATUS_TIMEOUT_MS) {
  const status = await loadStatus($, timeoutMs)
  if (status === undefined) return undefined
  remembered(status)
  $.ui.status(statusText(status, isManual))
  return status
}

async function ensureLoaded($: EngineInterface, timeoutMs = STATUS_TIMEOUT_MS) {
  if (!isLoaded) await attempt(() => refreshStatus($, timeoutMs))
}

async function capsule($: EngineInterface) {
  const outcome = await runCli($, ['session-start'], { timeoutMs: CAPSULE_TIMEOUT_MS, stdin: JSON.stringify({ cwd: await $.session.cwd(), session_id: await $.session.id() }) })
  return outcome.isOk ? outcome.stdout.trim() : ''
}

async function active($: EngineInterface) {
  try {
    const { value } = await $.state.get(isOnRef)
    return value ?? !isManual
  } catch {
    return !isManual
  }
}

async function reconcile($: EngineInterface) {
  const isOn = await active($)
  if (!isOn) {
    if (tools.size > 0) {
      for (const handle of tools.values()) await attempt(() => handle.dispose())
      tools = new Map()
      isLoaded = false
      current = undefined
      await attempt(async () => $.ui.status(undefined))
    }
    return false
  }
  const wasOff = tools.size === 0
  for (const spec of toolSpecs(isManual)) {
    if (tools.has(spec.name)) continue
    await attempt(async () => tools.set(spec.name, await $.tool.register(spec)))
  }
  if (wasOff) await attempt(() => refreshStatus($))
  return true
}

async function policy($: EngineInterface) {
  if (!isManual) return ''
  try {
    return stripFrontmatter(await $.fs.read(`${$.plugin.root}/rules/obsidian-vault.md`))
  } catch {
    return ''
  }
}

async function announce($: EngineInterface) {
  const spec = { name: 'obsidian', description: 'Obsidian memory: on, off, status, recall, tasks, doctor, save', argumentHint: '[on | off | status | recall <query> | tasks [project] | doctor | save]' }
  try {
    await $.command.register({ ...spec, aliases: ['vault'] })
  } catch {
    await attempt(() => $.command.register(spec))
  }
}

async function begin($: EngineInterface, startDirectory: string) {
  cwd = startDirectory
  isLoaded = false
  current = undefined
  seen.clear()
  await announce($)
  await reconcile($)
}

async function serve($: EngineInterface, built: Built, timeoutMs: number) {
  if ('error' in built) return { deny: `obsidian-memory: ${built.error}` }
  const outcome = await runCli($, built.argv, { timeoutMs, ...(built.stdin === undefined ? {} : { stdin: built.stdin }) })
  const parsed = outcome.isOk ? parseObject(outcome.stdout) : undefined
  if (parsed === undefined) return { deny: `obsidian-memory: ${failure(outcome)}` }
  return { result: bounded(outcome.stdout.trim()) }
}

async function recalled($: EngineInterface, input: Fields) {
  if (!(await active($))) return { deny: OFF_DENIAL }
  await ensureLoaded($)
  return serve($, recallArgv(input, project), recallTimeoutMs(input.mode))
}

async function listed($: EngineInterface, input: Fields) {
  if (!(await active($))) return { deny: OFF_DENIAL }
  await ensureLoaded($)
  return serve($, tasksArgv(input, project, cwd), TOOL_TIMEOUT_MS)
}

async function captured($: EngineInterface, input: Fields) {
  if (!(await active($))) return { deny: OFF_DENIAL }
  await ensureLoaded($)
  return serve($, captureArgv(input, project, cwd), TOOL_TIMEOUT_MS)
}

async function commit($: EngineInterface) {
  const outcome = await runCli($, ['stop'], { timeoutMs: STOP_TIMEOUT_MS })
  const stopped = outcome.isOk ? parseStop(outcome.stdout) : undefined
  if (stopped === undefined || !stopped.ok) return
  if (stopped.message !== undefined) $.ui.log(`memory: ${stopped.message}`)
  if (stopped.message !== undefined || hasAttention) await refreshStatus($)
}

async function transcriptPath($: EngineInterface) {
  try {
    return (await $.session.info()).transcriptPath
  } catch {
    return ''
  }
}

async function finish($: EngineInterface, remainingMs: number) {
  await ensureLoaded($, END_STOP_CEILING_MS)
  const transcript = hasAutoDigest ? await transcriptPath($) : ''
  if (transcript !== '') await execute($, detachedDigestArgv($.plugin.root, transcript), { timeoutMs: END_LAUNCH_MS })
  const timeoutMs = Math.min(END_STOP_CEILING_MS, Math.max(END_RESERVE_MS, remainingMs - END_RESERVE_MS))
  const outcome = await runCli($, ['stop'], { timeoutMs })
  const message = outcome.isOk ? parseStop(outcome.stdout).message : undefined
  if (message !== undefined) $.ui.log(`memory: ${message}`)
  seen.clear()
}

async function recallEntry($: EngineInterface, query: string) {
  await ensureLoaded($, AUTO_RECALL_TIMEOUT_MS)
  const outcome = await runCli($, autoRecallArgv(query, project), { timeoutMs: AUTO_RECALL_TIMEOUT_MS })
  const recall = outcome.isOk ? parseRecall(outcome.stdout) : undefined
  if (recall === undefined) return undefined
  const hits = freshHits(recall, seen)
  if (hits.length === 0) return undefined
  remember(seen, hits)
  $.ui.log(`memory: recalled ${hits.map(hit => flat(hit.path)).join(', ')}`)
  return wrapRecall(hits)
}

async function switchTo($: EngineInterface, isOn: boolean) {
  await $.state.set(isOnRef, isOn, { lasts: 'transcript' })
  await reconcile($)
  await attempt(async () => $.ui.invalidate('prompt.context'))
  if (!isOn) return { text: 'vault memory off', context: [OFF_NOTE] }
  return { text: current?.ok === true ? onLine(current) : UNREADABLE_LINE, context: [ON_NOTE] }
}

async function report($: EngineInterface, args: string): Promise<{ text: string; context?: string[] }> {
  const command = parseMemoryCommand(args)
  const isOn = await active($)
  if (command.action === 'off') return isOn ? switchTo($, false) : { text: 'vault memory is already off' }
  const isTurningOn = command.action === 'on' || (command.action === 'status' && args.trim() === '')
  if (isTurningOn && !isOn) return switchTo($, true)
  if (!isOn) return { text: command.action === 'help' ? HELP : OFF_LINE }
  return { text: await answer($, command.action === 'on' ? { action: 'status' } : command) }
}

async function answer($: EngineInterface, command: Exclude<MemoryCommand, { action: 'on' | 'off' }>) {
  if (command.action === 'recall' || command.action === 'tasks') await ensureLoaded($)
  switch (command.action) {
    case 'help':
      return HELP
    case 'save':
      void $.prompt.submit({ text: CHECKPOINT_PROMPT, consent: 'Typed /obsidian save' }).catch(() => undefined)
      return 'Asking the agent to write a memory checkpoint.'
    case 'status': {
      const status = await refreshStatus($)
      return status === undefined ? 'memory: status unavailable' : statusLines(status).join('\n')
    }
    case 'recall': {
      const built = recallArgv({ query: command.query }, project)
      if ('error' in built) return built.error
      const outcome = await runCli($, built.argv, { timeoutMs: TOOL_TIMEOUT_MS })
      const recall = outcome.isOk ? parseRecall(outcome.stdout) : undefined
      return recall === undefined ? `memory: recall ${rejection(outcome) ?? 'unavailable'}` : recallLines(recall).join('\n')
    }
    case 'tasks': {
      const built = tasksArgv({ project: command.project }, project, cwd)
      if ('error' in built) return built.error
      const outcome = await runCli($, built.argv, { timeoutMs: TOOL_TIMEOUT_MS })
      const parsed = outcome.isOk ? parseObject(outcome.stdout) : undefined
      return parsed === undefined ? `memory: tasks ${rejection(outcome) ?? 'unavailable'}` : taskLines(parsed).join('\n')
    }
    case 'doctor': {
      const outcome = await runCli($, ['doctor'], { timeoutMs: DOCTOR_TIMEOUT_MS })
      return outcome.isOk ? clip(outcome.stdout.trim(), 4000) : 'memory: doctor unavailable'
    }
  }
}

export const register: Register = (on, options) => {
  const isStrict = options.autoRecall === 'strict'
  isManual = isManualOption(options.activation)
  tools = new Map()

  on('prompt.context', async ($, e, next) => {
    const context = await next(e)
    if (!(await active($))) return context
    const text = contextText(await capsule($).catch(() => ''), await policy($))
    if (text === '') return context
    return { ...context, blocks: [...context.blocks.filter(block => block.name !== CONTEXT_BLOCK), { name: CONTEXT_BLOCK, text }] }
  }).catch((_, e, next) => next(e))

  on('prompt.attachment', { type: 'skill_listing' }, async ($, e, next) => (await active($) ? next(e) : next({ ...e, text: withoutOwnSkills(e.text) }))).catch((_, e, next) => next(e))

  on('session.start', async ($, e, next) => {
    const started = await next(e)
    await attempt(() => begin($, e.cwd))
    return started
  }).catch((_, e, next) => next(e))

  on('tool.run', { tool: 'mcp__obsidian-memory__memory_recall' }, async ($, e) => recalled($, e as Fields)).catch(() => ({ deny: 'obsidian-memory: memory_recall failed' }))

  on('tool.run', { tool: 'mcp__obsidian-memory__memory_tasks' }, async ($, e) => listed($, e as Fields)).catch(() => ({ deny: 'obsidian-memory: memory_tasks failed' }))

  on('tool.run', { tool: 'mcp__obsidian-memory__memory_capture' }, async ($, e) => captured($, e as Fields)).catch(() => ({ deny: 'obsidian-memory: memory_capture failed' }))

  on('turn.complete', async ($, e, next) => {
    const completed = await next(e)
    if (e.agentId === undefined && (await active($))) await attempt(() => commit($))
    return completed
  }).catch((_, e, next) => next(e))

  on('session.end', async ($, e, next) => {
    if (await active($)) await attempt(() => finish($, next.budget.remainingMs))
    if (isManual && e.reason === 'clear') await attempt(async () => $.ui.status(undefined))
    return next(e)
  }).catch((_, e, next) => next(e))

  on('prompt.submit', async ($, e, next) => {
    const isOn = await reconcile($)
    if (!isOn || !isStrict) return next(e)
    const query = autoRecallQuery(e)
    const entry = query === undefined ? undefined : await recallEntry($, query).catch(() => undefined)
    return entry === undefined ? next(e) : next({ ...e, context: [...(e.context ?? []), entry] })
  }).catch((_, e, next) => next(e))

  on('command.run', { command: 'obsidian' }, async ($, e) => report($, e.args)).catch(() => ({ text: 'memory: command failed' }))
}
