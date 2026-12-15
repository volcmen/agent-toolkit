import { describe, expect, test } from 'claude-code/testing'

import { CHECKPOINT_PROMPT, attentionText, autoRecallArgv, autoRecallQuery, captureArgv, failure, freshHits, hitLine, parseMemoryCommand, parseRecall, parseStatus, parseStop, recallArgv, recallTimeoutMs, rejection, remember, statusLines, taskLines, tasksArgv, wrapRecall } from '../../hooks/memory'
import type { Status } from '../../hooks/memory'

const ALPHABET = ['a', 'b', ' ', '\n', '\r', '\t', '<', '>', '/', '-', '—', '‹', '\u0000', '\u001b', 'é', '🙂', '"', '$']
const RUNS = 200

const randomText = (maximum: number) => Array.from({ length: Math.floor(Math.random() * maximum) }, () => ALPHABET[Math.floor(Math.random() * ALPHABET.length)]).join('')

const forAll = <T>(make: () => T, holds: (input: T) => void) => {
  for (let run = 0; run < RUNS; run += 1) {
    const input = make()
    try {
      holds(input)
    } catch (error) {
      throw new Error(`failing input ${JSON.stringify(input)}: ${String(error)}`)
    }
  }
}

const status = (overrides: Partial<Status> = {}): Status => ({ ok: true, vault: '/v', project: 'alpha', tasksOpen: 0, inbox: 0, commitState: 'ok', commitStreak: 0, attention: [], autoDigest: false, ...overrides })

describe('wrapping', () => {
  test('whatever the vault returns, only the two tag lines contain angle brackets and every hit is one line', () => {
    forAll(
      () => Array.from({ length: 1 + Math.floor(Math.random() * 4) }, () => ({ path: `p${randomText(12)}`, snippet: randomText(400), title: randomText(20) })),
      hits => {
        const lines = wrapRecall(hits).split('\n')
        expect(lines).toHaveLength(hits.length + 3)
        expect(lines[0]).toBe('<obsidian-memory-recall>')
        expect(lines.at(-1)).toBe('</obsidian-memory-recall>')
        for (const line of lines.slice(1, -1)) expect(/[<>\r\u0000\u001b]/.test(line)).toBe(false)
      },
    )
  })

  test('a hit line keeps the path, the line number and a bounded snippet', () => {
    expect(hitLine({ path: 'wiki/a.md', line: 7, snippet: 'x'.repeat(500) })).toBe(`wiki/a.md:7 — ${'x'.repeat(239)}…`)
  })
})

describe('auto recall gating', () => {
  const prompt = (text: string, extra: Record<string, unknown> = {}) => ({ text, origin: { kind: 'composer' }, ...extra })
  const long = 'how did we decide to shard the billing queue'

  test('the query is a single line of at most 400 characters', () => {
    forAll(
      () => `${long} ${randomText(900)}`,
      text => {
        const query = autoRecallQuery(prompt(text))
        if (query === undefined) return
        expect(query.length).toBeLessThanOrEqual(400)
        expect(/[\n\r\t]/.test(query)).toBe(false)
      },
    )
  })

  test('accepts a typed prompt and declines each excluded shape', () => {
    expect(autoRecallQuery(prompt(long))).toBe(long)
    expect(autoRecallQuery(prompt(long, { origin: { kind: 'bridge' } }))).toBe(long)
    expect(autoRecallQuery(prompt(long, { command: { name: 'x', args: '' } }))).toBeUndefined()
    expect(autoRecallQuery(prompt(long, { isMeta: true }))).toBeUndefined()
    expect(autoRecallQuery(prompt(long, { turnId: 't' }))).toBeUndefined()
    expect(autoRecallQuery(prompt(long, { origin: { kind: 'plugin' } }))).toBeUndefined()
    expect(autoRecallQuery(prompt('fix the failing test please now'.slice(0, 23)))).toBeUndefined()
    expect(autoRecallQuery(prompt('aaaaaaaaaaaa bbbbbbbbbbbb cccccccccccc'))).toBeUndefined()
    expect(autoRecallQuery(prompt('one two three four five'))).toBeUndefined()
    expect(autoRecallQuery(prompt('one two three four five six'))).toBe('one two three four five six')
  })

  test('a query that starts with a dash stays after the separator', () => {
    expect(autoRecallArgv('--top 99', undefined).slice(-2)).toEqual(['--', '--top 99'])
  })

  test('hits are deduplicated against what was injected and capped at three, abstention yields none', () => {
    const seen = new Set<string>()
    const hits = ['a', 'b', 'c', 'd'].map(path => ({ path }))
    expect(freshHits({ hits, abstained: false, degraded: false }, seen).map(hit => hit.path)).toEqual(['a', 'b', 'c'])
    remember(seen, [{ path: 'a' }, { path: 'b' }])
    expect(freshHits({ hits, abstained: false, degraded: false }, seen).map(hit => hit.path)).toEqual(['c', 'd'])
    expect(freshHits({ hits, abstained: true, degraded: false }, seen)).toEqual([])
  })

  test('the injected-path memory is bounded and forgets the oldest first', () => {
    const seen = new Set<string>()
    remember(seen, Array.from({ length: 300 }, (_, index) => ({ path: `n${index}` })))
    expect(seen.size).toBe(200)
    expect(seen.has('n0')).toBe(false)
    expect(seen.has('n299')).toBe(true)
  })
})

