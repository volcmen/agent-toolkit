import { atom, read, update } from 'claude-code'
import type { CommandInfo, EngineInterface, Register } from 'claude-code'

import type { Deck, DeckCommand, DeckFilter, DeckMod, DeckModKind, DeckSource } from '../types'

const PANE = 'command-deck'
const deck = atom({ plugin: 'command-deck', key: 'deck' } as const, null)
const controls = atom({ plugin: 'command-deck', key: 'controls' } as const, { filter: 'all' })

const SOURCE_ORDER: DeckSource[] = ['user', 'plugin', 'mcp']
const SOURCE_TITLE: Record<DeckSource, string> = { user: 'YOUR COMMANDS & SKILLS', plugin: 'PLUGIN & MOD COMMANDS', mcp: 'MCP PROMPTS' }
const FILTERS: { filter: DeckFilter; hotkey: string; label: string }[] = [
  { filter: 'all', hotkey: 'a', label: 'All' },
  { filter: 'user', hotkey: 'y', label: 'Yours' },
  { filter: 'plugin', hotkey: 'p', label: 'Plugins' },
  { filter: 'mcp', hotkey: 'm', label: 'MCP' },
]
const KIND_RANK: Record<DeckModKind, number> = { 'dev mod': 0, 'plugin dir': 1, marketplace: 2, 'built-in': 3 }

type DeckElements = ReturnType<EngineInterface['ui']['resolve']>
type Manifest = { name?: string; version?: string; description?: string }
type InstalledPlugins = { plugins?: Record<string, { installPath?: string; version?: string }[]> }

export function customCommandsOf(commands: CommandInfo[]): DeckCommand[] {
  return commands
    .filter((command): command is CommandInfo & { source: DeckSource } => command.source !== 'builtin')
    .map(command => ({
      name: command.name,
      description: command.description,
      source: command.source,
      ...(command.plugin ? { plugin: command.plugin } : {}),
    }))
}

export function visibleCommands(commands: DeckCommand[], filter: DeckFilter): DeckCommand[] {
  return commands
    .filter(command => filter === 'all' || command.source === filter)
    .sort(
      (left, right) =>
        SOURCE_ORDER.indexOf(left.source) - SOURCE_ORDER.indexOf(right.source) ||
        (left.plugin ?? '').localeCompare(right.plugin ?? '') ||
        left.name.localeCompare(right.name),
    )
}

export function commandsOfMod(commands: DeckCommand[], modName: string): DeckCommand[] {
  return commands.filter(command => command.plugin === modName || command.name.startsWith(`${modName}:`))
}

export function pluginNameOf(key: string): string {
  return key.split('@')[0] ?? key
}

export function installedModsOf(installed: InstalledPlugins, enabled: Record<string, boolean>): DeckMod[] {
  const keys = new Set([...Object.keys(installed.plugins ?? {}), ...Object.keys(enabled)])
  return [...keys].map(key => {
    const origin = key.split('@')[1] ?? ''
    const install = installed.plugins?.[key]?.[0]
    return {
      name: pluginNameOf(key),
      kind: origin === 'builtin' ? 'built-in' : 'marketplace',
      origin,
      ...(install?.version ? { version: install.version } : {}),
      ...(install?.installPath ? { path: install.installPath } : {}),
      isEnabled: enabled[key] === true,
      isHookMod: false,
    }
  })
}

export function sortedMods(mods: DeckMod[]): DeckMod[] {
  const unique = new Map<string, DeckMod>()
  for (const mod of mods) {
    const known = unique.get(mod.name)
    if (!known || KIND_RANK[mod.kind] < KIND_RANK[known.kind]) unique.set(mod.name, mod)
  }
  return [...unique.values()].sort(
    (left, right) =>
      Number(right.isEnabled) - Number(left.isEnabled) ||
      KIND_RANK[left.kind] - KIND_RANK[right.kind] ||
      left.name.localeCompare(right.name),
  )
}

