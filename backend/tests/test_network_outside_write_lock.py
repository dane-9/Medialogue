"""TMDB, Plex and qBittorrent are never waited on while holding SQLite's one write lock."""

import sqlite3

import pytest
from sqlalchemy import select

from app.db import session as db_session
from app.integrations.filesystem import DirectoryObservation
from app.models.domain import DiscoveryMode, MediaType, Show, StorageRoot
from app.services import reconciliation
from app.services.shows import add_show_from_tmdb, reconcile_show_directory
from tests.test_media_discoveries import FakeTMDBClient, client, configure_tmdb, fake_tmdb, login  # noqa: F401


@pytest.fixture
def lock_checking_tmdb(client, tmp_path, monkeypatch):  # noqa: F811
    """A TMDB that takes the write lock itself on each call, as another save would."""

    configure_tmdb(client, login(client))
    calls: list[str] = []

    def checked(name):
        original = getattr(FakeTMDBClient, name)

        async def call(self, *args, **kwargs):
            calls.append(name)
            other = sqlite3.connect(tmp_path / "medialogue.db", isolation_level=None, timeout=0.2)
            try:
                other.execute("BEGIN IMMEDIATE")
                other.execute("ROLLBACK")
            finally:
                other.close()
            return await original(self, *args, **kwargs)

        return call

    for name in ("search_show", "get_show", "get_season"):
        monkeypatch.setattr(FakeTMDBClient, name, checked(name))
    return calls


def test_adding_a_show_reads_tmdb_before_it_writes(client, lock_checking_tmdb):  # noqa: F811
    async def add():
        async with db_session.async_session_factory() as db:
            show = await add_show_from_tmdb(db, 194764, client_factory=FakeTMDBClient)
            await db.commit()
            return show.title

    assert client.portal.call(add) == "Dollface"
    assert "get_season" in lock_checking_tmdb


def test_scanning_a_new_show_reads_tmdb_before_it_writes(client, lock_checking_tmdb, tmp_path):  # noqa: F811
    folder = tmp_path / "tv" / "Dollface (2019)"

    async def scan():
        async with db_session.async_session_factory() as db:
            root = StorageRoot(
                name="tv", resolved_root_path=str(folder.parent), media_type=MediaType.SHOWS,
                discovery_mode=DiscoveryMode.AUTOMATIC,
            )
            db.add(root)
            await db.commit()
            result = await reconcile_show_directory(db, root, DirectoryObservation(
                path=str(folder), name=folder.name, media_files=("Dollface.S01E01.1080p.WEB-DL.mkv",),
                has_dvd_structure=False, has_bluray_structure=False,
            ))
            await db.commit()
            return result, (await db.scalars(select(Show.title))).all()

    assert client.portal.call(scan) == ("matched", ["Dollface"])
    assert "get_season" in lock_checking_tmdb


async def test_plex_that_does_not_answer_is_asked_once_for_a_batch():
    class Down:
        asked = 0

        async def health(self):
            self.asked += 1
            raise OSError("timed out")

    plex = Down()
    reconciliation.clear_plex_snapshot_cache()
    try:
        for _ in range(3):
            with pytest.raises(OSError):
                await reconciliation._shared_plex_snapshot(plex, "http://plex", "token")
        assert plex.asked == 1
        reconciliation.clear_plex_snapshot_cache()  # Plex settings were saved
        with pytest.raises(OSError):
            await reconciliation._shared_plex_snapshot(plex, "http://plex", "token")
        assert plex.asked == 2
    finally:
        reconciliation.clear_plex_snapshot_cache()
