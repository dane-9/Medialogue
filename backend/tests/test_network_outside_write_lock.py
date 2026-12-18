"""TMDB, Plex and qBittorrent are never waited on while holding SQLite's one write lock."""

import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import select

from app.db import session as db_session
from app.integrations.filesystem import DirectoryObservation
from app.models.domain import DiscoveryMode, Job, JobStatus, MediaDirectory, MediaFile, MediaType, Show, StorageRoot
from app.services import health_sweep, reconciliation, scheduled_media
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


def test_checking_known_media_reads_the_disk_before_it_writes(client, write_lock_free, tmp_path):  # noqa: F811
    folder = tmp_path / "movies" / "Heat (1995)"
    folder.mkdir(parents=True)
    (folder / "here.mkv").write_bytes(b"video")

    async def verify():
        async with db_session.async_session_factory() as db:
            root = StorageRoot(name="movies", resolved_root_path=str(folder.parent), media_type=MediaType.MOVIES, missing_grace_checks=1)
            db.add(root)
            await db.flush()
            directory = MediaDirectory(storage_root_id=root.id, resolved_path=str(folder))
            directory.files = [MediaFile(relative_path=name, filename=name) for name in ("here.mkv", "gone.mkv")]
            db.add(directory)
            await db.commit()
            result = await scheduled_media._verify_root(db, root)
            await db.commit()
            if not result["missing"]:
                result = await scheduled_media._verify_root(db, root)
            await db.commit()
            return result["checked"], {row.filename: row.exists for row in (await db.scalars(select(MediaFile))).all()}

    assert client.portal.call(verify) == (2, {"here.mkv": True, "gone.mkv": False})


def test_a_folder_added_during_the_disk_check_is_not_marked_missing(client, monkeypatch, tmp_path):  # noqa: F811
    (tmp_path / "movies").mkdir()
    existing_paths = scheduled_media._existing_paths

    async def verify():
        async with db_session.async_session_factory() as db:
            root = StorageRoot(name="movies", resolved_root_path=str(tmp_path / "movies"), media_type=MediaType.MOVIES, missing_grace_checks=1)
            db.add(root)
            await db.commit()

            def add_one_meanwhile(paths):
                other = sqlite3.connect(tmp_path / "medialogue.db")
                row = other.execute("SELECT COUNT(*) FROM media_directories").fetchone()[0]
                other.close()
                if not row:
                    client.portal.call(add_folder, root.id)
                return existing_paths(paths)

            monkeypatch.setattr(scheduled_media, "_existing_paths", add_one_meanwhile)
            await scheduled_media._verify_root(db, root)
            await db.commit()
            return (await db.scalars(select(MediaDirectory.missing_since))).all()

    async def add_folder(root_id):
        async with db_session.async_session_factory() as db:
            directory = MediaDirectory(storage_root_id=root_id, resolved_path=str(Path(tmp_path, "movies", "New (2024)")))
            directory.files = [MediaFile(relative_path="new.mkv", filename="new.mkv")]
            db.add(directory)
            await db.commit()

    assert client.portal.call(verify) == [None]


def test_the_health_check_saves_each_result_before_asking_the_next_service(client, monkeypatch, tmp_path):  # noqa: F811
    headers = login(client)
    for name in ("One", "Two"):
        created = client.post("/api/v1/indexers", headers=headers, json={
            "name": name, "torznab_url": f"http://{name}.test/api", "api_key": "key", "scope": "both",
        })
        assert created.status_code == 201, created.text
    asked: list[str] = []

    async def answer(*, url, **_):
        other = sqlite3.connect(tmp_path / "medialogue.db", isolation_level=None, timeout=0.2)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.execute("ROLLBACK")
        finally:
            other.close()
        asked.append(url)
        return {"status": "healthy", "latency_ms": 1}

    monkeypatch.setattr("app.services.indexers.test_indexer_connection", answer)

    async def sweep():
        async with db_session.async_session_factory() as db:
            job = Job(job_type="integration_health_sweep")
            db.add(job)
            await db.commit()
            await health_sweep.run_integration_health_sweep(job.id)
            await db.refresh(job)
            return job.status, job.summary["healthy"]

    assert client.portal.call(sweep) == (JobStatus.COMPLETED, 2)
    assert len(asked) == 2
