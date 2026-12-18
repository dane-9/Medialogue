from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Callable
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.errors import AppError
from app.integrations.filesystem import FilesystemObserver
from app.models.domain import (
    MediaType,
    IdentityState,
    JobStatus,
    MediaDirectory,
    Movie,
    MovieRelease,
    Problem,
    ProblemStatus,
    ReleaseState,
    Show,
    StorageRoot,
    utcnow,
)
from app.core.problem_types import MOVIE_MATCH_REASONS, SHOW_MATCH_REASONS
from app.services.events import create_event, queue_live_event
from app.services.libraries import directory_library_id
from app.services.jobs import JobFailure, checkpoint_job, create_job, run_job
from app.parser import EDITION_OPTIONS
from app.services.reconciliation import reconcile_movie_directory, refresh_movie_duplicate_problem
from app.services.shows import reconcile_show_directory
from app.services.movie_identity import apply_movie_identity
from app.services.tmdb import get_tmdb_configuration, sync_show_metadata

CONFIRMATION_TTL_SECONDS = 10 * 60


def available_actions(problem: Problem) -> list[str]:
    """What can be done about this Problem, most useful first.

    Dismiss and recheck end every list, so the only question worth asking is
    whether this particular condition has a step in front of them. Reasons that
    do not are not enumerated: they take the same ending as everything else.
    """
    if problem.status == ProblemStatus.DISMISSED:
        return ["restore"]
    if problem.status != ProblemStatus.OPEN:
        return []

    closing = ["dismiss", "recheck"]
    reason = problem.reason
    if problem.entity_type == "download_client" and reason == "TORRENT_PATH_NOT_FOUND":
        return ["remove_torrents", *closing]
    if problem.entity_type == "movie" and reason == "DUPLICATE_PHYSICAL_RELEASE":
        return ["keep_duplicate_copy", *closing]
    if problem.entity_type == "season" and reason == "DUPLICATE_EPISODE_RELEASE":
        return ["keep_duplicate_copy", *closing]
    if problem.entity_type == "movie" and reason == "AMBIGUOUS_REPLACEMENT_TARGET":
        return ["choose_replacement_target", *closing]
    if problem.entity_type in {"media_directory", "movie"} and reason in MOVIE_MATCH_REASONS:
        return ["confirm_movie_match", *closing]
    if problem.entity_type in {"media_directory", "show"} and reason in SHOW_MATCH_REASONS:
        return ["confirm_show_match", *closing]
    return closing


async def resolve_explicit_problem_action(
    db: AsyncSession,
    problem: Problem,
    action: str,
    payload: dict[str, Any],
    *,
    tmdb_client_factory: Callable[..., Any] | None = None,
    qbittorrent_client_factory: Callable[..., Any] | None = None,
) -> Problem:
    if action == "restore":
        if problem.status != ProblemStatus.DISMISSED:
            raise AppError("PROBLEM_ACTION_NOT_ALLOWED", "Only a suppressed problem can be restored.", status_code=409)
        problem.status = ProblemStatus.OPEN
        problem.resolution = {"action": "restored", "restored_at": utcnow().isoformat()}
        problem.resolved_at = None
        await create_event(
            db,
            "problem.restored",
            entity_type=problem.entity_type,
            entity_id=problem.entity_id,
            message="A suppressed Problem was restored to the active queue.",
            details={"problem_id": str(problem.id), "reason": problem.reason},
        )
        queue_live_event(
            db,
            "problem.updated",
            entity_type=problem.entity_type,
            entity_id=problem.entity_id,
            data={"problem_id": str(problem.id), "reason": problem.reason},
        )
        return problem

    if problem.status != ProblemStatus.OPEN:
        raise AppError("PROBLEM_ALREADY_RESOLVED", "Problem is no longer open.", status_code=409)

    if action == "dismiss":
        problem.status = ProblemStatus.DISMISSED
        problem.resolution = {"action": action, "suppressed": True, "suppressed_at": utcnow().isoformat()}
        problem.resolved_at = utcnow()
        await _resolution_event(db, problem, "Problem dismissed after manual review.")
        return problem

    if action == "recheck":
        problem.resolution = {"action": "recheck_requested", "requested_at": utcnow().isoformat()}
        queue_live_event(
            db,
            "problem.updated",
            entity_type=problem.entity_type,
            entity_id=problem.entity_id,
            data={"problem_id": str(problem.id), "reason": problem.reason},
        )
        await create_event(
            db,
            "problem.recheck_requested",
            entity_type=problem.entity_type,
            entity_id=problem.entity_id,
            message="A manual evidence recheck was requested.",
            details={"problem_id": str(problem.id), "reason": problem.reason},
        )
        return problem

    if action == "choose_replacement_target":
        release_id = await _choose_replacement_target(db, problem, payload)
        # Reconciliation resolves the Problem when the attachment succeeds;
        # record what the administrator chose on it.
        problem.status = ProblemStatus.RESOLVED
        problem.resolution = {"action": action, "release_id": release_id}
        problem.resolved_at = problem.resolved_at or utcnow()
        await _resolution_event(db, problem, "Replacement target chosen manually.")
        return problem

    if action == "confirm_movie_match":
        await _confirm_movie_match(db, problem, payload, tmdb_client_factory=tmdb_client_factory)
        problem.status = ProblemStatus.RESOLVED
        problem.resolution = {"action": action, "tmdb_id": int(payload["tmdb_id"])}
        problem.resolved_at = utcnow()
        await _resolution_event(db, problem, "Movie identity manually confirmed.")
        return problem

    if action == "confirm_show_match":
        followup_job_id = await _confirm_show_match(
            db,
            problem,
            payload,
            tmdb_client_factory=tmdb_client_factory,
        )
        problem.status = ProblemStatus.RESOLVED
        problem.resolution = {
            "action": action,
            "tmdb_id": int(payload["tmdb_id"]),
        }
        if followup_job_id is not None:
            problem.resolution["followup_job_id"] = str(followup_job_id)
        problem.resolved_at = utcnow()
        await _resolution_event(db, problem, "Show identity manually confirmed.")
        return problem

    if action == "keep_duplicate_copy":
        if problem.entity_type == "season":
            await _keep_season_copy(db, problem, payload, qbittorrent_client_factory=qbittorrent_client_factory)
        else:
            await _keep_duplicate_copy(db, problem, payload, qbittorrent_client_factory=qbittorrent_client_factory)
        return problem

    if action == "remove_torrents":
        await _remove_missing_torrents(db, problem, payload, qbittorrent_client_factory=qbittorrent_client_factory)
        return problem

    raise AppError("PROBLEM_ACTION_NOT_ALLOWED", f"Unsupported resolution action: {action}", status_code=422)


