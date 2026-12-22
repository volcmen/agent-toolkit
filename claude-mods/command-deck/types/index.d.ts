export type DeckSource = 'user' | 'plugin' | 'mcp'

export type DeckCommand = {
  name: string
  description: string
  source: DeckSource
  plugin?: string
}

export type DeckModKind = 'dev mod' | 'marketplace' | 'built-in' | 'plugin dir'

export type DeckMod = {
  name: string
  kind: DeckModKind
  origin: string
  version?: string
  description?: string
  path?: string
  isEnabled: boolean
  isHookMod: boolean
}

export type Deck = {
  scannedAt: number
  commands: DeckCommand[]
  mods: DeckMod[]
}

export type DeckFilter = 'all' | DeckSource

export type DeckControls = {
  filter: DeckFilter
  selectedMod?: string
  notice?: string
}

declare module 'claude-code' {
  interface PluginState {
    'command-deck': { deck: Deck | null; controls: DeckControls }
  }
}
