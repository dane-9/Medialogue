"""Delete a download from qBittorrent and its media from disk, from Downloads,
or remove whole titles from the library (Movies and Shows).

A plan comes first and is shown to the user: the folders that will be
deleted, every torrent that goes with them (cross-seeds of the same files
would be left broken, so they are removed too) and the library titles
affected. Executing re-plans from scratch and refuses anything the plan
would block, so nothing changed in between slips through.

What is deleted:
- a movie: the whole folder the movie is in, so files added by hand
  (subtitles, artwork) go too;
- a show: only the torrent's own season or episode content, never the show
  folder with its other seasons;
- a torrent not in the library: its own content.

Never deleted: a configured media folder itself, anything outside one, a
folder in a read-only media folder, or a folder that also holds another
title's media.

Afterwards the library either lists the title in Replace Media as Missing, so
a replacement is found, or forgets it ("forget"): a movie is removed from
Medialogue, a show loses those releases and stops wanting the season, and the
show goes only when nothing of it is left.

Removing a title from Movies or Shows plans from the title instead: every
folder it has (a show's whole show folder) and every torrent of it still in
qBittorrent, an upgrade still downloading included. It may also keep the
files ("keep_files"): nothing is deleted, the title is forgotten, and its
folders are ignored by scans so it does not come straight back.
"""

from __future__ import annotations

import asyncio
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.errors import AppError
from app.integrations.filesystem import folder_writable
from app.models.domain import (AccessMode, EpisodeMediaMap, IgnoredFolder, MediaDirectory, MediaFile, MediaType, Movie,
                               MovieRelease, MovieReleaseTorrent, ReleaseState, Season, Severity, Show, ShowRelease,
                               ShowReleaseTorrent, StorageRoot, Torrent, TorrentClientObservation, UpgradeCandidate)
from app.services.events import create_event
from app.services.ignored_folders import path_inside as _inside
from app.services.ignored_folders import path_key as _key
from app.services.integration_state import get_configured_download_client
from app.services.torrent_tracking import deactivate_client_tracker_health

KEEP_IN_REPLACE_MEDIA = "replace"
FORGET = "forget"
KEEP_FILES = "keep_files"
FROM_DOWNLOADS = "Deleted from Downloads"


@dataclass
class PlannedTorrent:
    observation_id: UUID
    torrent_id: UUID
    client_id: UUID
    client_name: str
    info_hash: str
    name: str
    selected: bool


@dataclass
class PlannedTitle:
    kind: str  # "movie" or "show"
    id: UUID
    title: str
    year: int | None
    season_numbers: list[int] = field(default_factory=list)


@dataclass
class DeletionPlan:
    folders: list[str] = field(default_factory=list)
    torrents: list[PlannedTorrent] = field(default_factory=list)
    titles: list[PlannedTitle] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)
    movie_release_ids: set[UUID] = field(default_factory=set)
    show_release_ids: set[UUID] = field(default_factory=set)


