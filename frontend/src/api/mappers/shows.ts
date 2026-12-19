import type { Episode, EpisodeMedia, Season, Show } from '../../types'
import type { components } from '../generated/schema'
import { mapEvidence, mapEvent, mapPlexState, mapTorrentStatus } from './mediaCommon'
import { mapTorrentArchiveItem } from './torrentArchive'
import { formatEta } from './downloads'
import { percentValue } from './shared'

type EpisodeMediaDto = components['schemas']['EpisodeMediaResponse']
type EpisodeDto = components['schemas']['EpisodeResponse']
type SeasonDto = components['schemas']['SeasonResponse']
type ShowSummaryDto = components['schemas']['ShowSummaryResponse']
type ShowDetailDto = components['schemas']['ShowDetailResponse']

function mapEpisodeMedia(value: EpisodeMediaDto): EpisodeMedia {
  return {
    mediaFileId: value.media_file_id,
    showReleaseId: value.show_release_id ?? undefined,
    path: value.path,
    exists: value.exists,
    quality: value.quality ?? undefined,
    releaseGroup: value.release_group ?? undefined,
    releaseName: value.release_name ?? undefined,
    releaseScope: value.release_scope ?? undefined,
    mappedEpisodeNumbers: value.mapped_episode_numbers ?? [],
    manualMapping: value.manual_mapping ?? false,
    torrentStatus: mapTorrentStatus(value.torrent_status),
  }
}

export function mapEpisode(value: EpisodeDto): Episode {
  const statuses: Record<EpisodeDto['presence_state'], Episode['status']> = {
    present: 'Present',
    missing: 'Missing',
  }
  return {
    id: value.id,
    seasonNumber: value.season_number,
    episodeNumber: value.episode_number,
    title: value.title ?? undefined,
    airDate: value.air_date ?? undefined,
    tmdbId: value.tmdb_id ?? undefined,
    tvdbId: value.tvdb_id ?? undefined,
    status: value.presence_state === 'missing' && value.released === false ? 'Unreleased' : statuses[value.presence_state],
    revision: value.revision,
    quality: value.quality ?? undefined,
    media: (value.media ?? []).map(mapEpisodeMedia),
  }
}

export function mapSeason(value: SeasonDto): Season {
  return {
    id: value.id,
    seasonNumber: value.season_number,
    title: value.title ?? undefined,
    monitored: value.monitored,
    counted: value.counted ?? true,
    revision: value.revision,
    episodeCount: value.episode_count,
    presentCount: value.present_count,
    missingCount: value.missing_count,
    unreleasedCount: value.unreleased_count ?? 0,
    episodes: (value.episodes ?? []).map(mapEpisode),
  }
}

export function mapShow(value: ShowSummaryDto | ShowDetailDto): Show {
  const detail = 'overview' in value ? value as ShowDetailDto : undefined
  return {
    id: value.resource_id,
    internalId: value.id,
    libraryId: value.library_id ?? undefined,
    kodiHidden: value.kodi_hidden ?? false,
    title: value.title,
    year: value.year ?? 0,
    poster: value.poster_ref ?? undefined,
    seasons: value.season_count,
    episodesPresent: value.episodes_present,
    episodesTotal: value.episode_count,
    episodesMissing: value.episodes_missing,
    status: value.state,
    plex: mapPlexState(value.plex_state),
    tmdbId: value.tmdb_id ?? undefined,
    tvdbId: value.tvdb_id ?? undefined,
    tmdbEpisodeGroupId: value.tmdb_episode_group_id ?? undefined,
    monitored: value.monitored,
    identityState: value.identity_state,
    problemCount: value.problem_count,
    incomingCount: value.incoming_count ?? 0,
    incomingProgress: value.incoming_progress == null ? undefined : percentValue(value.incoming_progress),
    overview: detail?.overview ?? undefined,
    revision: value.revision,
    seasonDetail: (detail?.seasons ?? []).map(mapSeason),
    recentEvents: (detail?.recent_events ?? []).map(mapEvent),
    torrentHistory: (detail?.torrent_history ?? []).map(mapTorrentArchiveItem),
    incomingDownloads: (detail?.incoming_downloads ?? []).map((item) => ({
      id: item.id,
      torrentId: item.torrent_id ?? undefined,
      seasonNumber: item.season_number,
      name: item.name,
      client: item.client_name,
      progress: item.progress * 100,
      state: item.state,
      quality: item.quality ?? undefined,
      eta: item.eta_seconds ? formatEta(item.eta_seconds) : undefined,
    })),
    problems: (detail?.problems ?? []).map(mapEvidence),
    folderCategory: detail?.folder_category ?? undefined,
    storageRoots: detail?.storage_roots?.map((root) => ({ id: root.id, name: root.name, path: root.path, health: root.health ?? undefined })),
    lastObservedAt: value.last_observed_at ?? undefined,
    torrentStatus: mapTorrentStatus(value.torrent_status),
  }
}
