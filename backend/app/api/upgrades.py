from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, field
from pathlib import PurePath, PurePosixPath

from typing import Any, Iterable, Iterator
from uuid import UUID

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import JSON, case, func, select, type_coerce
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer, load_only

from app.services.shows import resolve_show_resource
from app.api import downloads as downloads_api
from app.api import indexers as indexers_api
from app.api.dependencies import require_admin, require_csrf
from app.core.errors import AppError
from app.core.integration_config import get_integration_config_store
from app.db.session import get_db, release_connection
from app.models.auth import AdminUser
from app.models.domain import (
    AccessMode,
    Episode,
    EpisodeMediaMap,
    MediaDirectory,
    MediaFile,
    MediaType,
    Movie,
    MovieRelease,
    MovieReleaseTorrent,
    ReleaseState,
    MediaProfileOverride,
    Indexer,
    QualityProfile,
    ReleaseBlocklist,
    Schedule,
    Season,
    Show,
    ShowReleaseTorrent,
    StorageRoot,
    Torrent,
    TorrentClientObservation,
    UpgradeCandidate,
    UpgradeSnooze,
)
from app.parser import parse_release
from app.services.format_breakdown import comparison_formats_many
from app.services.release_source import CHUNK, SourceLookup, source_lookup
from app.services.libraries import title_categories
from app.schemas.upgrades import (
    MediaHistoryItem,
    UpgradeCandidateCount,
    UpgradeCurrentRelease,
    UpgradeMatchedFormat,
    UpgradeCandidateResponse,
    UpgradeCleanupCommitRequest,
    UpgradeCleanupPreviewResponse,
    UpgradeCleanupResult,
    UpgradeExecuteRequest,
    UpgradeQualityProfileBulkUpdate,
    UpgradeQualityProfileUpdateResponse,
    UpgradeSearchResponse,
    UpgradeSnoozeRequest,
    UpgradeSnoozeResponse,
    NotAnUpgradeResponse,
    UpgradeSearchResultResponse,
    UpgradeSearchNowResponse,
    UpgradeSearchResultsResponse,
    UpgradeSearchResultSelectRequest,
)
from app.services.blocklist import blocklist_entries_for_target, entry_matches
from app.services.events import create_event
from app.services.movie_editions import edition_label, edition_slot, same_edition
from app.services.shared_results import pin_shared_result, shared_result
from app.services.quality_profiles import (
    get_assignment,
    profiles_cached,
    resolve_default_profile,
    refresh_movie_release_scores,
    refresh_show_release_scores,
)
from app.services.scheduler import ensure_default_schedules, trigger_schedule
from app.services.jobs import create_job
from app.services.runtime_jobs import launch_runtime_job
from app.services.upgrade_candidates import apply_search_result, run_upgrade_search_job, search_upgrade_now
from app.services.upgrade_cleanup import cleanup_preview, commit_cleanup, run_automatic_cleanups
from app.services.upgrade_execution import retry_upgrade_handoff, submit_upgrade_candidate

router = APIRouter(tags=["upgrade candidates"])


def _indexer_color(indexer_id: UUID | None) -> str | None:
    """The badge colour configured for an indexer, if it still exists."""

    if indexer_id is None:
        return None
    for item in get_integration_config_store().list_indexers():
        if item.id == indexer_id:
            return item.color
    return None


def _in_chunks(values: Iterable[Any], size: int = CHUNK) -> Iterator[list[Any]]:
    values = list(values)
    for start in range(0, len(values), size):
        yield values[start:start + size]


def _release_ids(row: UpgradeCandidate) -> list[UUID]:
    return [UUID(value) for value in row.current_release_ids or []]


@dataclass
class _Lookups:
    """What building candidate responses reads, fetched once for all rows.

    Built one row at a time this cost a dozen-odd queries per candidate, and a
    live page re-reads the whole list, so it is fetched here by kind instead.
    """

    movies: dict[UUID, Movie] = field(default_factory=dict)
    seasons: dict[UUID, Season] = field(default_factory=dict)
    shows: dict[UUID, Show] = field(default_factory=dict)
    #: Movie -> edition slots of its current releases.
    movie_edition_slots: dict[UUID, set[Any]] = field(default_factory=dict)
    #: Movie release -> its effective edition.
    release_editions: dict[UUID, str | None] = field(default_factory=dict)
    #: Movie release -> (folder path, exists, media folder name) per directory.
    movie_directories: dict[UUID, list[tuple[str, bool, str | None]]] = field(default_factory=dict)
    season_episode_counts: dict[UUID, int] = field(default_factory=dict)
    #: Show release -> (episode, file exists, relative path, folder path, media folder name) per mapped file.
    show_files: dict[UUID, list[tuple[UUID, bool, str, str | None, str | None]]] = field(default_factory=dict)
    #: Release (movie or show) -> its torrents.
    release_torrents: dict[UUID, list[Torrent]] = field(default_factory=dict)
    sources: SourceLookup = field(default_factory=lambda: SourceLookup(upgrades={}, searches={}))
    observations: dict[tuple[UUID, UUID], TorrentClientObservation] = field(default_factory=dict)
    assignments: dict[tuple[MediaType, UUID], MediaProfileOverride] = field(default_factory=dict)
    profiles: dict[UUID, QualityProfile] = field(default_factory=dict)
    default_profile: QualityProfile | None = None
    indexer_colors: dict[UUID, str | None] = field(default_factory=dict)
    formats: dict[UUID, tuple[list[dict], list[dict]]] = field(default_factory=dict)
    #: Movie or show -> the qBittorrent category of its media folder.
    title_categories: dict[UUID, str | None] = field(default_factory=dict)
    #: Target key -> the date its snooze runs out, for snoozes still running.
    snoozes: dict[str, datetime] = field(default_factory=dict)


