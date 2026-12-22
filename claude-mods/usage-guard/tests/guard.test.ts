import { expect, mock, test } from 'claude-code/testing'
import type { On } from 'claude-code'

import { duration } from '../hooks/register'

const START = Date.parse('2026-10-11T10:00:00Z')
const RESETS = START + 30 * 60_000
const HOLD_FILE = '/home/tester/.claude/usage-guard/hold.json'
const COMPOSER = { kind: 'composer' } as const
const BAND_PROPS = {
  hasSurvey: false,
  isWorking: false,
  maxRows: 10,
  bodyColumns: 120,
  scroll: { offset: 0, bodyRows: 10 },
  view: {},
}

function world(on: On, env: Record<string, string> = {}) {
  const files = new Map<string, string>()
  const submitted: string[] = []
  const aborted: string[] = []
  const requests: number[] = []
  mock.env(on, { HOME: '/home/tester', ...env })
  const clock = mock.clock(on, { now: START })
  on('fs.read', ($, e) => {
    const text = files.get(e.path)
    if (text === undefined) throw new Error(`ENOENT: ${e.path}`)
    return { value: text }
  })
  on('fs.write', ($, e) => {
    files.set(e.path, e.text)
    return { value: undefined }
  })
  on('session.start', ($, e) => ({ cwd: e.cwd }))
  on('session.measure', ($, e) => ({ changed: e.changed }))
  on('turn.start', ($, e) => ({ turnId: e.turnId }))
  on('session.id', () => ({ value: 'session-a' }))
  on('session.usage', () => ({ value: { startedAt: START, context: { window: 200_000 }, rateLimits: [] } }))
  on('command.register', ($, e) => ({ value: { command: e.name } }))
  on('turn.abort', ($, e) => {
    aborted.push(e.turnId)
    return { value: undefined }
  })
  on('ui.notify', () => ({ value: { isSent: true, channel: 'terminal_bell' } }))
  on('ui.toast', () => ({ value: undefined }))
  on('ui.status', () => ({ value: undefined }))
  on('prompt.submit', ($, e) => {
    submitted.push(e.text)
    return { text: e.text }
  })
  on('turn.step', async function* ($, e) {
    requests.push(e.index)
    return { turnId: e.turnId, index: e.index, answer: 'ok', toolUses: [], stopReason: 'end_turn', usage: null }
  })
  const readHold = () => JSON.parse(files.get(HOLD_FILE) ?? 'null')
  return { files, submitted, aborted, requests, clock, readHold }
}

const window = (percentUsed: number, resetsAt = RESETS) => [
  { kind: 'five_hour', percentUsed, resetsAt: new Date(resetsAt).toISOString() },
]

const measure = (percentUsed: number, resetsAt?: number) => ({
  context: { window: 200_000 },
  rateLimits: window(percentUsed, resetsAt),
  changed: ['rateLimits' as const],
})

test('below the threshold nothing is held', async ($, on) => {
  const w = world(on)
  await $.session.start({ cwd: '/work', surface: 'terminal', isInteractive: true })
  await $.session.measure(measure(98.9))
  expect(w.readHold()).toBe(null)
  const prompt = await $.prompt.submit({ text: 'hello', wait: false, origin: COMPOSER })
  expect(prompt).toEqual({ text: 'hello' })
})

test('reaching the threshold writes a shared hold until just after the reset', async ($, on) => {
  const w = world(on)
  await $.session.start({ cwd: '/work', surface: 'terminal', isInteractive: true })
  await $.session.measure(measure(99.2))
  const hold = w.readHold()
  expect(hold.percent).toBe(99.2)
  expect(hold.until).toBe(RESETS + 60_000)
  expect(hold.isReleased).toBe(false)
})

test('a running turn is aborted when the threshold trips', async ($, on) => {
  const w = world(on)
  await $.session.start({ cwd: '/work', surface: 'terminal', isInteractive: true })
  await $.turn.start({ text: 'refactor it', turnId: 'turn-1' })
  await $.session.measure(measure(99.5))
  expect(w.aborted).toEqual(['turn-1'])
})

test('while held, model requests are not sent and prompts are refused', async ($, on) => {
  const w = world(on)
  await $.session.start({ cwd: '/work', surface: 'terminal', isInteractive: true })
  await $.session.measure(measure(99))
  const step = $.turn.step({ turnId: 'turn-2', index: 0, model: 'claude-opus-5-5', messageCount: 3 })
  let item = await step.next()
  while (item.done !== true) item = await step.next()
  expect(item.value.stopReason).toBe(null)
  expect(item.value.toolUses).toEqual([])
  expect(w.requests).toEqual([])
  const prompt = await $.prompt.submit({ text: 'keep going', wait: false, origin: COMPOSER })
  expect('drop' in prompt).toBe(true)
  expect(w.submitted).toEqual([])
})

test('a hold written by another session pauses this one within a poll', async ($, on) => {
  const w = world(on)
  await $.session.start({ cwd: '/work', surface: 'terminal', isInteractive: true })
  await $.turn.start({ text: 'long task', turnId: 'turn-3' })
  w.files.set(
    HOLD_FILE,
    JSON.stringify({ percent: 99.1, since: START, until: RESETS, session: 'session-b', reason: 'limit', isReleased: false }),
  )
  await w.clock.advance(3_000)
  expect(w.aborted).toEqual(['turn-3'])
})

