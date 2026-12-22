import type { On } from 'claude-code'
import { describe, expect, test } from 'claude-code/testing'
import type { Engine } from 'claude-code/testing'

export const VAULT = '/vaults/main'
export const RECALL_TOOL = 'mcp__obsidian-memory__memory_recall'
export const TASKS_TOOL = 'mcp__obsidian-memory__memory_tasks'
export const CAPTURE_TOOL = 'mcp__obsidian-memory__memory_capture'
export const QUERY = 'how did we decide to shard the billing queue'

export type Reply = { exitCode?: number; stdout: string; stderr?: string }
export type Call = { argv: readonly string[]; verb: string; args: readonly string[]; stdin: string | undefined; timeoutMs: number | undefined }
export type Script = (call: Call) => Reply | undefined

export const statusJson = (overrides: Record<string, unknown> = {}) =>
  JSON.stringify({ ok: true, vault: VAULT, project: 'alpha', counts: { tasks_open: 3, inbox: 2 }, commit: { enabled: true, state: 'ok', streak: 0, index_lock_age_seconds: null }, index: {}, attention: [], ...overrides })

export const recallJson = (...paths: string[]) => JSON.stringify({ results: paths.map(path => ({ path, snippet: `about ${path}` })), abstained: false, degraded: false })

export const harness = (on: On, script: Script) => {
  const calls: Call[] = []
  const session = { transcriptPath: '' }
  const logs: string[] = []
  const statuses: (string | undefined)[] = []
  const registered: { tools: Record<string, unknown>[]; commands: string[]; aliases: (readonly string[] | undefined)[] } = { tools: [], commands: [], aliases: [] }
  const prompts: { text: string; context: readonly string[] | undefined }[] = []
  const store: { value: boolean | undefined; isReadable: boolean; writes: boolean[]; lasts: (string | undefined)[]; invalidated: string[]; aliasTaken: boolean } = { value: undefined, isReadable: true, writes: [], lasts: [], invalidated: [], aliasTaken: false }
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  on('prompt.context', (_, e) => ({ blocks: e.blocks }))
  on('session.info', () => ({ value: { transcriptPath: session.transcriptPath } }))
  on('session.id', () => ({ value: 'session-under-test' }))
  on('session.cwd', () => ({ value: '/work/alpha' }))
  on('tool.register', (_, e) => {
    registered.tools.push(e)
    return { value: { tool: e.name } }
  })
  on('state.get', () => {
    if (!store.isReadable) throw new Error('state unavailable')
    return { value: { value: store.value, version: store.value === undefined ? 0 : 1 } }
  })
  on('state.set', (_, e) => {
    store.value = e.value as boolean
    store.writes.push(store.value)
    store.lasts.push((e as { lasts?: string }).lasts)
    return { value: { isSet: true, version: 1 } }
  })
  on('ui.invalidate', (_, e) => {
    store.invalidated.push(e.event)
    return { value: undefined }
  })
  on('fs.read', () => ({ value: '---\ndescription: rules\n---\n# Shared Obsidian memory\n\nUse the vault.\n' }))
  on('command.register', (_, e) => {
    if (store.aliasTaken && e.aliases !== undefined) throw new Error('alias held by another command')
    registered.commands.push(e.name)
    registered.aliases.push(e.aliases)
    return { value: { command: e.name } }
  })
  on('ui.log', (_, e) => {
    logs.push(e.text)
    return { value: undefined }
  })
  on('ui.status', (_, e) => {
    statuses.push(e.text)
    return { value: undefined }
  })
  on('process.run', (_, e) => {
    const [, , verb = '', ...args] = e.argv
    const call: Call = { argv: e.argv, verb: e.argv[0] === 'sh' ? 'sh' : verb, args, stdin: e.init?.stdin, timeoutMs: e.init?.timeoutMs }
    calls.push(call)
    const reply = script(call)
    if (reply === undefined) throw new Error('not runnable')
    return { value: { exitCode: reply.exitCode ?? 0, stdout: reply.stdout, stderr: reply.stderr ?? '', isStdoutTruncated: false, isStderrTruncated: false } }
  })
  on('prompt.submit', (_, e) => {
    prompts.push({ text: e.text, context: e.context })
    return { text: e.text }
  })
  on('prompt.attachment', (_, e) => ({ text: e.text }))
  on('turn.complete', () => ({ text: '' }))
  on('session.end', (_, e) => ({ sessionId: e.sessionId }))
  return { calls, logs, statuses, registered, prompts, session, store }
}

export const healthy: Script = ({ verb }) => {
  if (verb === 'status') return { stdout: statusJson() }
  if (verb === 'session-start') return { stdout: '<obsidian-memory>\nZEBRAQUARTZ\n</obsidian-memory>\n' }
  if (verb === 'stop') return { stdout: '{}\n' }
  return undefined
}

export const begin = ($: Engine) => $.session.start({ cwd: '/work/alpha', surface: null, isInteractive: false })

export const verbs = (calls: readonly Call[]) => calls.map(call => call.verb)

export const finished = (extra: Record<string, unknown> = {}) => ({ answer: '', durationMs: 1, isAborted: false, turnId: 't1', reason: 'answer' as const, ...extra })

export const typed = (text: string, extra: Record<string, unknown> = {}) => ({ text, wait: false, origin: { kind: 'composer' as const }, ...extra })

export const submitTyped = ($: Engine, text: string, extra: Record<string, unknown> = {}) => $.prompt.submit(typed(text, extra) as never)