export function summaryOf(current: Deck): string {
  const lines = [`${current.commands.length} custom commands · ${current.mods.length} mods and plugins`]
  for (const source of SOURCE_ORDER) {
    const group = visibleCommands(current.commands, source)
    if (group.length === 0) continue
    lines.push('', SOURCE_TITLE[source])
    for (const command of group) lines.push(`  /${command.name}${command.description ? ` — ${command.description}` : ''}`)
  }
  lines.push('', 'MODS & PLUGINS')
  for (const mod of current.mods) {
    const version = mod.version ? ` ${mod.version}` : ''
    lines.push(`  ${mod.isHookMod ? '◆' : '◇'} ${mod.name}${version} · ${mod.kind}${mod.isEnabled ? '' : ' · off'}`)
  }
  return lines.join('\n')
}

export function briefOf(current: Deck): string {
  const mods = current.mods.map(mod => `${mod.name}${mod.isEnabled ? '' : ' (off)'}`).join(', ')
  const commands = visibleCommands(current.commands, 'all').map(command => `/${command.name}`).join(' ')
  return `Command Deck: ${current.mods.length} mods and plugins (${mods}); ${current.commands.length} custom commands: ${commands}`
}

async function readJson($: EngineInterface, path: string): Promise<unknown> {
  try {
    return JSON.parse(await $.fs.read(path))
  } catch {
    return undefined
  }
}

async function isHookModAt($: EngineInterface, root: string): Promise<boolean> {
  const hooks = (await readJson($, `${root}/hooks/hooks.json`)) as { modules?: unknown } | undefined
  return Array.isArray(hooks?.modules) && hooks.modules.length > 0
}

async function withManifest($: EngineInterface, mod: DeckMod): Promise<DeckMod> {
  if (!mod.path) return mod
  const manifest = (await readJson($, `${mod.path}/.claude-plugin/plugin.json`)) as Manifest | undefined
  return {
    ...mod,
    ...(manifest?.version ? { version: manifest.version } : {}),
    ...(manifest?.description ? { description: manifest.description } : {}),
    isHookMod: await isHookModAt($, mod.path),
  }
}

async function folderMod($: EngineInterface, root: string, kind: DeckModKind, origin: string): Promise<DeckMod | undefined> {
  const manifest = (await readJson($, `${root}/.claude-plugin/plugin.json`)) as Manifest | undefined
  if (!manifest?.name) return undefined
  return withManifest($, { name: manifest.name, kind, origin, path: root, isEnabled: true, isHookMod: false })
}

async function subfolders($: EngineInterface, path: string): Promise<string[]> {
  try {
    return (await $.fs.list(path)).filter(entry => entry.kind === 'dir').map(entry => `${path}/${entry.name}`)
  } catch {
    return []
  }
}

async function devMods($: EngineInterface, home: string): Promise<DeckMod[]> {
  const found: DeckMod[] = []
  for (const sessionFolder of await subfolders($, `${home}/.claude/dev-mods`)) {
    const session = `session ${(sessionFolder.split('/').at(-1) ?? '').slice(0, 8)}`
    for (const root of await subfolders($, sessionFolder)) {
      const mod = await folderMod($, root, 'dev mod', session)
      if (mod) found.push(mod)
    }
  }
  return found
}

async function pluginDirMods($: EngineInterface, home: string): Promise<DeckMod[]> {
  const folders = ((await $.env.get('CLAUDE_CODE_PLUGIN_DIRS')) ?? '')
    .split(':')
    .filter(folder => folder !== '')
    .map(folder => folder.replace(/^~(?=\/|$)/, home))
  const found = await Promise.all(folders.map(folder => folderMod($, folder, 'plugin dir', folder)))
  return found.filter((mod): mod is DeckMod => mod !== undefined)
}

async function installedMods($: EngineInterface, home: string): Promise<DeckMod[]> {
  const installed = ((await readJson($, `${home}/.claude/plugins/installed_plugins.json`)) ?? {}) as InstalledPlugins
  const settings = ((await readJson($, `${home}/.claude/settings.json`)) ?? {}) as { enabledPlugins?: Record<string, boolean> }
  return Promise.all(installedModsOf(installed, settings.enabledPlugins ?? {}).map(mod => withManifest($, mod)))
}