test('after the reset the interrupted task and queued prompts are resubmitted', async ($, on) => {
  const w = world(on)
  await $.session.start({ cwd: '/work', surface: 'terminal', isInteractive: true })
  await $.turn.start({ text: 'migrate', turnId: 'turn-4' })
  await $.session.measure(measure(99.4))
  await $.prompt.submit({ text: 'also update the docs', wait: false, origin: COMPOSER })
  await w.clock.set(RESETS + 60_000 + 3_000)
  expect(w.submitted.length).toBe(1)
  expect(w.submitted[0]).toContain('usage window has reset')
  expect(w.submitted[0]).toContain('also update the docs')
})

test('with auto-continue off nothing is resubmitted after the reset', { options: { autoContinue: false } }, async ($, on) => {
  const w = world(on)
  await $.session.start({ cwd: '/work', surface: 'terminal', isInteractive: true })
  await $.turn.start({ text: 'migrate', turnId: 'turn-5' })
  await $.session.measure(measure(99.4))
  await w.clock.set(RESETS + 60_000 + 3_000)
  expect(w.submitted).toEqual([])
})

test('release lifts the hold for the window and the same window does not re-trip', async ($, on) => {
  const w = world(on)
  await $.session.start({ cwd: '/work', surface: 'terminal', isInteractive: true })
  await $.session.measure(measure(99.3))
  const presentation = { isFullscreen: false, columns: 120 }
  await $.command.run({ command: 'usage-guard', args: 'release', origin: COMPOSER, presentation })
  expect(w.readHold().isReleased).toBe(true)
  await $.session.measure(measure(99.8))
  expect(w.readHold().isReleased).toBe(true)
  const prompt = await $.prompt.submit({ text: 'go on', wait: false, origin: COMPOSER })
  expect(prompt).toEqual({ text: 'go on' })
})

test('a session on another account keeps its own hold and ignores the work one', async ($, on) => {
  const w = world(on, { CLAUDE_ACCOUNT: 'personal' })
  w.files.set(
    HOLD_FILE,
    JSON.stringify({ percent: 99.1, since: START, until: RESETS, session: 'session-b', reason: 'limit', isReleased: false }),
  )
  await $.session.start({ cwd: '/work', surface: 'terminal', isInteractive: true })
  const prompt = await $.prompt.submit({ text: 'keep going', wait: false, origin: COMPOSER })
  expect(prompt).toEqual({ text: 'keep going' })
  await $.session.measure(measure(99.3))
  expect(JSON.parse(w.files.get('/home/tester/.claude/usage-guard/hold-personal.json') ?? 'null').percent).toBe(99.3)
  expect(w.readHold().session).toBe('session-b')
})

test('a reading whose reset time has passed is ignored', async ($, on) => {
  const w = world(on)
  await $.session.start({ cwd: '/work', surface: 'terminal', isInteractive: true })
  await $.session.measure(measure(100, START - 1_000))
  expect(w.readHold()).toBe(null)
})

test('the threshold option is honoured', { options: { threshold: 99.5 } }, async ($, on) => {
  const w = world(on)
  await $.session.start({ cwd: '/work', surface: 'terminal', isInteractive: true })
  await $.session.measure(measure(99.4))
  expect(w.readHold()).toBe(null)
  await $.session.measure(measure(99.5))
  expect(w.readHold().percent).toBe(99.5)
})

test('duration never shows more minutes than an hour holds and rounds up', async () => {
  for (let run = 0; run < 500; run += 1) {
    const ms = Math.floor(Math.random() * 6 * 3_600_000)
    const text = duration(ms)
    const match = /^(?:(\d+)h (\d{2})m|(\d+)m|<1m)$/.exec(text)
    if (match === null) throw new Error(`unexpected format for ${ms}: ${text}`)
    const minutes = match[1] !== undefined ? Number(match[1]) * 60 + Number(match[2]) : Number(match[3] ?? 0)
    if (minutes * 60_000 < ms || (minutes - 1) * 60_000 >= ms) throw new Error(`${ms} ms rendered as ${text}`)
  }
})

test('the band above the prompt shows the pause and releases on press', async ($, on) => {
  const w = world(on)
  await $.session.start({ cwd: '/work', surface: 'terminal', isInteractive: true })
  await $.session.measure(measure(99.6))
  for (const surface of ['terminal', 'desktop'] as const) {
    const ui = await $.ui.mount({
      plugin: 'usage-guard',
      surface,
      component: 'AbovePrompt',
      props: BAND_PROPS,
    })
    expect(await ui.find({ type: 'Text', text: /Claude paused/ })).toBeDefined()
    await ui.unmount()
  }
  const ui = await $.ui.mount({
    plugin: 'usage-guard',
    surface: 'terminal',
    component: 'AbovePrompt',
    props: BAND_PROPS,
  })
  await ui.press({ key: 'release' })
  expect(w.readHold().isReleased).toBe(true)
  await ui.unmount()
})
