from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.integration_config import get_integration_config_store
from app.core.identity import identity_titles_equivalent
from app.integrations.filesystem import DirectoryObservation
from app.models.domain import (
    DiscoveryMode,
    Episode,
    EpisodeMediaMap,
    IdentityState,
    MatchMethod,
    AssociationType,
    MediaDirectory,
    MediaDiscovery,
    MediaFile,
    MediaRole,
    MediaType,
    NewMediaState,
    ParseEvidence,
    PlexObservation,
    PresenceState,
    Problem,
    ProblemStatus,
    QualityDefinition,
    ReleaseScope,
    ReleaseState,
    Season,
    Severity,
    Show,
    ShowRelease,
    ShowReleaseTorrent,
    Torrent,
    SourceType,
    StorageRoot,
)
from app.parser import episode_number_after_season, extract_episode_numbers, parse_release, parse_season_folder
from app.services.discoveries import retire_missing_new_media_discovery, stage_media_discovery
from app.services.libraries import directory_library_id, note_title_in_other_library
from app.services.events import create_event
from app.services.plex import overall_show_plex_state
from app.services.quality_profiles import evaluate_current_release_score, preferred_release_name
from app.services.reconciliation import open_problem, resolve_problem
from app.services.title_blocklist import blocked_title, ensure_title_allowed
from app.services.episode_ordering import auto_select_episode_ordering
from app.services.tmdb import ShowMetadata, TMDBUnavailable, fetch_show_metadata, resolve_show_identity_detailed, sync_show_metadata


logger = logging.getLogger(__name__)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


async def _find_show_by_identity(db: AsyncSession, title: str, year: int | None) -> Show | None:
    statement = select(Show)
    if year is not None:
        statement = statement.where(Show.year == year)
    candidates = (await db.scalars(statement)).all()
    matches = [item for item in candidates if identity_titles_equivalent(item.title, title)]
    return matches[0] if len(matches) == 1 else None


def _sync_discovery_files(directory: MediaDirectory, observation: DirectoryObservation) -> None:
    """Persist the physical episode-file inventory before a Show is admitted."""

    existing = {item.relative_path: item for item in directory.files}
    seen = set(observation.media_files)
    now = utcnow()
    for relative_path in observation.media_files:
        item = existing.get(relative_path)
        if item is None:
            item = MediaFile(
                media_directory_id=directory.id,
                relative_path=relative_path,
                filename=Path(relative_path).name,
                media_role=MediaRole.OTHER_MEDIA,
                exists=True,
            )
            directory.files.append(item)
        item.exists = True
        item.last_seen_at = now
        item.last_exists_check_at = now
        item.missing_since = None
        item.missing_check_count = 0
    for relative_path, item in existing.items():
        if relative_path not in seen:
            item.last_exists_check_at = now


async def resolve_show_resource(db: AsyncSession, resource_id: str) -> Show | None:
    if resource_id.isdigit():
        return await db.scalar(select(Show).where(Show.tmdb_id == int(resource_id)))
    try:
        show_id = UUID(resource_id)
    except ValueError:
        return None
    return await db.get(Show, show_id)


async def add_show_from_tmdb(
    db: AsyncSession,
    tmdb_id: int,
    *,
    monitored: bool = True,
    client_factory=None,
    library_id: UUID | None = None,
    metadata: ShowMetadata | None = None,
) -> Show:
    existing = await db.scalar(select(Show).where(Show.tmdb_id == tmdb_id))
    if existing is not None:
        return existing
    await ensure_title_allowed(db, MediaType.SHOWS, tmdb_id)
    # Everything is read from TMDB (one request per season) before the first
    # write: a flush takes SQLite's only write lock, and holding it through
    # those requests stopped every other save in the app. If TMDB cannot return
    # details, abort rather than inventing a title for a logical Show.
    if metadata is None:
        metadata = await fetch_show_metadata(db, tmdb_id, client_factory=client_factory)
    if metadata is None:
        raise RuntimeError("TMDB did not return show metadata")
    # Another worker may have added it during those requests.
    existing = await db.scalar(select(Show).where(Show.tmdb_id == tmdb_id))
    if existing is not None:
        return existing
    show = Show(
        library_id=library_id,
        title=metadata.details.title,
        year=metadata.details.year,
        tmdb_id=tmdb_id,
        monitored=monitored,
        identity_state=IdentityState.MATCHED,
    )
    db.add(show)
    await db.flush()
    await sync_show_metadata(db, show, metadata=metadata)
    await create_event(
        db,
        "show.added",
        entity_type="show",
        entity_id=show.id,
        message=f"Added {show.title} from TMDB.",
        details={"tmdb_id": tmdb_id},
    )
    return show


async def _ensure_season(db: AsyncSession, show: Show, season_number: int) -> Season:
    season = await db.scalar(
        select(Season).where(Season.show_id == show.id, Season.season_number == season_number)
    )
    if season is None:
        season = Season(
            show_id=show.id,
            season_number=season_number,
            title=f"Season {season_number}",
            # Follows the show, as a season from TMDB metadata does.
            monitored=show.monitored,
            # Season 0 follows the library-wide Specials setting, the same
            # as a season created from TMDB metadata. Taking the column
            # default here made a scanned Specials folder count even with
            # the setting off.
            counted=season_number != 0 or get_integration_config_store().get_count_specials(),
            metadata_json={},
        )
        db.add(season)
        await db.flush()
    return season


async def _ensure_episode_for_mapping(
    db: AsyncSession,
    show: Show,
    season: Season,
    episode_number: int,
    *,
    title_hint: str | None = None,
) -> Episode | None:
    episode = await db.scalar(
        select(Episode).where(
            Episode.show_id == show.id,
            Episode.season_number == season.season_number,
            Episode.episode_number == episode_number,
        )
    )
    if episode is not None:
        return episode

    expected = int((season.metadata_json or {}).get("episode_count") or 0)
    known = int(
        await db.scalar(select(func.count()).select_from(Episode).where(Episode.season_id == season.id)) or 0
    )
    if expected > 0 and known >= expected:
        return None

    episode = Episode(
        show_id=show.id,
        season_id=season.id,
        season_number=season.season_number,
        episode_number=episode_number,
        title=title_hint,
        presence_state=PresenceState.MISSING,
        metadata_json={"provider": "local_observation"},
    )
    db.add(episode)
    await db.flush()
    return episode


async def _quality_for_parse(db: AsyncSession, parsed: Any) -> QualityDefinition | None:
    if not parsed.quality.canonical:
        return None
    return await db.scalar(select(QualityDefinition).where(QualityDefinition.name == parsed.quality.canonical))


def _release_matches_member_identity(
    release: ShowRelease,
    *,
    show_id: UUID,
    season_id: UUID,
    season_number: int,
    episode_numbers: tuple[int, ...],
) -> bool:
    """Prevent an old/shared release from being rewritten around a new member."""

    if release.show_id != show_id or release.season_id != season_id:
        return False
    release_identity = parse_release(release.raw_release_name).identity
    release_seasons = release_identity.seasons
    if len(release_seasons) > 1:
        return False
    if release_seasons and season_number not in release_seasons:
        return False
    if release_identity.episodes:
        return tuple(dict.fromkeys(release_identity.episodes)) == episode_numbers
    return True