async function scan($: EngineInterface): Promise<Deck> {
  const home = (await $.env.get('HOME')) ?? ''
  const [commands, developed, listed, installed] = await Promise.all([
    $.command.list(),
    devMods($, home),
    pluginDirMods($, home),
    installedMods($, home),
  ])
  const scanned: Deck = {
    scannedAt: await $.clock.now(),
    commands: customCommandsOf(commands),
    mods: sortedMods([...developed, ...listed, ...installed]),
  }
  await update($, deck, () => scanned)
  return scanned
}

async function rescan($: EngineInterface): Promise<void> {
  const scanned = await scan($)
  await tell($, `Rescanned: ${scanned.commands.length} commands, ${scanned.mods.length} mods and plugins.`)
}

async function tell($: EngineInterface, notice: string): Promise<void> {
  await update($, controls, current => ({ ...current, notice }))
}

async function chooseFilter($: EngineInterface, filter: DeckFilter): Promise<void> {
  await update($, controls, current => ({ ...current, filter }))
}

async function selectMod($: EngineInterface, name: string): Promise<void> {
  await update($, controls, current => ({ ...current, selectedMod: name, notice: undefined }))
}

async function goBack($: EngineInterface): Promise<void> {
  await update($, controls, current => ({ ...current, selectedMod: undefined, notice: undefined }))
}

async function putInPrompt($: EngineInterface, name: string): Promise<void> {
  const filled = await $.prompt.fill({ text: `/${name} ` })
  await tell($, filled.isFilled ? `/${name} is in the prompt: add arguments or press Enter.` : `Could not reach the prompt (${filled.refusal ?? 'refused'}).`)
}

