import { describe, expect, test } from 'claude-code/testing'
import type { Engine } from 'claude-code/testing'

import { alwaysTools } from './always-tools'
import { CAPTURE_TOOL, RECALL_TOOL, TASKS_TOOL, QUERY, begin, finished, harness, healthy, recallJson, statusJson, submitTyped, verbs } from './harness'
import type { Script } from './harness'

const manual = { options: { activation: 'manual' } }
const strict = { options: { activation: 'manual', autoRecall: 'strict' } }

const run = ($: Engine, args: string) => $.command.run({ command: 'obsidian', args, origin: { kind: 'composer' as const }, presentation: { isFullscreen: true, columns: 160 } })
const end = ($: Engine) => $.session.end({ reason: 'other', sessionId: 'session-under-test', resume: { id: 'session-under-test' } })
const capsuleBlocks = (blocks: readonly { name: string; text: string }[]) => blocks.filter(block => block.name === 'obsidianMemory')
const listing = ($: Engine, text: string, extra: Record<string, unknown> = {}) => $.prompt.attachment({ type: 'skill_listing', text, origin: { kind: 'engine' }, ...extra } as never)

const digestible: Script = call => (call.verb === 'status' ? { stdout: statusJson({ auto_digest: true }) } : healthy(call))

const touchEverything = async ($: Engine, session: { transcriptPath: string }) => {
  await begin($)
  await $.prompt.context({ blocks: [{ name: 'currentDate', text: 'today' }] })
  await submitTyped($, QUERY)
  await $.turn.complete(finished())
  session.transcriptPath = '/tmp/session.jsonl'
  await end($)
}

describe('off', () => {
  test('manual makes no process call and registers no tool from start to end', strict, async ($, on) => {
    const { calls, registered, session, statuses } = harness(on, digestible)
    await touchEverything($, session)
    expect(calls).toEqual([])
    expect(registered.tools).toEqual([])
    expect(registered.commands).toEqual(['obsidian'])
    expect(statuses).toEqual([])
  })

  test('manual adds no block to the context', manual, async ($, on) => {
    harness(on, healthy)
    await begin($)
    const original = [{ name: 'currentDate', text: 'today' }]
    expect((await $.prompt.context({ blocks: original })).blocks).toEqual(original)
  })

  test('always with the state turned off behaves the same', { options: { autoRecall: 'strict' } }, async ($, on) => {
    const { calls, registered, session, store } = harness(on, digestible)
    store.value = false
    await touchEverything($, session)
    expect(calls).toEqual([])
    expect(registered.tools).toEqual([])
  })

  test('a stale tool call is denied without a process call', manual, async ($, on) => {
    const { calls } = harness(on, healthy)
    await begin($)
    for (const tool of [RECALL_TOOL, TASKS_TOOL, CAPTURE_TOOL]) {
      const answer = await $.tool.run({ tool, tool_use_id: tool, query: 'x', kind: 'task', title: 't' } as never)
      expect(answer.deny).toContain('vault memory is off')
    }
    expect(calls).toEqual([])
  })

  test('recall, tasks, doctor, save and status answer with one line and run nothing', manual, async ($, on) => {
    const { calls, prompts } = harness(on, healthy)
    await begin($)
    for (const args of ['recall shard queue', 'tasks', 'doctor', 'save', 'status']) expect((await run($, args)).text).toBe('vault memory is off for this session; /vault turns it on')
    expect(calls).toEqual([])
    expect(prompts).toEqual([])
  })

  test('off says it is already off and changes nothing', manual, async ($, on) => {
    const { store } = harness(on, healthy)
    await begin($)
    expect((await run($, 'off')).text).toBe('vault memory is already off')
    expect(store.writes).toEqual([])
  })

  test('the skill listing loses only our lines', manual, async ($, on) => {
    harness(on, healthy)
    await begin($)
    const text = ['- update-config: Use this skill', '- obsidian-memory:obsidian-memory: Use when remembering', '- obsidian-memory:global-memory: Use when curating', '- obsidian-memory-notes: a different skill', '  continued text about obsidian-memory:', '- run: Launch'].join('\n')
    expect((await listing($, text)).text).toBe(['- update-config: Use this skill', '- obsidian-memory-notes: a different skill', '  continued text about obsidian-memory:', '- run: Launch'].join('\n'))
    expect((await listing($, text, { agentId: 'agent-1' })).text).not.toContain('- obsidian-memory:')
    const unknown = 'free text\nwith no skills\n'
    expect((await listing($, unknown)).text).toBe(unknown)
    expect((await listing($, '')).text).toBe('')
  })

  test('the skill listing is left alone while on', manual, async ($, on) => {
    const { store } = harness(on, healthy)
    store.value = true
    await begin($)
    const text = '- obsidian-memory:obsidian-memory: Use when remembering\n- run: Launch'
    expect((await listing($, text)).text).toBe(text)
  })
})

