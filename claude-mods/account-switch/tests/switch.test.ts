import { expect, mock, test } from 'claude-code/testing'
import type { On } from 'claude-code'
import type { Engine } from 'claude-code/testing'

import {
  accountList,
  chosenAccount,
  handoffText,
  isMisfiled,
  recognize,
  parseAccounts,
  pickerLabel,
  statusText,
  storedLogin,
  tightest,
} from '../hooks/register'

const START = Date.parse('2026-11-24T10:00:00Z')
const RESETS = START + 90 * 60_000
const HANDOFF = '/home/tester/.claude/account-switch/handoff.abc123'
const COMPOSER = { kind: 'composer' } as const
const PRESENTATION = { isFullscreen: false, columns: 120 }
const BAND_PROPS = {
  hasSurvey: false,
  isCollapsed: false,
  isWorking: false,
  maxRows: 10,
  bodyColumns: 120,
  scroll: { offset: 0, bodyRows: 10 },
  view: {},
}

type WorldInit = {
  env?: Record<string, string>
  accounts?: string[]
  answer?: string | null
  configs?: Record<string, string>
}

const loginRecord = (emailAddress: string, organizationType: string, accountUuid: string = crypto.randomUUID()) =>
  JSON.stringify({ numStartups: 3, oauthAccount: { emailAddress, organizationType, accountUuid } })

const TEAM_LOGIN = { '/home/tester/.claude.json': loginRecord('dev@corp.example', 'claude_team') }

