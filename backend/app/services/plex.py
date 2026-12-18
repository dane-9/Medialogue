from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import PurePosixPath
from time import perf_counter
from typing import Callable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.integrations.plex import PlexClient, PlexLibrarySnapshot, PlexMediaMatch
from app.models.domain import (
    Episode,
    EpisodeMediaMap,
    MediaDirectory,
    MediaFile,
    MediaType,
    Movie,
    MovieRelease,
    PlexMatchMethod,
    PlexMatchState,
    PlexObservation,
    ReleaseState,
    Severity,
    Show,
    StorageRoot,
)
from app.services.events import create_event
from app.services.integration_state import ConfiguredPlex, get_configured_plex
from app.services.reconciliation import resolve_problem

PlexClientFactory = Callable[[str, str], PlexClient]


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


async def get_plex_configuration(db: AsyncSession) -> ConfiguredPlex | None:
    return await get_configured_plex(db)


async def test_plex_connection(
    url: str,
    token: str,
    *,
    client_factory: PlexClientFactory = PlexClient,
) -> dict[str, object]:
    started = perf_counter()
    client = client_factory(url, token)
    try:
        health = await client.health()
        return {
            "status": "healthy",
            "machine_identifier": health.get("machine_identifier"),
            "latency_ms": round((perf_counter() - started) * 1000),
        }
    finally:
        await client.close()


async def refresh_plex_health(
    db: AsyncSession,
    configuration: ConfiguredPlex,
    *,
    client_factory: PlexClientFactory = PlexClient,
) -> dict[str, object]:
    previous_health = configuration.health
    configuration.last_checked_at = utcnow()
    try:
        result = await test_plex_connection(
            configuration.url, configuration.token, client_factory=client_factory
        )
    except Exception as exc:
        configuration.health = "unavailable"
        configuration.last_error = str(exc)
        configuration.latency_ms = None
        await _record_health_change(db, configuration, previous_health)
        return {"status": "unavailable", "message": str(exc)}
    configuration.health = "healthy"
    configuration.machine_identifier = str(result.get("machine_identifier") or "") or None
    configuration.latency_ms = int(result["latency_ms"])
    configuration.last_success_at = utcnow()
    configuration.last_error = None
    await _record_health_change(db, configuration, previous_health)
    return result


async def _record_health_change(
    db: AsyncSession, configuration: ConfiguredPlex, previous_health: str
) -> None:
    if configuration.health == previous_health:
        return
    await create_event(
        db,
        "plex.health",
        entity_type="integration",
        entity_id=configuration.id,
        message=f"Plex health changed to {configuration.health}.",
        severity=Severity.ERROR if configuration.health == "unavailable" else Severity.INFO,
        details={"status": configuration.health},
    )

@dataclass
class PlexRead:
    """One reading of the Plex library, or why it could not be read."""

    snapshot: PlexLibrarySnapshot | None = None
    machine_identifier: str | None = None
    latency_ms: int | None = None
    error: Exception | None = None


async def read_plex_library(
    configuration: ConfiguredPlex, client_factory: PlexClientFactory = PlexClient
) -> PlexRead:
    """Read Plex without touching the database.

    Call it before opening a savepoint and hand the result to the recheck
    functions. A savepoint reads first, and SQLite refuses its later write at
    once when anything else was saved while Plex was answering.
    """

    client = client_factory(configuration.url, configuration.token)
    try:
        started = perf_counter()
        health = await client.health()
        latency_ms = round((perf_counter() - started) * 1000)
        return PlexRead(
            await client.library_snapshot(), str(health.get("machine_identifier") or "") or None, latency_ms
        )
    except Exception as exc:
        return PlexRead(error=exc)
    finally:
        await client.close()


