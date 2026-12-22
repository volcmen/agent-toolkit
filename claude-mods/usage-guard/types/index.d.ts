export type Reading = { percent: number; resetsAt: number | null; at: number }

export type Hold = {
  percent: number
  since: number
  until: number
  session: string
  reason: 'limit' | 'manual'
  isReleased: boolean
}

declare module 'claude-code' {
  interface PluginState {
    'usage-guard': {
      reading: Reading | null
      hold: Hold | null
      isPending: boolean
      queued: string[]
      autoContinue: boolean | null
      minute: number
    }
  }
}