async def plan_deletion(db: AsyncSession, observation_ids: list[UUID]) -> DeletionPlan:
    plan = DeletionPlan()
    selected = (await db.execute(
        select(TorrentClientObservation, Torrent)
        .join(Torrent, Torrent.id == TorrentClientObservation.torrent_id)
        .where(TorrentClientObservation.id.in_(observation_ids), TorrentClientObservation.is_present.is_(True))
    )).all()
    if not selected:
        raise AppError("NOT_FOUND", "No live downloads matched the request.", status_code=404)

    folders: list[str] = []
    for observation, torrent in selected:
        movie_releases = (await db.scalars(
            select(MovieRelease).options(selectinload(MovieRelease.directories), selectinload(MovieRelease.movie))
            .join(MovieReleaseTorrent, MovieReleaseTorrent.movie_release_id == MovieRelease.id)
            .where(MovieReleaseTorrent.torrent_id == torrent.id)
        )).all()
        show_releases = (await db.scalars(
            select(ShowRelease).options(selectinload(ShowRelease.show), selectinload(ShowRelease.season))
            .join(ShowReleaseTorrent, ShowReleaseTorrent.show_release_id == ShowRelease.id)
            .where(ShowReleaseTorrent.torrent_id == torrent.id)
        )).all()
        movie_folders = [directory.resolved_path for release in movie_releases for directory in release.directories
                         if directory.resolved_path]
        if movie_folders:
            folders.extend(movie_folders)
        elif observation.resolved_save_path:
            folders.append(observation.resolved_save_path)
        else:
            plan.blocked.append(f"{torrent.name}: qBittorrent does not report where its files are.")
        for release in movie_releases:
            plan.movie_release_ids.add(release.id)
            if not any(item.kind == "movie" and item.id == release.movie_id for item in plan.titles):
                plan.titles.append(PlannedTitle("movie", release.movie_id, release.movie.title, release.movie.year))
        for release in show_releases:
            plan.show_release_ids.add(release.id)
            title = next((item for item in plan.titles if item.kind == "show" and item.id == release.show_id), None)
            if title is None:
                title = PlannedTitle("show", release.show_id, release.show.title, release.show.year)
                plan.titles.append(title)
            if release.season is not None and release.season.season_number not in title.season_numbers:
                title.season_numbers.append(release.season.season_number)
    return await _complete_plan(db, plan, folders, {observation.id for observation, _ in selected})


async def plan_title_removal(db: AsyncSession, movie_ids: list[UUID], show_ids: list[UUID]) -> DeletionPlan:
    """What removing these movies and shows would delete: all of each title."""

    plan = DeletionPlan()
    folders: list[str] = []
    torrent_ids: set[UUID] = set()
    movies = (await db.scalars(
        select(Movie).options(selectinload(Movie.releases).selectinload(MovieRelease.directories),
                              selectinload(Movie.releases).selectinload(MovieRelease.torrents))
        .where(Movie.id.in_(movie_ids)).order_by(Movie.sort_title)
    )).all() if movie_ids else []
    shows = (await db.scalars(
        select(Show).options(selectinload(Show.releases).selectinload(ShowRelease.directories),
                             selectinload(Show.releases).selectinload(ShowRelease.torrents))
        .where(Show.id.in_(show_ids)).order_by(Show.title)
    )).all() if show_ids else []
    if not movies and not shows:
        raise AppError("NOT_FOUND", "None of these titles are in the library.", status_code=404)
    for movie in movies:
        plan.titles.append(PlannedTitle("movie", movie.id, movie.title, movie.year))
        for release in movie.releases:
            plan.movie_release_ids.add(release.id)
            folders.extend(directory.resolved_path for directory in release.directories if directory.exists)
            torrent_ids.update(torrent.id for torrent in release.torrents)
    for show in shows:
        plan.titles.append(PlannedTitle("show", show.id, show.title, show.year))
        for release in show.releases:
            plan.show_release_ids.add(release.id)
            torrent_ids.update(torrent.id for torrent in release.torrents)
        # The show folder itself goes, every season in it.
        folders.extend(await _show_directory_paths(db, show.id))

    # The titles' torrents still in qBittorrent, an upgrade still downloading
    # among them: their files go too, wherever they are being saved.
    linked = (await db.execute(
        select(TorrentClientObservation, Torrent)
        .join(Torrent, Torrent.id == TorrentClientObservation.torrent_id)
        .where(TorrentClientObservation.torrent_id.in_(torrent_ids), TorrentClientObservation.is_present.is_(True))
    )).all() if torrent_ids else []
    for observation, torrent in linked:
        if not observation.resolved_save_path:
            plan.blocked.append(f"{torrent.name}: qBittorrent does not report where its files are.")
        elif not any(_inside(observation.resolved_save_path, folder) for folder in folders):
            folders.append(observation.resolved_save_path)
    return await _complete_plan(db, plan, folders, {observation.id for observation, _ in linked})


