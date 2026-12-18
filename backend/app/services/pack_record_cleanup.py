"""Removes what rechecks left behind when they recorded a known season pack again.

Only database records go; media files and torrents are never touched. A pack
record is a leftover when no file or folder belongs to it and another record of the
same pack has the files and every torrent the leftover has. Each recheck also
wrote a "Mapped season pack" event and a copy of every file's parsed name.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass, field
from uuid import UUID

from sqlalchemy import delete, func, literal_column, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import session as db_session
from app.models.domain import (
    AssociationType,
    EpisodeMediaMap,
    Event,
    MediaDirectory,
    MediaFile,
    MediaType,
    ParseEvidence,
    Problem,
    ReleaseScope,
    ReleaseState,
    Season,
    Show,
    ShowRelease,
    ShowReleaseTorrent,
    SourceType,
    UpgradeCandidate,
)
from app.services.jobs import with_lock_retries
from app.services.quality_profiles import evaluate_current_release_score, preferred_release_name

#: Records removed per transaction, and the pause after each, so that other
#: saves never wait long.
DELETE_BATCH = 40
PAUSE_SECONDS = 0.3
#: The same for events and name copies, which nothing refers to.
ROW_BATCH = 2000
ROW_PAUSE_SECONDS = 0.15


@dataclass(slots=True)
class PackLeftovers:
    """One kept pack record and the leftovers of it."""

    title: str
    show_id: UUID
    keep: UUID
    leftovers: list[UUID] = field(default_factory=list)


async def _referenced_release_ids(db: AsyncSession, *, by_waiting_upgrades: bool = True) -> set[str]:
    """Releases that upgrades or Problems still point to; those are never removed."""

    referenced: set[str] = set()
    for current, incoming, state in (await db.execute(
        select(UpgradeCandidate.current_release_ids, UpgradeCandidate.incoming_release_ids, UpgradeCandidate.execution_state)
    )).all():
        referenced.update(str(value) for value in incoming or [])
        if by_waiting_upgrades or state is not None:
            referenced.update(str(value) for value in current or [])
    referenced.update(str(value) for value in (await db.scalars(
        select(Problem.entity_id).where(Problem.entity_type == "show_release", Problem.entity_id.is_not(None))
    )).all())
    return referenced


async def find_pack_leftovers(
    db: AsyncSession, show_ids: Iterable[UUID] | None = None, *, of_waiting_upgrades: bool = False
) -> list[PackLeftovers]:
    """Every season pack that has leftover records, with the record that stays.

    ``of_waiting_upgrades`` includes records an upgrade nobody has started points to.
    """

    query = (
        select(ShowRelease, Show.title)
        .join(Show, Show.id == ShowRelease.show_id)
        .where(
            ShowRelease.release_scope == ReleaseScope.SEASON_PACK,
            ShowRelease.season_id.is_not(None),
            ShowRelease.release_state.in_([ReleaseState.CURRENT, ReleaseState.MISSING]),
        )
        .order_by(Show.title, ShowRelease.raw_release_name, ShowRelease.created_at.desc())
    )
    if show_ids is not None:
        query = query.where(ShowRelease.show_id.in_(list(show_ids)))
    groups: dict[tuple, list[ShowRelease]] = {}
    for release, _title in (rows := (await db.execute(query)).all()):
        groups.setdefault((release.show_id, release.season_id, release.raw_release_name), []).append(release)
    groups = {key: releases for key, releases in groups.items() if len(releases) > 1}
    if not groups:
        return []
    titles = {release.show_id: title for release, title in rows}
    of_shows = select(ShowRelease.id).where(ShowRelease.show_id.in_({key[0] for key in groups}))

    mapped = set((await db.scalars(
        select(EpisodeMediaMap.show_release_id).where(EpisodeMediaMap.show_release_id.in_(of_shows)).distinct()
    )).all())
    with_files = set((await db.scalars(
        select(EpisodeMediaMap.show_release_id)
        .join(MediaFile, MediaFile.id == EpisodeMediaMap.media_file_id)
        .where(EpisodeMediaMap.show_release_id.in_(of_shows), MediaFile.exists.is_(True))
        .distinct()
    )).all())
    in_use = mapped | set((await db.scalars(
        select(MediaDirectory.show_release_id).where(MediaDirectory.show_release_id.in_(of_shows))
    )).all())
    referenced = await _referenced_release_ids(db, by_waiting_upgrades=not of_waiting_upgrades)
    attached: dict[UUID, set[UUID]] = {}
    arriving: set[UUID] = set()
    for release_id, torrent_id, association in (await db.execute(
        select(ShowReleaseTorrent.show_release_id, ShowReleaseTorrent.torrent_id, ShowReleaseTorrent.association_type)
        .where(ShowReleaseTorrent.show_release_id.in_(of_shows))
    )).all():
        attached.setdefault(release_id, set()).add(torrent_id)
        if association == AssociationType.INCOMING:
            arriving.add(release_id)

    found: list[PackLeftovers] = []
    for (show_id, _season_id, name), releases in groups.items():
        keepers = [release for release in releases if release.id in with_files and release.id not in arriving]
        by_keeper = {release.id: PackLeftovers(f"{titles[show_id]}: {name}", show_id, release.id) for release in keepers}
        for release in releases:
            snapshot = release.parse_snapshot or {}
            torrents = attached.get(release.id, set())
            if (
                release.id in in_use
                or release.id in arriving
                or str(release.id) in referenced
                or snapshot.get("incoming")
                or snapshot.get("replacement_of_release_ids")
                or not torrents
            ):
                continue
            keeper = next((item for item in keepers if torrents <= attached.get(item.id, set())), None)
            if keeper is not None:
                by_keeper[keeper.id].leftovers.append(release.id)
        found.extend(item for item in by_keeper.values() if item.leftovers)
    return found


async def repoint_waiting_upgrades(db: AsyncSession) -> int:
    """Point upgrades nobody has started from a leftover to the record that has the files.

    On a leftover an upgrade has no media folder and is refused when started.
    """

    waiting = (await db.execute(
        select(UpgradeCandidate, Season.show_id)
        .join(Season, Season.id == UpgradeCandidate.season_id)
        .where(UpgradeCandidate.execution_state.is_(None))
    )).all()
    if not waiting:
        return 0
    found = await find_pack_leftovers(db, {show_id for _row, show_id in waiting}, of_waiting_upgrades=True)
    kept = {str(gone): str(item.keep) for item in found for gone in item.leftovers}
    changed = 0
    for row, _show_id in waiting:
        current = [str(value) for value in row.current_release_ids or []]
        wanted = list(dict.fromkeys(kept.get(value, value) for value in current))
        if wanted != current:
            row.current_release_ids = wanted
            changed += 1
    return changed


async def _carry_over(db: AsyncSession, keeper: ShowRelease, leftovers: list[ShowRelease]) -> None:
    """Keep what only the first record of the pack knew: its tracker title, first score and date."""

    for release in sorted(leftovers, key=lambda item: item.created_at):
        if keeper.original_custom_format_score is None:
            keeper.original_custom_format_score = release.original_custom_format_score
        if release.first_seen_at < keeper.first_seen_at:
            keeper.first_seen_at = release.first_seen_at
        if keeper.tracker_title is None and release.tracker_title:
            keeper.tracker_title = release.tracker_title
            # The score is read from the tracker title when there is one.
            score, snapshot = await evaluate_current_release_score(
                db, media_type=MediaType.SHOWS, entity_id=keeper.show_id, release_name=preferred_release_name(keeper)
            )
            keeper.current_custom_format_score = score
            keeper.parse_snapshot = {**(keeper.parse_snapshot or {}), "current_score_snapshot": snapshot}


async def remove_pack_leftovers() -> int:
    """Remove every leftover and return how many went. Safe while Medialogue runs, and to run again."""

    async with db_session.async_session_factory() as db:
        show_ids = list(dict.fromkeys(item.show_id for item in await find_pack_leftovers(db)))

    async def remove_some(show_id: UUID) -> int:
        async with db_session.async_session_factory() as db:
            # Take the write lock before looking, so nothing can start using a
            # record between the check and its removal.
            await db.execute(delete(ShowRelease).where(ShowRelease.id.is_(None)))
            removed = 0
            for item in await find_pack_leftovers(db, [show_id]):
                batch = item.leftovers[: DELETE_BATCH - removed]
                if not batch:
                    break
                keeper = await db.get(ShowRelease, item.keep)
                releases = list((await db.scalars(select(ShowRelease).where(ShowRelease.id.in_(batch)))).all())
                await _carry_over(db, keeper, releases)
                await db.flush()
                await db.execute(
                    delete(ShowRelease).where(ShowRelease.id.in_(batch)),
                    execution_options={"synchronize_session": False},
                )
                removed += len(batch)
            await db.commit()
            return removed

    total = 0
    for show_id in show_ids:
        while removed := await with_lock_retries(lambda show_id=show_id: remove_some(show_id)):
            total += removed
            await asyncio.sleep(PAUSE_SECONDS)
    return total


async def find_repeated_pack_events(db: AsyncSession, gone: Iterable[UUID] = ()) -> list[UUID]:
    """"Mapped season pack" events that say again what an earlier one said, of a record that is no more.

    The first event of each pack and torrent stays, as does that of every
    record still in the library. ``gone`` are records about to be removed.
    """

    known = set((await db.scalars(select(ShowRelease.id))).all()) - set(gone)
    said: set[tuple] = set()
    repeated: list[UUID] = []
    for event_id, release_id, details in (await db.execute(
        select(Event.id, Event.entity_id, Event.details)
        .where(Event.event_type == "season_pack.mapped")
        .order_by(Event.created_at, Event.id)
    )).all():
        details = details or {}
        if not details.get("torrent_id"):
            continue
        what = tuple(details.get(key) for key in ("show_id", "season_number", "torrent_id", "episode_count"))
        if what in said and release_id not in known:
            repeated.append(event_id)
        said.add(what)
    return repeated


async def remove_repeated_pack_events() -> int:
    async with db_session.async_session_factory() as db:
        return await _remove_rows(Event, await find_repeated_pack_events(db))


_IS_FILE_NAME = ParseEvidence.source_type == SourceType.FILENAME


async def _newest_name_copies(db: AsyncSession) -> set[UUID]:
    # SQLite takes the other columns of a max() query from the row that has it.
    return {
        row_id
        for row_id, _newest in (await db.execute(
            select(ParseEvidence.id, func.max(ParseEvidence.created_at))
            .where(_IS_FILE_NAME)
            .group_by(ParseEvidence.source_id, ParseEvidence.raw_name)
        )).all()
    }


async def count_name_copies(db: AsyncSession) -> int:
    """How many parsed file names are stored more than once; the newest of each file's name stays."""

    stored = await db.scalar(select(func.count()).select_from(ParseEvidence).where(_IS_FILE_NAME))
    return int(stored or 0) - len(await _newest_name_copies(db))


