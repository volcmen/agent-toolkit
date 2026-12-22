import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register, SessionRateLimit } from 'claude-code'

import type { Usage } from '../types'

type $ = EngineInterface

const WORK = 'work'
const AUTO_AT = 99
const PICKER_LIMIT = 4
const CURRENT_MARK = ' (current)'
const ACCOUNT_NAME = /^[a-z][a-z0-9-]{0,30}$/
const KEYCHAIN_ITEMS = `security dump-keychain 2>/dev/null | grep -o '"svce"<blob>="claude-[a-z0-9-]*-oauth"'`
const TEAM_PLANS = new Set(['claude_team', 'claude_enterprise'])
const PLAN_NAMES: Record<string, string> = {
  claude_free: 'Free',
  claude_pro: 'Pro',
  claude_max: 'Max',
  claude_team: 'Team',
  claude_enterprise: 'Enterprise',
}
const CONTINUE_TEXT =
  'This session just moved to another Claude account. Continue the task you were working on, picking up exactly where you left off.'

const LOGIN_QUESTION =
  '/login changes the account for every work session at once and drops their Remote Control. What do you want to do?'
const SIGN_IN_AGAIN = 'Sign in to work again (it expired)'

const usage = atom({ plugin: 'account-switch', key: 'usage' } as const, null)
const isSwitching = atom({ plugin: 'account-switch', key: 'isSwitching' } as const, false)

export type Login = { email: string; plan: string; accountId: string }

export type Seen = {
  slot: string | undefined
  login: Login | null
  name: string | undefined
  accounts: string[]
  known: ReadonlyMap<string, Login>
  home: string | undefined
}

let fallback = 'personal'
let offerAt = 95
let autoSwitch = false
let running: string | undefined
let seen: Seen | undefined

export const clampPercent = (value: number, fallbackValue: number): number =>
  Number.isFinite(value) ? Math.min(100, Math.max(50, value)) : fallbackValue

export const tightest = (limits: readonly SessionRateLimit[], t: number): Usage | null => {
  const windows = limits
    .filter(limit => limit.kind === 'five_hour' || limit.kind === 'seven_day')
    .map(limit => {
      const parsed = limit.resetsAt === undefined ? NaN : Date.parse(limit.resetsAt)
      return { kind: limit.kind, percent: limit.percentUsed, resetsAt: Number.isFinite(parsed) ? parsed : null }
    })
    .filter(window => window.resetsAt === null || window.resetsAt > t)
  if (windows.length === 0) return null
  return windows.reduce((a, b) => (b.percent > a.percent ? b : a))
}

export const handoffText = (account: string, sessionId: string, prompt: string): string =>
  `${account}\n${sessionId}\n${prompt}\n`

export const windowLabel = (kind: string): string => (kind === 'seven_day' ? '7-day' : '5-hour')

export const parseAccounts = (keychainLines: string, current: string): string[] => {
  const found = [...keychainLines.matchAll(/"claude-([a-z0-9-]+)-oauth"/g)]
    .map(match => match[1] ?? '')
    .filter(name => ACCOUNT_NAME.test(name) && name !== WORK)
  const named = [...new Set([...found, ...(current === WORK ? [] : [current])])].sort()
  return [WORK, ...named]
}

export const pickerLabel = (name: string, current: string): string => (name === current ? `${name}${CURRENT_MARK}` : name)

export const chosenAccount = (answer: string): string => answer.trim().toLowerCase().replace(CURRENT_MARK, '')

type LoginRecord = { oauthAccount?: { emailAddress?: unknown; organizationType?: unknown; accountUuid?: unknown } } | null

export const storedLogin = (configText: string): Login | null => {
  let parsed: unknown
  try {
    parsed = JSON.parse(configText)
  } catch {
    return null
  }
  const account = (parsed as LoginRecord)?.oauthAccount
  if (typeof account?.emailAddress !== 'string' || account.emailAddress === '') return null
  return {
    email: account.emailAddress,
    plan: typeof account.organizationType === 'string' ? account.organizationType : '',
    accountId: typeof account.accountUuid === 'string' ? account.accountUuid : '',
  }
}

export const sameAccount = (a: Login, b: Login): boolean =>
  a.accountId !== '' && b.accountId !== '' ? a.accountId === b.accountId : a.email.toLowerCase() === b.email.toLowerCase()