async def retire_empty_releases(db: AsyncSession, show_id: UUID | None = None) -> int:
    """Take out of the library the releases whose files now belong to another release.

    A scan records the files of a season one by one; when their season pack is
    found later it takes the files over. What is left has no file, no folder
    and no torrent, and would be reported as media without a torrent.

    A missing one that never had a file goes too: older versions recorded one,
    at every check, for a file whose episode number the show does not have. A
    file that was really lost is still recorded, and a download on its way is
    marked as incoming.
    """

    link = select(ShowReleaseTorrent.id).where(ShowReleaseTorrent.show_release_id == ShowRelease.id)

    statement = (
        update(ShowRelease)
        .where(
            or_(
                and_(ShowRelease.release_state == ReleaseState.CURRENT, ~link.exists()),
                and_(
                    ShowRelease.release_state == ReleaseState.MISSING,
                    ShowRelease.release_scope.in_([ReleaseScope.EPISODE, ReleaseScope.MULTI_EPISODE]),
                    ~link.where(ShowReleaseTorrent.association_type == AssociationType.INCOMING).exists(),
                    func.coalesce(func.json_extract(ShowRelease.parse_snapshot, "$.incoming"), 0) == 0,
                ),
            ),
            ~select(EpisodeMediaMap.id).where(EpisodeMediaMap.show_release_id == ShowRelease.id).exists(),
            ~select(MediaDirectory.id).where(MediaDirectory.show_release_id == ShowRelease.id).exists(),
        )
        .values(release_state=ReleaseState.REMOVED)
        .execution_options(synchronize_session="fetch")
    )
    if show_id is not None:
        statement = statement.where(ShowRelease.show_id == show_id)
    return int((await db.execute(statement)).rowcount or 0)


async def _attach_torrent(
    db: AsyncSession, torrent: Torrent, release_ids: set[UUID], incoming_release: ShowRelease | None
) -> None:
    """Link a completed torrent to the releases its files belong to."""

    links = {
        link.show_release_id: link
        for link in (await db.scalars(
            select(ShowReleaseTorrent).where(ShowReleaseTorrent.torrent_id == torrent.id)
        )).all()
    }
    for release_id in release_ids:
        if release_id in links:
            links[release_id].association_type = AssociationType.ATTACHED
        else:
            db.add(ShowReleaseTorrent(
                show_release_id=release_id, torrent_id=torrent.id, association_type=AssociationType.ATTACHED,
            ))
    await db.flush()
    if incoming_release is None or incoming_release.id in release_ids:
        return
    # The files already had a release, so the one expected for the download
    # stays empty. One an upgrade waits for is left to the upgrade.
    snapshot = incoming_release.parse_snapshot or {}
    link = links.get(incoming_release.id)
    if (
        link is None
        or link.association_type != AssociationType.INCOMING
        or not snapshot.get("incoming")
        or snapshot.get("replacement_of_release_ids")
        or await db.scalar(
            select(EpisodeMediaMap.id).where(EpisodeMediaMap.show_release_id == incoming_release.id).limit(1)
        ) is not None
    ):
        return
    link.association_type = AssociationType.HISTORICAL
    incoming_release.release_state = ReleaseState.REMOVED


async def _known_pack_release(
    db: AsyncSession,
    *,
    show: Show,
    season: Season,
    directory: MediaDirectory,
    torrent: Torrent,
    member_paths: set[str] | None,
) -> ShowRelease | None:
    """The season pack already recorded for a torrent that is being checked again.

    Either the release its files here belong to (torrents sharing one folder
    share it), or the one this torrent was attached to before. Without it every
    recheck of a pack inside a show folder would record the pack once more.
    """

    owners = {
        mapping.show_release_id
        for media_file in directory.files
        if member_paths is None or media_file.relative_path in member_paths
        for mapping in media_file.episode_maps
        if mapping.show_release_id is not None
    }
    linked = set((await db.scalars(
        select(ShowReleaseTorrent.show_release_id).where(ShowReleaseTorrent.torrent_id == torrent.id)
    )).all())
    releases = [
        release
        for release in (await db.scalars(
            select(ShowRelease)
            .where(
                ShowRelease.show_id == show.id,
                ShowRelease.season_id == season.id,
                ShowRelease.release_scope == ReleaseScope.SEASON_PACK,
                ShowRelease.release_state.not_in([ReleaseState.REPLACED, ReleaseState.REMOVED]),
            )
            .order_by(ShowRelease.created_at.desc())
        )).all()
        if (release.id in owners and release.raw_release_name == torrent.name) or release.id in linked
    ]
    releases = [
        release
        for release in releases
        if _release_matches_member_identity(
            release, show_id=show.id, season_id=season.id, season_number=season.season_number, episode_numbers=(),
        )
    ]
    owner = next((release for release in releases if release.id in owners), None)
    if owner is not None or not releases:
        return owner
    # The same torrent may also be held in another folder: that copy keeps its
    # own release, so the two can be told apart.
    elsewhere = set((await db.scalars(
        select(EpisodeMediaMap.show_release_id)
        .join(MediaFile, MediaFile.id == EpisodeMediaMap.media_file_id)
        .where(
            EpisodeMediaMap.show_release_id.in_(
                select(ShowReleaseTorrent.show_release_id).where(ShowReleaseTorrent.torrent_id == torrent.id)
            ),
            MediaFile.media_directory_id != directory.id,
            MediaFile.exists.is_(True),
        )
    )).all())
    return next((release for release in releases if release.id not in elsewhere), None)


async def _prepare_show_release(
    db: AsyncSession,
    *,
    show: Show,
    season: Season,
    raw_release_name: str,
    scope: ReleaseScope,
    parsed: Any,
    existing: ShowRelease | None = None,
) -> ShowRelease:
    quality = await _quality_for_parse(db, parsed)
    release = existing
    if release is None:
        release = ShowRelease(
            show_id=show.id,
            season_id=season.id,
            raw_release_name=raw_release_name,
            release_scope=scope,
            quality_definition_id=quality.id if quality else None,
            release_group=parsed.release_group,
            release_state=ReleaseState.CURRENT,
            parse_snapshot={**parsed.to_dict(), "identity_confidence": 1.0},
        )
        db.add(release)
        await db.flush()
    else:
        release.show_id = show.id
        release.season_id = season.id
        release.release_scope = scope
        preserve_historical_state = release.release_state in {ReleaseState.REPLACED, ReleaseState.REMOVED} and not bool(
            (release.parse_snapshot or {}).get("incoming")
        )
        if not preserve_historical_state:
            release.release_state = ReleaseState.CURRENT
        release.quality_definition_id = quality.id if quality else release.quality_definition_id
        release.release_group = parsed.release_group or release.release_group
        release.parse_snapshot = {
            **dict(release.parse_snapshot or {}),
            **parsed.to_dict(),
            "identity_confidence": 1.0,
            "incoming": False,
        }

    current_score, snapshot = await evaluate_current_release_score(
        db,
        media_type=MediaType.SHOWS,
        entity_id=show.id,
        release_name=preferred_release_name(release),
    )
    release.current_custom_format_score = current_score
    release.parse_snapshot = {**dict(release.parse_snapshot or {}), "current_score_snapshot": snapshot}
    return release


# A file's path, to its real path and whether it is there.
DiskState = dict[str, tuple[str, bool]]


def _look_on_disk(paths: set[str]) -> DiskState:
    return {path: (str(Path(path).resolve(strict=False)), Path(path).is_file()) for path in paths}


