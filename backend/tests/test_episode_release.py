"""Only episodes that are out can be missing."""

from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.api.shows import _list_summaries, _season_responses, _show_query, _summary
from app.db.base import Base
from app.models.domain import (
    Episode, EpisodeMediaMap, MediaDirectory, MediaFile, MediaType, PresenceState, Season, Show, StorageRoot,
)
from app.services.episode_release import release_day

PRESENT, MISSING = PresenceState.PRESENT, PresenceState.MISSING


@pytest.fixture
async def db(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'release.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        yield session
    await engine.dispose()


async def add_show(db, title, seasons, *, uncounted=()):
    show = Show(title=title)
    db.add(show)
    await db.flush()
    for number, episodes in seasons.items():
        season = Season(show_id=show.id, season_number=number, counted=number not in uncounted)
        db.add(season)
        await db.flush()
        for index, (aired, presence) in enumerate(episodes, start=1):
            db.add(Episode(show_id=show.id, season_id=season.id, season_number=number, episode_number=index,
                           air_date=aired, presence_state=presence))
    await db.commit()


async def test_counts_leave_out_what_is_not_released(db):
    today = release_day()
    past, future = today - timedelta(days=30), today + timedelta(days=1)
    await add_show(db, "Airing", {1: [(past, PRESENT), (today, MISSING), (future, MISSING), (None, MISSING)]})
    await add_show(db, "Between seasons", {1: [(past, PRESENT)], 2: [(None, MISSING), (None, MISSING)]})
    await add_show(db, "Leaked early", {1: [(past, PRESENT), (future, PRESENT), (None, MISSING)]})
    await add_show(db, "Old gap in dates", {1: [(past, PRESENT), (None, MISSING), (past, PRESENT)], 0: [(None, MISSING)]})
    await add_show(db, "Announced", {1: [(future, MISSING), (None, MISSING)]})
    await add_show(db, "Nothing known", {})
    await add_show(db, "Only specials", {0: [(past, MISSING)]}, uncounted={0})

    shows = list((await db.scalars(_show_query().order_by(Show.title))).unique())
    listed = {item.title: (item.state, item.episodes_present, item.episode_count, item.episodes_missing)
              for item in await _list_summaries(db, shows)}
    assert listed == {
        "Airing": ("Missing", 1, 2, 1),
        "Between seasons": ("Present", 1, 1, 0),
        "Leaked early": ("Present", 2, 2, 0),
        "Old gap in dates": ("Missing", 2, 3, 1),
        "Announced": ("Unreleased", 0, 0, 0),
        "Nothing known": ("Missing", 0, 0, 0),
        "Only specials": ("Missing", 0, 0, 0),
    }
    # The show page works it out by itself and must agree.
    for show in shows:
        item = await _summary(db, show)
        assert (item.state, item.episodes_present, item.episode_count, item.episodes_missing) == listed[show.title]

    between = next(show for show in shows if show.title == "Between seasons")
    second = (await _season_responses(db, between))[1]
    assert (second.episode_count, second.missing_count, second.unreleased_count) == (0, 0, 2)
    assert [episode.released for episode in second.episodes] == [False, False]


async def test_an_undated_episode_whose_file_was_lost_is_missing(db):
    root = StorageRoot(name="Shows", resolved_root_path="/shows", media_type=MediaType.SHOWS)
    db.add(root)
    await add_show(db, "Undated", {1: [(None, MISSING), (None, MISSING)]})
    episode = await db.scalar(select(Episode).where(Episode.episode_number == 1))
    directory = MediaDirectory(storage_root_id=root.id, resolved_path="/shows/Undated", exists=True)
    db.add(directory)
    await db.flush()
    media = MediaFile(media_directory_id=directory.id, relative_path="a.mkv", filename="a.mkv", exists=False)
    db.add(media)
    await db.flush()
    db.add(EpisodeMediaMap(episode_id=episode.id, media_file_id=media.id))
    await db.commit()
    shows = list((await db.scalars(_show_query())).unique())
    for item in (await _list_summaries(db, shows))[0], await _summary(db, shows[0]):
        assert (item.state, item.episode_count, item.episodes_missing) == ("Missing", 1, 1)
