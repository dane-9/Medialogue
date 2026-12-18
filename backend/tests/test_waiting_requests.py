"""A request waiting for a shared list must leave its database connection to others."""

import pytest

from app.api import discoveries, movies, shows, upgrades
from app.services import replacements
from tests.test_show_packs import client, login  # noqa: F401


@pytest.mark.parametrize(("module", "path"), [
    (discoveries, "/api/v1/discoveries"),
    (movies, "/api/v1/movies?sort=year"),
    (shows, "/api/v1/shows"),
    (upgrades, "/api/v1/upgrade-candidates"),
    (replacements, "/api/v1/replacements"),
    (replacements, "/api/v1/replacements/count"),
])
def test_no_connection_is_held_while_waiting(client, monkeypatch, module, path):  # noqa: F811
    login(client)
    real = module.shared_result
    holding: list[bool] = []

    async def waiting(key, db, build):
        holding.append(db.in_transaction())
        return await real(key, db, build)

    monkeypatch.setattr(module, "shared_result", waiting)
    assert client.get(path).status_code == 200
    assert holding[0] is False
