import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register, SessionRateLimit } from 'claude-code'

import type { Hold, Reading } from '../types'

type $ = EngineInterface

const WINDOW = 'five_hour'
const POLL_MS = 3_000
const RESET_GRACE_MS = 60_000
const FALLBACK_HOLD_MS = 15 * 60_000
const SAME_WINDOW_MS = 10 * 60_000
const QUEUE_LIMIT = 10
const CONTINUE_TEXT =
  'The 5-hour usage window has reset. Continue the task you were working on when usage-guard paused this session, picking up exactly where you left off.'

const reading = atom({ plugin: 'usage-guard', key: 'reading' } as const, null)
const hold = atom({ plugin: 'usage-guard', key: 'hold' } as const, null)
const isPending = atom({ plugin: 'usage-guard', key: 'isPending' } as const, false)
const queued = atom({ plugin: 'usage-guard', key: 'queued' } as const, [])
const autoOverride = atom({ plugin: 'usage-guard', key: 'autoContinue' } as const, null)
const minute = atom({ plugin: 'usage-guard', key: 'minute' } as const, 0)

export const isActive = (held: Hold | null, t: number): held is Hold =>
  held !== null && !held.isReleased && t < held.until

export const duration = (ms: number): string => {
  const minutes = Math.ceil(Math.max(0, ms) / 60_000)
  if (minutes < 1) return '<1m'
  const hours = Math.floor(minutes / 60)
  const rest = minutes % 60
  return hours > 0 ? `${hours}h ${String(rest).padStart(2, '0')}m` : `${rest}m`
}

export const toReading = (limits: readonly SessionRateLimit[], t: number): Reading | null => {
  const window = limits.find(limit => limit.kind === WINDOW)
  if (window === undefined) return null
  const parsed = window.resetsAt === undefined ? NaN : Date.parse(window.resetsAt)
  const resetsAt = Number.isFinite(parsed) ? parsed : null
  if (resetsAt !== null && resetsAt <= t) return null
  return { percent: window.percentUsed, resetsAt, at: t }
}

export const holdUntil = (r: Reading, t: number): number =>
  r.resetsAt !== null ? r.resetsAt + RESET_GRACE_MS : t + FALLBACK_HOLD_MS

const parseHold = (text: string): Hold | null => {
  try {
    const value = JSON.parse(text) as Partial<Hold>
    const isHold =
      typeof value.until === 'number' &&
      typeof value.since === 'number' &&
      typeof value.percent === 'number' &&
      typeof value.isReleased === 'boolean'
    return isHold ? (value as Hold) : null
  } catch {
    return null
  }
}

const clampThreshold = (value: number): number =>
  Number.isFinite(value) ? Math.min(100, Math.max(50, value)) : 99

let threshold = 99
let autoDefault = true
let warnAt = 90
let file = ''
let sessionId = ''
let running: string | undefined
let current: Hold | null = null
let wasActive = false
let isSyncing = false
let isResuming = false
let lastStatus: string | undefined

async function holdPath($: $): Promise<string> {
  if (file !== '') return file
  const configDir = await $.env.get('CLAUDE_CONFIG_DIR')
  const home = await $.env.get('HOME')
  const account = await $.env.get('CLAUDE_ACCOUNT')
  const name = account === undefined || account === 'work' ? 'hold.json' : `hold-${account}.json`
  file = `${configDir ?? `${home ?? ''}/.claude`}/usage-guard/${name}`
  return file
}

async function loadHold($: $): Promise<Hold | null> {
  try {
    return parseHold(await $.fs.read(await holdPath($)))
  } catch {
    return null
  }
}

async function saveHold($: $, held: Hold): Promise<void> {
  await $.fs.write(await holdPath($), `${JSON.stringify(held, null, 2)}\n`)
}

async function publish($: $, held: Hold | null): Promise<void> {
  current = held
  if (JSON.stringify(await read($, hold)) !== JSON.stringify(held)) {
    await update($, hold, () => held)
  }
}

async function isAuto($: $): Promise<boolean> {
  return (await read($, autoOverride)) ?? autoDefault
}

function showStatus($: $, held: Hold | null, t: number): void {
  const text = isActive(held, t) ? `⏸ usage-guard: paused, resumes in ${duration(held.until - t)}` : undefined
  if (text !== lastStatus) {
    lastStatus = text
    $.ui.status(text)
  }
}

async function stopRunning($: $): Promise<void> {
  const turnId = running
  if (turnId === undefined) return
  running = undefined
  await update($, isPending, () => true)
  await $.turn.abort({ turnId }).catch(() => undefined)
}