describe('failure', () => {
  test('prefers the input rejection, then a timeout, then the generic message', () => {
    expect(failure({ exitCode: 2, stderr: 'error: bad', timedOutMs: 8000 })).toBe('the memory CLI rejected the input: error: bad')
    expect(failure({ exitCode: undefined, stderr: '', timedOutMs: 90_000 })).toBe('the memory CLI did not answer within 90 s')
    expect(failure({ exitCode: 1, stderr: '' })).toBe('the memory CLI is unavailable or returned an error')
  })
})

describe('recallTimeoutMs', () => {
  test('is long for model-backed modes and short otherwise', () => {
    expect([recallTimeoutMs('semantic'), recallTimeoutMs('hybrid'), recallTimeoutMs('fast'), recallTimeoutMs(undefined), recallTimeoutMs(3)]).toEqual([90_000, 90_000, 8000, 8000, 8000])
  })
})

describe('rejection', () => {
  test('only exit code 2 is an invalid-input answer, and it names the first stderr line', () => {
    expect(rejection({ exitCode: 2, stderr: '\n  error: unknown project\nusage: x\n' })).toBe('the memory CLI rejected the input: error: unknown project')
    expect(rejection({ exitCode: 2, stderr: '' })).toBe('the memory CLI rejected the input')
    expect(rejection({ exitCode: 1, stderr: 'error: bad' })).toBeUndefined()
    expect(rejection({ exitCode: undefined, stderr: 'error: bad' })).toBeUndefined()
  })

  test('whatever stderr holds, the detail is one neutralised line of at most 200 characters', () => {
    forAll(
      () => randomText(600),
      stderr => {
        const text = rejection({ exitCode: 2, stderr }) ?? ''
        expect(text.startsWith('the memory CLI rejected the input')).toBe(true)
        expect(text.length).toBeLessThanOrEqual('the memory CLI rejected the input: '.length + 200)
        expect(/[<>\n\r\u0000\u001b]/.test(text)).toBe(false)
      },
    )
  })
})

describe('parsing', () => {
  test('parsers never throw on arbitrary input', () => {
    forAll(
      () => [randomText(60), JSON.stringify({ results: [randomText(5), { path: randomText(5) }], counts: randomText(3), attention: [randomText(3)], commit: randomText(2) }), JSON.stringify([randomText(4)]), 'null'],
      inputs => {
        for (const input of inputs) {
          parseStatus(input)
          parseRecall(input)
          parseStop(input)
        }
      },
    )
  })

  test('status keeps the vault without a trailing slash and counts only valid numbers', () => {
    const parsed = parseStatus(JSON.stringify({ ok: true, vault: '/v/', project: null, counts: { tasks_open: 4, inbox: -1 }, commit: { state: 'deferred', streak: 3 }, attention: [{ code: 'x', detail: 'y' }, 7], auto_digest: true }))
    expect(parsed).toEqual({ ok: true, vault: '/v', project: undefined, tasksOpen: 4, inbox: 0, commitState: 'deferred', commitStreak: 3, attention: [{ code: 'x', detail: 'y' }], autoDigest: true })
    expect(parseStatus('[]')).toBeUndefined()
    expect(parseStatus('')).toBeUndefined()
  })

  test('recall keeps only hits with a path and reads the abstained flag strictly', () => {
    const parsed = parseRecall(JSON.stringify({ results: [{ path: 'a.md', score: 0.4, line: 2 }, { title: 'no path' }, 'x'], abstained: 'yes' }))
    expect(parsed).toEqual({ hits: [{ path: 'a.md', score: 0.4, line: 2 }], abstained: false, degraded: false })
    expect(parseRecall('{"hits":[]}')).toBeUndefined()
  })

  test('stop reads the last line and clips the message', () => {
    expect(parseStop('noise\n{"systemMessage":"a\\nb"}\n')).toEqual({ ok: true, message: 'a b' })
    expect(parseStop('{}')).toEqual({ ok: true, message: undefined })
    expect(parseStop('oops')).toEqual({ ok: false, message: undefined })
    expect(parseStop(`{"systemMessage":"${'m'.repeat(900)}"}`).message?.length).toBe(300)
  })
})

