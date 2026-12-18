"""A release picked in a movie's interactive search can replace its file of the same edition."""

import asyncio
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import select

from app.api import downloads as downloads_api
from app.api import indexers as indexers_api
from app.db import session as db_session
from app.integrations.torznab import SearchResult
from app.models.domain import (
    AccessMode,
    AssociationType,
    IdentityState,
    MediaDirectory,
    MediaType,
    Movie,
    MovieRelease,
    MovieReleaseTorrent,
    ReleaseState,
    StorageRoot,
    Torrent,
    TorrentArchiveState,
    UpgradeCandidate,
)
from tests.test_upgrade_execution import FakeQBitBehavior, _create_integrations, _login, client  # noqa: F401


pytestmark = pytest.mark.usefixtures("write_lock_free")


class _Torznab:
    def __init__(self, results: list[SearchResult]):
        self.results = results

    def factory(self, url: str, api_key: str, *, timeout: float = 15.0):
        return self

    async def search(self, query: str, **_):
        return list(self.results)

    async def fetch_torrent(self, download_url: str) -> bytes:
        return b"d4:infod4:name5:Movieee"

    async def close(self):
        return None


async def _seed(tmp_path: Path, *, edition_name: str = "Upgrade.Movie.2024.1080p.WEB-DL-GRP") -> UUID:
    folder = tmp_path / "movies" / "Upgrade Movie (2024)"
    folder.mkdir(parents=True)
    async with db_session.async_session_factory() as db:
        root = StorageRoot(name="Movies", resolved_root_path=str(folder.parent), media_type=MediaType.MOVIES,
                           access_mode=AccessMode.READ_WRITE, enabled=True)
        movie = Movie(title="Upgrade Movie", sort_title="Upgrade Movie", year=2024, tmdb_id=7001,
                      identity_state=IdentityState.MATCHED)
        db.add_all([root, movie])
        await db.flush()
        release = MovieRelease(movie_id=movie.id, raw_release_name=edition_name,
                               release_state=ReleaseState.CURRENT, current_custom_format_score=0)
        db.add(release)
        await db.flush()
        db.add(MediaDirectory(storage_root_id=root.id, resolved_path=str(folder), movie_release_id=release.id))
        torrent = Torrent(info_hash="old-hash", name=edition_name, archive_state=TorrentArchiveState.ARCHIVED,
                          archive_path=str(tmp_path / "old.torrent"))
        db.add(torrent)
        await db.flush()
        db.add(MovieReleaseTorrent(movie_release_id=release.id, torrent_id=torrent.id,
                                   association_type=AssociationType.ATTACHED))
        await db.commit()
        return movie.id


def _grab(test_client, headers, qbit, movie_id: UUID, title: str, *, replace: bool):
    started = test_client.post(f"/api/v1/movies/{movie_id}/interactive-search", headers=headers).json()
    for _ in range(100):
        job = test_client.get(f"/api/v1/search-jobs/{started['job_id']}", headers=headers).json()
        if job["status"] in {"completed", "failed"}:
            break
        asyncio.run(asyncio.sleep(0.05))
    result = next(item for item in job["results"] if item["title"] == title)
    return test_client.post(
        f"/api/v1/search-results/{result['id']}/download",
        headers=headers,
        json={"download_client_id": qbit["id"], "replace_same_edition": replace},
    )


def _candidates() -> list[UpgradeCandidate]:
    async def load():
        async with db_session.async_session_factory() as db:
            return list((await db.scalars(select(UpgradeCandidate))).all())
    return asyncio.run(load())