async def _complete_plan(db: AsyncSession, plan: DeletionPlan, folders: list[str], chosen: set[UUID]) -> DeletionPlan:
    """Settle the folders, what blocks deleting them, and every torrent seeding from them."""

    roots = (await db.scalars(select(StorageRoot).where(StorageRoot.active))).all()

    # One folder inside another is deleted once, as the outer folder.
    for folder in sorted(set(folders), key=len):
        if not any(_inside(folder, kept) for kept in plan.folders):
            plan.folders.append(folder)

    for folder in plan.folders:
        root = next((item for item in roots if _inside(folder, item.resolved_root_path)), None)
        if root is None:
            plan.blocked.append(f"{folder} is not inside a configured media folder.")
        elif _key(folder) == _key(root.resolved_root_path):
            plan.blocked.append(f"{folder} is the {root.name} media folder itself.")
        elif root.access_mode != AccessMode.READ_WRITE:
            plan.blocked.append(f"{folder} is in {root.name}, which Medialogue may only read.")
        elif not await asyncio.to_thread(folder_writable, root.resolved_root_path):
            plan.blocked.append(f"{root.name} is mounted read-only, so nothing in it can be deleted.")

    # Another title's media in the same folder would be deleted with it.
    others = (await db.scalars(
        select(MediaDirectory).options(selectinload(MediaDirectory.movie_release).selectinload(MovieRelease.movie),
                                       selectinload(MediaDirectory.show_release).selectinload(ShowRelease.show))
        .where(MediaDirectory.exists.is_(True))
        .where(or_(MediaDirectory.movie_release_id.is_not(None), MediaDirectory.show_release_id.is_not(None)))
    )).all()
    for folder in plan.folders:
        for directory in others:
            if not (_inside(directory.resolved_path, folder) or _inside(folder, directory.resolved_path)):
                continue
            if directory.movie_release_id and directory.movie_release_id not in plan.movie_release_ids:
                # The folder may hold the other movie's whole directory, or sit
                # inside it and hold some of its files.
                if _inside(directory.resolved_path, folder) or await _holds_files_of(db, directory, folder):
                    plan.blocked.append(f"{folder} also holds {directory.movie_release.movie.title}.")
            elif directory.show_release_id and directory.show_release_id not in plan.show_release_ids:
                if await _holds_files_of(db, directory, folder):
                    plan.blocked.append(f"{folder} also holds other files of {directory.show_release.show.title}.")

    # Every torrent seeding from the deleted files goes with them.
    seen: set[UUID] = set()
    present = (await db.execute(
        select(TorrentClientObservation, Torrent)
        .join(Torrent, Torrent.id == TorrentClientObservation.torrent_id)
        .where(TorrentClientObservation.is_present.is_(True))
    )).all()
    for observation, torrent in present:
        inside = observation.id in chosen or (
            observation.resolved_save_path and any(_inside(observation.resolved_save_path, folder) for folder in plan.folders))
        if not inside or observation.id in seen:
            continue
        seen.add(observation.id)
        client = await get_configured_download_client(db, observation.download_client_id)
        plan.torrents.append(PlannedTorrent(observation.id, torrent.id, observation.download_client_id,
                                            client.name if client else "Unknown client", torrent.info_hash, torrent.name,
                                            observation.id in chosen))
    plan.blocked = list(dict.fromkeys(plan.blocked))
    return plan


async def _holds_files_of(db: AsyncSession, directory: MediaDirectory, folder: str) -> bool:
    files = (await db.scalars(
        select(MediaFile).where(MediaFile.media_directory_id == directory.id, MediaFile.exists.is_(True))
    )).all()
    return any(_inside(_file_path(directory, item), folder) for item in files)


def _file_path(directory: MediaDirectory, media_file: MediaFile) -> str:
    return str(Path(directory.resolved_path) / media_file.relative_path)