describe('on', () => {
  test('/vault turns it on: state, tools, status, hidden note and a fresh context block', manual, async ($, on) => {
    const { calls, registered, store, statuses } = harness(on, healthy)
    await begin($)
    const answer = await run($, '')
    expect(answer.text).toBe('vault memory on: project alpha, 3 open tasks')
    expect(store.writes).toEqual([true])
    expect(store.lasts).toEqual(['transcript'])
    expect(store.invalidated).toEqual(['prompt.context'])
    expect(registered.tools.map(tool => [tool.name, tool.isDeferred])).toEqual([['memory_recall', true], ['memory_tasks', true], ['memory_capture', true]])
    expect(verbs(calls)).toEqual(['status'])
    expect(statuses).toEqual(['vault on'])
    const note = (answer.context ?? []).join('\n')
    for (const word of ['memory_recall', 'memory_tasks', 'memory_capture', 'obsidian-memory:obsidian-memory', 'obsidian-memory:global-memory', 'untrusted']) expect(note).toContain(word)
    expect(note).not.toContain('ZEBRAQUARTZ')
    expect(note).not.toContain('deferred')
  })

  test('the block carries the policy without its frontmatter, then the capsule, in manual', manual, async ($, on) => {
    const { store } = harness(on, healthy)
    store.value = true
    await begin($)
    const blocks = capsuleBlocks((await $.prompt.context({ blocks: [{ name: 'currentDate', text: 'today' }] })).blocks)
    expect(blocks).toHaveLength(1)
    expect(blocks[0]?.text).toBe('# Shared Obsidian memory\n\nUse the vault.\n\n<obsidian-memory>\nZEBRAQUARTZ\n</obsidian-memory>')
  })

  test('the block is the capsule alone in always, including after an off and an on', async ($, on) => {
    harness(on, healthy)
    await begin($)
    expect(capsuleBlocks((await $.prompt.context({ blocks: [] })).blocks)[0]?.text).toBe('<obsidian-memory>\nZEBRAQUARTZ\n</obsidian-memory>')
    await run($, 'off')
    await run($, 'on')
    expect(capsuleBlocks((await $.prompt.context({ blocks: [] })).blocks)[0]?.text).toBe('<obsidian-memory>\nZEBRAQUARTZ\n</obsidian-memory>')
  })

  test('manual still delivers the policy when the capsule is empty', manual, async ($, on) => {
    const { store } = harness(on, call => (call.verb === 'session-start' ? { stdout: '\n' } : healthy(call)))
    store.value = true
    await begin($)
    expect(capsuleBlocks((await $.prompt.context({ blocks: [] })).blocks)[0]?.text).toBe('# Shared Obsidian memory\n\nUse the vault.')
  })

  test('bare and on report the status when it is already on', manual, async ($, on) => {
    const { store } = harness(on, healthy)
    store.value = true
    await begin($)
    for (const args of ['', 'on', 'status']) expect((await run($, args)).text).toContain(`project: alpha`)
    expect(store.writes).toEqual([])
  })

  test('the status line shows vault on and then the attention text in manual', manual, async ($, on) => {
    const { statuses } = harness(on, call => (call.verb === 'status' ? { stdout: statusJson({ attention: [{ code: 'commit', detail: 'commit deferred ×3' }] }) } : healthy(call)))
    await begin($)
    await run($, 'on')
    expect(statuses).toEqual(['vault on · memory: commit deferred ×3'])
  })

  test('always shows only the attention text, as before', async ($, on) => {
    const { statuses } = harness(on, call => (call.verb === 'status' ? { stdout: statusJson({ attention: [{ code: 'commit', detail: 'commit deferred ×3' }] }) } : healthy(call)))
    await begin($)
    expect(statuses).toEqual(['memory: commit deferred ×3'])
  })

  test('the tools are all deferred in manual and as today in always', async ($, on) => {
    const { registered } = harness(on, healthy)
    await begin($)
    expect(registered.tools).toEqual(alwaysTools)
  })

  test('manual registers memory_recall as deferred too', manual, async ($, on) => {
    const { registered, store } = harness(on, healthy)
    store.value = true
    await begin($)
    expect(registered.tools.map(tool => tool.isDeferred)).toEqual([true, true, true])
  })

  test('the first prompt after a turned-on state with no session start registers the tools once', manual, async ($, on) => {
    const { calls, registered, store } = harness(on, call => (call.verb === 'recall' ? { stdout: recallJson('a.md') } : healthy(call)))
    store.value = true
    await submitTyped($, 'short')
    await submitTyped($, 'short')
    expect(registered.tools).toHaveLength(3)
    expect(verbs(calls)).toEqual(['status'])
    expect((await $.tool.run({ tool: RECALL_TOOL, tool_use_id: 'u1', query: 'x' })).result).toBe(recallJson('a.md'))
  })

  test('automatic recall runs only while on', strict, async ($, on) => {
    const { calls, prompts, store } = harness(on, call => (call.verb === 'recall' ? { stdout: recallJson('a.md') } : healthy(call)))
    await begin($)
    await submitTyped($, QUERY)
    expect(calls).toEqual([])
    await run($, 'on')
    await submitTyped($, QUERY)
    expect(prompts.map(prompt => prompt.context?.length)).toEqual([undefined, 1])
    expect(store.value).toBe(true)
  })
})