def _run(test_client, tmp_path, title: str, *, replace: bool, current: str | None = None):
    headers = _login(test_client)
    qbit, _indexer = _create_integrations(test_client, headers)
    movie_id = asyncio.run(_seed(tmp_path, **({"edition_name": current} if current else {})))
    torznab = _Torznab([SearchResult(guid=title, title=title, download_url=f"magnet:?xt=urn:btih:{'b' * 40}",
                                     size=1, seeders=10, published=None, tmdb_id=7001)])
    behavior = FakeQBitBehavior()
    test_client.app.dependency_overrides[indexers_api.get_torznab_client_factory] = lambda: torznab.factory
    test_client.app.dependency_overrides[downloads_api.get_qbittorrent_client_factory] = lambda: behavior.factory
    try:
        return _grab(test_client, headers, qbit, movie_id, title, replace=replace), behavior
    finally:
        test_client.app.dependency_overrides.clear()


def test_a_same_edition_pick_goes_out_as_an_upgrade_that_deletes_the_old_media(client) -> None:
    test_client, tmp_path = client
    response, qbit = _run(test_client, tmp_path, "Upgrade.Movie.2024.2160p.WEB-DL-GRP", replace=True)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["upgrade_candidate_id"]
    assert body["replaces_release"] == "Upgrade.Movie.2024.1080p.WEB-DL-GRP"
    assert len(qbit.submissions) == 1
    [row] = _candidates()
    assert row.execution_state == "submitted"
    assert row.comparison_snapshot["delete_old_media_after_upgrade"] is True


def test_another_edition_is_an_ordinary_grab_beside_the_file(client) -> None:
    test_client, tmp_path = client
    response, qbit = _run(test_client, tmp_path, "Upgrade.Movie.2024.Directors.Cut.2160p.WEB-DL-GRP", replace=True)
    assert response.status_code == 200, response.text
    assert response.json()["upgrade_candidate_id"] is None
    assert len(qbit.submissions) == 1
    assert _candidates() == []


def test_without_replace_the_same_edition_is_an_ordinary_grab(client) -> None:
    test_client, tmp_path = client
    response, qbit = _run(test_client, tmp_path, "Upgrade.Movie.2024.2160p.WEB-DL-GRP", replace=False)
    assert response.status_code == 200, response.text
    assert response.json()["upgrade_candidate_id"] is None
    assert _candidates() == []


def test_a_lower_quality_cannot_replace_and_nothing_is_sent(client) -> None:
    test_client, tmp_path = client
    response, qbit = _run(test_client, tmp_path, "Upgrade.Movie.2024.720p.WEB-DL-GRP", replace=True)
    assert response.status_code == 409, response.text
    assert "Turn off Replace" in response.json()["error"]["message"]
    assert qbit.submissions == []
    assert _candidates() == []


@pytest.mark.parametrize("offered_before", [False, True])
def test_a_pick_that_could_not_be_sent_leaves_upgrade_media_as_it_was(client, monkeypatch, offered_before) -> None:
    test_client, tmp_path = client

    async def refuse(self, *args, **kwargs):
        raise RuntimeError("qBittorrent is down")

    monkeypatch.setattr("tests.test_upgrade_execution.FakeQBitClient.add_url", refuse)
    if offered_before:
        seed = _seed

        async def seed_with_offer(*args, **kwargs):
            movie_id = await seed(*args, **kwargs)
            async with db_session.async_session_factory() as db:
                release = await db.scalar(select(MovieRelease))
                db.add(UpgradeCandidate(
                    target_key=f"movie-release:{release.id}", media_type=MediaType.MOVIES, movie_id=movie_id,
                    current_release_ids=[str(release.id)], current_release_name=release.raw_release_name,
                    indexer_name="Earlier", guid="earlier", title="Upgrade.Movie.2024.2160p.BluRay-EARLIER",
                ))
                await db.commit()
            return movie_id

        monkeypatch.setattr("tests.test_interactive_replace._seed", seed_with_offer)
    response, _qbit = _run(test_client, tmp_path, "Upgrade.Movie.2024.2160p.WEB-DL-GRP", replace=True)
    assert response.status_code == 503, response.text
    assert [(row.title, row.indexer_name, row.execution_state) for row in _candidates()] == (
        [("Upgrade.Movie.2024.2160p.BluRay-EARLIER", "Earlier", None)] if offered_before else []
    )