export const recognize = (login: Login | null, slot: string | undefined, known: ReadonlyMap<string, Login>): string | undefined => {
  if (login === null) return slot
  for (const [name, record] of known) if (sameAccount(login, record)) return name
  return slot
}

export const planName = (plan: string): string => PLAN_NAMES[plan] ?? (plan === '' ? 'unknown plan' : plan)

export const isMisfiled = (name: string | undefined, login: Login | null): boolean =>
  name === WORK && login !== null && login.plan !== '' && !TEAM_PLANS.has(login.plan)

export const statusText = (name: string | undefined, login: Login | null): string => {
  if (login === null) return name ?? 'token login'
  const who = `${login.email} (${planName(login.plan)})`
  if (name === undefined) return who
  return isMisfiled(name, login) ? `${name}? ${who} is not a Team seat` : `${name} · ${who}`
}

export const accountList = (accounts: readonly string[], current: string): string =>
  accounts.map(name => (name === current ? `● ${name}  (current)` : `○ ${name}`)).join('\n')

const present = (value: string | undefined): string | undefined => (value === '' ? undefined : value)

const loginRecordPath = (dir: string | undefined): string | undefined =>
  dir === undefined ? undefined : `${dir.replace(/\/+$/, '')}/.claude.json`

async function readLogin($: $, path: string | undefined): Promise<Login | null> {
  if (path === undefined) return null
  return storedLogin(await $.fs.read(path).catch(() => ''))
}

async function sessionLogin($: $, home: string | undefined): Promise<Login | null> {
  const configDir = present(await $.env.get('CLAUDE_CONFIG_DIR'))
  const hasToken = present(await $.env.get('CLAUDE_CODE_OAUTH_TOKEN')) !== undefined
  if (hasToken && configDir === undefined) return null
  return readLogin($, loginRecordPath(configDir ?? home))
}

async function knownLogins($: $, names: readonly string[], home: string | undefined): Promise<Map<string, Login>> {
  const known = new Map<string, Login>()
  if (home === undefined) return known
  for (const name of names) {
    if (name === WORK) continue
    const login = await readLogin($, loginRecordPath(`${home}/.claude-${name}`))
    if (login !== null) known.set(name, login)
  }
  return known
}

async function refresh($: $): Promise<Seen> {
  const slot = present(await $.env.get('CLAUDE_ACCOUNT'))
  const home = present(await $.env.get('HOME'))
  const listed = (await $.process.run(['/bin/sh', '-c', KEYCHAIN_ITEMS]).catch(() => null))?.stdout ?? ''
  const known = await knownLogins($, parseAccounts(listed, slot ?? WORK), home)
  const login = await sessionLogin($, home)
  const name = recognize(login, slot, known)
  seen = { slot, login, name, known, home, accounts: parseAccounts(listed, name ?? WORK) }
  $.ui.status(statusText(name, login))
  return seen
}

async function currentAccount($: $): Promise<string> {
  return (seen ?? (await refresh($))).name ?? WORK
}

async function hasToken($: $, name: string): Promise<boolean> {
  const found = await $.process.run(['security', 'find-generic-password', '-s', `claude-${name}-oauth`])
  return found.exitCode === 0
}

async function registerCommand($: $, accounts: readonly string[]): Promise<void> {
  await $.command.register({
    name: 'account',
    description: 'Pick the Claude account for this session (shows current and available)',
    argumentHint: `[${accounts.join(' | ')} | list]`,
    immediate: true,
  })
}

async function shouldContinue($: $): Promise<boolean> {
  const u = await read($, usage)
  return running !== undefined || (u !== null && u.percent >= AUTO_AT)
}

async function stopRunning($: $): Promise<void> {
  const turnId = running
  if (turnId === undefined) return
  running = undefined
  await $.turn.abort({ turnId }).catch(() => undefined)
}

export const addHint = (name: string): string =>
  `claude setup-token (sign in as ${name} in the browser), then claude-token set claude-${name}-oauth`

export const workSlotTaken = (stored: Login, holder: string): string =>
  `No work token is stored, so work falls back to the login in ~/.claude.json, which is the ${holder} account (${stored.email}). Store a work token once and switching never needs /login:\n  ${addHint(WORK)}`