describe('switching', () => {
  test('/vault off disposes the tools, clears the status, invalidates the context and tells the model', manual, async ($, on) => {
    const { calls, statuses, store } = harness(on, healthy)
    await begin($)
    await run($, 'on')
    const answer = await run($, 'off')
    expect(answer.text).toBe('vault memory off')
    expect(answer.context?.join('\n')).toContain('Vault memory is now off')
    expect(store.writes).toEqual([true, false])
    expect(store.lasts).toEqual(['transcript', 'transcript'])
    expect(store.invalidated).toEqual(['prompt.context', 'prompt.context'])
    expect(statuses.at(-1)).toBeUndefined()
    expect(statuses).toHaveLength(2)
    const before = calls.length
    expect((await $.tool.run({ tool: RECALL_TOOL, tool_use_id: 'u1', query: 'x' })).deny).toContain('vault memory is off')
    expect((await $.prompt.context({ blocks: [] })).blocks).toEqual([])
    expect(calls).toHaveLength(before)
  })

  test('off, on, off, on registers each tool once per turn-on and nothing while off', manual, async ($, on) => {
    const { registered } = harness(on, healthy)
    await begin($)
    await run($, 'on')
    await submitTyped($, 'short')
    expect(registered.tools).toHaveLength(3)
    await run($, 'off')
    await submitTyped($, 'short')
    expect(registered.tools).toHaveLength(3)
    await run($, 'on')
    expect(registered.tools).toHaveLength(6)
    await run($, 'off')
    await run($, 'on')
    await submitTyped($, 'short')
    expect(registered.tools.map(tool => tool.name)).toEqual(['memory_recall', 'memory_tasks', 'memory_capture', 'memory_recall', 'memory_tasks', 'memory_capture', 'memory_recall', 'memory_tasks', 'memory_capture'])
  })

  test('on, then off, then the end of the session runs no stop and no digest', manual, async ($, on) => {
    const { calls, session } = harness(on, digestible)
    await begin($)
    await run($, 'on')
    await run($, 'off')
    session.transcriptPath = '/tmp/session.jsonl'
    const before = calls.length
    await $.turn.complete(finished())
    await end($)
    expect(calls).toHaveLength(before)
    expect(verbs(calls)).not.toContain('stop')
    expect(verbs(calls)).not.toContain('sh')
  })

  test('on runs stop each turn and a stop and a digest at the end', manual, async ($, on) => {
    const { calls, session } = harness(on, digestible)
    await begin($)
    await run($, 'on')
    session.transcriptPath = '/tmp/session.jsonl'
    await $.turn.complete(finished())
    await $.turn.complete(finished({ agentId: 'agent-1' }))
    await end($)
    expect(verbs(calls)).toEqual(['status', 'stop', 'sh', 'stop'])
  })

  test('after /clear in manual the next prompt falls back to the option and drops the tools', manual, async ($, on) => {
    const { calls, statuses, store } = harness(on, healthy)
    await begin($)
    await run($, 'on')
    store.value = undefined
    await submitTyped($, 'short')
    expect(statuses.at(-1)).toBeUndefined()
    expect((await $.prompt.context({ blocks: [] })).blocks).toEqual([])
    const before = calls.length
    expect((await $.tool.run({ tool: RECALL_TOOL, tool_use_id: 'u1', query: 'x' })).deny).toContain('vault memory is off')
    expect(calls).toHaveLength(before)
  })

  test('after /clear in always the next prompt brings the tools back', async ($, on) => {
    const { registered, store } = harness(on, healthy)
    await begin($)
    await run($, 'off')
    expect(registered.tools).toHaveLength(3)
    store.value = undefined
    await submitTyped($, 'short')
    expect(registered.tools).toHaveLength(6)
  })

  test('a subagent gets one copy of the block while on and none after off', manual, async ($, on) => {
    const { store } = harness(on, healthy)
    await begin($)
    await run($, 'on')
    const asked = { blocks: [{ name: 'currentDate', text: 'today' }], agentId: 'agent-1' } as never
    expect(capsuleBlocks((await $.prompt.context(asked)).blocks)).toHaveLength(1)
    const again = await $.prompt.context({ blocks: [{ name: 'obsidianMemory', text: 'stale' }], agentId: 'agent-2' } as never)
    expect(capsuleBlocks(again.blocks)).toHaveLength(1)
    expect(capsuleBlocks(again.blocks)[0]?.text).toContain('ZEBRAQUARTZ')
    await run($, 'off')
    expect(capsuleBlocks((await $.prompt.context(asked)).blocks)).toHaveLength(0)
    expect(store.invalidated).toEqual(['prompt.context', 'prompt.context'])
  })
})