async def remove_name_copies() -> int:
    """Remove the copies a stretch of the table at a time: there may be millions."""

    rowid = literal_column("parse_evidence.rowid")
    async with db_session.async_session_factory() as db:
        last = int(await db.scalar(select(func.max(rowid)).select_from(ParseEvidence)) or 0)
        keep = await _newest_name_copies(db)
    removed = 0
    for start in range(0, last + 1, ROW_BATCH):
        async with db_session.async_session_factory() as db:
            stored = (await db.scalars(
                select(ParseEvidence.id).where(_IS_FILE_NAME, rowid >= start, rowid < min(start + ROW_BATCH, last + 1))
            )).all()
        removed += await _remove_rows(ParseEvidence, [row_id for row_id in stored if row_id not in keep])
    return removed


async def _remove_rows(model: type[Event] | type[ParseEvidence], ids: list[UUID]) -> int:
    async def remove(batch: list[UUID]) -> int:
        async with db_session.async_session_factory() as db:
            result = await db.execute(
                delete(model).where(model.id.in_(batch)), execution_options={"synchronize_session": False}
            )
            await db.commit()
            return result.rowcount or 0

    total = 0
    for start in range(0, len(ids), ROW_BATCH):
        batch = ids[start : start + ROW_BATCH]
        total += await with_lock_retries(lambda batch=batch: remove(batch))
        await asyncio.sleep(ROW_PAUSE_SECONDS)
    return total