async function resume($: $, held: Hold | null): Promise<void> {
  if (isResuming) return
  isResuming = true
  try {
    const wasPending = await read($, isPending)
    const prompts = await read($, queued)
    await update($, isPending, () => false)
    await update($, queued, () => [])
    const why = held?.isReleased === true ? 'released by hand' : 'the 5-hour window reset'
    const parts = [...(wasPending ? [CONTINUE_TEXT] : []), ...prompts]
    if (parts.length === 0) {
      $.ui.toast(`usage-guard: ${why}; Claude is unblocked`)
      return
    }
    if (!(await isAuto($))) {
      $.ui.toast(`usage-guard: ${why}; auto-continue is off, so nothing was resent`, { timeoutMs: 8_000 })
      return
    }
    $.ui.toast(`usage-guard: ${why}; continuing`)
    await $.prompt.submit({ text: parts.join('\n\n'), asUser: true })
  } finally {
    isResuming = false
  }
}

async function sync($: $): Promise<void> {
  if (isSyncing) return
  isSyncing = true
  try {
    const t = await $.clock.now()
    const held = await loadHold($)
    await publish($, held)
    const active = isActive(held, t)
    showStatus($, held, t)
    const tick = Math.floor(t / 60_000)
    if ((await read($, minute)) !== tick) await update($, minute, () => tick)
    if (active) await stopRunning($)
    if (wasActive && !active) await resume($, held)
    wasActive = active
  } finally {
    isSyncing = false
  }
}

async function engage($: $, held: Hold): Promise<void> {
  await saveHold($, held)
  await publish($, held)
  wasActive = true
  const t = await $.clock.now()
  showStatus($, held, t)
  await stopRunning($)
  const text = `5-hour usage at ${held.percent}%: every Claude Code session is paused for ${duration(held.until - t)}.`
  $.ui.toast(`usage-guard: ${text}`, { timeoutMs: 10_000 })
  await $.ui.notify(text, { title: 'Claude usage guard' }).catch(() => undefined)
}

async function check($: $, limits: readonly SessionRateLimit[]): Promise<void> {
  const t = await $.clock.now()
  const r = toReading(limits, t)
  if (r === null) return
  const last = await read($, reading)
  if (last === null || last.percent !== r.percent || last.resetsAt !== r.resetsAt) {
    await update($, reading, () => r)
  }
  if (r.percent < threshold) return
  const until = holdUntil(r, t)
  const existing = await loadHold($)
  const isSameWindow = existing !== null && Math.abs(existing.until - until) < SAME_WINDOW_MS
  if (isSameWindow && existing.isReleased) return
  if (isSameWindow && isActive(existing, t)) {
    await publish($, existing)
    await stopRunning($)
    return
  }
  await engage($, { percent: r.percent, since: t, until, session: sessionId, reason: 'limit', isReleased: false })
}

async function release($: $): Promise<string> {
  const t = await $.clock.now()
  const held = await loadHold($)
  if (!isActive(held, t)) return 'usage-guard: nothing is paused.'
  const released = { ...held, isReleased: true }
  await saveHold($, released)
  await publish($, released)
  showStatus($, released, t)
  wasActive = false
  await resume($, released)
  return 'usage-guard: released for this window in every session; it trips again after the next reset.'
}

async function describe($: $): Promise<string> {
  const t = await $.clock.now()
  const held = await loadHold($)
  const r = await read($, reading)
  const auto = await isAuto($)
  const usage =
    r === null
      ? '5-hour window: no reading yet (one arrives with the next model response).'
      : `5-hour window: ${r.percent}% used${r.resetsAt === null ? '' : `, resets in ${duration(r.resetsAt - t)}`}.`
  const state = isActive(held, t)
    ? `Paused (${held.reason === 'manual' ? 'manual trip' : `tripped at ${held.percent}%`}), resumes in ${duration(held.until - t)}.`
    : `Watching: pauses every session at ${threshold}%.`
  const queue = (await read($, queued)).length
  const pending = await read($, isPending)
  return [
    usage,
    state,
    `Auto-continue in this session: ${auto ? 'on' : 'off'}${pending ? ' (an interrupted task will resume)' : ''}${queue > 0 ? `, ${queue} queued prompt(s)` : ''}.`,
    `Shared hold file: ${await holdPath($)}`,
  ].join('\n')
}