async def _lookups(db: AsyncSession, rows: list[UpgradeCandidate], snapshots: list[dict[str, Any]]) -> _Lookups:
    found = _Lookups()
    movie_ids = {row.movie_id for row in rows if row.media_type == MediaType.MOVIES and row.movie_id}
    season_ids = {row.season_id for row in rows if row.media_type != MediaType.MOVIES and row.season_id}
    movie_release_ids = {value for row in rows if row.media_type == MediaType.MOVIES for value in _release_ids(row)}
    show_release_ids = {value for row in rows if row.media_type != MediaType.MOVIES for value in _release_ids(row)}

    for chunk in _in_chunks(movie_ids):
        found.movies.update((movie.id, movie) for movie in await db.scalars(select(Movie).where(Movie.id.in_(chunk))))
        for movie_id, edition in await db.execute(
            select(MovieRelease.movie_id, MovieRelease.effective_edition).where(
                MovieRelease.movie_id.in_(chunk), MovieRelease.release_state == ReleaseState.CURRENT
            )
        ):
            found.movie_edition_slots.setdefault(movie_id, set()).add(edition_slot(edition))
    for chunk in _in_chunks(season_ids):
        found.seasons.update((season.id, season) for season in await db.scalars(select(Season).where(Season.id.in_(chunk))))
        found.season_episode_counts.update(
            (season_id, int(count or 0)) for season_id, count in await db.execute(
                select(Episode.season_id, func.count()).where(Episode.season_id.in_(chunk)).group_by(Episode.season_id)
            )
        )
    show_ids = {season.show_id for season in found.seasons.values()}
    for chunk in _in_chunks(show_ids):
        found.shows.update((show.id, show) for show in await db.scalars(select(Show).where(Show.id.in_(chunk))))

    movie_categories, show_categories = await title_categories(db, list(found.movies.values()), list(found.shows.values()))
    found.title_categories = {**movie_categories, **show_categories}

    for chunk in _in_chunks(movie_release_ids):
        found.release_editions.update((await db.execute(
            select(MovieRelease.id, MovieRelease.effective_edition).where(MovieRelease.id.in_(chunk))
        )).tuples().all())
        for release_id, path, exists, root_name in await db.execute(
            select(MediaDirectory.movie_release_id, MediaDirectory.resolved_path, MediaDirectory.exists, StorageRoot.name)
            .outerjoin(StorageRoot, StorageRoot.id == MediaDirectory.storage_root_id)
            .where(MediaDirectory.movie_release_id.in_(chunk))
        ):
            found.movie_directories.setdefault(release_id, []).append((path, bool(exists), root_name))
        for release_id, torrent in await db.execute(
            select(MovieReleaseTorrent.movie_release_id, Torrent)
            .join(Torrent, Torrent.id == MovieReleaseTorrent.torrent_id)
            .where(MovieReleaseTorrent.movie_release_id.in_(chunk))
        ):
            found.release_torrents.setdefault(release_id, []).append(torrent)
    for chunk in _in_chunks(show_release_ids):
        for release_id, episode_id, exists, relative_path, path, root_name in await db.execute(
            select(EpisodeMediaMap.show_release_id, EpisodeMediaMap.episode_id, MediaFile.exists,
                   MediaFile.relative_path, MediaDirectory.resolved_path, StorageRoot.name)
            .join(MediaFile, MediaFile.id == EpisodeMediaMap.media_file_id)
            .outerjoin(MediaDirectory, MediaDirectory.id == MediaFile.media_directory_id)
            .outerjoin(StorageRoot, StorageRoot.id == MediaDirectory.storage_root_id)
            .where(EpisodeMediaMap.show_release_id.in_(chunk))
        ):
            found.show_files.setdefault(release_id, []).append((episode_id, bool(exists), relative_path, path, root_name))
        for release_id, torrent in await db.execute(
            select(ShowReleaseTorrent.show_release_id, Torrent)
            .join(Torrent, Torrent.id == ShowReleaseTorrent.torrent_id)
            .where(ShowReleaseTorrent.show_release_id.in_(chunk))
        ):
            found.release_torrents.setdefault(release_id, []).append(torrent)
    found.sources = await source_lookup(db, (torrent for torrents in found.release_torrents.values() for torrent in torrents))

    downloading = {row.torrent_id for row in rows if row.torrent_id is not None and row.selected_download_client_id is not None}
    for chunk in _in_chunks(downloading):
        for observation in await db.scalars(
            select(TorrentClientObservation).where(TorrentClientObservation.torrent_id.in_(chunk))
        ):
            found.observations[(observation.torrent_id, observation.download_client_id)] = observation

    for chunk in _in_chunks(set(found.movies)):
        for assignment in await db.scalars(select(MediaProfileOverride).where(
            MediaProfileOverride.media_type == MediaType.MOVIES, MediaProfileOverride.movie_id.in_(chunk)
        )):
            found.assignments[(MediaType.MOVIES, assignment.movie_id)] = assignment
    for chunk in _in_chunks(set(found.shows)):
        for assignment in await db.scalars(select(MediaProfileOverride).where(
            MediaProfileOverride.media_type != MediaType.MOVIES, MediaProfileOverride.show_id.in_(chunk)
        )):
            found.assignments[(assignment.media_type, assignment.show_id)] = assignment
    profiles = list(await db.scalars(select(QualityProfile)))
    found.profiles = {profile.id: profile for profile in profiles}
    found.default_profile = resolve_default_profile(profiles)

    found.indexer_colors = {item.id: item.color for item in get_integration_config_store().list_indexers()}
    formats = await comparison_formats_many(db, snapshots)
    found.formats = {row.id: pair for row, pair in zip(rows, formats)}
    found.snoozes = await _active_snoozes(db)
    return found


def _aware(value: datetime) -> datetime:
    """SQLite hands back naive datetimes; they were stored in UTC."""

    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


async def _active_snoozes(db: AsyncSession) -> dict[str, datetime]:
    """Snoozes still running, by target key. Few enough to read whole."""

    now = datetime.now(timezone.utc)
    return {
        snooze.target_key: until
        for snooze in await db.scalars(select(UpgradeSnooze))
        if (until := _aware(snooze.snoozed_until)) > now
    }


def _current_size(row: UpgradeCandidate, found: _Lookups) -> int | None:
    """Size of the releases an upgrade replaces, from their torrents.

    Cross-seeds of one release share a payload, so each release counts its
    largest torrent once. Unknown when no current release has a torrent.
    """

    sizes = []
    for release_id in dict.fromkeys(_release_ids(row)):
        known = [int(torrent.total_size) for torrent in found.release_torrents.get(release_id, []) if torrent.total_size]
        if known:
            sizes.append(max(known))
    return sum(sizes) if sizes else None


async def _response(db: AsyncSession, row: UpgradeCandidate) -> UpgradeCandidateResponse:
    snapshot = dict(row.comparison_snapshot or {})
    found = await _lookups(db, [row], [snapshot])
    return _build_response(row, found, snapshot, len(row.search_results or []))


