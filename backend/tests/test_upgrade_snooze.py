"""Setting a title's upgrade aside for a while from Upgrade Media."""

import asyncio
from datetime import datetime, timedelta, timezone

from app.db import session as db_session
from app.models.domain import UpgradeCandidate, UpgradeSnooze
from tests.test_upgrade_execution import _create_integrations, _login, _seed_movie_upgrade, client  # noqa: F401


def _listed(test_client, headers, candidate_id):
    rows = test_client.get("/api/v1/upgrade-candidates?summary=true", headers=headers).json()
    return next(row for row in rows if row["id"] == str(candidate_id))


def _count(test_client, headers) -> int:
    return test_client.get("/api/v1/upgrade-candidates/count", headers=headers).json()["count"]


def test_a_snoozed_upgrade_stays_listed_but_leaves_the_count_until_woken(client) -> None:  # noqa: F811
    test_client, tmp_path = client
    headers = _login(test_client)
    qbit, indexer = _create_integrations(test_client, headers)
    candidate_id, *_ = asyncio.run(_seed_movie_upgrade(tmp_path, qbit, indexer))
    before = _count(test_client, headers)
    assert _listed(test_client, headers, candidate_id)["snoozed_until"] is None

    response = test_client.post(f"/api/v1/upgrade-candidates/{candidate_id}/snooze", json={"days": 30}, headers=headers)

    assert response.status_code == 200, response.text
    until = datetime.fromisoformat(response.json()["snoozed_until"])
    assert timedelta(days=29, hours=23) < until - datetime.now(timezone.utc) <= timedelta(days=30)
    assert _listed(test_client, headers, candidate_id)["snoozed_until"] is not None
    assert _count(test_client, headers) == before - 1

    response = test_client.delete(f"/api/v1/upgrade-candidates/{candidate_id}/snooze", headers=headers)

    assert response.status_code == 204, response.text
    assert _listed(test_client, headers, candidate_id)["snoozed_until"] is None
    assert _count(test_client, headers) == before


def test_a_snooze_follows_the_title_and_runs_out(client) -> None:  # noqa: F811
    test_client, tmp_path = client
    headers = _login(test_client)
    qbit, indexer = _create_integrations(test_client, headers)
    candidate_id, *_ = asyncio.run(_seed_movie_upgrade(tmp_path, qbit, indexer))
    assert test_client.post(f"/api/v1/upgrade-candidates/{candidate_id}/snooze", headers=headers).status_code == 200

    async def expire() -> str:
        async with db_session.async_session_factory() as db:
            row = await db.get(UpgradeCandidate, candidate_id)
            snooze = await db.get(UpgradeSnooze, row.target_key)
            # Held by the title's key, not the candidate row a new search replaces.
            assert snooze is not None
            snooze.snoozed_until = datetime.now(timezone.utc) - timedelta(minutes=1)
            await db.commit()
            return row.target_key

    asyncio.run(expire())
    # Nothing has read the list since the snooze, so this read builds it anew.
    assert _listed(test_client, headers, candidate_id)["snoozed_until"] is None


def test_a_started_upgrade_cannot_be_snoozed(client) -> None:  # noqa: F811
    test_client, tmp_path = client
    headers = _login(test_client)
    qbit, indexer = _create_integrations(test_client, headers)
    candidate_id, *_ = asyncio.run(_seed_movie_upgrade(tmp_path, qbit, indexer))

    async def start() -> None:
        async with db_session.async_session_factory() as db:
            row = await db.get(UpgradeCandidate, candidate_id)
            row.execution_state = "downloading"
            await db.commit()

    asyncio.run(start())
    response = test_client.post(f"/api/v1/upgrade-candidates/{candidate_id}/snooze", headers=headers)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "UPGRADE_ALREADY_STARTED"
