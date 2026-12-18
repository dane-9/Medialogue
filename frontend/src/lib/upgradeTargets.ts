import { useCallback, useEffect, useState } from 'react'
import { upgradesApi } from '../api/modules/upgrades'
import type { UpgradeCandidate } from '../types'
import { useLiveRefresh } from './liveRefresh'

/** Whether an upgrade is set aside for now: snoozed, and not started since. */
export function upgradeSnoozed(item: Pick<UpgradeCandidate, 'snoozedUntil' | 'executionState'>, now = Date.now()) {
  const startable = !item.executionState || item.executionState === 'failed'
  return startable && Boolean(item.snoozedUntil) && Date.parse(item.snoozedUntil!) > now
}

/** Whether an upgrade waits on a decision, as the sidebar counts them: it can be started, and has not been. */
export function upgradeWaiting(item: Pick<UpgradeCandidate, 'snoozedUntil' | 'executionState' | 'executionEligible'>) {
  return !item.executionState && item.executionEligible && !upgradeSnoozed(item)
}

/** Movie or show database id (not the TMDB-based resource id) → the candidate that stands for it in Upgrade Media. */
export type UpgradeTargets = ReadonlyMap<string, string>

/**
 * Which titles have an upgrade waiting in Upgrade Media. A show counts when
 * any of its seasons has one; the first listed is the one its card links to.
 * Finished upgrades have left the page, so they do not count.
 */
export function upgradeTargetsOf(rows: UpgradeCandidate[], mediaType: 'movies' | 'shows'): UpgradeTargets {
  const targets = new Map<string, string>()
  for (const row of rows) {
    if (row.mediaType !== mediaType || row.executionState === 'completed' || upgradeSnoozed(row)) continue
    const owner = mediaType === 'movies' ? row.movieId : row.showId
    if (owner && !targets.has(owner)) targets.set(owner, row.id)
  }
  return targets
}

/** The link a title's upgrade button follows once it has one. */
export const upgradeMediaLink = (candidateId: string) => `/upgrade-media?focus=${encodeURIComponent(candidateId)}`

/**
 * Upgrade targets for the Movies or Shows page, kept current from live events.
 * reload() resolves to the new targets, so a check can tell what it found.
 */
export function useUpgradeTargets(mediaType: 'movies' | 'shows') {
  const [targets, setTargets] = useState<UpgradeTargets>(() => new Map())
  const reload = useCallback(async (): Promise<UpgradeTargets | undefined> => {
    try {
      // All media types: the shared, pinned view Upgrade Media opens on.
      const next = upgradeTargetsOf(await upgradesApi.upgradeCandidates(), mediaType)
      setTargets(next)
      return next
    } catch {
      // The marks are a hint; the library still works without them.
      return undefined
    }
  }, [mediaType])
  useEffect(() => { void reload() }, [reload])
  useLiveRefresh(reload, { events: ['results.upgrades', 'upgrade.execution'], coalesceMs: 500, pollMs: 60_000 })
  return { targets, reload }
}