async function workSlotHolder($: $, now: Seen): Promise<{ stored: Login; holder: string } | null> {
  const stored = await readLogin($, loginRecordPath(now.home))
  if (stored === null) return null
  const holder = recognize(stored, WORK, now.known) ?? WORK
  return holder === WORK ? null : { stored, holder }
}

async function switchTo($: $, target: string): Promise<string> {
  const now = seen ?? (await refresh($))
  const from = now.name ?? WORK
  if (!ACCOUNT_NAME.test(target)) return `"${target}" is not an account name.`
  if (target === from) return `Already on the ${from} account.`
  const targetHasToken = await hasToken($, target)
  if (!targetHasToken && target !== WORK) {
    return `No Keychain item claude-${target}-oauth. Add the token with:\n  ${addHint(target)}`
  }
  if (!targetHasToken) {
    const taken = await workSlotHolder($, now)
    if (taken !== null) return workSlotTaken(taken.stored, taken.holder)
  }
  const sessionId = await $.session.id()
  const handoff = present(await $.env.get('CLAUDE_ACCOUNT_HANDOFF'))
  if (handoff === undefined) {
    const line = `claude-as ${target} --resume ${sessionId}`
    await $.ui.copy({ text: line }).catch(() => undefined)
    return `This session was not started through the fish \`claude\` wrapper, so it cannot relaunch itself.\nExit, then run (copied to the clipboard):\n  ${line}`
  }
  const prompt = (await shouldContinue($)) ? CONTINUE_TEXT : ''
  await update($, isSwitching, () => true)
  await $.fs.write(handoff, handoffText(target, sessionId, prompt))
  await stopRunning($)
  $.ui.toast(`Moving this session from ${from} to ${target}…`)
  $.clock.after(300, () => {
    void $.command.run({ command: 'exit' }).catch(async () => {
      await $.fs.write(handoff, '')
      await update($, isSwitching, () => false)
      $.ui.toast('Could not exit the session; switch cancelled', { timeoutMs: 8_000 })
    })
  })
  return `Relaunching this session on the ${target} account${prompt === '' ? '' : ' and continuing the task'}.`
}

export const loginLine = (now: Pick<Seen, 'slot' | 'login' | 'name'>): string[] => {
  if (now.login === null) return [`Signed in with the ${now.name ?? 'unnamed'} setup token from the Keychain.`]
  const who = `${now.login.email} (${planName(now.login.plan)})`
  if (now.name === undefined) return [`Signed in as ${who}, which matches no named account.`]
  if (isMisfiled(now.name, now.login)) {
    return [
      `Signed in as ${who}, which is not a Team seat.`,
      `⚠ With no work token stored, work runs on the login in ~/.claude.json. Store one: ${addHint(WORK)}`,
    ]
  }
  const lines = [`Signed in as ${who}: the ${now.name} account.`]
  if (now.slot !== undefined && now.slot !== now.name) {
    lines.push(`Started as ${now.slot} with no ${now.slot} token stored, so it fell back to the login in ~/.claude.json: the ${now.name} account. Store one: ${addHint(now.slot)}`)
  }
  return lines
}

async function describe($: $, now: Seen): Promise<string> {
  const account = now.name ?? WORK
  const u = await read($, usage)
  const wrapped = present(await $.env.get('CLAUDE_ACCOUNT_HANDOFF')) !== undefined
  return [
    'Claude accounts:',
    accountList(now.accounts, account),
    '',
    ...loginLine(now),
    u === null ? 'Usage: no reading yet.' : `Usage on ${account}: ${windowLabel(u.kind)} window ${u.percent}%.`,
    `At ${offerAt}% the band offers ${fallback}${autoSwitch ? `; switches by itself at ${AUTO_AT}%` : ''}.`,
    ...(wrapped ? [] : ['Not started via the fish `claude` wrapper: switching prints a resume command instead.']),
    'Switch: /account (picker) or /account <name>. Add one: ' + addHint('<name>'),
  ].join('\n')
}

async function sharesWorkLogin($: $): Promise<boolean> {
  if (present(await $.env.get('CLAUDE_CONFIG_DIR')) !== undefined) return false
  // Isaac marks its lead session with a run id.
  if (present(await $.env.get('ISAAC_RUN_ID')) !== undefined) return false
  const now = await refresh($)
  return now.login !== null && now.name === WORK && !isMisfiled(now.name, now.login)
}

