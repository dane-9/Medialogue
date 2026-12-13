"""A library card's "Check for Upgrade" addresses its title by TMDB id or internal id."""

import asyncio

from app.api import indexers as indexers_api
from tests.test_interactive_replace import _seed, _Torznab
from tests.test_upgrade_execution import _login, client  # noqa: F401


def test_a_movie_is_checked_by_tmdb_id_or_internal_id(client) -> None:
    test_client, tmp_path = client
    headers = _login(test_client)
    movie_id = asyncio.run(_seed(tmp_path))
    test_client.app.dependency_overrides[indexers_api.get_torznab_client_factory] = lambda: _Torznab([]).factory
    try:
        for value in ("7001", str(movie_id)):
            response = test_client.post("/api/v1/upgrade-candidates/search", params={"movie_id": value}, headers=headers)
            assert response.status_code == 202, response.text
            for _ in range(200):
                job = test_client.get(f"/api/v1/jobs/{response.json()['job_id']}").json()
                if job["status"] in {"completed", "failed", "cancelled"}:
                    break
                asyncio.run(asyncio.sleep(0.05))
            assert job["status"] in {"completed", "failed"}, job
        missing = test_client.post("/api/v1/upgrade-candidates/search", params={"movie_id": "999999"}, headers=headers)
        assert missing.status_code == 404
        unknown_show = test_client.post("/api/v1/upgrade-candidates/search", params={"show_id": "424242"}, headers=headers)
        assert unknown_show.status_code == 404
    finally:
        test_client.app.dependency_overrides.clear()