describe('argv', () => {
  test('recall clamps top, keeps the query after the separator and prefers the explicit project', () => {
    expect(recallArgv({ query: 'q', top: 0, project: 'beta', scope: 'projects/beta' }, 'alpha')).toEqual({ argv: ['recall', '--mode', 'fast', '--top', '1', '--max-tokens', '600', '--project=beta', '--scope=projects/beta', '--', 'q'] })
    expect(recallArgv({ query: 'q', mode: 'hybrid' }, undefined)).toEqual({ argv: ['recall', '--mode', 'hybrid', '--top', '5', '--max-tokens', '600', '--', 'q'] })
    expect(recallArgv({ query: '  ' }, undefined)).toEqual({ error: 'query is required' })
    expect(recallArgv({ query: 'q', mode: 'x' }, undefined)).toEqual({ error: 'mode must be fast, semantic or hybrid' })
  })

  test('tasks and capture build their flags with the value attached', () => {
    expect(tasksArgv({}, 'alpha')).toEqual({ argv: ['tasks', '--project=alpha', '--limit', '20', '--json'] })
    expect(tasksArgv({ limit: 500 }, undefined)).toEqual({ argv: ['tasks', '--limit', '50', '--json'] })
    expect(captureArgv({ kind: 'inbox', title: ' do\nit ', body: 'b' }, undefined)).toEqual({ argv: ['capture', '--kind', 'inbox', '--title=do it', '--json'], stdin: 'b' })
  })

  test('tasks and capture carry the session directory so the CLI does not depend on its own', () => {
    expect(tasksArgv({}, 'alpha', '/work/alpha')).toEqual({ argv: ['tasks', '--project=alpha', '--cwd=/work/alpha', '--limit', '20', '--json'] })
    expect(captureArgv({ kind: 'inbox', title: 't' }, undefined, '/work/alpha')).toEqual({ argv: ['capture', '--kind', 'inbox', '--cwd=/work/alpha', '--title=t', '--json'], stdin: '' })
  })

  test('a task takes a title only: no body is sent and a given body is an error', () => {
    expect(captureArgv({ kind: 'task', title: 't' }, 'alpha')).toEqual({ argv: ['capture', '--kind', 'task', '--project=alpha', '--title=t', '--json'] })
    expect(captureArgv({ kind: 'task', title: 't', body: ' \n ' }, undefined)).toEqual({ argv: ['capture', '--kind', 'task', '--title=t', '--json'] })
    expect(captureArgv({ kind: 'task', title: 't', body: 'more' }, undefined)).toEqual({ error: 'a task takes a title only' })
  })

  test('an inbox note may have an empty body and oversize title and body reach the CLI unclipped', () => {
    expect(captureArgv({ kind: 'inbox', title: 't' }, undefined)).toEqual({ argv: ['capture', '--kind', 'inbox', '--title=t', '--json'], stdin: '' })
    const built = captureArgv({ kind: 'inbox', title: 'x'.repeat(500), body: 'y'.repeat(25_000) }, undefined)
    expect('argv' in built && built.argv.at(-2)).toBe(`--title=${'x'.repeat(500)}`)
    expect('stdin' in built && built.stdin?.length).toBe(25_000)
  })

  test('the command words map to their actions', () => {
    expect(parseMemoryCommand('')).toEqual({ action: 'status' })
    expect(parseMemoryCommand('STATUS')).toEqual({ action: 'status' })
    expect(parseMemoryCommand('recall  two  words')).toEqual({ action: 'recall', query: 'two words' })
    expect(parseMemoryCommand('tasks beta')).toEqual({ action: 'tasks', project: 'beta' })
    expect(parseMemoryCommand('tasks')).toEqual({ action: 'tasks', project: undefined })
    expect(parseMemoryCommand('recall')).toEqual({ action: 'help' })
    expect(parseMemoryCommand('save')).toEqual({ action: 'save' })
    expect(parseMemoryCommand('doctor')).toEqual({ action: 'doctor' })
  })
})

describe('status text', () => {
  test('attention is empty when nothing needs it and otherwise one short line with the overflow count', () => {
    expect(attentionText(status())).toBeUndefined()
    expect(attentionText(status({ attention: [{ code: 'commit', detail: 'commit deferred ×3' }] }))).toBe('memory: commit deferred ×3')
    expect(attentionText(status({ attention: [{ code: 'a', detail: '' }, { code: 'b', detail: 'x' }] }))).toBe('memory: a (+1)')
    expect(attentionText(status({ attention: [{ code: 'a', detail: 'y'.repeat(300) }] }))?.length).toBe(88)
  })

  test('the printed status lists attention rows and omits the streak when it is zero', () => {
    expect(statusLines(status({ vault: '' }))).toEqual(['project: alpha', 'vault: (unknown)', 'open tasks: 0, inbox: 0', 'commit: ok', 'attention: none'])
  })

  test('task lines show path, line and text and flag a truncated list', () => {
    expect(taskLines({ tasks: [] })).toEqual(['no open tasks'])
    expect(taskLines({ tasks: [{ path: 'a.md', line: 1, text: 'x' }, { nope: true }], truncated: true })).toEqual(['a.md:1 — x', '(more not shown)'])
  })
})

describe('checkpoint prompt', () => {
  test('names every journal section and the hot cache', () => {
    for (const section of ['Request', 'Investigated', 'Learned', 'Completed', 'Next steps', 'Notes', 'hot.md']) expect(CHECKPOINT_PROMPT).toContain(section)
  })
})
