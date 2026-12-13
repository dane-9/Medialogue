"""A season pack picked in a season's interactive search can replace the season's files."""

import asyncio
from datetime import date
from pathlib import Path
from uuid import UUID

from sqlalchemy import select

from app.api import downloads as downloads_api
from app.api import indexers as indexers_api
from app.db import session as db_session
from app.integrations.torznab import SearchResult
from app.models.domain import (
    AccessMode,
    Episode,
    EpisodeMediaMap,
    IdentityState,
    MatchMethod,
    MediaDirectory,
    MediaFile,
    MediaType,
    PresenceState,
    ReleaseScope,
    ReleaseState,
    Season,
    Show,
    ShowRelease,
    StorageRoot,
    UpgradeCandidate,
)
from tests.test_interactive_replace import _Torznab
from tests.test_upgrade_execution import FakeQBitBehavior, _create_show_integrations, _login, client  # noqa: F401


async def _seed(tmp_path: Path, *, air_date: date = date(2024, 1, 1), with_files: bool = True) -> UUID:
    show_path = tmp_path / "shows" / "Upgrade Show"
    (show_path / "Season 01").mkdir(parents=True)
    async with db_session.async_session_factory() as db:
        root = StorageRoot(name="Shows", resolved_root_path=str(show_path.parent), media_type=MediaType.SHOWS,
                           access_mode=AccessMode.READ_WRITE, enabled=True)
        show = Show(title="Upgrade Show", year=2024, tmdb_id=8001, identity_state=IdentityState.MATCHED)
        db.add_all([root, show])
        await db.flush()
        season = Season(show_id=show.id, season_number=1, title="Season 1", monitored=True,
                        metadata_json={"episode_count": 2})
        db.add(season)
        await db.flush()
        directory = MediaDirectory(storage_root_id=root.id, resolved_path=str(show_path))
        db.add(directory)
        await db.flush()
        for number in (1, 2):
            episode = Episode(show_id=show.id, season_id=season.id, season_number=1, episode_number=number,
                              title=f"Episode {number}", monitored=True, air_date=air_date,
                              presence_state=PresenceState.PRESENT if with_files else PresenceState.MISSING)
            db.add(episode)
            await db.flush()
            if not with_files:
                continue
            name = f"Upgrade.Show.S01E0{number}.1080p.WEB-DL-GRP"
            (show_path / "Season 01" / f"{name}.mkv").write_bytes(b"old")
            release = ShowRelease(show_id=show.id, season_id=season.id, raw_release_name=name,
                                  release_scope=ReleaseScope.EPISODE, release_state=ReleaseState.CURRENT,
                                  current_custom_format_score=0)
            media_file = MediaFile(media_directory_id=directory.id, relative_path=f"Season 01/{name}.mkv",
                                   filename=f"{name}.mkv")
            db.add_all([release, media_file])
            await db.flush()
            db.add(EpisodeMediaMap(episode_id=episode.id, media_file_id=media_file.id, show_release_id=release.id,
                                   match_method=MatchMethod.PARSER, confidence=1))
        await db.commit()
        return season.id


def _candidates() -> list[UpgradeCandidate]:
    async def load():
        async with db_session.async_session_factory() as db:
            return list((await db.scalars(select(UpgradeCandidate))).all())
    return asyncio.run(load())


def _run(test_client, tmp_path, title: str, *, replace: bool, **seed):
    headers = _login(test_client)
    qbit, _indexer = _create_show_integrations(test_client, headers)
    season_id = asyncio.run(_seed(tmp_path, **seed))
    torznab = _Torznab([SearchResult(guid=title, title=title, download_url=f"magnet:?xt=urn:btih:{'c' * 40}",
                                     size=1, seeders=10, published=None, tmdb_id=8001)])
    behavior = FakeQBitBehavior()
    test_client.app.dependency_overrides[indexers_api.get_torznab_client_factory] = lambda: torznab.factory
    test_client.app.dependency_overrides[downloads_api.get_qbittorrent_client_factory] = lambda: behavior.factory
    try:
        started = test_client.post(f"/api/v1/seasons/{season_id}/interactive-search", headers=headers).json()
        for _ in range(100):
            job = test_client.get(f"/api/v1/search-jobs/{started['job_id']}", headers=headers).json()
            if job["status"] in {"completed", "failed"}:
                break
            asyncio.run(asyncio.sleep(0.05))
        result = next(item for item in job["results"] if item["title"] == title)
        response = test_client.post(
            f"/api/v1/search-results/{result['id']}/download",
            headers=headers,
            json={"download_client_id": qbit["id"], "replace_current_season": replace},
        )
        return response, behavior
    finally:
        test_client.app.dependency_overrides.clear()


def test_a_season_pack_goes_out_as_an_upgrade_that_deletes_the_old_files(client) -> None:
    test_client, tmp_path = client
    response, qbit = _run(test_client, tmp_path, "Upgrade.Show.S01.2160p.WEB-DL-PACK", replace=True)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["upgrade_candidate_id"] and body["show_id"]
    assert body["replaces_release"]
    assert len(qbit.submissions) == 1
    [row] = _candidates()
    assert row.execution_state == "submitted"
    assert row.comparison_snapshot["delete_old_media_after_upgrade"] is True


def test_without_replace_the_pack_is_an_ordinary_grab(client) -> None:
    test_client, tmp_path = client
    response, qbit = _run(test_client, tmp_path, "Upgrade.Show.S01.2160p.WEB-DL-PACK", replace=False)
    assert response.status_code == 200, response.text
    assert response.json()["upgrade_candidate_id"] is None
    assert len(qbit.submissions) == 1
    assert _candidates() == []


def test_a_season_with_no_files_is_an_ordinary_grab(client) -> None:
    test_client, tmp_path = client
    response, qbit = _run(test_client, tmp_path, "Upgrade.Show.S01.2160p.WEB-DL-PACK", replace=True, with_files=False)
    assert response.status_code == 200, response.text
    assert response.json()["upgrade_candidate_id"] is None
    assert _candidates() == []


def test_a_lower_quality_pack_cannot_replace_and_nothing_is_sent(client) -> None:
    test_client, tmp_path = client
    response, qbit = _run(test_client, tmp_path, "Upgrade.Show.S01.720p.WEB-DL-PACK", replace=True)
    assert response.status_code == 409, response.text
    assert "Turn off Replace" in response.json()["error"]["message"]
    assert qbit.submissions == []
    assert _candidates() == []


def test_a_season_still_airing_cannot_be_replaced(client) -> None:
    test_client, tmp_path = client
    response, qbit = _run(test_client, tmp_path, "Upgrade.Show.S01.2160p.WEB-DL-PACK", replace=True,
                          air_date=date(2099, 1, 1))
    assert response.status_code == 409, response.text
    assert "still airing" in response.json()["error"]["message"]
    assert qbit.submissions == []