def _use_plex_read(configuration: ConfiguredPlex, read: PlexRead) -> PlexLibrarySnapshot:
    if read.error is not None:
        raise read.error
    assert read.snapshot is not None
    configuration.health = "healthy"
    configuration.last_checked_at = utcnow()
    configuration.last_success_at = utcnow()
    configuration.machine_identifier = read.machine_identifier
    configuration.latency_ms = read.latency_ms
    configuration.last_error = None
    return read.snapshot


async def recheck_movie_plex(
    db: AsyncSession,
    movie: Movie,
    configuration: ConfiguredPlex,
    *,
    client_factory: PlexClientFactory = PlexClient,
    snapshot: PlexLibrarySnapshot | None = None,
    read: PlexRead | None = None,
) -> dict[str, int | str]:
    loaded_releases = (
        await db.scalars(
            select(MovieRelease)
            .options(selectinload(MovieRelease.directories).selectinload(MediaDirectory.files))
            .where(MovieRelease.movie_id == movie.id)
        )
    ).all()
    releases = [
        release
        for release in loaded_releases
        if release.release_state in {ReleaseState.CURRENT, ReleaseState.DUPLICATE}
        and any(directory.exists for directory in release.directories)
    ]
    effective_snapshot = snapshot
    checked = matched = conflicts = not_found = 0
    overall = PlexMatchState.PENDING
    multiple_versions = 0
    previous_health = configuration.health
    try:
        if snapshot is None:
            effective_snapshot = _use_plex_read(
                configuration, read or await read_plex_library(configuration, client_factory)
            )
        for release in releases:
            checked += 1
            assert effective_snapshot is not None
            exact, checked_path = await _find_release_exact_match(
                db, release, snapshot=effective_snapshot
            )
            if exact is not None:
                # TMDB/manual matching owns movie identity. Once Plex reports
                # the same physical file, its display title/year are metadata
                # only and cannot turn a verified path into a conflict.
                state = PlexMatchState.MATCHED
                method = PlexMatchMethod.EXACT_PATH
                matched += 1
                await _upsert_observation(
                    db, movie, release, state, method, exact=exact, resolved_path=checked_path
                )
                continue

            assert effective_snapshot is not None
            title_matches = effective_snapshot.search_title_year(movie.title, movie.year)
            if len(title_matches) == 1:
                title_match = title_matches[0]
                state = PlexMatchState.MATCHED
                matched += 1
                await _upsert_observation(
                    db,
                    movie,
                    release,
                    state,
                    PlexMatchMethod.TITLE_YEAR,
                    title=title_match.title,
                    year=title_match.year,
                    rating_key=title_match.rating_key,
                    edition=title_match.edition,
                    resolved_path=checked_path,
                )
            elif len(title_matches) > 1:
                state = PlexMatchState.MULTIPLE_VERSIONS
                multiple_versions += 1
                await _upsert_observation(
                    db, movie, release, state, PlexMatchMethod.TITLE_YEAR, resolved_path=checked_path
                )
            else:
                state = PlexMatchState.NOT_FOUND
                not_found += 1
                await _upsert_observation(db, movie, release, state, None, resolved_path=checked_path)

        if conflicts:
            overall = PlexMatchState.CONFLICT
        elif multiple_versions:
            overall = PlexMatchState.MULTIPLE_VERSIONS
        elif not_found:
            overall = PlexMatchState.NOT_FOUND
        elif matched:
            overall = PlexMatchState.MATCHED
    except Exception as exc:
        # When a caller supplied (or this function loaded) a Plex snapshot,
        # Plex already answered successfully. Local parser/database failures
        # must not be misreported as a Plex outage.
        if effective_snapshot is not None:
            raise
        configuration.health = "unavailable"
        configuration.last_checked_at = utcnow()
        configuration.last_error = str(exc)
        overall = PlexMatchState.UNAVAILABLE
        checked = len(releases)
        for release in releases:
            await _upsert_observation(db, movie, release, PlexMatchState.UNAVAILABLE, None)
    await _record_health_change(db, configuration, previous_health)
    return {
        "state": overall.value,
        "checked_releases": checked,
        "matched_releases": matched,
        "not_found_releases": not_found,
        "multiple_version_releases": multiple_versions,
        "conflict_releases": conflicts,
    }