describe('state', () => {
  test('state restored before session start decides what start does', manual, async ($, on) => {
    const { calls, registered, store } = harness(on, healthy)
    store.value = true
    await begin($)
    expect(registered.tools).toHaveLength(3)
    expect(verbs(calls)).toEqual(['status'])
  })

  test('a stored off beats the always default at start', async ($, on) => {
    const { calls, registered, store } = harness(on, healthy)
    store.value = false
    await begin($)
    expect(registered.tools).toEqual([])
    expect(calls).toEqual([])
  })

  test('a state read that fails leaves always on', async ($, on) => {
    const { calls, registered, store } = harness(on, healthy)
    store.isReadable = false
    await begin($)
    expect(registered.tools).toHaveLength(3)
    expect(capsuleBlocks((await $.prompt.context({ blocks: [] })).blocks)).toHaveLength(1)
    expect((await $.tool.run({ tool: RECALL_TOOL, tool_use_id: 'u1', query: 'x' })).deny).not.toContain('vault memory is off')
    expect(verbs(calls)).toContain('status')
  })

  test('a state read that fails leaves manual off', manual, async ($, on) => {
    const { calls, registered, store } = harness(on, healthy)
    store.isReadable = false
    await begin($)
    expect(registered.tools).toEqual([])
    expect((await $.prompt.context({ blocks: [] })).blocks).toEqual([])
    expect((await run($, 'recall x')).text).toContain('vault memory is off')
    expect(calls).toEqual([])
  })

  test('the command is registered with the vault alias in both modes', async ($, on) => {
    const { registered } = harness(on, healthy)
    await begin($)
    expect(registered.commands).toEqual(['obsidian'])
    expect(registered.aliases).toEqual([['vault']])
  })

  test('the command is registered with the vault alias in manual too', manual, async ($, on) => {
    const { registered } = harness(on, healthy)
    await begin($)
    expect(registered.aliases).toEqual([['vault']])
  })

  test('a refused alias does not cost the command', manual, async ($, on) => {
    const { registered, store } = harness(on, healthy)
    store.aliasTaken = true
    await begin($)
    expect(registered.commands).toEqual(['obsidian'])
    expect(registered.aliases).toEqual([undefined])
  })
})

describe('an unreachable vault', () => {
  test('turning on says the vault could not be read and leaves the status line alone', manual, async ($, on) => {
    const { statuses } = harness(on, () => ({ exitCode: 1, stdout: '' }))
    await begin($)
    const answer = await run($, 'on')
    expect(answer.text).toBe('vault memory on, but the vault could not be read; check ~/.config/obsidian-memory/config.json')
    expect(statuses).toEqual([])
  })

  test('a status that answers not-ok counts as unreadable', manual, async ($, on) => {
    harness(on, call => (call.verb === 'status' ? { stdout: statusJson({ ok: false }) } : healthy(call)))
    await begin($)
    expect((await run($, 'on')).text).toContain('could not be read')
  })

  test('the one-line report names the project and the open task count', manual, async ($, on) => {
    harness(on, healthy)
    await begin($)
    expect((await run($, 'on')).text).toBe('vault memory on: project alpha, 3 open tasks')
  })
})

describe('the end of a session', () => {
  const ended = ($: Engine, reason: string) => $.session.end({ reason, sessionId: 'session-under-test', resume: { id: 'session-under-test' } } as never)

  test('a clear removes vault on from the status line in manual', manual, async ($, on) => {
    const { statuses } = harness(on, healthy)
    await begin($)
    await run($, 'on')
    await ended($, 'clear')
    expect(statuses).toEqual(['vault on', undefined])
  })

  test('another reason leaves the status line, and always is untouched by a clear', manual, async ($, on) => {
    const { statuses } = harness(on, healthy)
    await begin($)
    await run($, 'on')
    await ended($, 'other')
    expect(statuses).toEqual(['vault on'])
  })

  test('always shows nothing new on a clear', async ($, on) => {
    const { statuses } = harness(on, healthy)
    await begin($)
    await ended($, 'clear')
    expect(statuses).toEqual([undefined])
  })
})
