"""Connecting Kodi, and the library it follows."""

import asyncio
import io
import zipfile

from app.db import session as db_session
from app.models.domain import (
    Episode,
    EpisodeMediaMap,
    MediaDirectory,
    MediaFile,
    Movie,
    MovieRelease,
    ReleaseState,
    Season,
    Show,
    ShowRelease,
    StorageRoot,
)
from app.services.kodi import PAIRING_ATTEMPTS, PAIRING_CODE_SECONDS, PairingCodes
from sqlalchemy import select
from tests.test_libraries import client, create_root, login  # noqa: F401  (client is a fixture)


def connect(test_client, headers, name="Living room") -> dict[str, str]:
    code = test_client.post("/api/v1/kodi/pairing-code", headers=headers).json()["code"]
    paired = test_client.post("/api/v1/kodi/pair", json={"code": f"{code[:4]} {code[4:]}", "name": name})
    assert paired.status_code == 201, paired.text
    return {"Authorization": f"Bearer {paired.json()['token']}"}


def seed(movies_root: str, shows_root: str) -> None:
    async def run() -> None:
        async with db_session.async_session_factory() as db:
            roots = {root.name: root for root in await db.scalars(select(StorageRoot))}

            def movie(title, tmdb_id, folder, *, state=ReleaseState.CURRENT, exists=True, edition=None):
                item = Movie(title=title, sort_title=title, year=2009, tmdb_id=tmdb_id)
                release = MovieRelease(movie=item, raw_release_name=folder, release_state=state, effective_edition=edition)
                directory = MediaDirectory(storage_root=roots["Movies"], resolved_path=f"{movies_root}/{folder}", movie_release=release, exists=exists)
                directory.files.append(MediaFile(relative_path="a.mkv", filename="a.mkv", exists=exists))
                db.add(directory)

            movie("Up", 14160, "Up (2009)", edition="IMAX")
            movie("Replaced", 2, "Replaced", state=ReleaseState.REPLACED)
            movie("Missing", 3, "Missing", exists=False)

            show = Show(title="Lost", year=2004, tmdb_id=4607)
            season = Season(show=show, season_number=1)
            episodes = [Episode(show=show, season=season, season_number=1, episode_number=number) for number in (1, 2)]
            release = ShowRelease(show=show, raw_release_name="Lost")
            directory = MediaDirectory(storage_root=roots["Shows"], resolved_path=f"{shows_root}/Lost", show_release=release)
            double = MediaFile(relative_path="S01/Lost.S01E01E02.mkv", filename="Lost.S01E01E02.mkv")
            directory.files += [double, MediaFile(relative_path="extra.mkv", filename="extra.mkv")]
            db.add(directory)
            db.add_all(EpisodeMediaMap(episode=episode, media_file=double, show_release=release) for episode in episodes)
            await db.commit()

    asyncio.run(run())


def test_a_code_connects_one_kodi_once_and_it_can_be_disconnected(client):  # noqa: F811
    headers = login(client)
    code = client.post("/api/v1/kodi/pairing-code", headers=headers).json()["code"]
    assert len(code) == 8 and code.isdigit()
    paired = client.post("/api/v1/kodi/pair", json={"code": code, "name": "Shield"})
    assert paired.status_code == 201
    assert client.post("/api/v1/kodi/pair", json={"code": code, "name": "Another"}).status_code == 403

    kodi = {"Authorization": f"Bearer {paired.json()['token']}"}
    assert client.get("/api/v1/kodi/library", headers=kodi).status_code == 200
    assert client.put("/api/v1/kodi/status", headers=kodi, json={"movies": 12, "not_added": ["Up"]}).status_code == 204
    [device] = client.get("/api/v1/kodi/devices").json()
    assert (device["name"], device["status"]["movies"], device["status"]["not_added"]) == ("Shield", 12, ["Up"])
    assert device["last_seen_at"].endswith("Z") and device["created_at"].endswith("Z")
    assert "token" not in str(device)

    assert client.delete(f"/api/v1/kodi/devices/{device['id']}", headers=headers).status_code == 204
    assert client.get("/api/v1/kodi/library", headers=kodi).status_code == 401