async def _keep_duplicate_copy(
    db: AsyncSession,
    problem: Problem,
    payload: dict[str, Any],
    *,
    qbittorrent_client_factory: Callable[..., Any] | None,
) -> None:
    """Keep one copy of a movie edition and delete the others of that edition.

    The copies go the way a deletion from Downloads does: their torrents leave
    qBittorrent first, then their folders are deleted, and their releases are
    forgotten. Anything the deletion would block (a read-only media folder, a
    folder holding other media) stops it before anything is touched.
    """

    from app.integrations.qbittorrent import QBittorrentClient
    from app.models.domain import MovieReleaseTorrent, Torrent, TorrentClientObservation
    from app.services.download_deletion import FORGET, DeletionPlan, PlannedTitle, _carry_out, _complete_plan
    from app.services.movie_editions import same_edition

    if problem.reason != "DUPLICATE_PHYSICAL_RELEASE" or problem.entity_type != "movie" or problem.entity_id is None:
        raise AppError("PROBLEM_ACTION_NOT_ALLOWED", "Only duplicate movie copies can be chosen between.", status_code=409)
    listed = {str(item) for item in (problem.details or {}).get("release_ids") or []}
    keep_id = str(payload.get("release_id") or "")
    if keep_id not in listed:
        raise AppError("RELEASE_NOT_A_CANDIDATE", "Choose one of the copies listed on this Problem.", status_code=422)
    movie = await db.get(Movie, problem.entity_id)
    if movie is None:
        raise AppError("NOT_FOUND", "The movie is no longer in the library.", status_code=404)
    releases = (await db.scalars(
        select(MovieRelease).options(selectinload(MovieRelease.directories))
        .where(MovieRelease.movie_id == movie.id, MovieRelease.id.in_([UUID(value) for value in listed]))
    )).all()
    keep = next((release for release in releases if str(release.id) == keep_id), None)
    if keep is None:
        raise AppError("RELEASE_NOT_A_CANDIDATE", "That copy is no longer part of this movie.", status_code=409)
    drop = [
        release for release in releases
        if release.id != keep.id
        and release.release_state in {ReleaseState.CURRENT, ReleaseState.DUPLICATE}
        and same_edition(release.effective_edition, keep.effective_edition)
    ]
    if not drop:
        raise AppError("NOTHING_TO_REMOVE", "No other copy of this edition is left. Recheck the Problem.", status_code=409)
    plan = DeletionPlan(titles=[PlannedTitle("movie", movie.id, movie.title, movie.year)])
    plan.movie_release_ids = {release.id for release in drop}
    folders = [directory.resolved_path for release in drop for directory in release.directories if directory.exists]
    chosen = set((await db.scalars(
        select(TorrentClientObservation.id)
        .join(MovieReleaseTorrent, MovieReleaseTorrent.torrent_id == TorrentClientObservation.torrent_id)
        .where(MovieReleaseTorrent.movie_release_id.in_(plan.movie_release_ids), TorrentClientObservation.is_present.is_(True))
    )).all())
    plan = await _complete_plan(db, plan, folders, chosen)
    if plan.blocked:
        raise AppError("DELETE_BLOCKED", " ".join(plan.blocked), status_code=409)
    # The kept copy is the movie's file now, so forgetting the others leaves
    # the movie in place rather than removing it with them.
    # _carry_out saves this once qBittorrent has let the torrents go.
    keep.release_state = ReleaseState.CURRENT
    await _carry_out(db, plan, library=FORGET, client_factory=qbittorrent_client_factory or QBittorrentClient,
                     reason="Duplicate copy removed")
    await refresh_movie_duplicate_problem(db, movie.id)
    await db.refresh(problem)
    await _resolution_event(db, problem, f"Kept {keep.raw_release_name}; removed {len(drop)} other cop{'ies' if len(drop) != 1 else 'y'}.")