def _delete_path(path: str) -> None:
    target = Path(path)
    if target.is_dir():
        shutil.rmtree(target)
    elif target.exists():
        target.unlink()


async def execute_deletion(db: AsyncSession, observation_ids: list[UUID], *, library: str, client_factory) -> DeletionPlan:
    if library not in {KEEP_IN_REPLACE_MEDIA, FORGET}:
        raise AppError("VALIDATION_ERROR", "Choose whether to keep the title in Replace Media or remove it from Medialogue.", status_code=422)
    plan = await plan_deletion(db, observation_ids)
    return await _carry_out(db, plan, library=library, client_factory=client_factory, reason=FROM_DOWNLOADS)


async def execute_title_removal(db: AsyncSession, movie_ids: list[UUID], show_ids: list[UUID], *, mode: str,
                                client_factory) -> DeletionPlan:
    """Remove whole titles from Movies or Shows; see the module docstring."""

    if mode not in {KEEP_IN_REPLACE_MEDIA, FORGET, KEEP_FILES}:
        raise AppError("VALIDATION_ERROR", "Choose what happens to the files and the titles.", status_code=422)
    plan = await plan_title_removal(db, movie_ids, show_ids)
    if mode != KEEP_FILES:
        return await _carry_out(db, plan, library=mode, client_factory=client_factory, reason="Removed with its files")

    # Nothing on disk or in qBittorrent is touched; only the library lets go.
    await _ignore_folders(db, plan)
    await _forget(db, plan, reason="Removed, files kept")
    names = [item.title for item in plan.titles]
    await create_event(
        db, "media.removed", entity_type=plan.titles[0].kind, entity_id=plan.titles[0].id, severity=Severity.WARNING,
        message=f"Removed {_count(len(names), 'title')} from Medialogue and kept the files. "
                f"Scans now skip {_count(len(plan.folders), 'folder')}.",
        details={"titles": names, "ignored_folders": plan.folders, "mode": mode},
    )
    await db.commit()
    return plan


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


async def _ignore_folders(db: AsyncSession, plan: DeletionPlan) -> None:
    """Have scans pass over the kept folders, so the titles do not come straight back."""

    roots = (await db.scalars(select(StorageRoot))).all()
    known = {_key(path) for path in (await db.scalars(select(IgnoredFolder.resolved_path))).all()}
    for folder in plan.folders:
        root = next((item for item in roots if _inside(folder, item.resolved_root_path)), None)
        # A media folder itself is never ignored: that would hide everything in it.
        if _key(folder) in known or (root is not None and _key(folder) == _key(root.resolved_root_path)):
            continue
        owner = plan.titles[0]
        for title in plan.titles:
            if await _title_owns(db, title, folder):
                owner = title
                break
        media_type = root.media_type if root is not None else (MediaType.SHOWS if owner.kind == "show" else MediaType.MOVIES)
        db.add(IgnoredFolder(resolved_path=folder, media_type=media_type, title=owner.title, year=owner.year))
        known.add(_key(folder))
    await db.flush()


async def _show_directory_paths(db: AsyncSession, show_id: UUID) -> list[str]:
    """The folders holding a show's media.

    A show folder is one directory for every season, linked to a release only
    for a season pack; episodes link it through their files.
    """

    packs = select(MediaDirectory.resolved_path).join(
        ShowRelease, ShowRelease.id == MediaDirectory.show_release_id
    ).where(ShowRelease.show_id == show_id, MediaDirectory.exists.is_(True))
    episodes = (
        select(MediaDirectory.resolved_path)
        .join(MediaFile, MediaFile.media_directory_id == MediaDirectory.id)
        .join(EpisodeMediaMap, EpisodeMediaMap.media_file_id == MediaFile.id)
        .join(ShowRelease, ShowRelease.id == EpisodeMediaMap.show_release_id)
        .where(ShowRelease.show_id == show_id, MediaDirectory.exists.is_(True))
    )
    paths = [*(await db.scalars(packs)).all(), *(await db.scalars(episodes)).all()]
    return list(dict.fromkeys(paths))