async function drawDeck($: EngineInterface, { Box, Button, Text }: DeckElements, columns: number) {
  const current = await read($, deck)
  const choice = await read($, controls)
  const rule = '─'.repeat(Math.max(24, columns))

  if (current === null) return <Text dimColor>Shuffling the deck…</Text>

  const notice = choice.notice ? <Text color="cyan" wrap="truncate">» {choice.notice}</Text> : null
  const commandRow = (command: DeckCommand) => (
    <Box key={`row-${command.source}-${command.name}`}>
      <Button key={`command-${command.name}`} plain label={`/${command.name}`} onPress={() => void putInPrompt($, command.name)} />
      <Text dimColor wrap="truncate">  {command.description}</Text>
    </Box>
  )
  const selected = choice.selectedMod ? current.mods.find(mod => mod.name === choice.selectedMod) : undefined

  if (selected) {
    const own = visibleCommands(commandsOfMod(current.commands, selected.name), 'all')
    return (
      <Box flexDirection="column">
        <Box>
          <Button key="back" hotkey="b" plain label="← back" onPress={() => void goBack($)} />
          <Text bold color="magenta">  {selected.isHookMod ? '◆' : '◇'} {selected.name}</Text>
        </Box>
        <Text dimColor>{rule}</Text>
        <Text>
          <Text color="yellow">{selected.kind}</Text>
          <Text dimColor>
            {selected.origin ? ` · ${selected.origin}` : ''}
            {selected.version ? ` · v${selected.version}` : ''}
          </Text>
          <Text color={selected.isEnabled ? 'green' : 'red'}> · {selected.isEnabled ? 'enabled' : 'disabled'}</Text>
          <Text dimColor> · {selected.isHookMod ? 'function-hook mod' : 'plugin'}</Text>
        </Text>
        {selected.description && <Text wrap="wrap">{selected.description}</Text>}
        {selected.path && <Text dimColor wrap="truncate">{selected.path}</Text>}
        <Text dimColor>{rule}</Text>
        <Text bold color="cyan">COMMANDS ({own.length})</Text>
        {own.length === 0 && <Text dimColor>It adds no slash commands (hooks, skills or tools only).</Text>}
        {own.map(commandRow)}
        <Text dimColor>{rule}</Text>
        {notice}
        <Text dimColor>click a command to put it in the prompt · b back</Text>
      </Box>
    )
  }

  const commands = visibleCommands(current.commands, choice.filter)
  let group = ''

  return (
    <Box flexDirection="column">
      <Text>
        <Text bold color="magenta">⌘ COMMANDS & MODS </Text>
        <Text dimColor>
          {current.commands.length} commands · {current.mods.length} mods
        </Text>
      </Text>
      <Box>
        {FILTERS.map(option => (
          <Box key={`filter-box-${option.filter}`}>
            <Button
              key={`filter-${option.filter}`}
              hotkey={option.hotkey}
              plain
              dimColor={choice.filter !== option.filter}
              label={choice.filter === option.filter ? `●${option.label}` : option.label}
              onPress={() => void chooseFilter($, option.filter)}
            />
            <Text> </Text>
          </Box>
        ))}
        <Button key="rescan" hotkey="r" plain dimColor label="rescan" onPress={() => void rescan($)} />
      </Box>
      <Text dimColor>{rule}</Text>
      <Text bold color="cyan">MODS & PLUGINS</Text>
      {current.mods.map((mod, index) => {
        const count = commandsOfMod(current.commands, mod.name).length
        return (
          <Box key={`mod-row-${mod.name}`}>
            <Button
              key={`mod-${mod.name}`}
              {...(index < 9 ? { hotkey: String(index + 1) } : {})}
              plain
              dimColor={!mod.isEnabled}
              label={`${mod.isHookMod ? '◆' : '◇'} ${mod.name}`}
              onPress={() => void selectMod($, mod.name)}
            />
            <Text dimColor wrap="truncate">
              {'  '}
              {mod.kind}
              {mod.version ? ` · ${mod.version}` : ''}
              {count > 0 ? ` · ${count} cmd${count === 1 ? '' : 's'}` : ''}
              {mod.isEnabled ? '' : ' · off'}
            </Text>
          </Box>
        )
      })}
      {commands.length === 0 && <Text dimColor>No commands match this filter.</Text>}
      {commands.map(command => {
        const heading = command.source === 'plugin' ? `${SOURCE_TITLE.plugin} · ${command.plugin ?? '?'}` : SOURCE_TITLE[command.source]
        const isNewGroup = heading !== group
        group = heading
        return (
          <Box key={`group-${command.source}-${command.name}`} flexDirection="column">
            {isNewGroup && <Text dimColor>{rule}</Text>}
            {isNewGroup && <Text bold color="cyan">{heading}</Text>}
            {commandRow(command)}
          </Box>
        )
      })}
      <Text dimColor>{rule}</Text>
      {notice}
      <Text dimColor wrap="truncate">click a command to put it in the prompt · 1-9 mod details · a/y/p/m filter · r rescan</Text>
    </Box>
  )
}

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    const started = await next(e)
    await $.command.register({
      name: 'mods',
      description: 'Command Deck: your mods and custom commands as a clickable list; "pane" opens it beside you, "list" as plain text',
    })
    void scan($)
    return started
  })

  on('command.run', { command: 'mods' }, async ($, e) => {
    const scanned = await scan($)
    const action = e.args.trim()
    if (action === 'list') return { text: summaryOf(scanned) }
    if (action !== 'pane') return { text: briefOf(scanned) }
    const opened = await $.ui.open({ id: PANE, title: 'Commands & Mods' })
    return { text: opened.isPlaced ? 'Command Deck pane opened.' : 'Command Deck pane is waiting for room; /mods shows the deck here instead.' }
  })

  on('ui.render', { component: 'CommandOutput', props: { command: 'mods' } }, async ($, e, next) => {
    if (e.props.args.trim() !== '' || e.props.isErrored) return next(e)
    return drawDeck($, $.ui.resolve(e), e.viewport?.columns ?? 80)
  })

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => drawDeck($, $.ui.resolve(e), e.props.bodyColumns))

}