function world(on: On, init: WorldInit = {}) {
  const files = new Map<string, string>()
  const commands: string[] = []
  const aborted: string[] = []
  const copied: string[] = []
  const asked: string[][] = []
  const hints: string[] = []
  const statuses: (string | undefined)[] = []
  const toasts: string[] = []
  const reads: string[] = []
  const configs = new Map(Object.entries(init.configs ?? TEAM_LOGIN))
  const accounts = new Set(init.accounts ?? ['personal'])
  mock.env(on, { HOME: '/home/tester', ...(init.env ?? {}) })
  const clock = mock.clock(on, { now: START })
  on('fs.read', ($, e) => {
    reads.push(e.path)
    const text = configs.get(e.path)
    if (text === undefined) throw new Error(`ENOENT: ${e.path}`)
    return { value: text }
  })
  on('fs.write', ($, e) => {
    files.set(e.path, e.text)
    return { value: undefined }
  })
  on('process.run', ($, e) => {
    if (e.argv[0] === '/bin/sh') {
      const stdout = [...accounts].map(name => `"svce"<blob>="claude-${name}-oauth"`).join('\n')
      return { value: { exitCode: 0, stdout, stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }
    }
    const service = e.argv[e.argv.indexOf('-s') + 1] ?? ''
    const name = service.replace(/^claude-/, '').replace(/-oauth$/, '')
    const exitCode = e.argv[0] === 'security' && accounts.has(name) ? 0 : 44
    return { value: { exitCode, stdout: '', stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }
  })
  on('command.run', { command: 'exit' }, ($, e) => {
    commands.push(e.command)
    return { text: '' }
  })
  on('ui.copy', ($, e) => {
    copied.push(e.text)
    return { value: { isCopied: true } }
  })
  on('session.start', ($, e) => ({ cwd: e.cwd }))
  on('session.measure', ($, e) => ({ changed: e.changed }))
  on('turn.start', ($, e) => ({ turnId: e.turnId }))
  on('turn.abort', ($, e) => {
    aborted.push(e.turnId)
    return { value: undefined }
  })
  on('session.id', () => ({ value: 'session-a' }))
  on('session.usage', () => ({ value: { startedAt: START, context: { window: 200_000 }, rateLimits: [] } }))
  on('command.register', ($, e) => {
    hints.push(e.argumentHint ?? '')
    return { value: { command: e.name } }
  })
  on('tool.call', { tool: 'AskUserQuestion' }, ($, e) => {
    const question = e.questions[0]
    asked.push((question?.options ?? []).map(option => option.label))
    if (init.answer === null || question === undefined) return { deny: 'dismissed' }
    return { result: { questions: e.questions, answers: { [question.question]: init.answer ?? 'personal' } } }
  })
  on('command.run', { command: 'login' }, () => {
    configs.set('/home/tester/.claude.json', loginRecord('dev@corp.example', 'claude_team'))
    return { text: '' }
  })
  on('ui.toast', ($, e) => {
    toasts.push(e.text)
    return { value: undefined }
  })
  on('ui.status', ($, e) => {
    statuses.push(e.text)
    return { value: undefined }
  })
  return { files, commands, aborted, copied, asked, hints, statuses, toasts, reads, clock }
}

const wrapped = { CLAUDE_ACCOUNT: 'work', CLAUDE_ACCOUNT_HANDOFF: HANDOFF }

const measure = (percentUsed: number, kind = 'five_hour', resetsAt = RESETS) => ({
  context: { window: 200_000 },
  rateLimits: [{ kind, percentUsed, resetsAt: new Date(resetsAt).toISOString() }],
  changed: ['rateLimits' as const],
})

const start = ($: Engine) =>
  $.session.start({ cwd: '/work', surface: 'terminal', isInteractive: true })

const account = ($: Engine, args: string) =>
  $.command.run({ command: 'account', args, origin: COMPOSER, presentation: PRESENTATION })

test('an idle switch writes the handoff without a continue prompt and exits the session', async ($, on) => {
  const w = world(on, { env: wrapped })
  await start($)
  await account($, 'personal')
  expect(w.files.get(HANDOFF)).toBe('personal\nsession-a\n\n')
  expect(w.commands).toEqual([])
  await w.clock.advance(300)
  expect(w.commands).toEqual(['exit'])
})

test('a switch during a running turn aborts it and asks the next account to continue', async ($, on) => {
  const w = world(on, { env: wrapped })
  await start($)
  await $.turn.start({ text: 'refactor it', turnId: 'turn-1' })
  await account($, 'personal')
  expect(w.aborted).toEqual(['turn-1'])
  const [target, session, prompt] = (w.files.get(HANDOFF) ?? '').split('\n')
  expect(target).toBe('personal')
  expect(session).toBe('session-a')
  expect(prompt).toContain('Continue the task')
})

test('without the wrapper nothing is written or exited and the resume command is copied', async ($, on) => {
  const w = world(on, { env: { CLAUDE_ACCOUNT: 'work' } })
  await start($)
  const result = await account($, 'personal')
  await w.clock.advance(1_000)
  expect(w.files.size).toBe(0)
  expect(w.commands).toEqual([])
  expect(w.copied).toEqual(['claude-as personal --resume session-a'])
  expect(JSON.stringify(result)).toContain('claude-as personal --resume session-a')
})

test('an account with no Keychain token is refused', async ($, on) => {
  const w = world(on, { env: wrapped, accounts: [] })
  await start($)
  const result = await account($, 'personal')
  await w.clock.advance(1_000)
  expect(w.files.size).toBe(0)
  expect(w.commands).toEqual([])
  expect(JSON.stringify(result)).toContain('claude-token set claude-personal-oauth')
})

test('switching to the account already in use does nothing', async ($, on) => {
  const w = world(on, { env: { ...wrapped, CLAUDE_ACCOUNT: 'personal' } })
  await start($)
  await account($, 'personal')
  await w.clock.advance(1_000)
  expect(w.files.size).toBe(0)
  expect(w.commands).toEqual([])
})

test('a name that is not an account name is refused before any lookup', async ($, on) => {
  const w = world(on, { env: wrapped, accounts: ['x;rm'] })
  await start($)
  await account($, 'x;rm')
  await w.clock.advance(1_000)
  expect(w.files.size).toBe(0)
})

test('the work account needs no Keychain token', async ($, on) => {
  const w = world(on, { env: { ...wrapped, CLAUDE_ACCOUNT: 'personal' }, accounts: [] })
  await start($)
  await account($, 'work')
  expect(w.files.get(HANDOFF)).toBe('work\nsession-a\n\n')
})

test('the band offers the fallback once a window reaches the threshold and switches on press', async ($, on) => {
  const w = world(on, { env: wrapped })
  await start($)
  await $.session.measure(measure(94.9))
  const below = await $.ui.mount({ plugin: 'account-switch', surface: 'terminal', component: 'AbovePrompt', props: BAND_PROPS })
  expect(await below.find({ type: 'Text', text: /usage 94.9%/ })).toBeUndefined()
  await below.unmount()
  await $.session.measure(measure(96, 'seven_day'))
  const ui = await $.ui.mount({ plugin: 'account-switch', surface: 'terminal', component: 'AbovePrompt', props: BAND_PROPS })
  expect(await ui.find({ type: 'Text', text: /7-day usage 96%/ })).toBeDefined()
  await ui.press({ key: 'switch' })
  expect(w.files.get(HANDOFF)?.startsWith('personal\nsession-a\n')).toBe(true)
  await ui.unmount()
})

test('at 99% a switch asks the next account to continue even when idle', async ($, on) => {
  const w = world(on, { env: wrapped })
  await start($)
  await $.session.measure(measure(99.2))
  await account($, 'personal')
  expect(w.files.get(HANDOFF)).toContain('Continue the task')
})

test('auto-switch moves the session by itself at 99%', { options: { autoSwitch: true } }, async ($, on) => {
  const w = world(on, { env: wrapped })
  await start($)
  await $.session.measure(measure(98.9))
  expect(w.files.size).toBe(0)
  await $.session.measure(measure(99))
  expect(w.files.get(HANDOFF)?.startsWith('personal\nsession-a\n')).toBe(true)
  await w.clock.advance(300)
  expect(w.commands).toEqual(['exit'])
})

test('auto-switch stays off by default', async ($, on) => {
  const w = world(on, { env: wrapped })
  await start($)
  await $.session.measure(measure(100))
  await w.clock.advance(1_000)
  expect(w.files.size).toBe(0)
  expect(w.commands).toEqual([])
})

test('tightest picks the fullest live window and ignores expired ones', async () => {
  for (let run = 0; run < 500; run += 1) {
    const now = START
    const limits = Array.from({ length: Math.floor(Math.random() * 4) }, () => ({
      kind: Math.random() < 0.5 ? 'five_hour' : 'seven_day',
      percentUsed: Math.round(Math.random() * 1000) / 10,
      resetsAt: new Date(now + (Math.random() < 0.2 ? -1 : 1) * (1 + Math.floor(Math.random() * 3_600_000))).toISOString(),
    }))
    const live = limits.filter(limit => Date.parse(limit.resetsAt) > now)
    const picked = tightest(limits, now)
    if (live.length === 0) {
      if (picked !== null) throw new Error(`expected null for ${JSON.stringify(limits)}`)
      continue
    }
    const best = Math.max(...live.map(limit => limit.percentUsed))
    if (picked === null || picked.percent !== best) throw new Error(`picked ${JSON.stringify(picked)} from ${JSON.stringify(limits)}`)
  }
})

test('handoff text round-trips through the three lines the fish wrapper reads', async () => {
  for (let run = 0; run < 500; run += 1) {
    const account = `a${Math.random().toString(36).slice(2, 10)}`
    const session = crypto.randomUUID()
    const prompt = Math.random() < 0.5 ? '' : `continue ${Math.random()}`
    const [a, s, p, rest] = handoffText(account, session, prompt).split('\n')
    if (a !== account || s !== session || p !== prompt || rest !== '') throw new Error(`${account} ${session} ${prompt}`)
  }
})

test('/account opens a picker of every stored account with the current one marked', async ($, on) => {
  const w = world(on, { env: wrapped, accounts: ['personal', 'side'] })
  await start($)
  await account($, '')
  expect(w.asked).toEqual([['work (current)', 'personal', 'side']])
  expect(w.files.get(HANDOFF)).toBe('personal\nsession-a\n\n')
})

test('picking the current account in the picker stays put', async ($, on) => {
  const w = world(on, { env: wrapped, answer: 'work (current)' })
  await start($)
  const result = await account($, '')
  await w.clock.advance(1_000)
  expect(w.files.size).toBe(0)
  expect(w.commands).toEqual([])
  expect(JSON.stringify(result)).toContain('Staying on the work account')
})

test('a dismissed picker falls back to the account list', async ($, on) => {
  const w = world(on, { env: wrapped, answer: null })
  await start($)
  const result = await account($, '')
  expect(w.files.size).toBe(0)
  expect(JSON.stringify(result)).toContain('● work  (current)')
  expect(JSON.stringify(result)).toContain('○ personal')
})

test('with only the work account the picker is skipped and the add command is shown', async ($, on) => {
  const w = world(on, { env: wrapped, accounts: [] })
  await start($)
  const result = await account($, '')
  expect(w.asked).toEqual([])
  expect(JSON.stringify(result)).toContain('claude-token set claude-<name>-oauth')
})

test('/account list shows current and available accounts', async ($, on) => {
  world(on, { env: { ...wrapped, CLAUDE_ACCOUNT: 'personal' } })
  await start($)
  const result = JSON.stringify(await account($, 'list'))
  expect(result).toContain('○ work')
  expect(result).toContain('● personal  (current)')
})

test('the command hint names the accounts found in the Keychain', async ($, on) => {
  const w = world(on, { env: wrapped, accounts: ['personal'] })
  await start($)
  expect(w.hints[0]).toBe('[work | personal | list]')
})

test('parsed accounts always start with work, hold the current one, and never duplicate', async () => {
  const names = ['personal', 'side', 'work', 'Bad', 'x_y', 'a1-b']
  for (let run = 0; run < 500; run += 1) {
    const picked = names.filter(() => Math.random() < 0.5)
    const lines = [...picked, ...picked.filter(() => Math.random() < 0.3)]
      .map(name => `"svce"<blob>="claude-${name}-oauth"`)
      .join(Math.random() < 0.5 ? '\n' : ' junk ')
    const current = Math.random() < 0.5 ? 'work' : 'side'
    const accounts = parseAccounts(lines, current)
    const valid = new Set(picked.filter(name => /^[a-z][a-z0-9-]*$/.test(name)))
    if (accounts[0] !== 'work') throw new Error(`work not first: ${accounts}`)
    if (new Set(accounts).size !== accounts.length) throw new Error(`duplicate in ${accounts}`)
    if (!accounts.includes(current)) throw new Error(`current ${current} missing from ${accounts}`)
    for (const name of valid) if (!accounts.includes(name)) throw new Error(`${name} missing from ${accounts}`)
    for (const name of accounts) if (name !== 'work' && name !== current && !valid.has(name)) throw new Error(`stray ${name}`)
  }
})

test('a picker label maps back to its account name', async () => {
  for (const name of ['work', 'personal', 'side-2']) {
    for (const current of ['work', 'personal']) {
      if (chosenAccount(pickerLabel(name, current)) !== name) throw new Error(`${name} / ${current}`)
    }
  }
  expect(accountList(['work', 'personal'], 'work')).toBe('● work  (current)\n○ personal')
})

const PERSONAL_ID = 'personal-account-uuid'
const PERSONAL_RECORD = '/home/tester/.claude-personal/.claude.json'
const personalEverywhere = {
  '/home/tester/.claude.json': loginRecord('me@mail.example', 'claude_max', PERSONAL_ID),
  [PERSONAL_RECORD]: loginRecord('me@mail.example', 'claude_max', PERSONAL_ID),
}

test('the status line names the work account and its login', async ($, on) => {
  const w = world(on, { env: wrapped })
  await start($)
  expect(w.statuses.at(-1)).toBe('work · dev@corp.example (Team)')
  expect(w.toasts).toEqual([])
})

test('a work slot whose stored login is the personal account is shown as personal', async ($, on) => {
  const w = world(on, { env: wrapped, configs: personalEverywhere })
  await start($)
  expect(w.statuses.at(-1)).toBe('personal · me@mail.example (Max)')
  expect(w.toasts).toEqual([])
  const listed = JSON.stringify(await account($, 'list'))
  expect(listed).toContain('● personal  (current)')
  expect(listed).toContain('Started as work with no work token stored, so it fell back to the login in ~/.claude.json: the personal account.')
})

test('a work slot holding the personal login refuses to switch to personal or to work', async ($, on) => {
  const w = world(on, { env: wrapped, configs: personalEverywhere })
  await start($)
  expect(JSON.stringify(await account($, 'personal'))).toContain('Already on the personal account')
  expect(JSON.stringify(await account($, 'work'))).toContain('which is the personal account (me@mail.example)')
  await w.clock.advance(1_000)
  expect(w.files.size).toBe(0)
  expect(w.commands).toEqual([])
})

test('without a work token, personal cannot switch to a work slot that holds the personal login', async ($, on) => {
  const w = world(on, {
    env: { CLAUDE_ACCOUNT: 'personal', CLAUDE_ACCOUNT_HANDOFF: HANDOFF, CLAUDE_CODE_OAUTH_TOKEN: 'tok' },
    configs: personalEverywhere,
  })
  await start($)
  const result = JSON.stringify(await account($, 'work'))
  expect(result).toContain('Store a work token once and switching never needs /login')
  expect(result).toContain('claude-token set claude-work-oauth')
  expect(w.files.size).toBe(0)
})

test('with a work token stored, personal switches to work whatever the stored login is', async ($, on) => {
  const w = world(on, {
    env: { CLAUDE_ACCOUNT: 'personal', CLAUDE_ACCOUNT_HANDOFF: HANDOFF, CLAUDE_CODE_OAUTH_TOKEN: 'tok' },
    configs: personalEverywhere,
    accounts: ['personal', 'work'],
  })
  await start($)
  await account($, 'work')
  expect(w.files.get(HANDOFF)).toBe('work\nsession-a\n\n')
  await w.clock.advance(300)
  expect(w.commands).toEqual(['exit'])
})

test('a work token session is named work and offered nothing to log in to', async ($, on) => {
  const w = world(on, { env: { ...wrapped, CLAUDE_CODE_OAUTH_TOKEN: 'tok' }, configs: personalEverywhere, accounts: ['personal', 'work'] })
  await start($)
  expect(w.statuses.at(-1)).toBe('work')
  expect(w.toasts).toEqual([])
  const listed = JSON.stringify(await account($, 'list'))
  expect(listed).toContain('● work  (current)')
  expect(listed).not.toContain('/login')
})

test('the band does not offer personal to a session already on the personal login', async ($, on) => {
  world(on, { env: wrapped, configs: personalEverywhere })
  await start($)
  await $.session.measure(measure(97))
  const ui = await $.ui.mount({ plugin: 'account-switch', surface: 'terminal', component: 'AbovePrompt', props: BAND_PROPS })
  expect(await ui.find({ type: 'Button' })).toBeUndefined()
  await ui.unmount()
})

test('a work slot on an unrecognised personal plan is flagged in the status, a toast, and the list', async ($, on) => {
  const w = world(on, { env: wrapped, configs: { '/home/tester/.claude.json': loginRecord('me@mail.example', 'claude_max') } })
  await start($)
  expect(w.statuses.at(-1)).toBe('work? me@mail.example (Max) is not a Team seat')
  expect(w.toasts.join('\n')).toContain('not a Team seat')
  const listed = JSON.stringify(await account($, 'list'))
  expect(listed).toContain('⚠ With no work token stored, work runs on the login in ~/.claude.json.')
})

test('/login refreshes the status from the new stored login', async ($, on) => {
  const w = world(on, { env: wrapped, configs: personalEverywhere })
  await start($)
  await $.command.run({ command: 'login', args: '', origin: COMPOSER, presentation: PRESENTATION })
  expect(w.statuses.at(-1)).toBe('work · dev@corp.example (Team)')
})

const login = ($: Engine) => $.command.run({ command: 'login', args: '', origin: COMPOSER, presentation: PRESENTATION })
const SECOND_LOGIN = loginRecord('second@corp.example', 'claude_team')

test('/login on a healthy work login can move only this session and leaves the shared login alone', async ($, on) => {
  const w = world(on, { env: wrapped, answer: 'Move only this session to personal', configs: { '/home/tester/.claude.json': SECOND_LOGIN } })
  await start($)
  await login($)
  expect(w.files.get(HANDOFF)).toBe('personal\nsession-a\n\n')
  expect(w.statuses.at(-1)).toContain('second@corp.example')
})

test('/login on a healthy work login does nothing when the question is dismissed', async ($, on) => {
  const w = world(on, { env: wrapped, answer: null, configs: { '/home/tester/.claude.json': SECOND_LOGIN } })
  await start($)
  expect(JSON.stringify(await login($))).toContain('Login unchanged')
  expect(w.files.size).toBe(0)
  await account($, 'list')
  expect(w.statuses.at(-1)).toContain('second@corp.example')
})

test('/login still signs in to work again when asked', async ($, on) => {
  const w = world(on, { env: wrapped, answer: 'Sign in to work again (it expired)', configs: { '/home/tester/.claude.json': SECOND_LOGIN } })
  await start($)
  await login($)
  expect(w.asked.length).toBe(1)
  expect(w.statuses.at(-1)).toContain('dev@corp.example')
})

test('/login in the Isaac lead asks nothing when ISAAC_RUN_ID is set, because Isaac answers it itself', async ($, on) => {
  const w = world(on, { env: { ...wrapped, ISAAC_RUN_ID: 'run' } })
  await start($)
  await login($)
  expect(w.asked).toEqual([])
})

test('/login still asks when the run id variable is empty', async ($, on) => {
  const w = world(on, { env: { ...wrapped, ISAAC_RUN_ID: '', CLAUDE_CONFIG_DIR: '' } })
  await start($)
  await login($)
  expect(w.asked.length).toBe(1)
})

test('a token session without its own config dir skips the stored login and shows its slot', async ($, on) => {
  const w = world(on, { env: { CLAUDE_ACCOUNT: 'personal', CLAUDE_ACCOUNT_HANDOFF: HANDOFF, CLAUDE_CODE_OAUTH_TOKEN: 'tok' } })
  await start($)
  expect(w.reads).not.toContain('/home/tester/.claude.json')
  expect(w.statuses.at(-1)).toBe('personal')
  expect(w.toasts).toEqual([])
})

test('a clauded session reads its own config dir and is named personal', async ($, on) => {
  const w = world(on, {
    env: { CLAUDE_CONFIG_DIR: '/home/tester/.claude-personal/', CLAUDE_CODE_OAUTH_TOKEN: 'tok' },
    configs: { [PERSONAL_RECORD]: loginRecord('me@mail.example', 'claude_max', PERSONAL_ID) },
  })
  await start($)
  expect(w.statuses.at(-1)).toBe('personal · me@mail.example (Max)')
  expect(w.toasts).toEqual([])
})

test('an unwrapped session on a login no account matches shows the login alone', async ($, on) => {
  const w = world(on, { configs: { '/home/tester/.claude.json': loginRecord('other@mail.example', 'claude_pro') } })
  await start($)
  expect(w.statuses.at(-1)).toBe('other@mail.example (Pro)')
})

test('an unreadable login record falls back to the slot name', async ($, on) => {
  const w = world(on, { env: wrapped, configs: {} })
  await start($)
  expect(w.statuses.at(-1)).toBe('work')
})

const randomText = () =>
  Array.from({ length: Math.floor(Math.random() * 40) }, () =>
    String.fromCodePoint(Math.random() < 0.8 ? 32 + Math.floor(Math.random() * 95) : Math.floor(Math.random() * 0x2fff)),
  ).join('')

const PLANS = ['', 'claude_free', 'claude_pro', 'claude_max', 'claude_team', 'claude_enterprise', 'claude_future']

test('a stored login round-trips its email, plan and account id, and junk never throws', async () => {
  for (let run = 0; run < 500; run += 1) {
    const email = `${randomText()}@x`
    const plan = PLANS[Math.floor(Math.random() * PLANS.length)] ?? ''
    const id = Math.random() < 0.2 ? '' : crypto.randomUUID()
    const login = storedLogin(loginRecord(email, plan, id))
    if (login?.email !== email || login.plan !== plan || login.accountId !== id) {
      throw new Error(`${JSON.stringify(email)} ${plan} ${id} -> ${JSON.stringify(login)}`)
    }
    const junk = Math.random() < 0.5 ? randomText() : JSON.stringify({ oauthAccount: Math.random() < 0.5 ? null : { emailAddress: Math.random() } })
    if (storedLogin(junk) !== null) throw new Error(`junk accepted: ${JSON.stringify(junk)}`)
  }
})

test('recognize names the known account sharing the login id, else keeps the slot', async () => {
  const names = ['personal', 'side', 'lab']
  for (let run = 0; run < 500; run += 1) {
    const ids = names.map(() => (Math.random() < 0.3 ? 'shared' : crypto.randomUUID()))
    const known = new Map(names.filter(() => Math.random() < 0.7).map(name => [name, { email: `${name}@x`, plan: 'claude_max', accountId: ids[names.indexOf(name)] ?? '' }]))
    const login = { email: `${randomText()}@y`, plan: 'claude_max', accountId: Math.random() < 0.5 ? 'shared' : crypto.randomUUID() }
    const slot = Math.random() < 0.3 ? undefined : 'work'
    const named = recognize(login, slot, known)
    const matches = [...known].filter(([, record]) => record.accountId === login.accountId).map(([name]) => name)
    const expected = matches[0] ?? slot
    if (named !== expected) throw new Error(`${named} != ${expected} for ${JSON.stringify([...known])} ${JSON.stringify(login)}`)
  }
})

test('only work on a known non-Team plan is misfiled, and only then the status warns', async () => {
  for (const name of [undefined, 'work', 'personal']) {
    for (const plan of PLANS) {
      const login = { email: 'a@b', plan, accountId: 'id' }
      const expected = name === 'work' && ['claude_free', 'claude_pro', 'claude_max', 'claude_future'].includes(plan)
      if (isMisfiled(name, login) !== expected) throw new Error(`${name} ${plan}`)
      if (statusText(name, login).includes('not a Team seat') !== expected) throw new Error(`status ${name} ${plan}`)
    }
    if (isMisfiled(name, null)) throw new Error(`token login misfiled for ${name}`)
  }
})