async def _title_owns(db: AsyncSession, title: PlannedTitle, folder: str) -> bool:
    if title.kind == "movie":
        paths = (await db.scalars(
            select(MediaDirectory.resolved_path).join(MovieRelease, MovieRelease.id == MediaDirectory.movie_release_id)
            .where(MovieRelease.movie_id == title.id)
        )).all()
    else:
        paths = await _show_directory_paths(db, title.id)
    return any(_inside(path, folder) or _inside(folder, path) for path in paths)


async def _carry_out(db: AsyncSession, plan: DeletionPlan, *, library: str, client_factory, reason: str,
                     keep_seasons: bool = False) -> DeletionPlan:
    if plan.blocked:
        raise AppError("DELETE_BLOCKED", " ".join(plan.blocked), status_code=409)

    # qBittorrent first: a torrent left behind on deleted files would only
    # report errors. Files stay until every client has let go of them.
    by_client: dict[UUID, list[PlannedTorrent]] = {}
    for item in plan.torrents:
        by_client.setdefault(item.client_id, []).append(item)
    for client_id, items in by_client.items():
        # A caller's pending change is saved with the result, not before: written
        # now, it would hold the write lock while qBittorrent answers.
        with db.no_autoflush:
            client = await get_configured_download_client(db, client_id)
        if client is None or not client.enabled:
            raise AppError("DOWNLOAD_CLIENT_NOT_FOUND", "A qBittorrent client holding these files is unavailable or disabled.", status_code=409)
        adapter = client_factory(client.url, client.username or "", client.password or "")
        try:
            for item in items:
                await adapter.remove_torrent(item.info_hash, delete_files=False)
        except Exception as exc:
            raise AppError("UPSTREAM_ERROR", f"{client.name} could not remove the torrents, so no files were deleted: {exc}", status_code=502) from exc
        finally:
            await adapter.close()

    now = datetime.now(timezone.utc)
    for item in plan.torrents:
        observation = await db.get(TorrentClientObservation, item.observation_id)
        if observation is not None:
            observation.is_present = False
            observation.removed_at = now
        torrent = await db.get(Torrent, item.torrent_id)
        if torrent is not None:
            # Removed on purpose: never put back by the re-add task.
            torrent.readd_state = "removed"
            torrent.auto_readded_at = torrent.auto_readded_at or now
        await deactivate_client_tracker_health(db, item.torrent_id, item.client_id)
    await db.commit()

    # The torrents are already gone, so a folder that cannot be deleted must
    # not stop the rest: the library is still brought in line and the failure
    # reported, otherwise the deletion could never be finished or retried.
    failures: list[str] = []
    for folder in plan.folders:
        try:
            # Off the event loop: a large folder on a network drive takes a
            # while, and the whole app would stop answering until it is gone.
            await asyncio.to_thread(_delete_path, folder)
        except OSError as exc:
            failures.append(f"{folder}: {exc.strerror or exc}")

    if library == FORGET and not failures:
        await _forget(db, plan, reason=reason, keep_seasons=keep_seasons)
    else:
        # A folder that could not be deleted may be partly there; keeping the
        # titles lets the next scan settle what is left.
        await _mark_missing(db, plan)
    deleted_count = len(plan.folders) - len(failures)
    await create_event(
        db, "media.deleted", entity_type="torrent", entity_id=plan.torrents[0].torrent_id if plan.torrents else None,
        severity=Severity.ERROR if failures else Severity.WARNING,
        message=f"Deleted {_count(deleted_count, 'folder')} and removed {_count(len(plan.torrents), 'torrent')} "
                + ("from Downloads." if reason == FROM_DOWNLOADS
                   else f"with {_count(len(plan.titles), 'title')} removed from the library.")
                + (f" {len(failures)} folder{'s' if len(failures) != 1 else ''} could not be deleted." if failures else ""),
        details={"folders": plan.folders, "torrents": [item.info_hash for item in plan.torrents], "library": library,
                 "titles": [item.title for item in plan.titles], "failed_folders": failures},
    )
    await db.commit()
    if failures:
        raise AppError(
            "DELETE_INCOMPLETE",
            "The torrents were removed, but some files could not be deleted: " + "; ".join(failures)
            + (" The titles were kept and listed as Missing." if library == FORGET else ""),
            status_code=500,
        )
    return plan