async def _keep_season_copy(
    db: AsyncSession,
    problem: Problem,
    payload: dict[str, Any],
    *,
    qbittorrent_client_factory: Callable[..., Any] | None,
) -> None:
    """Keep one copy of a season's duplicated episodes and delete the others.

    A copy is a release, usually a season pack, and the whole of it goes: its
    torrents leave qBittorrent first, then its folder (or its files, when they
    share a folder with other media) is deleted, and the release is forgotten.
    It is refused before anything is touched if that would leave an episode
    with no file, or if the deletion would reach other media.
    """

    from sqlalchemy import or_

    from app.integrations.qbittorrent import QBittorrentClient
    from app.models.domain import (
        Episode,
        EpisodeMediaMap,
        MediaFile,
        Season,
        Show,
        ShowRelease,
        ShowReleaseTorrent,
        StorageRoot,
        TorrentClientObservation,
    )
    from app.parser import parse_season_folder
    from app.services.download_deletion import FORGET, DeletionPlan, PlannedTitle, _carry_out, _complete_plan, _inside
    from app.services.shows import recheck_season_duplicate_problem

    if problem.reason != "DUPLICATE_EPISODE_RELEASE" or problem.entity_id is None:
        raise AppError("PROBLEM_ACTION_NOT_ALLOWED", "Only duplicate episode copies can be chosen between.", status_code=409)
    copies = {str(item.get("key")): item for item in (problem.details or {}).get("copies") or []}
    keep_key = str(payload.get("copy_key") or "")
    if keep_key not in copies:
        raise AppError("RELEASE_NOT_A_CANDIDATE", "Choose one of the copies listed on this Problem.", status_code=422)
    season = await db.get(Season, problem.entity_id)
    show = await db.get(Show, season.show_id) if season is not None else None
    if season is None or show is None:
        raise AppError("NOT_FOUND", "The season is no longer in the library.", status_code=404)
    drop = [item for key, item in copies.items() if key != keep_key]
    if not drop:
        raise AppError("NOTHING_TO_REMOVE", "No other copy is left. Recheck the Problem.", status_code=409)
    drop_release_ids = {UUID(str(item["show_release_id"])) for item in drop if item.get("show_release_id")}
    drop_file_ids = {UUID(str(value)) for item in drop if not item.get("show_release_id") for value in item.get("media_file_ids") or []}

    conditions = []
    if drop_release_ids:
        conditions.append(EpisodeMediaMap.show_release_id.in_(drop_release_ids))
    if drop_file_ids:
        conditions.append(MediaFile.id.in_(drop_file_ids))
    rows = (await db.execute(
        select(MediaFile, MediaDirectory, EpisodeMediaMap)
        .join(EpisodeMediaMap, EpisodeMediaMap.media_file_id == MediaFile.id)
        .join(MediaDirectory, MediaDirectory.id == MediaFile.media_directory_id)
        .where(MediaFile.exists.is_(True), or_(*conditions))
    )).all()
    files: dict[UUID, tuple[MediaFile, MediaDirectory]] = {}
    episode_ids: set[UUID] = set()
    for media_file, directory, _mapping in rows:
        files[media_file.id] = (media_file, directory)
    if not files:
        raise AppError("NOTHING_TO_REMOVE", "The other copies have no files left. Recheck the Problem.", status_code=409)
    for mapping in (await db.scalars(select(EpisodeMediaMap).where(EpisodeMediaMap.media_file_id.in_(files)))).all():
        episode_ids.add(mapping.episode_id)
        if mapping.show_release_id is not None and mapping.show_release_id not in drop_release_ids:
            raise AppError("DELETE_BLOCKED", f"{files[mapping.media_file_id][0].filename} also belongs to another release, so it cannot be deleted.", status_code=409)

    # Every episode the deleted copies hold must keep a file of its own.
    lost: list[str] = []
    for episode in (await db.scalars(select(Episode).where(Episode.id.in_(episode_ids)).order_by(Episode.season_number, Episode.episode_number))).all():
        kept = await db.scalar(
            select(MediaFile.id)
            .join(EpisodeMediaMap, EpisodeMediaMap.media_file_id == MediaFile.id)
            .where(EpisodeMediaMap.episode_id == episode.id, MediaFile.exists.is_(True), MediaFile.id.not_in(files))
            .limit(1)
        )
        if kept is None:
            lost.append(f"S{episode.season_number:02d}E{episode.episode_number:02d}")
    if lost:
        raise AppError(
            "DUPLICATE_KEEP_LOSES_EPISODES",
            f"The other copy also has {', '.join(lost)}, which the copy you chose does not, so deleting it would leave "
            f"{'those episodes' if len(lost) != 1 else 'that episode'} with no file. Keep the other copy, or delete files yourself and recheck.",
            status_code=409,
        )

    # A copy whose files sit in a folder of their own goes as that folder,
    # sidecars and all. Files that share a folder with other media go alone.
    by_folder: dict[str, list[UUID]] = {}
    for media_file_id, (media_file, directory) in files.items():
        by_folder.setdefault(str(Path(directory.resolved_path, media_file.relative_path).parent), []).append(media_file_id)
    roots = (await db.scalars(select(StorageRoot))).all()
    targets: list[str] = []
    for folder, ids in by_folder.items():
        own_folder = (
            parse_season_folder(Path(folder).name) is None
            and not any(Path(folder) == Path(directory.resolved_path) for _file, directory in files.values())
            and not any(_inside(root.resolved_root_path, folder) for root in roots)
        )
        if own_folder:
            neighbours = (await db.execute(
                select(MediaFile, MediaDirectory)
                .join(MediaDirectory, MediaDirectory.id == MediaFile.media_directory_id)
                .where(
                    MediaFile.exists.is_(True),
                    MediaFile.id.not_in(files),
                    or_(MediaFile.media_directory_id.in_({directory.id for _file, directory in files.values()}),
                        MediaDirectory.resolved_path.startswith(folder)),
                )
            )).all()
            own_folder = not any(_inside(str(Path(item_dir.resolved_path, item.relative_path)), folder) for item, item_dir in neighbours)
        if own_folder:
            targets.append(folder)
        else:
            targets.extend(str(Path(files[media_file_id][1].resolved_path, files[media_file_id][0].relative_path)) for media_file_id in ids)

    chosen: set[UUID] = set()
    if drop_release_ids:
        linked = (await db.execute(
            select(TorrentClientObservation.id, ShowReleaseTorrent.torrent_id)
            .join(ShowReleaseTorrent, ShowReleaseTorrent.torrent_id == TorrentClientObservation.torrent_id)
            .where(ShowReleaseTorrent.show_release_id.in_(drop_release_ids), TorrentClientObservation.is_present.is_(True))
        )).all()
        chosen = {observation_id for observation_id, _torrent_id in linked}
        shared = await db.scalar(
            select(ShowRelease.raw_release_name)
            .join(ShowReleaseTorrent, ShowReleaseTorrent.show_release_id == ShowRelease.id)
            .where(
                ShowReleaseTorrent.torrent_id.in_({torrent_id for _observation_id, torrent_id in linked}),
                ShowRelease.id.not_in(drop_release_ids),
                ShowRelease.release_state == ReleaseState.CURRENT,
            )
            .limit(1)
        )
        if shared is not None:
            raise AppError("DELETE_BLOCKED", f"A torrent of the other copy also seeds {shared}, so it cannot be removed.", status_code=409)

    plan = DeletionPlan(titles=[PlannedTitle("show", show.id, show.title, show.year, [season.season_number])])
    plan.show_release_ids = drop_release_ids
    plan = await _complete_plan(db, plan, targets, chosen)
    if plan.blocked:
        raise AppError("DELETE_BLOCKED", " ".join(plan.blocked), status_code=409)
    keep_name = copies[keep_key].get("release_name") or "the chosen copy"
    await _carry_out(db, plan, library=FORGET, client_factory=qbittorrent_client_factory or QBittorrentClient,
                     reason="Duplicate copy removed", keep_seasons=True)
    await recheck_season_duplicate_problem(db, season.id)
    await db.refresh(problem)
    await _resolution_event(db, problem, f"Kept {keep_name}; removed {len(drop)} other cop{'ies' if len(drop) != 1 else 'y'}.")


