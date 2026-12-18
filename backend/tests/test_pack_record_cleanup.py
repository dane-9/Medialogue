"""The cleanup of repeated season pack records removes only what nothing uses."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from app.db import session as db_session
from app.models.domain import (
    AssociationType, Base, Episode, EpisodeMediaMap, IdentityState, MediaDirectory, MediaFile, MediaRole, MediaType,
    Problem, ReleaseScope, ReleaseState, Season, Severity, Show, ShowRelease, ShowReleaseTorrent, Torrent, UpgradeCandidate,
)
from app.services import pack_record_cleanup
from app.services.pack_record_cleanup import find_pack_leftovers, remove_pack_leftovers

START = datetime(2026, 12, 1, tzinfo=timezone.utc)
PACK = "Dollface.S01.1080p.WEB-DL-HONE"


@pytest.fixture
def database(tmp_path):
    before = db_session.engine, db_session.async_session_factory
    db_session.configure_database(f"sqlite+aiosqlite:///{tmp_path / 'cleanup.db'}")

    async def create():
        async with db_session.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        await db_session.engine.dispose()

    asyncio.run(create())
    yield
    asyncio.run(db_session.engine.dispose())
    db_session.engine, db_session.async_session_factory = before


async def seed(db) -> dict:
    show = Show(title="Dollface", year=2019, tmdb_id=1, identity_state=IdentityState.MATCHED)
    torrents = [Torrent(info_hash=letter * 40, name=PACK, metadata_json={}) for letter in "ab"]
    db.add_all([show, *torrents])
    await db.flush()
    season = Season(show_id=show.id, season_number=1, title="Season 1", metadata_json={})
    db.add(season)
    await db.flush()
    made = 0

    async def release(*attached, name=PACK, **values):
        nonlocal made
        made += 1
        row = ShowRelease(**{
            "show_id": show.id, "season_id": season.id, "raw_release_name": name, "release_scope": ReleaseScope.SEASON_PACK,
            "release_state": ReleaseState.CURRENT, "parse_snapshot": {}, "first_seen_at": START + timedelta(days=made),
            "created_at": START + timedelta(days=made), **values,
        })
        db.add(row)
        await db.flush()
        for torrent in attached:
            db.add(ShowReleaseTorrent(show_release_id=row.id, torrent_id=torrent.id, association_type=AssociationType.ATTACHED))
        return row

    async def give_file(row, folder: str, number: int = 1):
        episode = Episode(show_id=show.id, season_id=season.id, season_number=1, episode_number=number, title="One")
        directory = MediaDirectory(resolved_path=folder, reported_path=folder)
        db.add_all([episode, directory])
        await db.flush()
        media_file = MediaFile(media_directory_id=directory.id, relative_path="1.mkv", filename="1.mkv", media_role=MediaRole.EPISODE_VIDEO)
        db.add(media_file)
        await db.flush()
        db.add(EpisodeMediaMap(episode_id=episode.id, media_file_id=media_file.id, show_release_id=row.id))

    return {"show": show, "season": season, "a": torrents[0], "b": torrents[1], "release": release, "file": give_file}


async def names_left(db) -> set:
    return set((await db.scalars(select(ShowRelease.id))).all())


def test_leftovers_go_and_the_kept_record_learns_what_the_first_knew(database, monkeypatch):
    monkeypatch.setattr(pack_record_cleanup, "DELETE_BATCH", 2)

    async def scenario():
        async with db_session.async_session_factory() as db:
            made = await seed(db)
            await made["release"](made["a"], tracker_title="Dollface S01 1080p WEB-DL DD+ 5.1-HONE", original_custom_format_score=70)
            for _ in range(4):
                await made["release"](made["a"], release_state=ReleaseState.MISSING)
            keep = await made["release"](made["a"], made["b"])
            await made["file"](keep, "/shows/Dollface")
            await db.commit()
            found = await find_pack_leftovers(db)
            assert [(item.keep, len(item.leftovers)) for item in found] == [(keep.id, 5)]
        assert await remove_pack_leftovers() == 5
        assert await remove_pack_leftovers() == 0
        async with db_session.async_session_factory() as db:
            assert await names_left(db) == {keep.id}
            kept = await db.get(ShowRelease, keep.id)
            assert kept.tracker_title == "Dollface S01 1080p WEB-DL DD+ 5.1-HONE"
            assert kept.original_custom_format_score == 70
            assert kept.first_seen_at.replace(tzinfo=timezone.utc) == START + timedelta(days=1)
            assert await db.scalar(select(func.count()).select_from(ShowReleaseTorrent)) == 2
            assert await db.scalar(select(func.count()).select_from(Torrent)) == 2
            assert await db.scalar(select(func.count()).select_from(EpisodeMediaMap)) == 1

    asyncio.run(scenario())


def test_records_that_something_still_uses_stay(database):
    async def scenario():
        async with db_session.async_session_factory() as db:
            made = await seed(db)
            release, a, b = made["release"], made["a"], made["b"]
            keep = await release(a)
            await made["file"](keep, "/shows/Dollface")
            # The same pack in another folder, another torrent's record, another name.
            other_folder = await release(a)
            await made["file"](other_folder, "/shows2/Dollface", 2)
            await release(b)
            await release(a, name="Dollface.S01.2160p.WEB-DL-HONE")
            await release()
            await release(a, release_state=ReleaseState.REPLACED)
            await release(a, release_scope=ReleaseScope.EPISODE)
            await release(a, parse_snapshot={"incoming": True})
            upgrading, troubled, foldered = await release(a), await release(a), await release(a)
            db.add(UpgradeCandidate(
                target_key="show:1", media_type=MediaType.SHOWS, season_id=made["season"].id,
                current_release_ids=[str(upgrading.id)], current_release_name=PACK, title="Better", guid="g", indexer_name="Tracker",
            ))
            db.add(Problem(reason="TORRENT_PATH_NOT_FOUND", entity_type="show_release", entity_id=troubled.id,
                           message="x", severity=Severity.WARNING, details={}))
            db.add(MediaDirectory(resolved_path="/shows/x", reported_path="/shows/x", show_release_id=foldered.id))
            await db.commit()
            before = await names_left(db)
            assert await find_pack_leftovers(db) == []
        assert await remove_pack_leftovers() == 0
        async with db_session.async_session_factory() as db:
            assert await names_left(db) == before

    asyncio.run(scenario())


def test_the_command_only_lists_unless_told_to_delete(database, capsys):
    from app.cleanup_pack_records import run

    async def scenario():
        async with db_session.async_session_factory() as db:
            made = await seed(db)
            await made["release"](made["a"])
            await made["file"](await made["release"](made["a"]), "/shows/Dollface")
            await db.commit()
        assert await run(delete=False) == 0
        async with db_session.async_session_factory() as db:
            assert len(await names_left(db)) == 2
        assert "Nothing was changed" in capsys.readouterr().out
        assert await run(delete=True) == 0
        async with db_session.async_session_factory() as db:
            assert len(await names_left(db)) == 1
        assert "Removed 1 records" in capsys.readouterr().out

    asyncio.run(scenario())