async function pick($: $): Promise<string> {
  const now = await refresh($)
  const current = now.name ?? WORK
  await registerCommand($, now.accounts)
  if (now.accounts.length < 2) return `${await describe($, now)}\n\nNo other account yet. Store its token first.`
  if (now.accounts.length > PICKER_LIMIT) return await describe($, now)
  const labels = now.accounts.map(name => pickerLabel(name, current))
  const answer = await $.ui
    .ask(`Which account should this session use? (now: ${current})`, { options: labels, header: 'Account' })
    .catch(() => null)
  if (answer === null) return await describe($, now)
  const target = chosenAccount(answer)
  if (target === current) return `Staying on the ${current} account.`
  return await switchTo($, target)
}

async function measure($: $, limits: readonly SessionRateLimit[]): Promise<void> {
  const u = tightest(limits, await $.clock.now())
  const last = await read($, usage)
  if (JSON.stringify(last) !== JSON.stringify(u)) await update($, usage, () => u)
  if (!autoSwitch || u === null || u.percent < AUTO_AT) return
  if (await read($, isSwitching)) return
  if ((await currentAccount($)) === fallback) return
  const text = await switchTo($, fallback)
  $.ui.toast(text, { timeoutMs: 8_000 })
}

export const register: Register = (on, options) => {
  fallback = typeof options.fallback === 'string' && ACCOUNT_NAME.test(options.fallback) ? options.fallback : 'personal'
  offerAt = clampPercent(Number(options.offerAt ?? 95), 95)
  autoSwitch = options.autoSwitch === true
  seen = undefined

  on('session.start', async ($, e, next) => {
    const result = await next(e)
    await update($, isSwitching, () => false)
    const now = await refresh($)
    await registerCommand($, now.accounts)
    if (isMisfiled(now.name, now.login)) $.ui.toast(loginLine(now).join(' '), { timeoutMs: 12_000 })
    await measure($, (await $.session.usage()).rateLimits).catch(() => undefined)
    return result
  })

  on('session.measure', async ($, e, next) => {
    if (e.changed.includes('rateLimits')) await measure($, e.rateLimits)
    return next(e)
  })

  on('turn.start', async ($, e, next) => {
    if (e.agentId === undefined) running = e.turnId
    return next(e)
  })

  on('turn.complete', async ($, e, next) => {
    if (running === e.turnId) running = undefined
    return next(e)
  })

  on('command.run', { command: 'login' }, async ($, e, next) => {
    if (await sharesWorkLogin($)) {
      const only = `Move only this session to ${fallback}`
      const answer = await $.ui
        .ask(LOGIN_QUESTION, { options: [only, SIGN_IN_AGAIN], header: 'Login' })
        .catch(() => null)
      if (answer === only) return { text: await switchTo($, fallback) }
      if (answer !== SIGN_IN_AGAIN) return { text: 'Login unchanged.' }
    }
    const result = await next(e)
    await refresh($)
    return result
  })

  on('command.run', { command: 'account' }, async ($, e) => {
    const word = (e.args.trim().split(/\s+/)[0] ?? '').toLowerCase()
    if (word === '') return { text: await pick($) }
    if (word === 'list' || word === 'status') return { text: await describe($, await refresh($)) }
    return { text: await switchTo($, word) }
  })

  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    if (e.props.hasSurvey) return next(e)
    const u = await read($, usage)
    const switching = await read($, isSwitching)
    const account = await currentAccount($)
    if (switching) {
      const { Box, Text } = $.ui.resolve(e)
      return (
        <Box>
          <Text color="warning">↪ moving this session to another account…</Text>
        </Box>
      )
    }
    if (u === null || u.percent < offerAt || account === fallback) return next(e)
    const { Box, Text, Button } = $.ui.resolve(e)
    return (
      <Box flexDirection="row" gap={1}>
        <Text color="warning" bold>
          {account} account
        </Text>
        <Text>
          {windowLabel(u.kind)} usage {u.percent}%
        </Text>
        <Button
          key="switch"
          label={`continue on ${fallback}`}
          onPress={async () => {
            $.ui.toast(await switchTo($, fallback), { timeoutMs: 8_000 })
          }}
        />
      </Box>
    )
  })
}
