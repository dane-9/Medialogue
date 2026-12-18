// How many folders wait in New Media, for the sidebar. While the New Media page
// is open the number is the length of the list it shows, so the two can never
// differ; on other pages it is the count the server gives.

import { useSyncExternalStore } from 'react'

let count = 0
let shownByPage = false
const listeners = new Set<() => void>()

function set(next: number) {
  if (next === count) return
  count = next
  listeners.forEach((listener) => listener())
}

/** The server's count: ignored while the page shows its list. */
export function setServerNewMediaCount(next: number): void {
  if (!shownByPage) set(next)
}

/** The length of the list the New Media page shows. */
export function setShownNewMediaCount(next: number): void {
  shownByPage = true
  set(next)
}

/** The page was left: its last number stays until the server gives the next. */
export function releaseNewMediaCount(): void {
  shownByPage = false
}

export function useNewMediaCount(): number {
  return useSyncExternalStore((listener) => {
    listeners.add(listener)
    return () => listeners.delete(listener)
  }, () => count)
}
