import { describe, expect, mock, test } from 'claude-code/testing'
import type { CommandInfo, On } from 'claude-code'
import type { Engine } from 'claude-code/testing'

import { commandsOfMod, customCommandsOf, sortedMods, visibleCommands } from '../hooks/register'
import type { DeckCommand, DeckFilter, DeckMod, DeckModKind } from '../types'

const HOME = '/home/hero'
const RUNS = 300
const PANE_PROPS = {
  title: 'Commands & Mods',
  isFocused: false,
  bodyColumns: 70,
  placement: 'dock',
  scroll: { offset: 0, bodyRows: 40 },
  view: {},
} as const
const COMMANDS: CommandInfo[] = [
  { name: 'help', description: 'Show help', source: 'builtin' },
  { name: 'engineering', description: 'Route engineering work', source: 'user' },
  { name: 'arcade', description: 'Shell Arcade pane', source: 'plugin', plugin: 'shell-arcade' },
  { name: 'codex:rescue', description: 'Delegate to Codex', source: 'plugin', plugin: 'codex' },
  { name: 'jira-summary', description: 'Summarise an issue', source: 'mcp' },
]
const FILES: Record<string, string> = {
  [`${HOME}/.claude/dev-mods/7bac2e05/shell-arcade/.claude-plugin/plugin.json`]: JSON.stringify({ name: 'shell-arcade', version: '0.1.0', description: 'Running shells as an arcade' }),
  [`${HOME}/.claude/dev-mods/7bac2e05/shell-arcade/hooks/hooks.json`]: JSON.stringify({ modules: ['./register.tsx'] }),
  [`${HOME}/.claude/plugins/installed_plugins.json`]: JSON.stringify({ plugins: { 'codex@openai-codex': [{ installPath: '/cache/codex', version: '1.0.5' }] } }),
  [`${HOME}/.claude/settings.json`]: JSON.stringify({ enabledPlugins: { 'codex@openai-codex': true, 'cc-plugin-diff@builtin': false } }),
  ['/cache/codex/.claude-plugin/plugin.json']: JSON.stringify({ name: 'codex', version: '1.0.5', description: 'Codex in Claude Code' }),
}
const FOLDERS: Record<string, string[]> = {
  [`${HOME}/.claude/dev-mods`]: ['7bac2e05'],
  [`${HOME}/.claude/dev-mods/7bac2e05`]: ['shell-arcade'],
}

function stubEngine(on: On, fills: string[], opened: string[] = []) {
  mock.clock(on)
  mock.env(on, { HOME })
  on('command.list', () => ({ value: COMMANDS }))
  on('fs.read', ($, e) => (e.path in FILES ? { value: FILES[e.path] ?? '' } : { deny: `ENOENT ${e.path}` }))
  on('fs.list', ($, e) => ({
    value: (FOLDERS[e.path] ?? []).map(name => ({ name, kind: 'dir' as const, size: 0, mtimeMs: 0, isLink: false })),
  }))
  on('ui.open', ($, e) => {
    opened.push(e.id)
    return { value: { isPlaced: true } }
  })
  on('prompt.fill', ($, e) => {
    fills.push(e.text)
    return { isFilled: true }
  })
}

function command(input: string) {
  return { command: 'mods', args: input, origin: { kind: 'composer' }, presentation: { isFullscreen: true, columns: 160 } } as const
}

async function mountOutput($: Engine, args: string, text: string) {
  return $.ui.mount({ plugin: 'command-deck', surface: 'terminal', component: 'CommandOutput', props: { command: 'mods', args, text, isErrored: false } })
}

async function mountDeck($: Engine) {
  return $.ui.mount({ plugin: 'command-deck', surface: 'terminal', component: 'Pane', requestId: 'command-deck', props: PANE_PROPS })
}

function randomInt(below: number): number {
  return Math.floor(Math.random() * below)
}

function pick<T>(values: readonly T[]): T {
  return values[randomInt(values.length)] as T
}

