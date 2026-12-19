"""Replace Media reads a season's stored scores without all of their details."""

from datetime import date, datetime, timezone

import pytest

from app.db import session as db_session
from app.db.base import Base
from app.models.domain import (
    AssociationType, Episode, MediaType, QualityDefinition, ReleaseScope, ReleaseState, Season, Show, ShowRelease,
    ShowReleaseTorrent, Torrent,
)
from app.services import quality_profiles
from app.services.replacements import replacement_targets


@pytest.fixture
async def season(tmp_path, monkeypatch):
    previous = str(db_session.engine.url.render_as_string(hide_password=False))
    db_session.configure_database(f"sqlite+aiosqlite:///{(tmp_path / 'scores.db').as_posix()}")
    async with db_session.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with db_session.async_session_factory() as db:
        quality = QualityDefinition(name="1080p BluRay Remux", rank=1)
        show = Show(title="Show", year=2000)
        db.add_all([quality, show])
        await db.flush()
        season = Season(show_id=show.id, season_number=1, metadata_json={"episode_count": 3})
        torrent = Torrent(info_hash="a" * 40, name="Show.S01", total_size=1, tracker_summary={}, metadata_json={})
        db.add_all([season, torrent])
        await db.flush()
        profile = await quality_profiles.load_effective_profile(db, media_type=MediaType.SHOWS, entity_id=show.id)
        for number in (1, 2, 3):
            score = {
                "profile_id": str(profile.profile_id) if profile.profile_id else None,
                "profile_revision": profile.profile_revision, "assignment_revision": profile.assignment_revision,
                "breakdown": [{"custom_format_id": "f", "custom_format_name": f"Format {number}", "matched": True}],
            }
            db.add(Episode(show_id=show.id, season_id=season.id, season_number=1, episode_number=number, title="t",
                           air_date=date(2010, 1, 1)))
            release = ShowRelease(
                show_id=show.id, season_id=season.id, raw_release_name=f"Show.S01E0{number}.1080p.BluRay.REMUX-GRP",
                release_scope=ReleaseScope.OTHER, quality_definition_id=quality.id, release_state=ReleaseState.MISSING,
                parse_snapshot={"current_score_snapshot": score}, current_custom_format_score=number * 10,
                first_seen_at=datetime(2020, 1, number, tzinfo=timezone.utc),
            )
            db.add(release)
            await db.flush()
            db.add(ShowReleaseTorrent(show_release_id=release.id, torrent_id=torrent.id, association_type=AssociationType.ATTACHED))
        await db.commit()
    yield
    await db_session.engine.dispose()
    db_session.configure_database(previous)


async def _targets(**options):
    async with db_session.async_session_factory() as db:
        return await replacement_targets(db, **options)


async def test_the_list_gets_the_same_titles_and_scores_as_a_search(season, monkeypatch):
    async def never(*_, **__):
        raise AssertionError("a current stored score was computed again")

    monkeypatch.setattr("app.services.upgrade_candidates.evaluate_current_release_score", never)
    (listed,), (searched,) = await _targets(for_list=True), await _targets()

    assert [item.custom_format_score for item in listed.target.releases] == [10, 20, 30]
    # The release the title is compared by keeps its details, for the formats shown.
    assert listed.target.reference == searched.target.reference
    assert listed.target.reference.score_snapshot["breakdown"][0]["custom_format_name"] == "Format 3"
    assert [item.release_id for item in listed.target.releases] == [item.release_id for item in searched.target.releases]
    assert {item.id for item in listed.releases} == {item.id for item in searched.releases}
    assert (listed.reason, listed.target.excluded_hashes) == (searched.reason, searched.target.excluded_hashes)


async def test_a_score_for_another_profile_is_computed_again(season, monkeypatch):
    from sqlalchemy import select

    async with db_session.async_session_factory() as db:
        for number, release in enumerate((await db.scalars(select(ShowRelease).order_by(ShowRelease.first_seen_at))).all()):
            stored = dict(release.parse_snapshot["current_score_snapshot"], profile_revision=99)
            # The last one has no stored details at all.
            release.parse_snapshot = {"current_score_snapshot": stored} if number < 2 else {}
        await db.commit()

    async def scored(*_, **__):
        return 7, {"breakdown": []}

    monkeypatch.setattr("app.services.upgrade_candidates.evaluate_current_release_score", scored)
    (listed,) = await _targets(for_list=True)
    assert [item.custom_format_score for item in listed.target.releases] == [7, 7, 7]