def _folder_category(row: UpgradeCandidate, found: _Lookups) -> str | None:
    if row.media_type == MediaType.MOVIES:
        return found.title_categories.get(row.movie_id) if row.movie_id else None
    season = found.seasons.get(row.season_id) if row.season_id else None
    return found.title_categories.get(season.show_id) if season is not None else None


def _candidate_edition(title: str, candidate: Any) -> str | None:
    if isinstance(candidate, dict) and "edition" in candidate:
        return candidate.get("edition")
    return parse_release(title).edition


def _build_response(
    row: UpgradeCandidate, found: _Lookups, snapshot: dict[str, Any], result_count: int,
    *, summary: bool = False,
) -> UpgradeCandidateResponse:
    media_title = "Unknown media"
    media_year: int | None = None
    tmdb_id: int | None = None
    season_number: int | None = None
    current_episode_count: int | None = None
    season_episode_count: int | None = None
    current_paths: list[str] = []
    root_name: str | None = None
    poster_ref: str | None = None
    release_folder: str | None = None
    current_edition: str | None = None
    movie_has_multiple_editions = False
    show_id: UUID | None = None
    profile_media_type = row.media_type
    profile_entity_id: UUID | None = None
    release_ids = _release_ids(row)
    if row.media_type == MediaType.MOVIES:
        movie = found.movies.get(row.movie_id) if row.movie_id else None
        if movie is not None:
            profile_entity_id = movie.id
            media_title = movie.title
            media_year = movie.year
            tmdb_id = movie.tmdb_id
            poster_ref = movie.poster_ref
            movie_has_multiple_editions = len(found.movie_edition_slots.get(movie.id, set())) > 1
        if release_ids:
            current_edition = found.release_editions.get(release_ids[0])
            directories = [entry for release_id in release_ids for entry in found.movie_directories.get(release_id, [])]
            current_paths = list(dict.fromkeys(path for path, exists, _root in directories if exists and path))
            root_name = next((root for _path, _exists, root in directories if root), None)
            if current_paths:
                release_folder = PurePath(current_paths[0]).name or None
    else:
        season = found.seasons.get(row.season_id) if row.season_id else None
        show = found.shows.get(season.show_id) if season is not None else None
        if show is not None:
            show_id = show.id
            profile_entity_id = show.id
            media_title = show.title
            media_year = show.year
            tmdb_id = show.tmdb_id
            poster_ref = show.poster_ref
        if season is not None:
            season_number = season.season_number
            # What the season holds, so a pack that fills gaps can be told
            # apart from one that swaps like for like.
            season_episode_count = found.season_episode_counts.get(season.id) or None
        if release_ids:
            # Show MediaDirectory is the Show container. Keep only paths that
            # actually contain one of the old release's mapped media files.
            files = [entry for release_id in release_ids for entry in found.show_files.get(release_id, [])]
            present = [entry for entry in files if entry[1]]
            current_paths = list(dict.fromkeys(path for _episode, _exists, _relative, path, _root in present if path))
            # The media folder this candidate belongs to, so the page can group
            # by folder the way New Media does.
            root_name = next((entry[4] for entry in files if entry[4]), None)
            current_episode_count = len({entry[0] for entry in present}) or None
            # Reported only when the whole season agrees on one folder, so a
            # season split across folders falls back to the show container
            # rather than showing whichever one happened to come first.
            folders = set()
            for _episode, _exists, value, _path, _root in present:
                parts = PurePosixPath(value.replace("\\", "/")).parts
                if len(parts) > 1:
                    folders.add(parts[0])
            release_folder = next(iter(folders)) if len(folders) == 1 else None

    progress = None
    download_state = None
    download_speed = None
    download_eta_seconds = None
    if row.torrent_id is not None and row.selected_download_client_id is not None:
        observation = found.observations.get((row.torrent_id, row.selected_download_client_id))
        if observation is not None:
            progress = float(observation.progress) if observation.progress is not None else None
            download_state = observation.state
            download_speed = int(observation.download_speed) if observation.download_speed is not None else None
            download_eta_seconds = int(observation.eta_seconds) if observation.eta_seconds is not None else None

    # As load_effective_profile has it: no explicit assignment inherits the default.
    profile_name: str | None = None
    profile_id: UUID | None = None
    profile_inherited = True
    if profile_entity_id is not None:
        assignment = found.assignments.get((profile_media_type, profile_entity_id))
        profile = found.profiles.get(assignment.quality_profile_id) if assignment and assignment.quality_profile_id else None
        profile_inherited = profile is None
        if profile is None:
            profile = found.default_profile
        profile_name = profile.name if profile else None
        profile_id = profile.id if profile else None

    current_formats, candidate_formats = found.formats.get(row.id, ([], []))
    source = found.sources.source(
        torrent for release_id in release_ids for torrent in found.release_torrents.get(release_id, [])
    )
    candidate_edition = _candidate_edition(row.title, snapshot.get("candidate"))
    edition_matches = row.media_type != MediaType.MOVIES or same_edition(current_edition, candidate_edition)
    execution_eligible = bool(row.execution_eligible and edition_matches)
    execution_block_reason = row.execution_block_reason
    if not edition_matches:
        execution_block_reason = (
            "Edition mismatch: "
            f"{edition_label(current_edition)} cannot be replaced by {edition_label(candidate_edition)}. "
            "Search for upgrades again."
        )
    return UpgradeCandidateResponse(
        id=row.id,
        target_key=row.target_key,
        media_type=row.media_type,
        movie_id=row.movie_id,
        season_id=row.season_id,
        show_id=show_id,
        media_title=media_title,
        media_year=media_year,
        tmdb_id=tmdb_id,
        season_number=season_number,
        current_paths=current_paths,
        root_name=root_name,
        poster_ref=poster_ref,
        release_folder=release_folder,
        current_release_ids=[UUID(value) for value in row.current_release_ids],
        current_release_name=row.current_release_name,
        current_quality=row.current_quality,
        current_size=_current_size(row, found),
        current_indexer=source.indexer_name,
        current_indexer_color=found.indexer_colors.get(source.indexer_id) if source.indexer_id else None,
        current_tracker=source.tracker,
        current_edition=current_edition,
        movie_has_multiple_editions=movie_has_multiple_editions,
        current_custom_format_score=row.current_custom_format_score,
        quality_profile_id=None if profile_inherited else profile_id,
        quality_profile_name=profile_name,
        quality_profile_inherited=profile_inherited,
        indexer_id=row.indexer_id,
        indexer_name=row.indexer_name,
        indexer_color=found.indexer_colors.get(row.indexer_id) if row.indexer_id else None,
        title=row.title,
        quality=row.quality,
        candidate_edition=candidate_edition,
        result_count=max(1, result_count),
        custom_format_score=row.custom_format_score,
        score_delta=row.score_delta,
        size=row.size,
        seeders=row.seeders,
        leechers=row.leechers,
        published_at=row.published_at,
        snoozed_until=found.snoozes.get(row.target_key) if row.target_key else None,
        upgrade_types=list(row.upgrade_types or []),
        added_custom_formats=[dict(value) for value in row.added_custom_formats or []],
        current_releases=[
            UpgradeCurrentRelease(
                release_id=str(value.get("release_id") or ""),
                release_name=str(value.get("release_name") or ""),
                quality=value.get("quality"),
                edition=value.get("edition"),
                custom_format_score=int(value.get("custom_format_score") or 0),
            )
            for value in ((snapshot.get("current") or {}).get("releases") or [])
            if isinstance(value, dict)
        ],
        current_episode_count=current_episode_count,
        season_episode_count=season_episode_count,
        current_matched_formats=[UpgradeMatchedFormat(**item) for item in current_formats],
        candidate_matched_formats=[UpgradeMatchedFormat(**item) for item in candidate_formats],
        execution_eligible=execution_eligible,
        execution_block_reason=execution_block_reason,
        comparison_snapshot={"candidate": snapshot["candidate"]} if summary else snapshot,
        execution_state=row.execution_state,
        selected_download_client_id=row.selected_download_client_id,
        selected_download_client_name=row.selected_download_client_name,
        selected_category=row.selected_category,
        folder_category=_folder_category(row, found),
        torrent_id=row.torrent_id,
        download_progress=progress,
        download_state=download_state,
        download_speed=download_speed,
        download_eta_seconds=download_eta_seconds,
        execution_error=row.execution_error,
        submitted_at=row.submitted_at,
        validated_at=row.validated_at,
        old_torrents_removed_at=row.old_torrents_removed_at,
        cleanup_completed_at=row.cleanup_completed_at,
        last_searched_at=row.last_searched_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _snapshot_edition():
    snapshot = UpgradeCandidate.comparison_snapshot
    path = "$.candidate.edition"
    # Older snapshots may lack an edition; an explicit null means standard edition.
    return case(
        (func.json_type(snapshot, path).is_not(None), func.json_object("edition", func.json_extract(snapshot, path))),
        else_="{}",
    )


def _matched_snapshot_formats(path: str, *, include_conditions: bool = False):
    entries = func.json_each(UpgradeCandidate.comparison_snapshot, path).table_valued("key", "value", "type")
    entry = case((entries.c.type == "object", entries.c.value), else_="{}")
    fields = ["custom_format_id", "custom_format_name", "custom_format_group", "contribution", "matched"]
    if include_conditions:
        fields.extend(["suppressed_for_upgrade", "conditions"])
    projected = func.json_object(*(part for name in fields for part in (name, func.json_extract(entry, f"$.{name}"))))
    return (
        select(func.json_group_array(projected))
        .select_from(entries)
        .where(func.typeof(entries.c.key) == "integer", func.json_extract(entry, "$.matched"))
        .correlate(UpgradeCandidate)
        .scalar_subquery()
    )


def _list_snapshot():
    """Project the comparison evidence used by the rows before decoding it in Python."""
    candidate = func.json_set(
        _snapshot_edition(), "$.formats", func.json(_matched_snapshot_formats("$.candidate.formats", include_conditions=True)),
    )
    current = func.json_object(
        "releases", func.json_extract(UpgradeCandidate.comparison_snapshot, "$.current.releases"),
        "score_snapshot", func.json_object(
            "breakdown", func.json(_matched_snapshot_formats("$.current.score_snapshot.breakdown")),
        ),
    )
    return type_coerce(func.json_object("candidate", func.json(candidate), "current", current), JSON)


@router.get("/upgrade-candidates", response_model=list[UpgradeCandidateResponse])
async def list_upgrade_candidates(
    media_type: MediaType | None = Query(default=None),
    summary: bool = Query(False, description="Return only the comparison evidence used by the Upgrade Media list."),
    _: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> list[UpgradeCandidateResponse]:
    await release_connection(db)
    return await shared_result(
        ("upgrades", media_type, summary), db, lambda session: _list_upgrade_candidates(session, media_type, summary=summary)
    )


async def _list_upgrade_candidates(
    db: AsyncSession, media_type: MediaType | None, *, summary: bool,
) -> list[UpgradeCandidateResponse]:
    statement = select(UpgradeCandidate).where(~UpgradeCandidate.target_key.startswith("replace:"))
    if media_type is not None:
        statement = statement.where(UpgradeCandidate.media_type == media_type)
    statement = statement.order_by(
        UpgradeCandidate.execution_eligible.desc(), UpgradeCandidate.updated_at.desc(), UpgradeCandidate.title,
    )
    if summary:
        entries = (await db.execute(statement.options(
            defer(UpgradeCandidate.comparison_snapshot, raiseload=True),
            defer(UpgradeCandidate.search_results, raiseload=True),
            defer(UpgradeCandidate.download_url, raiseload=True),
        ).add_columns(_list_snapshot(), func.json_array_length(UpgradeCandidate.search_results)))).tuples().all()
    else:
        entries = [
            (row, dict(row.comparison_snapshot or {}), len(row.search_results or []))
            for row in (await db.scalars(statement)).all()
        ]
    if not entries:
        return []
    replacing = await _titles_in_replace_media(db)
    visible = [(row, snapshot, count) for row, snapshot, count in entries if not _left_to_replace_media(row, replacing)]
    found = await _lookups(db, [row for row, _, _ in visible], [snapshot for _, snapshot, _ in visible])
    return [_build_response(row, found, snapshot, count or 0, summary=summary) for row, snapshot, count in visible]


# The view the Upgrade Media page opens on.
pin_shared_result(("upgrades", None, True), lambda session: _list_upgrade_candidates(session, None, summary=True))


async def _titles_in_replace_media(db: AsyncSession) -> set[str]:
    """Movies and seasons Replace Media is handling (lost source, not ignored).

    A title whose source is lost is fixed there: its search accepts anything
    equal or better, so a better release arrives as the replacement, and two
    downloads for one title would race to retire the same old release.
    """

    from app.services.replacements import replacing_title_ids

    return await replacing_title_ids(db)


def _left_to_replace_media(row: UpgradeCandidate, replacing: set[str]) -> bool:
    """Whether Upgrade Media leaves this row to Replace Media.

    An upgrade already under way stays, so its progress is never hidden.
    """

    if row.execution_state:
        return False
    return str(row.movie_id or "") in replacing or str(row.season_id or "") in replacing


def _search_result_rows(row: UpgradeCandidate) -> list[dict[str, Any]]:
    return [dict(value) for value in (row.search_results or []) if isinstance(value, dict)]


def _search_result_response(row: UpgradeCandidate, value: dict[str, Any], *, position: int) -> UpgradeSearchResultResponse:
    indexer_id = UUID(str(value["indexer_id"])) if value.get("indexer_id") else None
    snapshot = value.get("snapshot") or {}
    candidate = snapshot.get("candidate") if isinstance(snapshot, dict) else {}
    formats = candidate.get("formats") if isinstance(candidate, dict) else []
    matched_format_names = [
        str(item["custom_format_name"])
        for item in (formats or [])
        if isinstance(item, dict) and item.get("matched") and item.get("custom_format_name")
    ]
    selected = (
        str(value.get("guid") or "") == row.guid
        and indexer_id == row.indexer_id
        and str(value.get("title") or "") == row.title
    )
    return UpgradeSearchResultResponse(
        id=UUID(str(value.get("id") or row.id)),
        indexer_id=indexer_id,
        indexer_name=str(value.get("indexer_name") or "Unknown indexer"),
        indexer_color=_indexer_color(indexer_id),
        title=str(value.get("title") or "Untitled result"),
        quality=value.get("quality"),
        edition=value.get("edition"),
        release_group=value.get("release_group"),
        custom_format_score=value.get("custom_format_score"),
        size=value.get("size"),
        seeders=value.get("seeders"),
        leechers=value.get("leechers"),
        published_at=value.get("published_at"),
        eligible=bool(value.get("eligible")),
        selectable=bool(value.get("eligible") or value.get("selectable")),
        rejection_reasons=[str(reason) for reason in value.get("rejection_reasons") or []],
        upgrade_types=[str(reason) for reason in value.get("upgrade_types") or []],
        matched_format_names=matched_format_names,
        parser=dict(value.get("parser") or {}),
        recommended=position == 0 and bool(value.get("eligible")),
        selected=selected,
        same_file=bool(value.get("same_file")),
        link_failed=bool(value.get("link_failed")),
    )


@router.get("/upgrade-candidates/{candidate_id}/results", response_model=UpgradeSearchResultsResponse)
async def upgrade_search_results(
    candidate_id: UUID,
    _: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> UpgradeSearchResultsResponse:
    row = await db.get(UpgradeCandidate, candidate_id)
    if row is None:
        raise AppError("NOT_FOUND", "Upgrade candidate was not found.", status_code=404)
    values = _search_result_rows(row)
    return UpgradeSearchResultsResponse(
        candidate_id=row.id,
        searched_at=row.last_searched_at,
        results=[_search_result_response(row, value, position=index) for index, value in enumerate(values)],
    )


@router.post("/upgrade-candidates/{candidate_id}/search-now", response_model=UpgradeSearchNowResponse)
async def search_upgrade_candidate_now(
    candidate_id: UUID,
    _: object = Depends(require_csrf),
    db: AsyncSession = Depends(get_db),
    client_factory=Depends(indexers_api.get_torznab_client_factory),
) -> UpgradeSearchNowResponse:
    """Search the trackers again for one upgrade and list every release found."""

    from types import SimpleNamespace
    from uuid import uuid4

    row, results, searched_at, failures = await search_upgrade_now(db, candidate_id, client_factory=client_factory)
    # Nothing kept means nothing is selected; the rows still describe themselves.
    anchor = row or SimpleNamespace(id=uuid4(), guid=None, indexer_id=None, title=None)
    return UpgradeSearchNowResponse(
        candidate_id=row.id if row else None,
        searched_at=searched_at,
        results=[_search_result_response(anchor, value, position=index) for index, value in enumerate(results)],
        indexer_failures=failures,
    )


@router.post("/upgrade-candidates/{candidate_id}/results/select", response_model=UpgradeCandidateResponse)
async def select_upgrade_search_result(
    candidate_id: UUID,
    payload: UpgradeSearchResultSelectRequest,
    _: object = Depends(require_csrf),
    db: AsyncSession = Depends(get_db),
) -> UpgradeCandidateResponse:
    row = await db.get(UpgradeCandidate, candidate_id)
    if row is None:
        raise AppError("NOT_FOUND", "Upgrade candidate was not found.", status_code=404)
    if row.execution_state is not None:
        raise AppError("UPGRADE_ALREADY_STARTED", "The selected result cannot change after an upgrade starts.", status_code=409)
    value = next((item for item in _search_result_rows(row) if str(item.get("id")) == str(payload.result_id)), None)
    if value is None:
        raise AppError("UPGRADE_RESULT_NOT_FOUND", "That cached search result is no longer available.", status_code=404)
    if not (value.get("eligible") or value.get("selectable")):
        reasons = " ".join(str(reason) for reason in value.get("rejection_reasons") or [])
        raise AppError("UPGRADE_RESULT_REJECTED", reasons or "That result does not qualify as an upgrade.", status_code=409)
    apply_search_result(row, value)
    # Picked by hand: later searches keep it while it is still listed.
    row.picked_at = datetime.now(timezone.utc)
    # Choosing a different release changes only the recommendation. Target-level
    # guards (for example a profile that is awaiting re-evaluation) must survive.
    await create_event(
        db,
        "upgrade.result_selected",
        entity_type="upgrade_candidate",
        entity_id=row.id,
        message=f"Selected alternate upgrade result {row.title}.",
        details={"candidate_id": str(row.id), "result_id": str(payload.result_id)},
    )
    await db.commit()
    return await _response(db, row)


NOT_AN_UPGRADE_REASON = "Not an upgrade"


def _same_release_name(first: str, second: str) -> bool:
    """One release listed on several trackers, whatever the punctuation or extension."""

    def comparable(value: str) -> str:
        return re.sub(r"[^0-9a-z]+", "", re.sub(r"\.(mkv|mp4|avi|m2ts)$", "", value.strip(), flags=re.I).casefold())

    return comparable(first) == comparable(second)


@router.post("/upgrade-candidates/{candidate_id}/not-an-upgrade", response_model=NotAnUpgradeResponse)
async def mark_not_an_upgrade(
    candidate_id: UUID,
    _: object = Depends(require_csrf),
    db: AsyncSession = Depends(get_db),
) -> NotAnUpgradeResponse:
    """Reject this release for this title, on every tracker listing it."""

    row = await db.get(UpgradeCandidate, candidate_id)
    if row is None:
        raise AppError("NOT_FOUND", "Upgrade candidate was not found.", status_code=404)
    if row.execution_state not in {None, "failed"}:
        raise AppError("UPGRADE_ALREADY_STARTED", "This upgrade has already started.", status_code=409)
    target_type, target_id = ("movie", row.movie_id) if row.media_type == MediaType.MOVIES else ("season", row.season_id)
    results = _search_result_rows(row)
    listings = {(row.indexer_id, row.indexer_name, row.title)}
    for value in results:
        if _same_release_name(str(value.get("title") or ""), row.title):
            value["eligible"] = False
            value["selectable"] = False
            value["blocklisted"] = True
            value["rejection_reasons"] = [*(value.get("rejection_reasons") or []), f"Blocklisted: {NOT_AN_UPGRADE_REASON}"]
            indexer_id = UUID(str(value["indexer_id"])) if value.get("indexer_id") else None
            listings.add((indexer_id, value.get("indexer_name"), str(value.get("title"))))
    known = await blocklist_entries_for_target(db, media_type=row.media_type, target_entity_type=target_type, target_entity_id=target_id)
    rejected_title = row.title
    # A result can outlive its indexer's configuration; the name still matches it.
    wanted_ids = {indexer_id for indexer_id, _, _ in listings if indexer_id}
    configured_ids = set(await db.scalars(select(Indexer.id).where(Indexer.id.in_(wanted_ids)))) if wanted_ids else set()
    for indexer_id, indexer_name, title in listings:
        if not any(entry_matches(entry, source_title=title, indexer_id=indexer_id, indexer_name=indexer_name) for entry in known):
            db.add(ReleaseBlocklist(
                media_type=row.media_type, target_entity_type=target_type, target_entity_id=target_id, source_title=title,
                indexer_id=indexer_id if indexer_id in configured_ids else None,
                indexer_name=indexer_name, quality=row.quality, reason=NOT_AN_UPGRADE_REASON,
            ))
    await create_event(
        db, "upgrade.not_an_upgrade", entity_type="upgrade_candidate", entity_id=row.id,
        message=f"{rejected_title} was marked as not an upgrade.",
        details={"candidate_id": str(row.id), "title": rejected_title},
    )
    # The results are stored best first, so the next one left is the new best.
    following = next((value for value in results if value.get("eligible")), None)
    if following is None:
        await db.delete(row)
    else:
        apply_search_result(row, following)
        row.search_results = results
        row.execution_state = None
        row.execution_error = None
    await db.commit()
    return NotAnUpgradeResponse(next_title=str(following["title"]) if following else None)


@router.post("/upgrade-candidates/{candidate_id}/snooze", response_model=UpgradeSnoozeResponse)
async def snooze_upgrade(
    candidate_id: UUID,
    payload: UpgradeSnoozeRequest | None = None,
    _: object = Depends(require_csrf),
    db: AsyncSession = Depends(get_db),
) -> UpgradeSnoozeResponse:
    """Set this title's upgrade aside for a while. Searches go on; it is only left out of the queue."""

    row = await db.get(UpgradeCandidate, candidate_id)
    if row is None or not row.target_key:
        raise AppError("NOT_FOUND", "Upgrade candidate was not found.", status_code=404)
    if row.execution_state not in {None, "failed"}:
        raise AppError("UPGRADE_ALREADY_STARTED", "This upgrade has already started.", status_code=409)
    days = (payload or UpgradeSnoozeRequest()).days
    until = datetime.now(timezone.utc) + timedelta(days=days)
    snooze = await db.get(UpgradeSnooze, row.target_key)
    if snooze is None:
        db.add(UpgradeSnooze(target_key=row.target_key, snoozed_until=until))
    else:
        snooze.snoozed_until = until
    await create_event(
        db, "upgrade.snoozed", entity_type="upgrade_candidate", entity_id=row.id,
        message=f"The upgrade to {row.title} was snoozed for {days} days.",
        details={"candidate_id": str(row.id), "title": row.title, "days": days, "until": until.isoformat()},
    )
    await db.commit()
    return UpgradeSnoozeResponse(snoozed_until=until)


@router.delete("/upgrade-candidates/{candidate_id}/snooze", status_code=status.HTTP_204_NO_CONTENT)
async def unsnooze_upgrade(
    candidate_id: UUID,
    _: object = Depends(require_csrf),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Bring a snoozed upgrade back into the queue now."""

    row = await db.get(UpgradeCandidate, candidate_id)
    if row is None or not row.target_key:
        raise AppError("NOT_FOUND", "Upgrade candidate was not found.", status_code=404)
    snooze = await db.get(UpgradeSnooze, row.target_key)
    if snooze is not None:
        await db.delete(snooze)
        await db.commit()


@router.get("/upgrade-candidates/history", response_model=list[MediaHistoryItem])
async def upgrade_history(_: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)) -> list[MediaHistoryItem]:
    """Finished upgrades, newest first."""

    from app.services.media_history import finished_history

    return [MediaHistoryItem.model_validate(item) for item in await finished_history(db, replacements=False)]


@router.get("/upgrade-candidates/count", response_model=UpgradeCandidateCount)
async def count_upgrade_candidates(
    _: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> UpgradeCandidateCount:
    """Candidates still awaiting a decision.

    One already submitted is being acted on, and one that cannot be submitted is
    not a decision to make, so neither belongs in a badge that should reach zero
    once the queue has been worked through.
    """

    pending = (
        await db.execute(
            select(UpgradeCandidate, type_coerce(_snapshot_edition(), JSON))
            .options(load_only(
                UpgradeCandidate.movie_id, UpgradeCandidate.season_id, UpgradeCandidate.media_type,
                UpgradeCandidate.current_release_ids, UpgradeCandidate.title, UpgradeCandidate.execution_state,
                UpgradeCandidate.target_key,
                raiseload=True,
            ))
            .where(
                ~UpgradeCandidate.target_key.startswith("replace:"),
                UpgradeCandidate.execution_state.is_(None),
                UpgradeCandidate.execution_eligible.is_(True),
            )
        )
    ).tuples().all()
    await release_connection(db)
    replacing = await _titles_in_replace_media(db) if pending else set()
    # A snoozed upgrade is a decision already made, for now.
    snoozed = set(await _active_snoozes(db)) if pending else set()
    pending = [(row, candidate) for row, candidate in pending if row.target_key not in snoozed]
    # The same edition check the list applies: a different edition cannot be started.
    editions: dict[UUID, str | None] = {}
    for chunk in _in_chunks({ids[0] for row, _ in pending if row.media_type == MediaType.MOVIES and (ids := _release_ids(row))}):
        editions.update((await db.execute(
            select(MovieRelease.id, MovieRelease.effective_edition).where(MovieRelease.id.in_(chunk))
        )).tuples().all())

    def startable(row: UpgradeCandidate, candidate: dict[str, Any]) -> bool:
        if row.media_type != MediaType.MOVIES:
            return True
        release_ids = _release_ids(row)
        return same_edition(editions.get(release_ids[0]) if release_ids else None, _candidate_edition(row.title, candidate))

    count = sum(1 for row, candidate in pending if not _left_to_replace_media(row, replacing) and startable(row, candidate))
    read_only = list(
        await db.scalars(
            select(StorageRoot.name)
            .where(StorageRoot.access_mode == AccessMode.READ_ONLY)
            .order_by(StorageRoot.name)
        )
    )
    return UpgradeCandidateCount(count=count, read_only_roots=read_only)


async def _movie_by_resource(db: AsyncSession, resource_id: str) -> Movie | None:
    value = resource_id.strip()
    if value.isdigit():
        return await db.scalar(select(Movie).where(Movie.tmdb_id == int(value)))
    try:
        return await db.get(Movie, UUID(value))
    except ValueError:
        return None


@router.post("/upgrade-candidates/search", response_model=UpgradeSearchResponse, status_code=status.HTTP_202_ACCEPTED)
async def search_upgrade_candidates(
    _: object = Depends(require_csrf),
    db: AsyncSession = Depends(get_db),
    movie: str | None = Query(default=None, alias="movie_id", description="The movie's resource id: its TMDB id, or its internal id."),
    show: str | None = Query(default=None, alias="show_id", description="The show's resource id: its TMDB id, or its internal id."),
    client_factory=Depends(indexers_api.get_torznab_client_factory),
) -> UpgradeSearchResponse:
    if movie is not None and show is not None:
        raise AppError("INVALID_UPGRADE_TARGET", "Choose either a Movie or a Show to check for upgrades, not both.", status_code=422)
    # The library pages address titles by TMDB id, so either id is accepted.
    movie_id: UUID | None = None
    show_id: UUID | None = None
    if movie is not None:
        found = await _movie_by_resource(db, movie)
        if found is None:
            raise AppError("MOVIE_NOT_FOUND", "Movie was not found.", status_code=404)
        movie_id = found.id
    if show is not None:
        found_show = await resolve_show_resource(db, show.strip())
        if found_show is None:
            raise AppError("SHOW_NOT_FOUND", "Show was not found.", status_code=404)
        show_id = found_show.id
    if movie_id is not None or show_id is not None:
        target = {"movie_id": str(movie_id)} if movie_id is not None else {"show_id": str(show_id)}
        job = await create_job(
            db,
            "search_media_upgrades",
            cancellable=True,
            summary={"trigger": "manual", "target": target},
        )
        await db.commit()
        launch_runtime_job(
            job.id,
            lambda: run_upgrade_search_job(
                job.id,
                client_factory=client_factory,
                movie_id=movie_id,
                show_id=show_id,
            ),
        )
        return UpgradeSearchResponse(job_id=job.id)
    schedule = await db.scalar(select(Schedule).where(Schedule.job_type == "search_media_upgrades"))
    if schedule is None:
        await ensure_default_schedules(db)
        await db.commit()
        schedule = await db.scalar(select(Schedule).where(Schedule.job_type == "search_media_upgrades"))
    if schedule is None:
        raise AppError("UPGRADE_SEARCH_UNAVAILABLE", "Upgrade search task is unavailable.", status_code=503)
    job = await trigger_schedule(db, schedule, trigger="manual")
    return UpgradeSearchResponse(job_id=job.id)


async def _profile_targets(
    db: AsyncSession,
    candidate_ids: list[UUID],
) -> tuple[list[UpgradeCandidate], dict[tuple[MediaType, UUID], Movie | Show]]:
    rows = list((await db.scalars(select(UpgradeCandidate).where(UpgradeCandidate.id.in_(candidate_ids)))).all())
    if len(rows) != len(set(candidate_ids)):
        raise AppError("UPGRADE_CANDIDATE_NOT_FOUND", "One or more upgrade candidates were not found.", status_code=404)
    if any(row.execution_state is not None for row in rows):
        raise AppError(
            "UPGRADE_ALREADY_STARTED",
            "A Quality Profile cannot be changed after an upgrade has started.",
            status_code=409,
        )

    targets: dict[tuple[MediaType, UUID], Movie | Show] = {}
    for row in rows:
        if row.media_type == MediaType.MOVIES:
            target = await db.get(Movie, row.movie_id) if row.movie_id else None
        else:
            season = await db.get(Season, row.season_id) if row.season_id else None
            target = await db.get(Show, season.show_id) if season is not None else None
        if target is None:
            raise AppError("UPGRADE_MEDIA_NOT_FOUND", "The media for an upgrade candidate was not found.", status_code=404)
        targets[(row.media_type, target.id)] = target
    return rows, targets


async def _queue_upgrade_search(db: AsyncSession, *, trigger: str):
    schedule = await db.scalar(select(Schedule).where(Schedule.job_type == "search_media_upgrades"))
    if schedule is None:
        await ensure_default_schedules(db)
        await db.commit()
        schedule = await db.scalar(select(Schedule).where(Schedule.job_type == "search_media_upgrades"))
    if schedule is None:
        raise AppError("UPGRADE_SEARCH_UNAVAILABLE", "Upgrade search task is unavailable.", status_code=503)
    return await trigger_schedule(db, schedule, trigger=trigger)


async def _set_upgrade_quality_profile(
    db: AsyncSession,
    *,
    candidate_ids: list[UUID],
    quality_profile_id: UUID | None,
) -> UpgradeQualityProfileUpdateResponse:
    profile = await db.get(QualityProfile, quality_profile_id) if quality_profile_id else None
    if quality_profile_id is not None and profile is None:
        raise AppError("INVALID_QUALITY_PROFILE", "Quality Profile does not exist.", status_code=422)

    rows, targets = await _profile_targets(db, candidate_ids)
    changed = 0
    for (media_type, entity_id), _target in targets.items():
        assignment = await get_assignment(db, media_type=media_type, entity_id=entity_id, for_update=True)
        if assignment is None:
            if quality_profile_id is None:
                continue
            assignment = MediaProfileOverride(
                media_type=media_type,
                movie_id=entity_id if media_type == MediaType.MOVIES else None,
                show_id=entity_id if media_type == MediaType.SHOWS else None,
                quality_profile_id=quality_profile_id,
                override_definition={},
                revision=1,
            )
            db.add(assignment)
        elif assignment.quality_profile_id != quality_profile_id:
            assignment.quality_profile_id = quality_profile_id
            assignment.revision += 1
        else:
            continue
        await db.flush()
        if media_type == MediaType.MOVIES:
            await refresh_movie_release_scores(db, entity_id)
        else:
            await refresh_show_release_scores(db, entity_id)
        await create_event(
            db,
            "quality_profile.assignment_updated",
            entity_type="movie" if media_type == MediaType.MOVIES else "show",
            entity_id=entity_id,
            message="Quality Profile assignment was changed from Upgrade Media.",
            details={
                "quality_profile_id": str(quality_profile_id) if quality_profile_id else None,
                "source": "upgrade_media",
                "overrides_preserved": True,
            },
        )
        changed += 1

    affected_keys = set(targets)
    all_candidates = (await db.scalars(select(UpgradeCandidate).where(UpgradeCandidate.execution_state.is_(None)))).all()
    affected_ids: list[UUID] = []
    season_show_ids: dict[UUID, UUID] = {}
    for candidate in all_candidates:
        if candidate.media_type == MediaType.MOVIES and candidate.movie_id is not None:
            key = (MediaType.MOVIES, candidate.movie_id)
        elif candidate.season_id is not None:
            show_id = season_show_ids.get(candidate.season_id)
            if show_id is None:
                season = await db.get(Season, candidate.season_id)
                show_id = season.show_id if season else None
                if show_id is not None:
                    season_show_ids[candidate.season_id] = show_id
            key = (MediaType.SHOWS, show_id) if show_id is not None else None
        else:
            key = None
        if key not in affected_keys:
            continue
        candidate.execution_eligible = False
        candidate.execution_block_reason = "Quality Profile changed; waiting for upgrade candidates to be re-evaluated."
        affected_ids.append(candidate.id)

    await db.commit()
    job = await _queue_upgrade_search(db, trigger="quality_profile_changed")
    return UpgradeQualityProfileUpdateResponse(
        job_id=job.id,
        candidate_ids=affected_ids or [row.id for row in rows],
        quality_profile_id=quality_profile_id,
        quality_profile_name=profile.name if profile else None,
        updated_entities=changed,
    )


@router.post(
    "/upgrade-candidates/quality-profile",
    response_model=UpgradeQualityProfileUpdateResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def set_upgrade_quality_profiles(
    payload: UpgradeQualityProfileBulkUpdate,
    _: object = Depends(require_csrf),
    db: AsyncSession = Depends(get_db),
) -> UpgradeQualityProfileUpdateResponse:
    with profiles_cached():
        return await _set_upgrade_quality_profile(
            db,
            candidate_ids=payload.candidate_ids,
            quality_profile_id=payload.quality_profile_id,
        )


@router.post("/upgrade-candidates/{candidate_id}/upgrade", response_model=UpgradeCandidateResponse)
async def execute_upgrade(
    candidate_id: UUID,
    payload: UpgradeExecuteRequest,
    _: object = Depends(require_csrf),
    db: AsyncSession = Depends(get_db),
    torznab_factory=Depends(indexers_api.get_torznab_client_factory),
    qbittorrent_client_factory=Depends(downloads_api.get_qbittorrent_client_factory),
) -> UpgradeCandidateResponse:
    row = await submit_upgrade_candidate(
        db,
        candidate_id,
        download_client_id=payload.download_client_id,
        category=payload.category,
        delete_old_media=payload.delete_old_media,
        torznab_client_factory=torznab_factory,
        qbittorrent_client_factory=qbittorrent_client_factory,
    )
    await db.commit()
    return await _response(db, row)


@router.post("/upgrade-candidates/{candidate_id}/retry-handoff", response_model=UpgradeCandidateResponse)
async def retry_handoff(
    candidate_id: UUID,
    _: object = Depends(require_csrf),
    db: AsyncSession = Depends(get_db),
    qbittorrent_client_factory=Depends(downloads_api.get_qbittorrent_client_factory),
) -> UpgradeCandidateResponse:
    row = await retry_upgrade_handoff(db, candidate_id, qbittorrent_client_factory=qbittorrent_client_factory)
    await db.commit()
    if await run_automatic_cleanups(db):
        await db.refresh(row)
    return await _response(db, row)


@router.get("/upgrade-candidates/{candidate_id}/cleanup-preview", response_model=UpgradeCleanupPreviewResponse)
async def preview_cleanup(
    candidate_id: UUID,
    _: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> UpgradeCleanupPreviewResponse:
    return UpgradeCleanupPreviewResponse.model_validate(await cleanup_preview(db, candidate_id))


@router.post("/upgrade-candidates/{candidate_id}/cleanup", response_model=UpgradeCleanupResult)
async def execute_cleanup(
    candidate_id: UUID,
    payload: UpgradeCleanupCommitRequest,
    _: object = Depends(require_csrf),
    db: AsyncSession = Depends(get_db),
) -> UpgradeCleanupResult:
    result = await commit_cleanup(db, candidate_id, payload.confirmation_token)
    await db.commit()
    return UpgradeCleanupResult.model_validate(result)
