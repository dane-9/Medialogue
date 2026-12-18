import { useCallback, useRef } from 'react'

// Pages reload on live events, on timers and after their own actions, and
// those reads can overlap. Without a guard, a read that started before a
// change could finish after it and put the old data back. Every change sent to
// the server is counted when it starts and when it ends, and a page only takes
// a read that is its newest and saw no change while it was in flight.

let changes = 0
let lastChangeAt = 0

/** A change was sent or answered (see api/transport). */
export function noteChange(): void {
  changes += 1
  lastChangeAt = Date.now()
}

/** When this tab last changed something: a list cached before then may be out of date. */
export function lastChangeTime(): number {
  return lastChangeAt
}

/** Reads one page's data so that only a current answer is shown.
 *
 * Returns a runner: `run(fetch, apply)` fetches and applies, unless a newer
 * read has started meanwhile (it then owns the page), or a change was made
 * while this one was in flight (it reads again, so the change shows).
 *
 * With `view`, naming what is read, a read also counts while a newer one of the
 * same view is under way. A page that polls needs it: when the server takes
 * longer than the poll interval, the newest read would never be the one that
 * ends.
 */
export function useFreshLoad() {
  const sequence = useRef(0)
  const applied = useRef(0)
  const newestView = useRef<string | undefined>(undefined)
  return useCallback(async <T,>(fetch: () => Promise<T>, apply: (value: T) => void, view?: string): Promise<boolean> => {
    for (let attempt = 0; attempt < 3; attempt += 1) {
      const mine = ++sequence.current
      const before = changes
      newestView.current = view
      const value = await fetch()
      const newest = mine === sequence.current
      if (!newest && (view === undefined || newestView.current !== view || mine < applied.current)) return false
      if (before === changes) { applied.current = mine; apply(value); return true }
      if (!newest) return false
    }
    return false
  }, [])
}