async def _deleted_media(db: AsyncSession, plan: DeletionPlan) -> tuple[list[MediaDirectory], list[MediaFile]]:
    """Directories deleted whole, and files deleted from directories that remain.

    A show is one directory (the show folder) with files under season folders,
    so deleting a season leaves the directory but takes some of its files.
    """

    rows = (await db.scalars(select(MediaDirectory).options(selectinload(MediaDirectory.files)))).all()
    whole: list[MediaDirectory] = []
    files: list[MediaFile] = []
    for row in rows:
        if any(_inside(row.resolved_path, folder) for folder in plan.folders):
            whole.append(row)
        elif any(_inside(folder, row.resolved_path) for folder in plan.folders):
            files.extend(
                item for item in row.files
                if any(_inside(_file_path(row, item), folder) for folder in plan.folders)
            )
    return whole, files


async def _episode_ids(db: AsyncSession, media_files: list[MediaFile]) -> set[UUID]:
    if not media_files:
        return set()
    maps = (await db.scalars(
        select(EpisodeMediaMap).where(EpisodeMediaMap.media_file_id.in_([item.id for item in media_files]))
    )).all()
    return {item.episode_id for item in maps}


async def _refresh_episodes(db: AsyncSession, episode_ids: set[UUID]) -> None:
    from app.models.domain import Episode
    from app.services.shows import refresh_episode_presence

    for episode_id in episode_ids:
        episode = await db.get(Episode, episode_id)
        if episode is not None:
            await refresh_episode_presence(db, episode, emit_event=False)


async def _mark_missing(db: AsyncSession, plan: DeletionPlan) -> None:
    """Keep the titles; their files are gone, so Replace Media lists them as Missing."""

    whole, partial = await _deleted_media(db, plan)
    gone_files = [media_file for directory in whole for media_file in directory.files] + partial
    episode_ids = await _episode_ids(db, gone_files)
    for directory in whole:
        directory.exists = False
    for media_file in gone_files:
        media_file.exists = False
    for release_id in plan.movie_release_ids:
        release = await db.get(MovieRelease, release_id)
        if release is not None and release.release_state in {ReleaseState.CURRENT, ReleaseState.DUPLICATE}:
            release.release_state = ReleaseState.MISSING
    for release_id in plan.show_release_ids:
        release = await db.get(ShowRelease, release_id)
        if release is not None and release.release_state in {ReleaseState.CURRENT, ReleaseState.DUPLICATE}:
            release.release_state = ReleaseState.MISSING
    await db.flush()
    await _refresh_episodes(db, episode_ids)


