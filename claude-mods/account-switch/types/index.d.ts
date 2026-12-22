export type Usage = { kind: string; percent: number; resetsAt: number | null }

declare module 'claude-code' {
  interface PluginState {
    'account-switch': {
      usage: Usage | null
      isSwitching: boolean
    }
  }
}