def test_kodi_access_needs_its_own_token_and_gives_nothing_else(client):  # noqa: F811
    headers = login(client)
    kodi = connect(client, headers)
    # A browser session is not a Kodi.
    assert client.get("/api/v1/kodi/library").status_code == 401
    client.cookies.clear()
    assert client.get("/api/v1/kodi/library", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.get("/api/v1/kodi/devices", headers=kodi).status_code == 401
    assert client.get("/api/v1/movies", headers=kodi).status_code == 401
    assert client.post("/api/v1/kodi/pairing-code", headers=kodi).status_code == 401


def test_a_code_expires_and_cannot_be_guessed():
    now = [0.0]
    codes = PairingCodes(clock=lambda: now[0])
    code = codes.create()
    now[0] = PAIRING_CODE_SECONDS
    assert not codes.redeem(code)

    code = codes.create()
    wrong = "00000000" if code != "00000000" else "11111111"
    for _ in range(PAIRING_ATTEMPTS):
        assert not codes.redeem(wrong)
    assert not codes.redeem(code)


def test_the_library_lists_what_is_on_disk_and_only_resends_changes(client, tmp_path):  # noqa: F811
    headers = login(client)
    movies_root, shows_root = str(tmp_path / "movies"), str(tmp_path / "shows")
    create_root(client, headers, movies_root, "Movies")
    create_root(client, headers, shows_root, "Shows", media_type="shows")
    seed(movies_root, shows_root)
    kodi = connect(client, headers)

    response = client.get("/api/v1/kodi/library", headers=kodi)
    assert response.status_code == 200, response.text
    library = response.json()
    roots = {root["name"]: root["id"] for root in library["roots"]}
    assert library["movies"] == [
        {"title": "Up", "year": 2009, "tmdb_id": 14160, "folders": [{"root": roots["Movies"], "name": "Up (2009)", "edition": "IMAX"}]},
    ]
    [show] = library["shows"]
    assert (show["title"], show["tmdb_id"]) == ("Lost", 4607)
    assert show["folders"] == [{"root": roots["Shows"], "name": "Lost", "files": [
        {"path": "S01/Lost.S01E01E02.mkv", "episodes": ["1x1", "1x2"]},
        {"path": "extra.mkv", "episodes": []},
    ]}]
    # Kodi plays over its own connection, so the server's paths stay private.
    assert str(tmp_path) not in response.text

    for etag in (response.headers["ETag"], f"W/{response.headers['ETag']}"):
        assert client.get("/api/v1/kodi/library", headers={**kodi, "If-None-Match": etag}).status_code == 304
    assert client.get("/api/v1/kodi/library", headers={**kodi, "If-None-Match": '"old"'}).status_code == 200


def test_the_addon_can_be_installed_from_a_folder_kodi_can_browse(client):  # noqa: F811
    client.cookies.clear()
    listing = client.get("/kodi/")
    assert listing.status_code == 200
    name = listing.text.split('href="')[1].split('"')[0]
    assert name.startswith("service.medialogue-")
    package = client.get(f"/kodi/{name}")
    assert package.status_code == 200
    files = zipfile.ZipFile(io.BytesIO(package.content)).namelist()
    assert "service.medialogue/addon.xml" in files
    assert all(file.startswith("service.medialogue/") and "__pycache__" not in file for file in files)
    assert client.get("/kodi/service.medialogue-0.0.0.zip").status_code == 404

    # Kodi seeks in the ZIP instead of downloading it first.
    whole = package.content
    for asked, expected in (("bytes=0-9", whole[:10]), ("bytes=100-", whole[100:]), ("bytes=-22", whole[-22:])):
        part = client.get(f"/kodi/{name}", headers={"Range": asked, "Accept-Encoding": "gzip"})
        assert (part.status_code, part.content) == (206, expected)
    assert client.get(f"/kodi/{name}", headers={"Range": f"bytes={len(whole)}-"}).status_code == 416


def test_hidden_titles_leave_kodi_and_come_back(client, tmp_path):  # noqa: F811
    headers = login(client)
    movies_root, shows_root = str(tmp_path / "movies"), str(tmp_path / "shows")
    create_root(client, headers, movies_root, "Movies")
    create_root(client, headers, shows_root, "Shows", media_type="shows")
    seed(movies_root, shows_root)
    kodi = connect(client, headers)

    def listed():
        library = client.get("/api/v1/kodi/library", headers=kodi).json()
        return [[item["title"] for item in library[kind]] for kind in ("movies", "shows")], [item["name"] for item in library["hidden"]]

    def hide(kind, title_id, hidden):
        response = client.put("/api/v1/kodi/visibility", headers=headers, json={"media_type": kind, "ids": [title_id], "hidden": hidden})
        assert response.status_code == 200, response.text
        return response.json()["updated"]

    movies = {item["title"]: item for item in client.get("/api/v1/movies").json()["items"]}
    [show] = client.get("/api/v1/shows").json()["items"]
    assert listed() == ([["Up"], ["Lost"]], [])
    assert not movies["Up"]["kodi_hidden"] and not show["kodi_hidden"]

    assert hide("movies", movies["Up"]["id"], True) == 1
    assert hide("movies", movies["Up"]["id"], True) == 0
    assert hide("shows", show["id"], True) == 1
    assert listed() == ([[], []], ["Up (2009)", "Lost"])
    # The lists the pages show know at once, and so do the titles' own pages.
    assert {item["title"] for item in client.get("/api/v1/movies").json()["items"] if item["kodi_hidden"]} == {"Up"}
    assert client.get("/api/v1/shows").json()["items"][0]["kodi_hidden"]
    assert client.get("/api/v1/movies/14160").json()["kodi_hidden"] and client.get("/api/v1/shows/4607").json()["kodi_hidden"]
    hidden = client.get("/api/v1/kodi/hidden").json()
    assert [(item["title"], item["media_type"], item["resource_id"]) for item in hidden["titles"]] == [
        ("Lost", "shows", "4607"), ("Up", "movies", "14160")]

    assert hide("movies", movies["Up"]["id"], False) == 1
    assert listed() == ([["Up"], []], ["Lost"])

    # A hidden library hides all of it, whatever its titles say.
    library_id = movies["Up"]["library_id"]
    patched = client.patch(f"/api/v1/libraries/{library_id}", headers=headers, json={"kodi_hidden": True})
    assert patched.json()["kodi_hidden"]
    assert listed() == ([[], []], ["Up (2009)", "Lost"])
    assert [item["id"] for item in client.get("/api/v1/kodi/hidden").json()["libraries"]] == [library_id]
    # Renaming leaves it as it is.
    assert client.patch(f"/api/v1/libraries/{library_id}", headers=headers, json={"name": "Films"}).json()["kodi_hidden"]
    client.patch(f"/api/v1/libraries/{library_id}", headers=headers, json={"kodi_hidden": False})
    assert listed() == ([["Up"], []], ["Lost"])

    # Only someone signed in decides it, not a Kodi.
    client.cookies.clear()
    assert client.put("/api/v1/kodi/visibility", headers=kodi, json={
        "media_type": "movies", "ids": [movies["Up"]["id"]], "hidden": True}).status_code == 401
    assert client.get("/api/v1/kodi/hidden", headers=kodi).status_code == 401