async def _read_disk_state(db: AsyncSession, *filters: Any) -> DiskState:
    """Look for the files of the episodes matching ``filters`` on disk, before anything is written.

    The disk may be slow, and looking later would hold the write lock meanwhile.
    """

    with db.no_autoflush:
        rows = (await db.execute(
            select(MediaDirectory.resolved_path, MediaFile.relative_path)
            .join(MediaFile, MediaFile.media_directory_id == MediaDirectory.id)
            .join(EpisodeMediaMap, EpisodeMediaMap.media_file_id == MediaFile.id)
            .join(Episode, Episode.id == EpisodeMediaMap.episode_id)
            .where(*filters, MediaFile.exists.is_(True), MediaDirectory.exists.is_(True))
            .distinct()
        )).all()
    paths = {str(Path(folder) / relative_path) for folder, relative_path in rows}
    return await asyncio.to_thread(_look_on_disk, paths) if paths else {}


async def _episode_duplicate_evidence(
    db: AsyncSession, episode: Episode, disk: DiskState | None = None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Every file mapped to ``episode``, and those of them present at distinct paths.

    Files are verified on disk only when the catalogue has more than one;
    ``disk`` is what was read of it beforehand.
    """

    rows = (
        await db.execute(
            select(EpisodeMediaMap, MediaFile, MediaDirectory, ShowRelease, StorageRoot.name)
            .join(MediaFile, MediaFile.id == EpisodeMediaMap.media_file_id)
            .join(MediaDirectory, MediaDirectory.id == MediaFile.media_directory_id)
            .outerjoin(ShowRelease, ShowRelease.id == EpisodeMediaMap.show_release_id)
            .outerjoin(StorageRoot, StorageRoot.id == MediaDirectory.storage_root_id)
            .where(EpisodeMediaMap.episode_id == episode.id)
        )
    ).all()

    paths = {
        media_file.id: str(Path(directory.resolved_path) / media_file.relative_path)
        for _mapping, media_file, directory, _release, _root_name in rows
    }
    catalogued = {
        media_file.id
        for _mapping, media_file, directory, _release, _root_name in rows
        if media_file.exists
        and directory.exists
        and media_file.missing_since is None
        and directory.missing_since is None
    }
    # One file cannot be a duplicate, so the disk is asked only when there are more.
    wanted = {paths[file_id] for file_id in catalogued}
    on_disk = dict(disk or {})
    unread = wanted - on_disk.keys() if len(wanted) > 1 else set()
    if unread:
        on_disk.update(await asyncio.to_thread(_look_on_disk, unread))

    evidence: list[dict[str, Any]] = []
    verified_by_path: dict[str, dict[str, Any]] = {}
    for mapping, media_file, directory, release, storage_root_name in rows:
        path = paths[media_file.id]
        canonical_path, found = on_disk.get(path, (path, media_file.id in catalogued))
        physically_present = media_file.id in catalogued and found
        item = {
            "media_file_id": str(media_file.id),
            "filename": media_file.filename,
            "path": path,
            "canonical_path": canonical_path,
            "catalogue_exists": bool(media_file.exists),
            "physical_exists": physically_present,
            "missing_since": media_file.missing_since.isoformat() if media_file.missing_since else None,
            "show_release_id": str(mapping.show_release_id) if mapping.show_release_id else None,
            "release_name": release.raw_release_name if release is not None else None,
            # Which media folder the copy sits in. Two duplicates of one episode
            # commonly live under different roots, and that is what tells them
            # apart once the shared path prefix is no longer shown.
            "storage_root_name": storage_root_name,
            "manual_mapping": bool(mapping.manual_override),
        }
        evidence.append(item)
        if physically_present:
            verified_by_path.setdefault(canonical_path, item)

    return evidence, list(verified_by_path.values())


DUPLICATE_EPISODES = "DUPLICATE_EPISODE_RELEASE"


async def _season_duplicate_problem(db: AsyncSession, season_id: UUID) -> Problem | None:
    """The season's duplicate Problem that still carries live evidence: open, or suppressed."""

    return await db.scalar(
        select(Problem)
        .where(
            Problem.reason == DUPLICATE_EPISODES,
            Problem.entity_type == "season",
            Problem.entity_id == season_id,
            Problem.status.in_([ProblemStatus.OPEN, ProblemStatus.DISMISSED]),
        )
        .order_by((Problem.status == ProblemStatus.OPEN).desc(), Problem.created_at.desc())
        .limit(1)
    )


async def _release_downloads(db: AsyncSession, release_ids: set[UUID]) -> dict[UUID, tuple[datetime | None, int | None]]:
    """When each release's download finished, and its size, from its latest torrent."""

    from app.models.domain import ShowReleaseTorrent, Torrent

    if not release_ids:
        return {}
    rows = (await db.execute(
        select(ShowReleaseTorrent.show_release_id, Torrent.completed_at, Torrent.total_size)
        .join(Torrent, Torrent.id == ShowReleaseTorrent.torrent_id)
        .where(ShowReleaseTorrent.show_release_id.in_(release_ids))
    )).all()
    found: dict[UUID, tuple[datetime | None, int | None]] = {}
    for release_id, completed_at, size in rows:
        current = found.get(release_id)
        if current is None or (completed_at is not None and (current[0] is None or completed_at > current[0])):
            found[release_id] = (completed_at, size)
    return found


async def _season_duplicate_details(db: AsyncSession, episodes: list[dict[str, Any]]) -> dict[str, Any]:
    """The season Problem's details: its duplicated episodes, and the copies to choose between.

    A copy is one release (usually a season pack) with its files for the
    duplicated episodes; a file without a release is a copy of its own.
    """

    episodes = sorted(episodes, key=lambda item: int(item.get("episode_number") or 0))
    copies: dict[str, dict[str, Any]] = {}
    for entry in episodes:
        for item in entry.get("media_files") or []:
            if not item.get("physical_exists"):
                continue
            release_id = item.get("show_release_id")
            key = str(release_id) if release_id else f"file:{item['media_file_id']}"
            copy = copies.setdefault(key, {
                "key": key,
                "show_release_id": release_id,
                "release_name": item.get("release_name") or item.get("filename"),
                "storage_root_name": item.get("storage_root_name"),
                "episode_numbers": [],
                "media_file_ids": [],
                "paths": [],
            })
            if entry["episode_number"] not in copy["episode_numbers"]:
                copy["episode_numbers"].append(entry["episode_number"])
            if item["media_file_id"] not in copy["media_file_ids"]:
                copy["media_file_ids"].append(item["media_file_id"])
                copy["paths"].append(item["path"])
    release_ids = {UUID(str(copy["show_release_id"])) for copy in copies.values() if copy["show_release_id"]}
    releases = {
        release.id: release
        for release in (await db.scalars(
            select(ShowRelease).options(selectinload(ShowRelease.quality_definition)).where(ShowRelease.id.in_(release_ids))
        )).all()
    } if release_ids else {}
    downloads = await _release_downloads(db, release_ids)
    for copy in copies.values():
        release = releases.get(UUID(str(copy["show_release_id"]))) if copy["show_release_id"] else None
        downloaded_at, size = downloads.get(release.id, (None, None)) if release is not None else (None, None)
        copy["custom_format_score"] = release.current_custom_format_score if release is not None else None
        copy["quality"] = release.quality_definition.name if release is not None and release.quality_definition else None
        copy["release_scope"] = release.release_scope.value if release is not None and release.release_scope else None
        copy["downloaded_at"] = downloaded_at.isoformat() if downloaded_at else None
        copy["size"] = size
        copy["folder"] = str(Path(copy["paths"][0]).parent) if copy["paths"] else None
    media_files = [item for entry in episodes for item in entry.get("media_files") or []]
    return {
        "episodes": episodes,
        "copies": sorted(copies.values(), key=lambda item: (-len(item["episode_numbers"]), str(item["release_name"] or ""))),
        "media_files": media_files,
        "media_file_ids": [item["media_file_id"] for item in media_files if item.get("physical_exists")],
        "verified_physical_file_count": sum(1 for item in media_files if item.get("physical_exists")),
    }


async def _refresh_episode_duplicate_problem(
    db: AsyncSession, episode: Episode, disk: DiskState | None = None
) -> None:
    """Record whether ``episode`` has more than one file, on its season's one duplicate Problem."""

    evidence, verified = await _episode_duplicate_evidence(db, episode, disk)
    # Duplicates used to be one Problem per episode; the season's replaces them.
    await resolve_problem(db, DUPLICATE_EPISODES, "episode", episode.id)
    existing = await _season_duplicate_problem(db, episode.season_id)
    episodes = [
        entry for entry in ((existing.details or {}).get("episodes") or [] if existing is not None else [])
        if entry.get("episode_id") != str(episode.id)
    ]
    if len(verified) > 1:
        verified_ids = {item["media_file_id"] for item in verified}
        episodes.append({
            "episode_id": str(episode.id),
            "season_number": episode.season_number,
            "episode_number": episode.episode_number,
            "label": f"S{episode.season_number:02d}E{episode.episode_number:02d}",
            "media_files": [item for item in evidence if item["media_file_id"] in verified_ids or not item["physical_exists"]],
        })
    if not episodes:
        await resolve_problem(db, DUPLICATE_EPISODES, "season", episode.season_id)
        return
    if existing is None and len(verified) <= 1:
        return
    count = len(episodes)
    season_name = "Specials" if episode.season_number == 0 else f"Season {episode.season_number}"
    await open_problem(
        db,
        reason=DUPLICATE_EPISODES,
        entity_type="season",
        entity_id=episode.season_id,
        message=f"{count} episode{'s' if count != 1 else ''} of {season_name} {'have' if count != 1 else 'has'} more than one file.",
        details=await _season_duplicate_details(db, episodes),
        severity=Severity.WARNING,
    )


async def recheck_season_duplicate_problem(db: AsyncSession, season_id: UUID) -> bool:
    """Recheck a season's duplicates against the filesystem now; True when none are left.

    A catalogue scan is not required because every file's last observed path
    is already stored. This matters during the missing-file grace period:
    deleting the unwanted copy should clear the Problem without waiting for its
    catalogue row to age out.
    """

    disk = await _read_disk_state(db, Episode.season_id == season_id)
    episodes = (await db.scalars(select(Episode).where(Episode.season_id == season_id))).all()
    if not episodes:
        await resolve_problem(db, DUPLICATE_EPISODES, "season", season_id)
    for episode in episodes:
        await _refresh_episode_duplicate_problem(db, episode, disk)
    await db.flush()
    remaining = await db.scalar(
        select(func.count())
        .select_from(Problem)
        .where(
            Problem.reason == DUPLICATE_EPISODES,
            Problem.entity_type == "season",
            Problem.entity_id == season_id,
            Problem.status == ProblemStatus.OPEN,
        )
    )
    return not bool(remaining)


async def recheck_episode_duplicate_problem(db: AsyncSession, episode_id: UUID) -> bool:
    """Recheck an older per-episode duplicate Problem: it moves to its season's Problem."""

    episode = await db.get(Episode, episode_id)
    if episode is None:
        await resolve_problem(db, DUPLICATE_EPISODES, "episode", episode_id)
        await db.flush()
        return True
    return await recheck_season_duplicate_problem(db, episode.season_id)


async def _refresh_episode_presence(
    db: AsyncSession, episode: Episode, *, emit_event: bool = True, disk: DiskState | None = None
) -> None:
    existing = int(
        await db.scalar(
            select(func.count())
            .select_from(EpisodeMediaMap)
            .join(MediaFile, MediaFile.id == EpisodeMediaMap.media_file_id)
            .where(EpisodeMediaMap.episode_id == episode.id, MediaFile.exists.is_(True))
        )
        or 0
    )
    next_state = PresenceState.PRESENT if existing else PresenceState.MISSING
    if episode.presence_state != next_state:
        episode.presence_state = next_state
        if emit_event:
            await create_event(
                db,
                "episode.present" if next_state == PresenceState.PRESENT else "episode.missing",
                entity_type="episode",
                entity_id=episode.id,
                message=(
                    f"S{episode.season_number:02d}E{episode.episode_number:02d} is present."
                    if next_state == PresenceState.PRESENT
                    else f"S{episode.season_number:02d}E{episode.episode_number:02d} is missing."
                ),
                severity=Severity.WARNING if next_state == PresenceState.MISSING else Severity.INFO,
                details={"show_id": str(episode.show_id)},
            )
    await _refresh_episode_duplicate_problem(db, episode, disk)


async def refresh_episode_presence(db: AsyncSession, episode: Episode, *, emit_event: bool = True) -> None:
    """Refresh public episode presence after an external known-file check."""

    await _refresh_episode_presence(db, episode, emit_event=emit_event)


def _season_from_relative_path(relative_path: str) -> int | None:
    """Season number implied by the folders a file sits in, nearest first.

    Libraries organise episodes under Season 1 / Season.1 / S01 / S1940 and then
    often name the file with only an index (``01 - Pilot``). The folder is
    reliable evidence, so it stands in for a season the filename omits.
    """

    for part in reversed(Path(relative_path).parent.parts):
        season = parse_season_folder(part)
        if season is not None:
            return season
    return None


def _numbers_without_e(parsed_by_path: dict[str, Any]) -> dict[str, int]:
    """Episode numbers of files named ``Show.S08.20.Title``, by path.

    Trusted only when several files of one folder and season are numbered that
    way, each differently: then it is how the release counts its episodes, not
    a number in a title.
    """

    groups: dict[tuple[str, int], dict[str, int]] = {}
    for path, parsed in parsed_by_path.items():
        season = parsed.identity.season
        if season is None or parsed.identity.episodes:
            continue
        number = episode_number_after_season(Path(path).stem, season)
        if number is not None:
            groups.setdefault((str(Path(path).parent), season), {})[path] = number
    return {
        path: number
        for found in groups.values()
        if len(found) > 1 and len(set(found.values())) == len(found)
        for path, number in found.items()
    }


async def prepare_show_folder(observation: DirectoryObservation) -> tuple[dict[str, Any], DiskState]:
    """Read a show folder's file names and the disk, for ``reconcile_show_directory``.

    A long show takes a while, and the write lock would be held throughout if
    anything had been written already: a caller that writes first passes this in
    as ``prepared``.
    """

    def read() -> tuple[dict[str, Any], DiskState]:
        return (
            {path: parse_release(Path(path).stem) for path in observation.media_files},
            _look_on_disk({str(Path(observation.path) / path) for path in observation.media_files}),
        )

    return await asyncio.to_thread(read)


async def reconcile_show_directory(
    db: AsyncSession,
    root: StorageRoot,
    observation: DirectoryObservation,
    **options: Any,
) -> str:
    """Map a show folder's media; recorded once however many workers see it at once."""

    from app.services.reconciliation import retry_on_folder_conflict

    return await retry_on_folder_conflict(
        db,
        lambda: _reconcile_show_directory(db, root, observation, **options),
        refresh=(root, options.get("torrent"), options.get("show_hint"), options.get("incoming_release")),
    )


async def _reconcile_show_directory(
    db: AsyncSession,
    root: StorageRoot,
    observation: DirectoryObservation,
    *,
    torrent: Torrent | None = None,
    show_hint: Show | None = None,
    incoming_release: ShowRelease | None = None,
    torrent_member_paths: set[str] | None = None,
    prepared: tuple[dict[str, Any], DiskState] | None = None,
) -> str:
    """Map episode, multi-episode, and season-pack media in place.

    A season pack is represented by one ShowRelease that may map to many
    MediaFiles/Episodes. A multi-episode file maps one MediaFile to every
    confidently identifiable Episode. Ambiguous members are isolated as
    Problems while the rest of the pack remains usable.
    """

    from app.services.ignored_folders import folder_ignored

    # A show removed with its files kept stays removed, unless someone matches
    # the folder by hand.
    if show_hint is None and incoming_release is None and await folder_ignored(db, observation.path):
        return "ignored"

    parsed_by_path, disk = prepared or await prepare_show_folder(observation)
    disk = dict(disk)
    folder_parse = parse_release(observation.name)
    torrent_parse = parse_release(torrent.name) if torrent is not None else None
    identity_parse = torrent_parse or folder_parse
    title = identity_parse.identity.title_candidate or folder_parse.identity.title_candidate or observation.name
    year = identity_parse.identity.year or folder_parse.identity.year

    directory = await db.scalar(
        select(MediaDirectory)
        .options(selectinload(MediaDirectory.files).selectinload(MediaFile.episode_maps))
        .where(
            MediaDirectory.resolved_path == observation.path,
            (MediaDirectory.storage_root_id == root.id) | MediaDirectory.storage_root_id.is_(None),
        )
    )
    if directory is not None and directory.storage_root_id is None:
        directory.storage_root_id = root.id
    created_directory = directory is None
    if directory is None:
        # Its id is set here rather than by a flush, so nothing is written (and
        # no write lock taken) before the TMDB lookups that may follow.
        directory = MediaDirectory(
            id=uuid4(),
            storage_root_id=root.id,
            reported_path=observation.path,
            resolved_path=observation.path,
            exists=True,
            source_type=SourceType.FILESYSTEM,
            files=[],
        )
        db.add(directory)
    directory.exists = True
    directory.last_seen_at = utcnow()
    directory.last_exists_check_at = utcnow()
    directory.missing_since = None
    directory.missing_check_count = 0

    show: Show | None = show_hint
    if show is None:
        for media_file in directory.files:
            for mapping in media_file.episode_maps:
                episode = await db.get(Episode, mapping.episode_id)
                if episode is not None:
                    show = await db.get(Show, episode.show_id)
                    break
            if show is not None:
                break

    if show is None and title:
        with db.no_autoflush:
            show = await _find_show_by_identity(db, title, year)

    if show is not None:
        disk |= await _read_disk_state(
            db, Episode.show_id == show.id, MediaDirectory.resolved_path != observation.path
        )

    if show is None and root.discovery_mode == DiscoveryMode.REVIEW:
        _sync_discovery_files(directory, observation)
        discovery = await stage_media_discovery(
            db,
            directory,
            folder_parse,
            media_type=MediaType.SHOWS,
            title=title,
            year=year,
        )
        await resolve_problem(db, "PLEX_IDENTITY_MISMATCH", "media_directory", directory.id)
        return "review" if discovery.new_media_state == NewMediaState.PENDING else "matched"

    if show is None:
        with db.no_autoflush:
            tmdb_resolution = await resolve_show_identity_detailed(db, title, year)
        match, reason = tmdb_resolution.match, tmdb_resolution.reason
        if match is None:
            if reason in {"not_configured", "unavailable"}:
                raise TMDBUnavailable(
                    f"TMDB is {reason.replace('_', ' ')}; Show identity cannot be established. "
                    "Check Settings -> TMDB, then run the scan again."
                )
            _sync_discovery_files(directory, observation)
            await stage_media_discovery(
                db,
                directory,
                folder_parse,
                media_type=MediaType.SHOWS,
                title=title,
                year=year,
                identity_resolution=tmdb_resolution,
            )
            return "review"
        with db.no_autoflush:
            show = await db.scalar(select(Show).where(Show.tmdb_id == match.tmdb_id))
            if show is None and await blocked_title(db, MediaType.SHOWS, match.tmdb_id) is not None:
                # A blocklisted show is never added; its folder is passed over.
                # Nothing has been written for it yet, so it is simply let go.
                if created_directory:
                    db.expunge(directory)
                return "ignored"
            metadata = None
            if show is None:
                metadata = await fetch_show_metadata(db, match.tmdb_id)
                # Another worker may have added it during those requests.
                show = await db.scalar(select(Show).where(Show.tmdb_id == match.tmdb_id))
        if show is None:
            show = Show(
                library_id=await directory_library_id(db, directory),
                title=match.title,
                year=match.year or year,
                tmdb_id=match.tmdb_id,
                overview=match.overview,
                poster_ref=match.poster_path,
                original_language=match.original_language,
                monitored=True,
                identity_state=IdentityState.MATCHED,
                metadata_refreshed_at=utcnow(),
            )
            db.add(show)
            await db.flush()
            if metadata is not None:
                await sync_show_metadata(db, show, metadata=metadata)
            await create_event(
                db,
                "show.discovered",
                entity_type="show",
                entity_id=show.id,
                message=f"Discovered {show.title} from the configured Show root.",
                details={"tmdb_id": show.tmdb_id, "path": observation.path},
            )
    await db.flush()
    await note_title_in_other_library(db, show, directory)
    container_parse = next(
        (
            candidate
            for candidate in (torrent_parse, folder_parse)
            if candidate is not None and candidate.identity.season is not None
        ),
        None,
    )
    pack_parse = None
    for candidate in (torrent_parse, folder_parse):
        if (
            candidate is not None
            and len(candidate.identity.seasons) == 1
            and candidate.identity.season is not None
            and not candidate.identity.episodes
        ):
            same_season_files = sum(
                1
                for item in parsed_by_path.values()
                if item.identity.season == candidate.identity.season and item.identity.episodes
            )
            if torrent is not None or same_season_files >= 2:
                pack_parse = candidate
                break

    pack_release: ShowRelease | None = None
    pack_season: Season | None = None
    pack_was_new = False
    pack_new_mappings = 0
    if pack_parse is not None:
        pack_season = await _ensure_season(db, show, pack_parse.identity.season)
        existing_pack = incoming_release if incoming_release and incoming_release.release_scope == ReleaseScope.SEASON_PACK else None
        if existing_pack is not None and not _release_matches_member_identity(
            existing_pack,
            show_id=show.id,
            season_id=pack_season.id,
            season_number=pack_season.season_number,
            episode_numbers=(),
        ):
            existing_pack = None
        if existing_pack is None and directory.show_release_id:
            candidate = await db.get(ShowRelease, directory.show_release_id)
            if (
                candidate is not None
                and candidate.release_scope == ReleaseScope.SEASON_PACK
                and _release_matches_member_identity(
                    candidate,
                    show_id=show.id,
                    season_id=pack_season.id,
                    season_number=pack_season.season_number,
                    episode_numbers=(),
                )
            ):
                existing_pack = candidate
        if existing_pack is None and torrent is not None:
            existing_pack = await _known_pack_release(
                db,
                show=show,
                season=pack_season,
                directory=directory,
                torrent=torrent,
                member_paths=torrent_member_paths,
            )
        pack_was_new = existing_pack is None
        pack_release = await _prepare_show_release(
            db,
            show=show,
            season=pack_season,
            raw_release_name=torrent.name if torrent is not None else observation.name,
            scope=ReleaseScope.SEASON_PACK,
            parsed=pack_parse,
            existing=existing_pack,
        )
        if folder_parse.identity.season == pack_season.season_number and not folder_parse.identity.episodes:
            directory.show_release_id = pack_release.id
        if torrent is not None:
            link = await db.scalar(
                select(ShowReleaseTorrent).where(
                    ShowReleaseTorrent.show_release_id == pack_release.id,
                    ShowReleaseTorrent.torrent_id == torrent.id,
                )
            )
            if link is None:
                db.add(ShowReleaseTorrent(
                    show_release_id=pack_release.id,
                    torrent_id=torrent.id,
                    association_type=AssociationType.ATTACHED,
                ))
            else:
                link.association_type = AssociationType.ATTACHED

    seen_paths = set(observation.media_files)
    mapped = unresolved = 0
    observed_numbers: dict[int, set[int]] = {}
    touched_episode_ids: set[UUID] = set()
    touched_release_ids: set[UUID] = set()
    file_release_ids: set[UUID] = set()

    threshold = max(1, root.missing_grace_checks or 2)
    now = utcnow()
    for media_file in directory.files:
        media_file.last_exists_check_at = now
        if media_file.relative_path in seen_paths:
            if not media_file.exists:
                touched_episode_ids.update(mapping.episode_id for mapping in media_file.episode_maps)
            media_file.exists = True
            media_file.missing_since = None
            media_file.missing_check_count = 0
            continue
        if not media_file.exists:
            continue
        if media_file.missing_since is None:
            media_file.missing_since = now
            media_file.missing_check_count = 1
            continue
        media_file.missing_check_count = (media_file.missing_check_count or 0) + 1
        if media_file.missing_check_count < threshold:
            continue
        media_file.exists = False
        for mapping in media_file.episode_maps:
            touched_episode_ids.add(mapping.episode_id)
            if mapping.show_release_id:
                touched_release_ids.add(mapping.show_release_id)

    incoming_identity = None
    if incoming_release is not None:
        incoming_identity = (incoming_release.parse_snapshot or {}).get("identity") or {}

    numbers_without_e = _numbers_without_e(parsed_by_path)
    for relative_path, parsed in parsed_by_path.items():
        media_file = next((item for item in directory.files if item.relative_path == relative_path), None)
        if media_file is None:
            media_file = MediaFile(
                media_directory_id=directory.id,
                relative_path=relative_path,
                filename=Path(relative_path).name,
                media_role=MediaRole.MULTI_EPISODE_VIDEO if len(parsed.identity.episodes) > 1 else MediaRole.EPISODE_VIDEO,
                exists=True,
                episode_maps=[],
            )
            db.add(media_file)
            await db.flush()
            directory.files.append(media_file)
            # Once per file: checking it again tells nothing new.
            db.add(ParseEvidence(
                source_type=SourceType.FILENAME,
                source_id=media_file.id,
                raw_name=Path(relative_path).stem,
                parse_snapshot=parsed.to_dict(),
            ))
        else:
            media_file.exists = True
            media_file.last_seen_at = utcnow()
            media_file.last_exists_check_at = utcnow()
            media_file.missing_since = None
            media_file.missing_check_count = 0
            media_file.media_role = MediaRole.MULTI_EPISODE_VIDEO if len(parsed.identity.episodes) > 1 else MediaRole.EPISODE_VIDEO

        explicit_member_season = parsed.identity.season
        explicit_member_episodes = tuple(dict.fromkeys(parsed.identity.episodes))
        belongs_to_pack = torrent_member_paths is None or relative_path in torrent_member_paths
        container_seasons = container_parse.identity.seasons if container_parse is not None else ()
        container_episodes = (
            tuple(dict.fromkeys(container_parse.identity.episodes))
            if container_parse is not None
            else ()
        )
        season_disagrees = bool(
            container_parse is not None
            and explicit_member_season is not None
            and explicit_member_season not in container_seasons
        )
        episodes_disagree = bool(
            container_parse is not None
            and len(container_seasons) == 1
            and explicit_member_season == container_seasons[0]
            and explicit_member_episodes
            and container_episodes
            and not set(explicit_member_episodes).issubset(container_episodes)
        )
        container_mismatch = bool(
            container_parse is not None
            and belongs_to_pack
            and (season_disagrees or episodes_disagree)
        )
        # A manual mapping is authoritative for the entire file, including
        # episode numbers intentionally removed from the parser-derived set.
        # If any current mapping is manual, a later scan may restore physical
        # presence but must not silently re-add parser mappings that the user
        # explicitly removed.
        manual_maps = [mapping for mapping in media_file.episode_maps if mapping.manual_override]
        if manual_maps:
            media_file.media_role = (
                MediaRole.MULTI_EPISODE_VIDEO if len(manual_maps) > 1 else MediaRole.EPISODE_VIDEO
            )
            for mapping in manual_maps:
                touched_episode_ids.add(mapping.episode_id)
                if mapping.show_release_id:
                    touched_release_ids.add(mapping.show_release_id)
                episode = await db.get(Episode, mapping.episode_id)
                if episode is not None:
                    episode.presence_state = PresenceState.PRESENT
            mapped += 1
            continue

        season_number = parsed.identity.season
        episode_numbers = tuple(dict.fromkeys(parsed.identity.episodes))
        folder_season = _season_from_relative_path(relative_path)
        if season_number is None and folder_season is not None:
            season_number = folder_season
        if not episode_numbers and folder_season is not None:
            episode_numbers = extract_episode_numbers(Path(relative_path).stem)
        if not episode_numbers and relative_path in numbers_without_e:
            episode_numbers = (numbers_without_e[relative_path],)
        if season_number is None or not episode_numbers:
            unresolved += 1
            logger.warning(
                "Skipping episode mapping for %s: no confident season/episode numbers were parsed",
                str(Path(observation.path) / relative_path),
            )
            continue
        season = await _ensure_season(db, show, season_number)

        observed_numbers.setdefault(season_number, set()).update(episode_numbers)
        unresolved_numbers: list[int] = []
        resolved_episodes: list[Episode] = []
        for episode_number in episode_numbers:
            episode = await _ensure_episode_for_mapping(
                db,
                show,
                season,
                episode_number,
                title_hint=parsed.identity.episode_title if len(episode_numbers) == 1 else None,
            )
            if episode is None:
                unresolved_numbers.append(episode_number)
                continue
            resolved_episodes.append(episode)

        release: ShowRelease | None = None
        if (
            pack_release is not None
            and pack_season is not None
            and not container_mismatch
            and season_number == pack_season.season_number
            and (torrent_member_paths is None or relative_path in torrent_member_paths)
        ):
            release = pack_release
        else:
            existing_release_ids = {mapping.show_release_id for mapping in media_file.episode_maps if mapping.show_release_id}
            if len(existing_release_ids) == 1:
                candidate = await db.get(ShowRelease, next(iter(existing_release_ids)))
                if candidate is not None and _release_matches_member_identity(
                    candidate,
                    show_id=show.id,
                    season_id=season.id,
                    season_number=season_number,
                    episode_numbers=episode_numbers,
                ):
                    release = candidate
            if release is None and incoming_release is not None and incoming_identity:
                incoming_season = incoming_identity.get("season")
                incoming_episodes = tuple(incoming_identity.get("episodes") or ())
                if incoming_season == season_number and tuple(episode_numbers) == incoming_episodes:
                    release = incoming_release
            scope = ReleaseScope.MULTI_EPISODE if len(episode_numbers) > 1 else ReleaseScope.EPISODE
            if release is None and not resolved_episodes:
                # No episode to map the file to, so a release for it would stay
                # empty, and every later check would record one more.
                unresolved += 1
                logger.warning(
                    "Skipping unknown episode numbers %s for %s; mapped known numbers %s",
                    unresolved_numbers,
                    str(Path(observation.path) / relative_path),
                    [item for item in episode_numbers if item not in unresolved_numbers],
                )
                continue
            # A compatible existing season pack remains the member's release;
            # never collapse or rewrite that shared container as an episode
            # release merely because a conflicting torrent was observed later.
            if release is None or release.release_scope != ReleaseScope.SEASON_PACK:
                release = await _prepare_show_release(
                    db,
                    show=show,
                    season=season,
                    raw_release_name=(torrent.name if torrent is not None and release is incoming_release else Path(relative_path).stem),
                    scope=scope,
                    parsed=(torrent_parse if torrent is not None and release is incoming_release and torrent_parse is not None else parsed),
                    existing=release,
                )
            if torrent is not None and release is incoming_release:
                link = await db.scalar(
                    select(ShowReleaseTorrent).where(
                        ShowReleaseTorrent.show_release_id == release.id,
                        ShowReleaseTorrent.torrent_id == torrent.id,
                    )
                )
                if link is None:
                    db.add(ShowReleaseTorrent(
                        show_release_id=release.id,
                        torrent_id=torrent.id,
                        association_type=AssociationType.ATTACHED,
                    ))
                else:
                    link.association_type = AssociationType.ATTACHED
        touched_release_ids.add(release.id)
        if torrent is not None and torrent_member_paths and relative_path in torrent_member_paths and not container_mismatch:
            # The file is this torrent's, also when a scan recorded it first or
            # the torrent holds several seasons.
            file_release_ids.add(release.id)

        # A confident current parse is authoritative over older automatic
        # parser mappings for this same physical file. Previous builds only
        # added mappings, so a corrected parse (for example S20E04 on a file
        # historically mapped to E20) left both rows behind and manufactured a
        # duplicate. Manual mappings are handled above and are never removed.
        if not unresolved_numbers:
            desired_episode_ids = {episode.id for episode in resolved_episodes}
            for stale_mapping in list(media_file.episode_maps):
                if stale_mapping.manual_override or stale_mapping.episode_id in desired_episode_ids:
                    continue
                touched_episode_ids.add(stale_mapping.episode_id)
                if stale_mapping.show_release_id:
                    touched_release_ids.add(stale_mapping.show_release_id)
                await db.delete(stale_mapping)
            await db.flush()

        newly_mapped = 0
        for episode in resolved_episodes:
            episode_number = episode.episode_number
            touched_episode_ids.add(episode.id)
            mapping = await db.scalar(
                select(EpisodeMediaMap).where(
                    EpisodeMediaMap.episode_id == episode.id,
                    EpisodeMediaMap.media_file_id == media_file.id,
                )
            )
            if mapping is None:
                mapping = EpisodeMediaMap(
                    episode_id=episode.id,
                    media_file_id=media_file.id,
                    show_release_id=release.id,
                    match_method=MatchMethod.PARSER,
                    confidence=1.0,
                )
                db.add(mapping)
                newly_mapped += 1
                if release is pack_release:
                    pack_new_mappings += 1
                await create_event(
                    db,
                    "episode.present",
                    entity_type="episode",
                    entity_id=episode.id,
                    message=f"S{season_number:02d}E{episode_number:02d} is present.",
                    details={
                        "show_id": str(show.id),
                        "path": str(Path(observation.path) / relative_path),
                        "release_scope": release.release_scope.value,
                    },
                )
            else:
                # A manual correction has higher authority than a later parser
                # pass. Automatic reconciliation may restore presence but must
                # not rewrite its logical episode assignment.
                if not mapping.manual_override:
                    mapping.show_release_id = release.id
                    mapping.match_method = MatchMethod.PARSER
                    mapping.confidence = 1.0
            episode.presence_state = PresenceState.PRESENT

        if unresolved_numbers:
            unresolved += 1
            logger.warning(
                "Skipping unknown episode numbers %s for %s; mapped known numbers %s",
                unresolved_numbers,
                str(Path(observation.path) / relative_path),
                [item for item in episode_numbers if item not in unresolved_numbers],
            )
        if newly_mapped or not unresolved_numbers:
            mapped += 1

    if torrent is not None and file_release_ids:
        await _attach_torrent(db, torrent, file_release_ids, incoming_release)

    for release_id in touched_release_ids:
        release = await db.get(ShowRelease, release_id)
        if release is None:
            continue
        existing = int(
            await db.scalar(
                select(func.count())
                .select_from(EpisodeMediaMap)
                .join(MediaFile, MediaFile.id == EpisodeMediaMap.media_file_id)
                .where(EpisodeMediaMap.show_release_id == release.id, MediaFile.exists.is_(True))
            )
            or 0
        )
        if release.release_state not in {ReleaseState.REPLACED, ReleaseState.REMOVED}:
            release.release_state = ReleaseState.CURRENT if existing else ReleaseState.MISSING

    await db.flush()
    await retire_empty_releases(db, show.id)

    for episode_id in touched_episode_ids:
        episode = await db.get(Episode, episode_id)
        if episode is not None:
            await _refresh_episode_presence(db, episode, disk=disk)

    if pack_release is not None and pack_season is not None and (pack_was_new or pack_new_mappings):
        mapped_episode_count = int(
            await db.scalar(
                select(func.count(func.distinct(EpisodeMediaMap.episode_id))).where(EpisodeMediaMap.show_release_id == pack_release.id)
            )
            or 0
        )
        await create_event(
            db,
            "season_pack.mapped",
            entity_type="show_release",
            entity_id=pack_release.id,
            message=f"Mapped season pack for {show.title} Season {pack_season.season_number}.",
            details={
                "show_id": str(show.id),
                "season_number": pack_season.season_number,
                "episode_count": mapped_episode_count,
                "torrent_id": str(torrent.id) if torrent is not None else None,
            },
        )

    discovery = await db.scalar(
        select(MediaDiscovery).where(MediaDiscovery.media_directory_id == directory.id)
    )
    if discovery is not None and discovery.new_media_state != NewMediaState.APPROVED:
        discovery.new_media_state = NewMediaState.APPROVED
        discovery.selected_tmdb_id = show.tmdb_id
        discovery.approved_media_id = show.id
        discovery.reviewed_at = utcnow()

    if unresolved:
        adopted = await auto_select_episode_ordering(db, show, observed_numbers)
        if adopted is not None:
            await create_event(
                db,
                "show.metadata_refreshed",
                entity_type="show",
                entity_id=show.id,
                message=f"Episode ordering switched to {adopted} to match the files on disk.",
                details={"show_id": str(show.id), "ordering": adopted},
            )
            return await reconcile_show_directory(
                db,
                root,
                observation,
                torrent=torrent,
                show_hint=show,
                incoming_release=incoming_release,
                torrent_member_paths=torrent_member_paths,
                prepared=(parsed_by_path, disk),
            )
    return "review" if unresolved and mapped == 0 else "matched"


async def set_media_file_episode_mappings(
    db: AsyncSession,
    media_file_id: UUID,
    episode_ids: list[UUID],
) -> dict[str, Any]:
    """Replace one file's logical episode mapping without touching the file."""

    media_file = await db.scalar(
        select(MediaFile)
        .options(selectinload(MediaFile.episode_maps), selectinload(MediaFile.media_directory))
        .where(MediaFile.id == media_file_id)
    )
    if media_file is None:
        raise LookupError("media file not found")
    unique_ids = list(dict.fromkeys(episode_ids))
    if not unique_ids:
        raise ValueError("at least one episode is required")
    episodes = (await db.scalars(select(Episode).where(Episode.id.in_(unique_ids)))).all()
    if len(episodes) != len(unique_ids):
        raise ValueError("one or more episodes do not exist")
    show_ids = {episode.show_id for episode in episodes}
    season_numbers = {episode.season_number for episode in episodes}
    if len(show_ids) != 1 or len(season_numbers) != 1:
        raise ValueError("all mapped episodes must belong to the same Show and Season")

    old_episode_ids = {mapping.episode_id for mapping in media_file.episode_maps}
    old_release_ids = {mapping.show_release_id for mapping in media_file.episode_maps if mapping.show_release_id}
    release = await db.get(ShowRelease, next(iter(old_release_ids))) if len(old_release_ids) == 1 else None
    show = await db.get(Show, next(iter(show_ids)))
    season = await db.get(Season, episodes[0].season_id)
    if show is None or season is None:
        raise ValueError("mapped Show/Season no longer exists")

    disk = await _read_disk_state(db, Episode.show_id == show.id, Episode.id.in_(old_episode_ids | set(unique_ids)))
    folder = media_file.media_directory
    if folder is not None:
        disk |= await asyncio.to_thread(
            _look_on_disk, {str(Path(folder.resolved_path) / media_file.relative_path)}
        )
    parsed = parse_release(Path(media_file.relative_path).stem)
    if release is None:
        release = await _prepare_show_release(
            db,
            show=show,
            season=season,
            raw_release_name=Path(media_file.relative_path).stem,
            scope=ReleaseScope.MULTI_EPISODE if len(unique_ids) > 1 else ReleaseScope.EPISODE,
            parsed=parsed,
        )
    elif release.release_scope != ReleaseScope.SEASON_PACK:
        release.release_scope = ReleaseScope.MULTI_EPISODE if len(unique_ids) > 1 else ReleaseScope.EPISODE

    for mapping in list(media_file.episode_maps):
        await db.delete(mapping)
    await db.flush()
    for episode in episodes:
        db.add(EpisodeMediaMap(
            episode_id=episode.id,
            media_file_id=media_file.id,
            show_release_id=release.id,
            match_method=MatchMethod.MANUAL,
            confidence=1.0,
            manual_override=True,
        ))
        episode.presence_state = PresenceState.PRESENT if media_file.exists else PresenceState.MISSING
    media_file.media_role = MediaRole.MULTI_EPISODE_VIDEO if len(unique_ids) > 1 else MediaRole.EPISODE_VIDEO
    await db.flush()

    for episode_id in old_episode_ids | set(unique_ids):
        episode = await db.get(Episode, episode_id)
        if episode is not None:
            await _refresh_episode_presence(db, episode, disk=disk)
    await create_event(
        db,
        "episode.mapping_corrected",
        entity_type="media_file",
        entity_id=media_file.id,
        message="Episode mapping was corrected manually without changing the media file.",
        details={
            "show_id": str(show.id),
            "season_number": season.season_number,
            "episode_ids": [str(item) for item in unique_ids],
            "episode_numbers": sorted(episode.episode_number for episode in episodes),
            "path": str(Path(media_file.media_directory.resolved_path) / media_file.relative_path) if getattr(media_file, "media_directory", None) else media_file.relative_path,
        },
    )
    return {
        "media_file_id": media_file.id,
        "show_release_id": release.id,
        "episode_ids": unique_ids,
        "episode_numbers": sorted(episode.episode_number for episode in episodes),
        "manual_override": True,
    }


async def mark_absent_show_directories(
    db: AsyncSession,
    root: StorageRoot,
    seen_paths: set[str],
    *,
    grace_checks: int | None = None,
    within: str | None = None,
) -> dict[str, int]:
    """Apply root-level Missing grace to Show containers and all mapped episodes.

    ``within`` limits the check to one folder (and what is inside it), for the media folder watcher.
    """

    from app.services.reconciliation import directories_within

    threshold = max(1, grace_checks or root.missing_grace_checks or 3)
    directories = (
        await db.scalars(
            select(MediaDirectory)
            .options(selectinload(MediaDirectory.files).selectinload(MediaFile.episode_maps))
            .where(MediaDirectory.storage_root_id == root.id, *directories_within(within))
        )
    ).unique().all()
    now = utcnow()
    started = missing = restored = 0
    for directory in directories:
        directory.last_exists_check_at = now
        if directory.resolved_path in seen_paths:
            if not directory.exists:
                restored += 1
            directory.exists = True
            directory.last_seen_at = now
            directory.missing_since = None
            directory.missing_check_count = 0
            continue
        if not directory.exists:
            await retire_missing_new_media_discovery(db, directory.id)
            continue
        await retire_missing_new_media_discovery(db, directory.id)
        if directory.missing_since is None:
            directory.missing_since = now
            directory.missing_check_count = 1
            started += 1
            continue
        directory.missing_check_count = (directory.missing_check_count or 0) + 1
        if directory.missing_check_count < threshold:
            continue
        directory.exists = False
        missing += 1
        await retire_missing_new_media_discovery(db, directory.id)
        affected: set[UUID] = set()
        for media_file in directory.files:
            media_file.exists = False
            for mapping in media_file.episode_maps:
                affected.add(mapping.episode_id)
                if mapping.show_release_id:
                    release = await db.get(ShowRelease, mapping.show_release_id)
                    if release is not None:
                        release.release_state = ReleaseState.MISSING
        for episode_id in affected:
            episode = await db.get(Episode, episode_id)
            if episode is not None:
                await _refresh_episode_presence(db, episode)
    return {"started": started, "missing": missing, "restored": restored, "threshold": threshold}


async def show_problem_count(db: AsyncSession, show_id: UUID) -> int:
    episode_ids = select(Episode.id).where(Episode.show_id == show_id)
    media_file_ids = (
        select(EpisodeMediaMap.media_file_id)
        .join(Episode, Episode.id == EpisodeMediaMap.episode_id)
        .where(Episode.show_id == show_id)
    )
    return int(
        await db.scalar(
            select(func.count()).select_from(Problem).where(
                Problem.status == ProblemStatus.OPEN,
                (
                    ((Problem.entity_type == "show") & (Problem.entity_id == show_id))
                    | ((Problem.entity_type == "episode") & Problem.entity_id.in_(episode_ids))
                    | ((Problem.entity_type == "season") & Problem.entity_id.in_(select(Season.id).where(Season.show_id == show_id)))
                    | ((Problem.entity_type == "media_file") & Problem.entity_id.in_(media_file_ids))
                ),
            )
        )
        or 0
    )


async def show_plex_state(db: AsyncSession, show_id: UUID) -> str:
    states = (
        await db.scalars(select(PlexObservation.match_state).where(PlexObservation.show_id == show_id))
    ).all()
    state = overall_show_plex_state(states)
    return state.value if state is not None else "unknown"
