// The numbers beside New Media, Replace Media, Upgrade Media and Problems in the
// sidebar. While one of those pages is open its number comes from the list the
// page shows, so the two can never differ; otherwise it is the server's count.

import { useLayoutEffect, useSyncExternalStore } from 'react'

export type SidebarCount = 'newMedia' | 'replace' | 'upgrades' | 'problems'

interface Entry {
  count: number
  shownByPage: boolean
  /** Reads sent, and the newest one whose answer counted. */
  asked: number
  answered: number
  fetch?: () => Promise<number>
}

const entry = (): Entry => ({ count: 0, shownByPage: false, asked: 0, answered: 0 })
const entries: Record<SidebarCount, Entry> = { newMedia: entry(), replace: entry(), upgrades: entry(), problems: entry() }
const listeners = new Set<() => void>()

function set(target: Entry, count: number) {
  if (count === target.count) return
  target.count = count
  listeners.forEach((listener) => listener())
}

/** Read the server's count. An answer older than one already used is dropped. */
export async function readSidebarCount(name: SidebarCount, fetch: () => Promise<number>): Promise<void> {
  const target = entries[name]
  target.fetch = fetch
  const mine = ++target.asked
  try {
    const count = await fetch()
    if (mine <= target.answered) return
    target.answered = mine
    if (!target.shownByPage) set(target, count)
  } catch { /* the last number stays */ }
}

/** While the calling page is open, the sidebar shows this count. Undefined until the page has its list. */
export function useShownSidebarCount(name: SidebarCount, count: number | undefined): void {
  useLayoutEffect(() => {
    if (count === undefined) return
    entries[name].shownByPage = true
    set(entries[name], count)
  }, [name, count])
  useLayoutEffect(() => () => {
    const target = entries[name]
    if (!target.shownByPage) return
    target.shownByPage = false
    // Answers asked for while the page was open may be older than its list.
    target.answered = target.asked
    if (target.fetch) void readSidebarCount(name, target.fetch)
  }, [name])
}

export function useSidebarCount(name: SidebarCount): number {
  return useSyncExternalStore((listener) => {
    listeners.add(listener)
    return () => listeners.delete(listener)
  }, () => entries[name].count)
}
