import type { components } from '../generated/schema'
import { openApiClient, openApiData } from '../transport'
import { mapSearchResults } from './upgrades'

export type ReplacementItem = components['schemas']['ReplacementItem']
export type MediaHistoryItem = components['schemas']['MediaHistoryItem']

export const replacementsApi = {
  queue: () => openApiData(openApiClient.GET('/api/v1/replacements')),
  history: () => openApiData(openApiClient.GET('/api/v1/replacements/history')),
  count: async () => (await openApiData(openApiClient.GET('/api/v1/replacements/count'))).count,
  /** Search the trackers for one title now and list every release found. */
  searchNow: async (targetKey: string) => {
    const value = await openApiData(openApiClient.POST('/api/v1/replacements/search-now', { body: { target_key: targetKey } }))
    return { ...mapSearchResults(value), indexerFailures: value.indexer_failures ?? 0 }
  },
  /** Keep a hand-picked release for a title whose search kept none. */
  pick: async (targetKey: string, resultId: string) =>
    (await openApiData(openApiClient.POST('/api/v1/replacements/pick', { body: { target_key: targetKey, result_id: resultId } }))).candidate_id,
  /** How far the search through the whole list running now is, if there is one. */
  currentSearch: async () => {
    const job = await openApiData(openApiClient.GET('/api/v1/replacements/search'))
    return job ? job.progress : null
  },
  search: (targetKey?: string) => openApiData(openApiClient.POST('/api/v1/replacements/search', { body: { target_key: targetKey ?? null } })),
  review: (targets: { target_key: string; reason: NonNullable<ReplacementItem['reason_code']> }[], action: 'ignore' | 'restore') =>
    openApiData(openApiClient.POST('/api/v1/replacements/review', { body: { targets, action } })),
  retireTorrents: (candidateId: string) =>
    openApiData(openApiClient.POST('/api/v1/replacements/{candidate_id}/retire-torrents', { params: { path: { candidate_id: candidateId } } })),
  finish: (candidateId: string) =>
    openApiData(openApiClient.POST('/api/v1/replacements/{candidate_id}/finish', { params: { path: { candidate_id: candidateId } } })),
}
