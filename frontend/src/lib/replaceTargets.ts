import { useCallback, useEffect, useState } from 'react'
import { replacementsApi, type ReplacementItem } from '../api/modules/replacements'
import { useLiveRefresh } from './liveRefresh'

/** Movie or show database id → the target key of its entry in Replace Media. */
export type ReplaceTargets = ReadonlyMap<string, string>

/**
 * Which titles Replace Media is handling. One you chose to ignore there is
 * not, so it carries no mark. A show counts when any of its seasons is listed.
 */
export function replaceTargetsOf(items: ReplacementItem[], mediaType: 'movies' | 'shows'): ReplaceTargets {
  const targets = new Map<string, string>()
  for (const item of items) {
    if (item.tab === 'dismissed' || (item.media_type ?? 'movies') !== mediaType) continue
    const owner = mediaType === 'movies' ? item.movie_id : item.show_id
    if (owner && !targets.has(owner)) targets.set(owner, item.target_key)
  }
  return targets
}

/** The link a title's Replace Media mark follows. */
export const replaceMediaLink = (targetKey: string) => `/replace-media?focus=${encodeURIComponent(targetKey)}`

/** Replace Media's titles for the Movies or Shows page, kept current from live events. */
export function useReplaceTargets(mediaType: 'movies' | 'shows') {
  const [targets, setTargets] = useState<ReplaceTargets>(() => new Map())
  const reload = useCallback(async () => {
    try { setTargets(replaceTargetsOf((await replacementsApi.queue()).items, mediaType)) }
    catch { /* The marks are a hint; the library still works without them. */ }
  }, [mediaType])
  useEffect(() => { void reload() }, [reload])
  useLiveRefresh(reload, { events: ['results.queue', 'replacement.finished', 'upgrade.execution'], coalesceMs: 800, pollMs: 60_000 })
  return targets
}
