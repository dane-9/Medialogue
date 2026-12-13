import type { BlocklistEntry, TitleBlocklistEntry } from '../../types'
import { openApiClient, openApiData } from '../transport'

const mapEntry = (value: Awaited<ReturnType<typeof rawEntries>>['items'][number]): BlocklistEntry => ({
  id: value.id,
  mediaType: value.media_type,
  targetEntityType: value.target_entity_type,
  mediaResourceId: value.media_resource_id ?? undefined,
  mediaTitle: value.media_title ?? undefined,
  mediaPosterRef: value.media_poster_ref ?? undefined,
  sourceTitle: value.source_title,
  infoHash: value.info_hash ?? undefined,
  indexerName: value.indexer_name ?? undefined,
  quality: value.quality ?? undefined,
  reason: value.reason,
  createdAt: value.created_at,
})

const rawEntries = (page = 1) => openApiData(openApiClient.GET('/api/v1/blocklist', { params: { query: { page, page_size: 250 } } }))

export const blocklistApi = {
  // Read every page: selection and "Clear all" must see the whole blocklist,
  // not just the first 250 entries.
  entries: async () => {
    const first = await rawEntries(1)
    const items = [...first.items]
    for (let page = 2; page <= first.pages; page += 1) items.push(...(await rawEntries(page)).items)
    return items.map(mapEntry)
  },
  count: async () => (await openApiData(openApiClient.GET('/api/v1/blocklist/count'))).count,
  remove: (id: string) => openApiData(openApiClient.DELETE('/api/v1/blocklist/{entry_id}', { params: { path: { entry_id: id } } })),
  removeMany: (ids: string[]) => openApiData(openApiClient.POST('/api/v1/blocklist/delete', { body: { ids } })),
  clear: () => openApiData(openApiClient.DELETE('/api/v1/blocklist')),
  /** Movies or shows that are never added to the library. */
  titles: async (mediaType: 'movies' | 'shows'): Promise<TitleBlocklistEntry[]> =>
    (await openApiData(openApiClient.GET('/api/v1/title-blocklist', { params: { query: { media_type: mediaType } } }))).map((value) => ({
      id: value.id,
      mediaType: value.media_type,
      tmdbId: value.tmdb_id,
      title: value.title,
      year: value.year ?? undefined,
      posterRef: value.poster_ref ?? undefined,
      reason: value.reason ?? undefined,
      createdAt: value.created_at,
    })),
  /** Block a title that is not in the library. */
  blockTitle: (entry: { mediaType: 'movies' | 'shows'; tmdbId: number; title: string; year?: number; posterRef?: string; reason?: string }) =>
    openApiData(openApiClient.POST('/api/v1/title-blocklist', { body: {
      media_type: entry.mediaType, tmdb_id: entry.tmdbId, title: entry.title, year: entry.year ?? null,
      poster_ref: entry.posterRef ?? null, reason: entry.reason?.trim() || null,
    } })),
  unblockTitles: (ids: string[]) => ids.length === 1
    ? openApiData(openApiClient.DELETE('/api/v1/title-blocklist/{entry_id}', { params: { path: { entry_id: ids[0] } } }))
    : openApiData(openApiClient.POST('/api/v1/title-blocklist/delete', { body: { ids } })),
}