async def _record_history(db: AsyncSession, plan: DeletionPlan, title: PlannedTitle, *, whole_show: bool, reason: str) -> None:
    """Keep a note of the title before its rows go, for the library's History."""

    from app.models.domain import LibraryHistoryEntry, MediaType, QualityDefinition

    if title.kind == "movie":
        owner = await db.get(Movie, title.id)
        releases = (await db.scalars(select(MovieRelease).options(selectinload(MovieRelease.torrents)).where(
            MovieRelease.id.in_(plan.movie_release_ids), MovieRelease.movie_id == title.id))).all()
    else:
        owner = await db.get(Show, title.id)
        releases = (await db.scalars(select(ShowRelease).options(selectinload(ShowRelease.torrents)).where(
            ShowRelease.id.in_(plan.show_release_ids), ShowRelease.show_id == title.id))).all()
    release = releases[0] if releases else None
    quality = await db.get(QualityDefinition, release.quality_definition_id) if release and release.quality_definition_id else None
    sizes = [torrent.total_size for item in releases for torrent in item.torrents if torrent.total_size]
    db.add(LibraryHistoryEntry(
        media_type=MediaType.MOVIES if title.kind == "movie" else MediaType.SHOWS,
        title=title.title, year=title.year,
        tmdb_id=getattr(owner, "tmdb_id", None), poster_ref=getattr(owner, "poster_ref", None),
        season_numbers=[] if whole_show else sorted(title.season_numbers),
        release_name=release.raw_release_name if release else None,
        quality=quality.name if quality else None,
        size=max(sizes) if sizes else None,
        reason=reason,
    ))


async def _forget(db: AsyncSession, plan: DeletionPlan, *, reason: str, keep_seasons: bool = False) -> None:
    """Remove the titles from Medialogue, as far as this deletion reaches.

    ``keep_seasons``: the releases go but their seasons stay wanted, as when
    one of two copies of a season is deleted.
    """

    for title in plan.titles:
        if title.kind == "show":
            # The show goes too when these are its last releases.
            others = await db.scalar(select(ShowRelease.id).where(
                ShowRelease.show_id == title.id, ShowRelease.id.not_in(plan.show_release_ids)).limit(1))
            # History lists shows that left the library, not single seasons.
            if others is None:
                await _record_history(db, plan, title, whole_show=True, reason=reason)
        else:
            # A movie kept through another edition has not left the library.
            others = await db.scalar(select(MovieRelease.id).where(
                MovieRelease.movie_id == title.id, MovieRelease.id.not_in(plan.movie_release_ids),
                MovieRelease.release_state.in_([ReleaseState.CURRENT, ReleaseState.MISSING])).limit(1))
            if others is None:
                await _record_history(db, plan, title, whole_show=False, reason=reason)
    whole, partial = await _deleted_media(db, plan)
    episode_ids = await _episode_ids(db, partial)
    for directory in whole:
        await db.delete(directory)
    for media_file in partial:
        await db.delete(media_file)
    await db.flush()
    for title in plan.titles:
        if title.kind == "movie":
            # Another edition kept elsewhere keeps the movie; only these releases go.
            others = (await db.scalars(select(MovieRelease.id).where(
                MovieRelease.movie_id == title.id, MovieRelease.id.not_in(plan.movie_release_ids),
                MovieRelease.release_state.in_([ReleaseState.CURRENT, ReleaseState.MISSING])))).all()
            if others:
                await db.execute(delete(MovieRelease).where(MovieRelease.id.in_(plan.movie_release_ids), MovieRelease.movie_id == title.id))
            else:
                movie = await db.get(Movie, title.id)
                if movie is not None:
                    await db.delete(movie)
        else:
            releases = (await db.scalars(select(ShowRelease).where(ShowRelease.id.in_(plan.show_release_ids), ShowRelease.show_id == title.id))).all()
            season_ids = {release.season_id for release in releases if release.season_id}
            for release in releases:
                await db.delete(release)
            await db.flush()
            for season_id in season_ids:
                season = await db.get(Season, season_id)
                if season is not None and not keep_seasons:
                    # Seasons come from TMDB and would return; not wanting it
                    # is what keeps it gone.
                    season.monitored = False
                    await db.execute(delete(UpgradeCandidate).where(UpgradeCandidate.season_id == season_id))
            left = await db.scalar(select(ShowRelease.id).where(ShowRelease.show_id == title.id).limit(1))
            if left is None:
                show = await db.get(Show, title.id)
                if show is not None:
                    await db.delete(show)
    await db.flush()
    await _refresh_episodes(db, episode_ids)