describe('command deck pane', () => {
  test('lists custom commands and mods but never built-ins', async ($, on) => {
    stubEngine(on, [])
    const ran = await $.command.run(command('pane'))
    const ui = await mountDeck($)

    expect(ran.text).toBe('Command Deck pane opened.')
    expect(await ui.find({ key: 'command-engineering' })).toBeDefined()
    expect(await ui.find({ key: 'command-arcade' })).toBeDefined()
    expect(await ui.find({ key: 'command-jira-summary' })).toBeDefined()
    expect(await ui.find({ key: 'command-help' })).toBeUndefined()
    expect((await ui.find({ key: 'mod-shell-arcade' }))?.text).toMatch(/◆ shell-arcade/)
    expect((await ui.find({ key: 'mod-codex' }))?.text).toMatch(/◇ codex/)
    expect(await ui.find({ key: 'mod-cc-plugin-diff' })).toBeDefined()
    await ui.unmount()
  })

  test('clicking a command puts it in the prompt for arguments', async ($, on) => {
    const fills: string[] = []
    stubEngine(on, fills)
    await $.command.run(command('pane'))
    const ui = await mountDeck($)

    await ui.press({ key: 'command-arcade' })

    expect(fills).toEqual(['/arcade '])
    expect(await ui.find({ type: 'Text', text: /\/arcade is in the prompt/ })).toBeDefined()
    await ui.unmount()
  })

  test('a mod opens its details and its own commands, and back returns', async ($, on) => {
    stubEngine(on, [])
    await $.command.run(command('pane'))
    const ui = await mountDeck($)

    await ui.press({ key: 'mod-shell-arcade' })

    expect(await ui.find({ type: 'Text', text: 'Running shells as an arcade' })).toBeDefined()
    expect(await ui.find({ type: 'Text', text: /function-hook mod/ })).toBeDefined()
    expect(await ui.find({ key: 'command-arcade' })).toBeDefined()
    expect(await ui.find({ key: 'command-engineering' })).toBeUndefined()

    await ui.press({ key: 'back' })
    expect(await ui.find({ key: 'command-engineering' })).toBeDefined()
    await ui.unmount()
  })

  test('filters show one source at a time', async ($, on) => {
    stubEngine(on, [])
    await $.command.run(command('pane'))
    const ui = await mountDeck($)

    await ui.press({ key: 'filter-user' })

    expect(await ui.find({ key: 'command-engineering' })).toBeDefined()
    expect(await ui.find({ key: 'command-arcade' })).toBeUndefined()
    expect(await ui.find({ key: 'command-jira-summary' })).toBeUndefined()
    await ui.unmount()
  })

  test('/mods draws the clickable deck in the transcript without opening a pane', async ($, on) => {
    const fills: string[] = []
    const opened: string[] = []
    stubEngine(on, fills, opened)

    const ran = await $.command.run(command(''))
    const ui = await mountOutput($, '', ran.text ?? '')

    expect(opened).toEqual([])
    expect(ran.text).toMatch(/^Command Deck: 3 mods and plugins \(shell-arcade, codex, cc-plugin-diff \(off\)/)
    expect((await ui.find({ key: 'mod-shell-arcade' }))?.text).toMatch(/◆ shell-arcade/)
    expect(await ui.find({ key: 'command-help' })).toBeUndefined()
    await ui.press({ key: 'command-engineering' })
    expect(fills).toEqual(['/engineering '])
    await ui.unmount()
  })

  test('/mods list keeps the engine text row', async ($, on) => {
    stubEngine(on, [])
    on('ui.render', { component: 'CommandOutput' }, ($, e) => {
      const { Text } = $.ui.resolve(e)
      return <Text>{e.props.text}</Text>
    })
    const ui = await mountOutput($, 'list', 'plain text')

    expect(await ui.find({ key: 'mod-shell-arcade' })).toBeUndefined()
    expect(await ui.find({ type: 'Text', text: /plain text/ })).toBeDefined()
    await ui.unmount()
  })

  test('/mods list prints the deck as text', async ($, on) => {
    stubEngine(on, [])

    const ran = await $.command.run(command('list'))

    expect(ran.text).toContain('/engineering — Route engineering work')
    expect(ran.text).toContain('◆ shell-arcade 0.1.0 · dev mod')
    expect(ran.text).toContain('◇ cc-plugin-diff · built-in · off')
    expect(ran.text).not.toContain('/help')
  })
})

describe('command deck rules', () => {
  const sources = ['builtin', 'user', 'plugin', 'mcp'] as const
  const plugins = ['shell-arcade', 'codex', 'session-bg', undefined]

  function randomCommands(): CommandInfo[] {
    return Array.from({ length: randomInt(25) }, (_, index) => {
      const plugin = pick(plugins)
      return {
        name: `${pick(['', 'codex:', 'x'])}c${index}`,
        description: pick(['', 'does things', 'ünïcode 🐉']),
        source: pick(sources),
        ...(plugin ? { plugin } : {}),
      }
    })
  }

  test('a filter keeps exactly the non-built-in commands of its source', () => {
    for (let run = 0; run < RUNS; run++) {
      const commands = randomCommands()
      const filter: DeckFilter = pick(['all', 'user', 'plugin', 'mcp'] as const)
      const shown = visibleCommands(customCommandsOf(commands), filter)
      const expected = commands.filter(one => one.source !== 'builtin' && (filter === 'all' || one.source === filter))
      const input = JSON.stringify({ commands, filter })
      expect(shown.map(one => one.name).sort(), input).toEqual(expected.map(one => one.name).sort())
    }
  })

  test('a mod owns the commands it registered or that carry its prefix', () => {
    for (let run = 0; run < RUNS; run++) {
      const commands: DeckCommand[] = customCommandsOf(randomCommands())
      const name = pick(['shell-arcade', 'codex', 'session-bg'])
      const owned = commandsOfMod(commands, name)
      const input = JSON.stringify({ commands, name })
      for (const one of commands) {
        const isOwned = one.plugin === name || one.name.startsWith(`${name}:`)
        expect(owned.includes(one), input).toBe(isOwned)
      }
    }
  })

  test('each mod name appears once, from its closest source', () => {
    const kinds: DeckModKind[] = ['dev mod', 'plugin dir', 'marketplace', 'built-in']
    for (let run = 0; run < RUNS; run++) {
      const mods: DeckMod[] = Array.from({ length: randomInt(20) }, () => ({
        name: pick(['a', 'b', 'c', 'd']),
        kind: pick(kinds),
        origin: '',
        isEnabled: Math.random() < 0.7,
        isHookMod: false,
      }))
      const sorted = sortedMods(mods)
      const input = JSON.stringify(mods)
      expect(sorted.map(mod => mod.name).sort(), input).toEqual([...new Set(mods.map(mod => mod.name))].sort())
      for (const mod of sorted) {
        const best = Math.min(...mods.filter(other => other.name === mod.name).map(other => kinds.indexOf(other.kind)))
        expect(kinds.indexOf(mod.kind), input).toBe(best)
      }
    }
  })
})