async def _find_release_exact_match(
    db: AsyncSession,
    release: MovieRelease,
    *,
    snapshot: PlexLibrarySnapshot,
) -> tuple[PlexMediaMatch | None, str | None]:
    root_ids = {directory.storage_root_id for directory in release.directories if directory.storage_root_id}
    roots = (
        await db.scalars(select(StorageRoot).where(StorageRoot.id.in_(root_ids)))
    ).all() if root_ids else []
    root_paths = {root.id: root.resolved_root_path for root in roots}
    first_checked_path: str | None = None
    for directory in release.directories:
        if not directory.exists:
            continue
        for media_file in directory.files:
            if not media_file.exists or media_file.media_role.value not in {"movie_video", "other_media"}:
                continue
            path = str(PurePosixPath(directory.resolved_path) / media_file.relative_path)
            first_checked_path = first_checked_path or path
            match = snapshot.find_exact_path(
                path,
                local_root=root_paths.get(directory.storage_root_id),
                media_type="movies",
            )
            if match is not None:
                return match, path
    return None, first_checked_path


async def _upsert_observation(
    db: AsyncSession,
    movie: Movie,
    release: MovieRelease,
    state: PlexMatchState,
    method: PlexMatchMethod | None,
    *,
    exact: PlexMediaMatch | None = None,
    title: str | None = None,
    year: int | None = None,
    rating_key: str | None = None,
    edition: str | None = None,
    resolved_path: str | None = None,
) -> PlexObservation:
    observation = await db.scalar(
        select(PlexObservation).where(PlexObservation.movie_release_id == release.id)
    )
    previous = observation.match_state if observation else None
    if observation is None:
        observation = PlexObservation(
            media_type=MediaType.MOVIES,
            movie_id=movie.id,
            movie_release_id=release.id,
            match_state=state,
            match_method=method,
        )
        db.add(observation)
    observation.match_state = state
    observation.match_method = method
    observation.plex_rating_key = exact.rating_key if exact else rating_key
    observation.plex_title = exact.title if exact else title
    observation.plex_year = exact.year if exact else year
    observation.plex_edition = exact.edition if exact else edition
    observation.plex_reported_path = exact.file_path if exact else None
    observation.resolved_path = resolved_path
    observation.last_seen_at = utcnow()
    await db.flush()
    if previous != state:
        await create_event(
            db,
            f"plex.{state.value}",
            entity_type="movie",
            entity_id=movie.id,
            message=f"Plex verification changed to {state.value} for {movie.title}.",
            severity=Severity.ERROR if state == PlexMatchState.CONFLICT else Severity.INFO,
            details={"release_id": str(release.id), "plex_state": state.value},
        )
    return observation


# Plex has the show as soon as it has any of its files. Observations left by
# earlier versions are per episode file; a conflict among them was about episode
# numbers, so that file was in Plex too.
_IN_PLEX = {PlexMatchState.MATCHED, PlexMatchState.CONFLICT, PlexMatchState.MULTIPLE_VERSIONS}


def overall_show_plex_state(states: Iterable[PlexMatchState]) -> PlexMatchState | None:
    found = set(states)
    if found & _IN_PLEX:
        return PlexMatchState.MATCHED
    for state in (PlexMatchState.UNAVAILABLE, PlexMatchState.PENDING, PlexMatchState.NOT_FOUND):
        if state in found:
            return state
    return None


