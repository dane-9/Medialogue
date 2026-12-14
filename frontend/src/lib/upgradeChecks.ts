import { useCallback, useEffect, useRef, useState } from 'react'
import { upgradesApi } from '../api/modules/upgrades'
import { systemApi } from '../api/modules/system'
import type { UpgradeTargets } from './upgradeTargets'

/** A title's check, as its card shows it: running, or just found nothing. */
export type UpgradeCheckState = 'checking' | 'nothing'

/** A title to check: its database id (as upgrade targets key it), resource id and name. */
export interface UpgradeCheckTitle { key: string; resource: string; title: string }

/** How long a check that found nothing stays red. */
export const NOTHING_FOUND_MS = 1200
/** Checks running at once; the rest wait their turn, showing as checking. */
const AT_ONCE = 4

/**
 * Upgrade checks for the Movies or Shows page, one title or a whole selection.
 * Every title shows as checking straight away; they run a few at a time, and
 * each card settles when its own check does: green once Upgrade Media lists
 * an upgrade for it, red for a moment when it found none or failed.
 */
export function useUpgradeChecks({ mediaType, reloadTargets, onFailure }: {
  mediaType: 'movies' | 'shows'
  reloadTargets: () => Promise<UpgradeTargets | undefined>
  /** Told what failed, by title, so the page can say it. */
  onFailure: (text: string) => void
}) {
  const [states, setStates] = useState<ReadonlyMap<string, UpgradeCheckState>>(() => new Map())
  const timers = useRef(new Map<string, number>())
  useEffect(() => () => timers.current.forEach((timer) => window.clearTimeout(timer)), [])
  const setState = useCallback((key: string, value?: UpgradeCheckState) => {
    window.clearTimeout(timers.current.get(key))
    timers.current.delete(key)
    setStates((current) => {
      if (current.get(key) === value) return current
      const next = new Map(current)
      if (value) next.set(key, value)
      else next.delete(key)
      return next
    })
    if (value === 'nothing') timers.current.set(key, window.setTimeout(() => setState(key), NOTHING_FOUND_MS))
  }, [])

  // Checks finishing together share reloads of the targets, but none reads a
  // reload that started before it finished.
  const reloading = useRef<Promise<UpgradeTargets | undefined> | null>(null)
  const queued = useRef<Promise<UpgradeTargets | undefined> | null>(null)
  const freshTargets = useCallback((): Promise<UpgradeTargets | undefined> => {
    if (!reloading.current) {
      const run = reloadTargets().finally(() => { if (reloading.current === run) reloading.current = null })
      reloading.current = run
      return run
    }
    if (!queued.current) {
      queued.current = reloading.current.then(() => { queued.current = null; return freshTargets() })
    }
    return queued.current
  }, [reloadTargets])

  const running = useRef(new Set<string>())
  const check = useCallback(async (titles: UpgradeCheckTitle[]) => {
    const fresh = titles.filter((title) => !running.current.has(title.key))
    fresh.forEach((title) => { running.current.add(title.key); setState(title.key, 'checking') })
    const failures: string[] = []
    const queue = [...fresh]
    const worker = async () => {
      for (let title = queue.shift(); title; title = queue.shift()) {
        let found = false
        try {
          const accepted = await upgradesApi.searchUpgrades(mediaType === 'movies' ? { movieId: title.resource } : { showId: title.resource })
          const [job] = await systemApi.waitForJobs([accepted.jobId])
          if (job?.state !== 'completed') failures.push(`${title.title} (${job?.state ?? 'failed'})`)
          else found = Boolean((await freshTargets())?.has(title.key))
        } catch (reason) {
          failures.push(`${title.title} (${reason instanceof Error ? reason.message : 'failed'})`)
        }
        running.current.delete(title.key)
        setState(title.key, found ? undefined : 'nothing')
      }
    }
    await Promise.all(Array.from({ length: Math.min(AT_ONCE, queue.length) }, worker))
    if (failures.length) onFailure(`Could not check ${failures.join(', ')} for upgrades. Check Tasks for details.`)
  }, [mediaType, freshTargets, setState, onFailure])

  return { states, check }
}