async def _remove_missing_torrents(
    db: AsyncSession,
    problem: Problem,
    payload: dict[str, Any],
    *,
    qbittorrent_client_factory: Callable[..., Any] | None,
) -> None:
    """Remove downloads whose files cannot be found from their qBittorrent.

    Only the torrent goes: its files, wherever they are, are left alone. Each
    removed download leaves the Problem, which resolves once none are left.
    ``payload["torrent_ids"]`` picks some; without it every listed one goes.
    """

    from app.models.domain import Torrent
    from app.services.integration_state import get_configured_download_client
    from app.services.missing_paths import clear_missing_path
    from app.services.qbittorrent import mark_removed_after_action, run_torrent_action

    if problem.reason != "TORRENT_PATH_NOT_FOUND" or problem.entity_type != "download_client" or problem.entity_id is None:
        raise AppError("PROBLEM_ACTION_NOT_ALLOWED", "Only missing completed downloads can be removed here.", status_code=409)
    listed = [
        str(item.get("torrent_id")) for item in (problem.details or {}).get("torrents") or []
        if isinstance(item, dict) and item.get("torrent_id")
    ]
    requested = payload.get("torrent_ids")
    wanted = [value for value in listed if requested is None or value in {str(item) for item in requested}]
    if not wanted:
        raise AppError("NOT_FOUND", "None of those downloads are listed on this Problem any more.", status_code=404)
    client = await get_configured_download_client(db, problem.entity_id)
    if client is None or not client.enabled:
        raise AppError("DOWNLOAD_CLIENT_UNAVAILABLE", "The download client for this Problem is not available.", status_code=409)
    torrents = list((await db.scalars(select(Torrent).where(Torrent.id.in_([UUID(value) for value in wanted])))).all())
    hashes = [torrent.info_hash for torrent in torrents]
    if hashes:
        kwargs = {"client_factory": qbittorrent_client_factory} if qbittorrent_client_factory is not None else {}
        try:
            await run_torrent_action(client, "remove", hashes, **kwargs)
        except Exception as exc:
            raise AppError("UPSTREAM_ERROR", f"{client.name} could not remove the download: {exc}", status_code=502) from exc
        await mark_removed_after_action(db, client, hashes)
    for torrent in torrents:
        await clear_missing_path(db, torrent)
    # A listed torrent Medialogue no longer knows has nothing left to remove.
    known = {str(torrent.id) for torrent in torrents}
    if any(value not in known for value in wanted):
        from app.services.missing_paths import _entries, _save_group
        await _save_group(db, problem.entity_id, [item for item in _entries(problem) if str(item.get("torrent_id")) not in set(wanted) - known])
    await _resolution_event(db, problem, f"Removed {len(wanted)} missing download{'s' if len(wanted) != 1 else ''} from {client.name}.")


