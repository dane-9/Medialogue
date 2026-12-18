"""Monitoring belongs to the show and its seasons; every episode of a season counts."""

import asyncio
from datetime import date

from app.db import session as db_session
from app.models.domain import Episode, MediaType, Show, UpgradeCandidate
from app.services.shows import _ensure_season
from app.services.upgrade_candidates import _season_airing_eligible
from app.services.upgrade_execution import _validate_show_replacement
from tests.test_upgrade_candidates import client  # noqa: F401


def test_new_seasons_follow_the_show(client):  # noqa: F811
    async def scenario():
        async with db_session.async_session_factory() as db:
            show = Show(title="Severance", year=2022, tmdb_id=95396, monitored=False)
            db.add(show)
            await db.flush()
            assert (await _ensure_season(db, show, 2)).monitored is False

    asyncio.run(scenario())


def test_an_episode_once_unmonitored_still_counts_for_upgrades(client):  # noqa: F811
    async def scenario():
        async with db_session.async_session_factory() as db:
            show = Show(title="Severance", year=2022, tmdb_id=95396)
            db.add(show)
            await db.flush()
            season = await _ensure_season(db, show, 1)
            season.metadata_json = {"episode_count": 1}
            episode = Episode(show_id=show.id, season_id=season.id, season_number=1, episode_number=1, monitored=False)
            db.add(episode)
            await db.flush()
            today = date(2026, 1, 1)
            assert _season_airing_eligible(season, [episode], today=today)[0] is False
            episode.air_date = date(2022, 2, 18)
            assert _season_airing_eligible(season, [episode], today=today) == (True, None)
            # A pack without it must not replace the files of the season.
            valid, error = await _validate_show_replacement(
                db, UpgradeCandidate(media_type=MediaType.SHOWS, season_id=season.id), []
            )
            assert valid is False and "1 episode(s)" in error

    asyncio.run(scenario())