async def recheck_show_plex(
    db: AsyncSession,
    show: Show,
    configuration: ConfiguredPlex,
    *,
    client_factory: PlexClientFactory = PlexClient,
    snapshot: PlexLibrarySnapshot | None = None,
    read: PlexRead | None = None,
) -> dict[str, int | str]:
    """Check whether Plex has the show, without triggering Plex scans.

    Only the show itself is compared: Plex has it when it has any of its files.
    How Plex numbers or names the seasons and episodes does not matter.
    """

    rows = (
        await db.execute(
            select(MediaFile, MediaDirectory)
            .join(MediaDirectory, MediaDirectory.id == MediaFile.media_directory_id)
            .where(
                MediaFile.id.in_(
                    select(EpisodeMediaMap.media_file_id)
                    .join(Episode, Episode.id == EpisodeMediaMap.episode_id)
                    .where(Episode.show_id == show.id)
                ),
                MediaFile.exists.is_(True),
                MediaDirectory.exists.is_(True),
            )
            .order_by(MediaDirectory.resolved_path, MediaFile.relative_path)
        )
    ).all()
    root_ids = {directory.storage_root_id for _, directory in rows if directory.storage_root_id}
    roots = (
        await db.scalars(select(StorageRoot).where(StorageRoot.id.in_(root_ids)))
    ).all() if root_ids else []
    root_paths = {root.id: root.resolved_root_path for root in roots}

    previous_health = configuration.health
    read = read or (PlexRead(snapshot) if snapshot is not None else await read_plex_library(configuration, client_factory))
    exact: PlexMediaMatch | None = None
    checked_path: str | None = None
    if read.error is not None:
        configuration.health = "unavailable"
        configuration.last_checked_at = utcnow()
        configuration.last_error = str(read.error)
        state = PlexMatchState.UNAVAILABLE
    else:
        effective_snapshot = snapshot if snapshot is not None else _use_plex_read(configuration, read)
        for media_file, directory in rows:
            path = str(PurePosixPath(directory.resolved_path) / media_file.relative_path)
            checked_path = checked_path or path
            exact = effective_snapshot.find_exact_path(
                path, local_root=root_paths.get(directory.storage_root_id), media_type="shows"
            )
            if exact is not None:
                checked_path = path
                break
        state = (
            PlexMatchState.MATCHED if exact is not None
            else PlexMatchState.NOT_FOUND if rows
            else PlexMatchState.PENDING
        )

    observations = (
        await db.scalars(select(PlexObservation).where(PlexObservation.show_id == show.id))
    ).all()
    previous = overall_show_plex_state([item.match_state for item in observations])
    # Earlier versions kept one observation per episode file.
    observation = next((item for item in observations if item.media_file_id is None and item.episode_id is None), None)
    for item in observations:
        if item is not observation:
            await db.delete(item)
    if observation is None:
        observation = PlexObservation(media_type=MediaType.SHOWS, show_id=show.id, match_state=state)
        db.add(observation)
    observation.match_state = state
    observation.last_seen_at = utcnow()
    if state != PlexMatchState.UNAVAILABLE:
        observation.match_method = PlexMatchMethod.EXACT_PATH if exact is not None else None
        observation.plex_rating_key = exact.rating_key if exact else None
        observation.plex_title = (exact.show_title or exact.title) if exact else None
        observation.plex_year = exact.year if exact else None
        observation.plex_reported_path = exact.file_path if exact else None
        observation.resolved_path = checked_path
        # Episode numbering used to be compared as well, and raised this.
        await resolve_problem(db, "PLEX_IDENTITY_MISMATCH", "show", show.id)
    if previous != state and state in {PlexMatchState.MATCHED, PlexMatchState.NOT_FOUND}:
        await create_event(
            db,
            f"plex.{state.value}",
            entity_type="show",
            entity_id=show.id,
            message=f"Plex verification changed to {state.value} for {show.title}.",
            severity=Severity.INFO,
            details={"show_id": str(show.id), "plex_state": state.value},
        )
    await _record_health_change(db, configuration, previous_health)
    return {
        "state": state.value,
        "checked_releases": 1 if rows else 0,
        "matched_releases": int(state == PlexMatchState.MATCHED),
        "not_found_releases": int(state == PlexMatchState.NOT_FOUND),
        "multiple_version_releases": 0,
        "conflict_releases": 0,
    }