async def _choose_replacement_target(db: AsyncSession, problem: Problem, payload: dict[str, Any]) -> str:
    """Attach the waiting download as the replacement of the chosen release."""

    from app.models.domain import Torrent

    if problem.entity_type != "movie" or problem.entity_id is None:
        raise AppError("PROBLEM_ACTION_NOT_ALLOWED", "Only a Movie can have a replacement target.", status_code=409)
    details = dict(problem.details or {})
    release_id = str(payload.get("release_id") or "")
    candidates = {str(item) for item in details.get("candidate_release_ids") or []}
    if release_id not in candidates:
        raise AppError("RELEASE_NOT_A_CANDIDATE", "Choose one of the missing releases listed on this Problem.", status_code=422)
    release = await db.get(MovieRelease, UUID(release_id))
    if release is None or release.movie_id != problem.entity_id:
        raise AppError("NOT_FOUND", "That release no longer exists.", status_code=404)
    if release.release_state not in {ReleaseState.CURRENT, ReleaseState.MISSING}:
        raise AppError("RELEASE_NOT_MISSING", "That release is no longer waiting for a replacement.", status_code=409)

    def _uuid(key: str) -> UUID | None:
        try:
            return UUID(str(details[key])) if details.get(key) else None
        except ValueError:
            return None

    directory = await db.get(MediaDirectory, _uuid("directory_id")) if _uuid("directory_id") else None
    if directory is None or directory.storage_root_id is None:
        raise AppError("NOT_FOUND", "The new download's folder is no longer known. Recheck this Problem.", status_code=404)
    root = await db.get(StorageRoot, directory.storage_root_id)
    if root is None:
        raise AppError("NOT_FOUND", "The download's media folder no longer exists.", status_code=404)
    try:
        observation = FilesystemObserver().inspect_directory(Path(directory.resolved_path), Path(root.resolved_root_path))
    except (FileNotFoundError, NotADirectoryError, PermissionError, OSError) as exc:
        raise AppError("MEDIA_PATH_UNAVAILABLE", f"Could not inspect the new download: {exc}", status_code=409) from exc

    movie = await db.get(Movie, problem.entity_id)
    torrent = await db.get(Torrent, _uuid("torrent_id")) if _uuid("torrent_id") else None
    incoming = await db.get(MovieRelease, _uuid("incoming_release_id")) if _uuid("incoming_release_id") else None
    result = await reconcile_movie_directory(
        db,
        root,
        observation,
        torrent=torrent,
        movie_hint=movie,
        incoming_release=incoming,
        replacement_of_release_id=release_id,
    )
    await db.refresh(release)
    if result != "matched" or release.release_state != ReleaseState.REPLACED:
        raise AppError(
            "REPLACEMENT_FAILED",
            "The download could not replace that release. Recheck this Problem to see its current state.",
            status_code=409,
        )
    return release_id


async def _resolution_event(db: AsyncSession, problem: Problem, message: str) -> None:
    await create_event(
        db,
        "problem.resolved",
        entity_type=problem.entity_type,
        entity_id=problem.entity_id,
        message=message,
        details={"problem_id": str(problem.id), "reason": problem.reason, "resolution": problem.resolution or {}},
    )


