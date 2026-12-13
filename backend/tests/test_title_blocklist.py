"""Movies and shows on the Blocklist are never added to the library."""

from __future__ import annotations

import asyncio
from pathlib import Path

from sqlalchemy import select

from app.db import session as db_session
from app.integrations.filesystem import FilesystemObserver
from app.integrations.tmdb import TMDBMovieMatch
from app.models.domain import MediaDirectory, Movie, StorageRoot
from app.services import reconciliation
from app.services.tmdb import TMDBMovieIdentityResolution
from tests.test_download_deletion import _setup
from tests.test_torrent_archive import archive_client  # noqa: F401


def _give_tmdb_id(movie_id, tmdb_id: int) -> None:
    async def run():
        async with db_session.async_session_factory() as db:
            movie = await db.get(Movie, movie_id)
            movie.tmdb_id = tmdb_id
            movie.poster_ref = "/gone.jpg"
            await db.commit()
    asyncio.run(run())


def test_a_title_can_be_blocked_listed_and_unblocked(archive_client):
    client, base, _ = archive_client
    headers, ids = _setup(client, base)
    _give_tmdb_id(ids["Keep"]["movie"], 111)

    added = client.post("/api/v1/title-blocklist", headers=headers, json={
        "media_type": "movies", "tmdb_id": 999, "title": "Not Wanted", "year": 2001, "poster_ref": "/nw.jpg", "reason": "Bad"})
    assert added.status_code == 201, added.text
    listed = client.get("/api/v1/title-blocklist?media_type=movies", headers=headers).json()
    assert [(item["title"], item["tmdb_id"], item["poster_ref"]) for item in listed] == [("Not Wanted", 999, "/nw.jpg")]
    assert client.get("/api/v1/title-blocklist?media_type=shows", headers=headers).json() == []

    # One in the library goes through Remove instead.
    present = client.post("/api/v1/title-blocklist", headers=headers, json={"media_type": "movies", "tmdb_id": 111, "title": "Keep"})
    assert present.status_code == 409 and present.json()["error"]["code"] == "TITLE_IN_LIBRARY"

    # Searching to add it is refused before anything else.
    refused = client.post("/api/v1/interactive-search/movies", headers=headers,
                          json={"tmdb_id": 999, "quality_profile_id": "00000000-0000-0000-0000-000000000000"})
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "TITLE_BLOCKLISTED"

    assert client.delete(f"/api/v1/title-blocklist/{listed[0]['id']}", headers=headers).json() == {"deleted": 1}
    assert client.get("/api/v1/title-blocklist?media_type=movies", headers=headers).json() == []


def test_removing_with_blocklist_blocks_the_movie_and_scans_pass_its_folder(archive_client, monkeypatch):
    client, base, _ = archive_client
    headers, ids = _setup(client, base)
    gone = ids["Gone"]
    _give_tmdb_id(gone["movie"], 555)

    response = client.post("/api/v1/library/remove", headers=headers, json={
        "movie_ids": [str(gone["movie"])], "mode": "replace", "blocklist": True})
    # Kept in Replace Media and blocklisted would contradict each other.
    assert response.status_code == 422

    from app.api import downloads as downloads_api
    from tests.test_torrent_archive import ArchiveQBitBehavior

    behavior = ArchiveQBitBehavior()
    client.app.dependency_overrides[downloads_api.get_qbittorrent_client_factory] = lambda: behavior.factory
    try:
        done = client.post("/api/v1/library/remove", headers=headers, json={
            "movie_ids": [str(gone["movie"])], "mode": "forget", "blocklist": True, "blocklist_reason": "Never again"})
    finally:
        client.app.dependency_overrides.clear()
    assert done.status_code == 200, done.text
    [entry] = client.get("/api/v1/title-blocklist?media_type=movies", headers=headers).json()
    assert (entry["title"], entry["tmdb_id"], entry["year"], entry["poster_ref"], entry["reason"]) == (
        "Gone", 555, 2020, "/gone.jpg", "Never again")

    # The movie turns up again in a new folder: the scan passes over it.
    async def lookup(db, title, year):
        return TMDBMovieIdentityResolution(
            match=TMDBMovieMatch(tmdb_id=555, title="Gone", original_title="Gone", year=2020, overview=None, poster_path=None),
            reason="matched")
    monkeypatch.setattr(reconciliation, "resolve_movie_identity_detailed", lookup)

    async def scan():
        async with db_session.async_session_factory() as db:
            root = await db.scalar(select(StorageRoot).where(StorageRoot.name == "Movies"))
            folder = Path(root.resolved_root_path) / "Gone.2020.2160p.WEB-DL-GRP"
            folder.mkdir()
            (folder / "Gone.2020.2160p.WEB-DL-GRP.mkv").write_bytes(b"video")
            observation = FilesystemObserver().inspect_directory(folder, Path(root.resolved_root_path).resolve())
            result = await reconciliation.reconcile_movie_directory(db, root, observation)
            await db.commit()
            directory = await db.scalar(select(MediaDirectory).where(MediaDirectory.resolved_path == observation.path))
            movie = await db.scalar(select(Movie).where(Movie.tmdb_id == 555))
            return result, directory, movie

    result, directory, movie = asyncio.run(scan())
    assert (result, directory, movie) == ("ignored", None, None)


def test_remove_accepts_the_tmdb_id_the_library_pages_use(archive_client):
    client, base, _ = archive_client
    headers, ids = _setup(client, base)
    _give_tmdb_id(ids["Gone"]["movie"], 777)
    plan = client.post("/api/v1/library/remove-plan", headers=headers, json={"movie_ids": ["777"]})
    assert plan.status_code == 200, plan.text
    assert [item["title"] for item in plan.json()["titles"]] == ["Gone"]
    missing = client.post("/api/v1/library/remove-plan", headers=headers, json={"movie_ids": ["424242"]})
    assert missing.status_code == 404
