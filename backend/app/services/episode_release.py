"""Whether an episode is out yet, which decides if it can be missing.

TMDB lists episodes long before they air, often without a date. Only one that is
out can be missing, so the rest are left out of every total until then:

- a release date that has come: out;
- a release date still to come: not out;
- no date: not out, unless a later episode of the show is. Old shows have gaps
  in their dates, and those episodes did air. Specials follow no order, so one
  without a date never counts as out.

One that has, or ever had, a file is out whatever its date says.
"""

from collections.abc import Iterable
from datetime import date, datetime, timezone
from uuid import UUID

from sqlalchemy import ColumnElement, Subquery, and_, exists, func, or_, select

from app.models.domain import Episode, EpisodeMediaMap

#: Puts every episode of a show in one order: season first, then number.
_PER_SEASON = 100_000


def release_day() -> date:
    return datetime.now(timezone.utc).date()


def released_episode_ids(episodes: Iterable[Episode], today: date | None = None) -> set[UUID]:
    """The episodes of one show that are out. Their ``media_maps`` must be loaded."""

    today = today or release_day()
    episodes = list(episodes)
    last = max(
        (item.season_number * _PER_SEASON + item.episode_number
         for item in episodes if item.season_number > 0 and item.air_date is not None and item.air_date <= today),
        default=0,
    )
    return {
        item.id for item in episodes
        if item.media_maps
        or (item.air_date is not None and item.air_date <= today)
        or (item.air_date is None and item.season_number > 0
            and item.season_number * _PER_SEASON + item.episode_number < last)
    }


def last_released_by_show(today: date, show_ids: list[UUID]) -> Subquery:
    return (
        select(Episode.show_id, func.max(Episode.season_number * _PER_SEASON + Episode.episode_number).label("position"))
        .where(Episode.show_id.in_(show_ids), Episode.season_number > 0, Episode.air_date <= today)
        .group_by(Episode.show_id)
        .subquery()
    )


def released(today: date, last: Subquery) -> ColumnElement[bool]:
    """The same rule in SQL, for a query joined (outer) to ``last_released_by_show``."""

    return or_(
        exists().where(EpisodeMediaMap.episode_id == Episode.id),
        and_(Episode.air_date.is_not(None), Episode.air_date <= today),
        and_(
            Episode.air_date.is_(None),
            Episode.season_number > 0,
            Episode.season_number * _PER_SEASON + Episode.episode_number < func.coalesce(last.c.position, 0),
        ),
    )