async def _tmdb_movie(db: AsyncSession, tmdb_id: int, factory: Callable[..., Any] | None) -> Any:
    configuration = await get_tmdb_configuration(db)
    if configuration is None or not configuration.enabled or not configuration.api_key:
        raise AppError("TMDB_NOT_CONFIGURED", "Configure TMDB before manually matching a Movie.", status_code=409)
    from app.integrations.tmdb import TMDBClient

    client = (factory or TMDBClient)(configuration.api_key)
    try:
        return await client.get_movie(tmdb_id)
    except Exception as exc:
        raise AppError("TMDB_UNAVAILABLE", f"Could not load the selected TMDB Movie: {exc}", status_code=503) from exc
    finally:
        await client.close()


async def _confirm_movie_match(
    db: AsyncSession,
    problem: Problem,
    payload: dict[str, Any],
    *,
    tmdb_client_factory: Callable[..., Any] | None,
) -> None:
    try:
        tmdb_id = int(payload["tmdb_id"])
    except (KeyError, TypeError, ValueError) as exc:
        raise AppError("TMDB_ID_REQUIRED", "confirm_movie_match requires tmdb_id.", status_code=422) from exc
    movie = await db.scalar(select(Movie).where(Movie.tmdb_id == tmdb_id))
    if movie is None:
        from app.services.title_blocklist import ensure_title_allowed

        await ensure_title_allowed(db, MediaType.MOVIES, tmdb_id)
    metadata = await _tmdb_movie(db, tmdb_id, tmdb_client_factory)

    if problem.entity_type == "movie":
        target = await db.get(Movie, problem.entity_id) if problem.entity_id else None
        if target is None:
            raise AppError("NOT_FOUND", "Affected Movie no longer exists.", status_code=404)
        # Same write as the Movie page's Change match, through one helper, so
        # the two ways of re-pointing a Movie cannot drift apart.
        await apply_movie_identity(db, target, tmdb_id, metadata=metadata)
        return
    if problem.entity_type == "media_directory":
        directory = await db.get(MediaDirectory, problem.entity_id) if problem.entity_id else None
        if directory is None:
            raise AppError("NOT_FOUND", "Affected media directory no longer exists.", status_code=404)
        if movie is None:
            movie = Movie(
                library_id=await directory_library_id(db, directory),
                title=metadata.title,
                sort_title=metadata.title.casefold(),
                year=metadata.year,
                tmdb_id=metadata.tmdb_id,
                overview=metadata.overview,
                poster_ref=metadata.poster_path,
                monitored=True,
                identity_state=IdentityState.MANUAL,
                manual_identity_override=True,
                metadata_refreshed_at=utcnow(),
            )
            db.add(movie)
            await db.flush()
        root = await db.get(StorageRoot, directory.storage_root_id)
        if root is None:
            raise AppError("NOT_FOUND", "The directory's media folder no longer exists.", status_code=404)
        try:
            observation = FilesystemObserver().inspect_directory(Path(directory.resolved_path), Path(root.resolved_root_path))
        except (FileNotFoundError, NotADirectoryError, PermissionError, OSError) as exc:
            raise AppError("MEDIA_PATH_UNAVAILABLE", f"Could not inspect the selected directory: {exc}", status_code=409) from exc
        result = await reconcile_movie_directory(db, root, observation, movie_hint=movie, manual_identity=True)
        if result not in {"matched", "duplicates"}:
            raise AppError("MANUAL_MATCH_FAILED", "The selected Movie could not be attached to this directory.", status_code=409)
    else:
        raise AppError("PROBLEM_ACTION_NOT_ALLOWED", "This problem cannot be resolved as a Movie match.", status_code=409)

    await apply_movie_identity(db, movie, tmdb_id, metadata=metadata)


async def _confirm_show_match(
    db: AsyncSession,
    problem: Problem,
    payload: dict[str, Any],
    *,
    tmdb_client_factory: Callable[..., Any] | None,
) -> UUID | None:
    try:
        tmdb_id = int(payload["tmdb_id"])
    except (KeyError, TypeError, ValueError) as exc:
        raise AppError("TMDB_ID_REQUIRED", "confirm_show_match requires tmdb_id.", status_code=422) from exc
    show = await db.scalar(select(Show).where(Show.tmdb_id == tmdb_id))
    if show is None:
        from app.services.title_blocklist import ensure_title_allowed

        await ensure_title_allowed(db, MediaType.SHOWS, tmdb_id)
    directory_id: UUID | None = None

    if problem.entity_type == "show":
        target = await db.get(Show, problem.entity_id) if problem.entity_id else None
        if target is None:
            raise AppError("NOT_FOUND", "Affected Show no longer exists.", status_code=404)
        if show is not None and show.id != target.id:
            raise AppError("TMDB_ID_ALREADY_USED", "That TMDB Show is already represented by another library record.", status_code=409)
        if show is None:
            # Existing logical record remains authoritative; metadata refresh
            # remains an explicit Show action rather than part of identity correction.
            target.tmdb_id = tmdb_id
            show = target
    elif problem.entity_type == "media_directory":
        directory = await db.get(MediaDirectory, problem.entity_id) if problem.entity_id else None
        if directory is None:
            raise AppError("NOT_FOUND", "Affected media directory no longer exists.", status_code=404)
        directory_id = directory.id
        if show is None:
            metadata = await _tmdb_show(db, tmdb_id, tmdb_client_factory)
            show = Show(
                library_id=await directory_library_id(db, directory),
                title=metadata.title,
                year=metadata.year,
                tmdb_id=metadata.tmdb_id,
                tvdb_id=metadata.tvdb_id,
                overview=metadata.overview,
                poster_ref=metadata.poster_path,
                monitored=True,
                identity_state=IdentityState.MANUAL,
                manual_identity_override=True,
            )
            db.add(show)
            await db.flush()
        root = await db.get(StorageRoot, directory.storage_root_id)
        if root is None:
            raise AppError("NOT_FOUND", "The directory's media folder no longer exists.", status_code=404)
    else:
        raise AppError("PROBLEM_ACTION_NOT_ALLOWED", "This problem cannot be resolved as a Show match.", status_code=409)

    show.identity_state = IdentityState.MANUAL
    show.manual_identity_override = True
    show.revision += 1
    if directory_id is None:
        return None

    job = await create_job(
        db,
        "confirmed_show_reconciliation",
        cancellable=False,
        summary={
            "show_id": str(show.id),
            "show_title": show.title,
            "directory_id": str(directory_id) if directory_id else None,
            "source_problem_id": str(problem.id),
            "message": f"Importing metadata and matching files for {show.title}…",
        },
    )
    return job.id