export const register: Register = (on, options) => {
  threshold = clampThreshold(Number(options.threshold ?? 99))
  autoDefault = options.autoContinue !== false
  warnAt = Math.min(90, threshold - 1)

  on('session.start', async ($, e, next) => {
    const result = await next(e)
    sessionId = await $.session.id()
    await $.command.register({
      name: 'usage-guard',
      description: 'Show or control the 5-hour usage guard',
      argumentHint: 'status | release | auto on|off | trip [minutes]',
      immediate: true,
    })
    await check($, (await $.session.usage()).rateLimits).catch(() => undefined)
    const t = await $.clock.now()
    const held = await loadHold($)
    await publish($, held)
    wasActive = isActive(held, t)
    showStatus($, held, t)
    const hasWork = (await read($, isPending)) || (await read($, queued)).length > 0
    if (!wasActive && hasWork) await resume($, held)
    $.clock.every(POLL_MS, () => {
      void sync($).catch(() => undefined)
    })
    return result
  })

  on('session.measure', async ($, e, next) => {
    if (e.changed.includes('rateLimits')) await check($, e.rateLimits)
    return next(e)
  })

  on('turn.start', async ($, e, next) => {
    running = e.turnId
    return next(e)
  })

  on('turn.complete', async ($, e, next) => {
    if (running === e.turnId) running = undefined
    return next(e)
  })

  on('turn.step', async function* ($, e, next) {
    const t = await $.clock.now()
    const held = await loadHold($)
    await publish($, held)
    if (isActive(held, t)) {
      if (e.agentId === undefined) await update($, isPending, () => true)
      return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: null, usage: null }
    }
    const result = yield* next(e)
    try {
      await check($, (await $.session.usage()).rateLimits)
    } catch {}
    return result
  })

  on('tool.call', async ($, e, next) =>
    isActive(current, await $.clock.now())
      ? { deny: 'usage-guard: the 5-hour usage window is nearly spent; Claude is paused until it resets.' }
      : next(e),
  )

  on('prompt.submit', async ($, e, next) => {
    const t = await $.clock.now()
    const held = await loadHold($)
    await publish($, held)
    if (!isActive(held, t)) return next(e)
    const auto = await isAuto($)
    if (auto && e.text.trim() !== '') await update($, queued, list => [...list, e.text].slice(-QUEUE_LIMIT))
    const later = auto
      ? 'it will be sent automatically after the reset'
      : 'auto-continue is off, so resend it after the reset'
    return {
      drop: `usage-guard: paused at ${held.percent}% of the 5-hour window, resumes in ${duration(held.until - t)}; ${later}. /usage-guard release overrides.`,
    }
  })

  on('command.run', { command: 'usage-guard' }, async ($, e) => {
    const [verb = 'status', arg] = e.args.trim().split(/\s+/).filter(word => word !== '')
    if (verb === 'status') return { text: await describe($) }
    if (verb === 'release') return { text: await release($) }
    if (verb === 'auto') {
      const value = arg === 'on' ? true : arg === 'off' ? false : null
      await update($, autoOverride, () => value)
      const auto = value ?? autoDefault
      return { text: `usage-guard: auto-continue ${auto ? 'on' : 'off'} in this session${value === null ? ' (the configured default)' : ''}.` }
    }
    if (verb === 'trip') {
      const minutes = Math.min(300, Math.max(1, Number(arg ?? 2) || 2))
      const t = await $.clock.now()
      const r = await read($, reading)
      await engage($, {
        percent: r?.percent ?? 0,
        since: t,
        until: t + minutes * 60_000,
        session: sessionId,
        reason: 'manual',
        isReleased: false,
      })
      return { text: `usage-guard: paused every session for ${minutes}m as a test.` }
    }
    return { text: 'Usage: /usage-guard [status | release | auto on|off|default | trip [minutes]]' }
  })

  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    if (e.props.hasSurvey) return next(e)
    const held = await read($, hold)
    const r = await read($, reading)
    await read($, minute)
    const t = await $.clock.now()
    const active = isActive(held, t)
    const isWarning = r !== null && r.percent >= warnAt && (r.resetsAt === null || r.resetsAt > t)
    if (!active && !isWarning) return next(e)
    const { Box, Text, Button } = $.ui.resolve(e)
    if (!active) {
      if (r === null) return next(e)
      const resets = r.resetsAt === null ? '' : ` · resets in ${duration(r.resetsAt - t)}`
      return (
        <Box>
          <Text color="warning">
            5h usage {r.percent}% · usage-guard pauses at {threshold}%{resets}
          </Text>
        </Box>
      )
    }
    const auto = await isAuto($)
    const why = held.reason === 'manual' ? 'test pause' : `5h usage ${held.percent}%`
    return (
      <Box flexDirection="row" gap={1}>
        <Text color="error" bold>
          ⏸ Claude paused
        </Text>
        <Text>
          {why} · resumes in {duration(held.until - t)}
        </Text>
        <Button
          key="auto"
          label={`auto-continue: ${auto ? 'on' : 'off'}`}
          onPress={() => update($, autoOverride, value => !(value ?? autoDefault))}
        />
        <Button key="release" label="release" onPress={() => void release($)} />
      </Box>
    )
  })
}