async def _tmdb_show(db: AsyncSession, tmdb_id: int, factory: Callable[..., Any] | None) -> Any:
    configuration = await get_tmdb_configuration(db)
    if configuration is None or not configuration.enabled or not configuration.api_key:
        raise AppError("TMDB_NOT_CONFIGURED", "Configure TMDB before manually matching a Show.", status_code=409)
    from app.integrations.tmdb import TMDBClient

    client = (factory or TMDBClient)(configuration.api_key)
    try:
        return await client.get_show(tmdb_id)
    except Exception as exc:
        raise AppError("TMDB_UNAVAILABLE", f"Could not load the selected TMDB Show: {exc}", status_code=503) from exc
    finally:
        await client.close()


async def run_confirmed_show_reconciliation(
    job_id: UUID,
    *,
    tmdb_client_factory: Callable[..., Any] | None = None,
) -> None:
    """Finish a confirmed Show import without holding open the Problems action."""

    async def worker(db: AsyncSession, job) -> None:
        summary = dict(job.summary or {})
        try:
            show_id = UUID(str(summary["show_id"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise JobFailure("SHOW_ID_REQUIRED", "The confirmed Show follow-up job has no valid Show id.") from exc
        show = await db.get(Show, show_id)
        if show is None:
            raise JobFailure("SHOW_NOT_FOUND", "The confirmed Show no longer exists.")

        await checkpoint_job(
            db,
            job,
            status=JobStatus.RUNNING,
            progress={"current": 0, "total": 2, "percent": 0, "stage": "importing_metadata", "detail": f"Importing TMDB metadata for {show.title}…"},
        )
        try:
            counts = await sync_show_metadata(db, show, client_factory=tmdb_client_factory)
        except Exception as exc:
            await db.rollback()
            raise JobFailure("TMDB_SHOW_METADATA_FAILED", str(exc)) from exc

        await checkpoint_job(
            db,
            job,
            progress={"current": 1, "total": 2, "percent": 50, "stage": "matching_files", "detail": f"Matching files for {show.title}…"},
        )

        result = "metadata_only"
        directory_value = summary.get("directory_id")
        if directory_value:
            try:
                directory_id = UUID(str(directory_value))
            except ValueError as exc:
                raise JobFailure("DIRECTORY_ID_INVALID", "The confirmed Show follow-up job has an invalid directory id.") from exc
            directory = await db.get(MediaDirectory, directory_id)
            if directory is None:
                raise JobFailure("DIRECTORY_NOT_FOUND", "The matched Show directory no longer exists.")
            root = await db.get(StorageRoot, directory.storage_root_id)
            if root is None:
                raise JobFailure("STORAGE_ROOT_NOT_FOUND", "The matched Show directory has no media folder.")
            try:
                observation = await asyncio.to_thread(
                    FilesystemObserver().inspect_directory,
                    Path(directory.resolved_path),
                    Path(root.resolved_root_path),
                )
                result = await reconcile_show_directory(db, root, observation, show_hint=show)
                if result not in {"matched", "review", "partial", "duplicates"}:
                    raise RuntimeError(f"Show file matching returned {result}.")
            except Exception as exc:
                await db.rollback()
                raise JobFailure("SHOW_FILE_MATCHING_FAILED", str(exc)) from exc

        await create_event(
            db,
            "show.confirmed_reconciliation_completed",
            entity_type="show",
            entity_id=show.id,
            message=f"Imported metadata and matched files for {show.title}.",
            details={**counts, "result": result},
        )
        completed = {
            **summary,
            **counts,
            "result": result,
            "message": f"Metadata import and file matching completed for {show.title}.",
        }
        await checkpoint_job(
            db,
            job,
            status=JobStatus.COMPLETED,
            progress={"current": 2, "total": 2, "percent": 100, "stage": "completed", "detail": completed["message"]},
            summary=completed,
        )

    await run_job(
        job_id,
        worker,
        failure_code="CONFIRMED_SHOW_RECONCILIATION_FAILED",
        failure_message="Could not finish the confirmed Show import.",
        failure_progress={"current": 0, "total": 2, "percent": 0, "stage": "failed", "detail": "Confirmed Show follow-up failed."},
    )


async def _load_movie_for_duplicate(db: AsyncSession, resource_id: str) -> Movie:
    statement = (
        select(Movie)
        .options(
            selectinload(Movie.releases).selectinload(MovieRelease.directories).selectinload(MediaDirectory.files),
            selectinload(Movie.releases).selectinload(MovieRelease.quality_definition),
        )
    )
    if resource_id.isdigit():
        statement = statement.where(Movie.tmdb_id == int(resource_id))
    else:
        try:
            movie_id = UUID(resource_id)
        except ValueError as exc:
            raise AppError("NOT_FOUND", "Movie was not found.", status_code=404) from exc
        statement = statement.where(Movie.id == movie_id)
    movie = (await db.scalars(statement)).unique().one_or_none()
    if movie is None:
        raise AppError("NOT_FOUND", "Movie was not found.", status_code=404)
    return movie


def _inside_root(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _canonical_manual_edition(value: str | None) -> str:
    edition = (value or "").strip()
    if not edition:
        raise AppError("EDITION_REQUIRED", "Choose an edition or enter a custom edition name.", status_code=422)
    canonical = next((item for item in EDITION_OPTIONS if item.casefold() == edition.casefold()), None)
    return canonical or edition


async def update_movie_release_editions(
    db: AsyncSession,
    resource_id: str,
    updates: list[Any],
) -> dict[str, Any]:
    """Apply edition choices together, then recompute duplicate evidence once."""

    movie = await _load_movie_for_duplicate(db, resource_id)
    update_ids = [item.release_id for item in updates]
    if len(set(update_ids)) != len(update_ids):
        raise AppError("DUPLICATE_EDITION_UPDATE", "Each movie copy can only be updated once.", status_code=422)

    releases = (
        await db.scalars(
            select(MovieRelease)
            .options(selectinload(MovieRelease.directories))
            .where(MovieRelease.movie_id == movie.id, MovieRelease.id.in_(update_ids))
            .with_for_update()
        )
    ).unique().all()
    by_id = {release.id: release for release in releases}
    if len(by_id) != len(update_ids):
        raise AppError("INVALID_EDITION_RELEASE", "Every selected copy must belong to this movie.", status_code=409)

    changed: list[dict[str, Any]] = []
    for update in updates:
        release = by_id[update.release_id]
        if release.release_state not in {ReleaseState.CURRENT, ReleaseState.DUPLICATE} or not any(
            directory.exists for directory in release.directories
        ):
            raise AppError("EDITION_RELEASE_NOT_PRESENT", "A selected movie copy is no longer present.", status_code=409)

        previous = release.effective_edition
        if update.mode == "automatic":
            release.edition_override_active = False
            release.manual_edition_override = None
            release.effective_edition = release.parsed_edition
        elif update.mode == "standard":
            release.edition_override_active = True
            release.manual_edition_override = None
            release.effective_edition = None
        else:
            edition = _canonical_manual_edition(update.edition)
            release.edition_override_active = True
            release.manual_edition_override = edition
            release.effective_edition = edition
        changed.append(
            {
                "release_id": str(release.id),
                "previous_edition": previous,
                "effective_edition": release.effective_edition,
                "mode": update.mode,
            }
        )

    await db.flush()
    await refresh_movie_duplicate_problem(db, movie.id)
    movie.revision += 1
    await create_event(
        db,
        "movie.editions_changed",
        entity_type="movie",
        entity_id=movie.id,
        message=f"Updated movie edition assignments for {movie.title}.",
        details={"updates": changed},
    )
    await db.flush()

    duplicate_open = await db.scalar(
        select(Problem.id).where(
            Problem.reason == "DUPLICATE_PHYSICAL_RELEASE",
            Problem.entity_type == "movie",
            Problem.entity_id == movie.id,
            Problem.status == ProblemStatus.OPEN,
        )
    )
    ordered = sorted(releases, key=lambda item: item.raw_release_name.casefold())
    return {
        "movie_id": movie.id,
        "duplicate_resolved": duplicate_open is None,
        "releases": [
            {
                "release_id": release.id,
                "parsed_edition": release.parsed_edition,
                "edition_override_active": bool(
                    release.edition_override_active or release.manual_edition_override is not None
                ),
                "manual_edition_override": release.manual_edition_override,
                "effective_edition": release.effective_edition,
                "state": release.release_state.value,
            }
            for release in ordered
        ],
    }
