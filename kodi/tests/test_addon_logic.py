"""The add-on's decisions: what to scan, remove, correct and restore."""

import sqlite3

import pytest
from medialogue import editions, match, watched
from medialogue.client import clean_url
from medialogue.paths import normalize, server_of
from medialogue.plan import make_plan

DAV = "dav://192.168.0.130:16000"
ROOTS = {"m": f"{DAV}/Movies/Movies/", "s": f"{DAV}/Shows/Shows/"}


def library(movies=(), shows=(), unavailable=()):
    return {
        "roots": [{"id": root, "name": root, "kind": kind, "available": root not in unavailable}
                  for root, kind in (("m", "movies"), ("s", "shows"))],
        "movies": [{"title": title, "year": None, "tmdb_id": tmdb, "folders": [{"root": "m", "name": name} for name in names]}
                   for title, tmdb, *names in movies],
        "shows": [{"title": title, "year": None, "tmdb_id": tmdb, "folders": [
            {"root": "s", "name": name, "files": [{"path": path, "episodes": numbers} for path, numbers in files.items()]}
            for name, files in folders.items()]} for title, tmdb, folders in shows],
    }


def movie(number, tmdb, *files, **state):
    files = [f"{DAV}/Movies/Movies/{file}" if "://" not in file else file for file in files]
    return {"id": number, "title": f"movie {number}", "tmdb": tmdb, "file": files[-1], "files": files,
            "playcount": 0, "lastplayed": "", "position": 0, "total": 0, **state}


def episode(number, show, season, numbered, file, **state):
    return {"id": number, "show": show, "season": season, "episode": numbered, "file": f"{DAV}/Shows/Shows/{file}",
            "playcount": 0, "lastplayed": "", "position": 0, "total": 0, **state}


def show(number, tmdb, path):
    return {"id": number, "title": f"show {number}", "tmdb": tmdb, "path": f"{DAV}/Shows/Shows/{path}/"}


def kodi(movies=(), shows=(), episodes=()):
    return {"movies": list(movies), "shows": list(shows), "episodes": list(episodes)}


def removed(plan):
    return {(item["kind"], item["id"]) for item in plan.removals}


@pytest.mark.parametrize("path", [
    f"{DAV}/Movies/Lilo%20&%20Stitch%20(2002)/",
    "dav://192.168.0.130:16000/Movies/Lilo%20%26%20Stitch%20%282002%29",
    "DAV://user:pa%40ss@192.168.0.130:16000/Movies/Lilo%20&%20Stitch%20(2002)|auth=x",
])
def test_one_folder_is_recognised_however_it_is_written(path):
    assert normalize(path) == f"{DAV}/Movies/Lilo & Stitch (2002)"


def test_other_protocols_are_not_decoded_and_discs_resolve_to_their_folder():
    assert normalize("smb://NAS/Movies/100%25 Wolf/a.mkv") == "smb://nas/Movies/100%25 Wolf/a.mkv"
    assert normalize("bluray://dav%3a%2f%2fnas%3a80%2fMovies%2fUp%2520(2009)%2f/BDMV/PLAYLIST/1.mpls") == "dav://nas:80/Movies/Up (2009)"
    assert normalize("stack://C:\\M\\Up\\1.avi , C:\\M\\Up\\2.avi") == "C:/M/Up/1.avi"
    assert server_of(ROOTS["m"]) == DAV
    assert server_of("C:\\Movies\\") == ""


def test_a_library_in_step_needs_nothing():
    plan = make_plan(
        library([("Up", 1, "Up (2009)")], [("Lost", 5, {"Lost": {"S01/e1.mkv": ["1x1"], "extra.mkv": []}})]),
        kodi([movie(1, 1, "Up%20(2009)/up.mkv")], [show(2, 5, "Lost")], [episode(3, 2, 1, 1, "Lost/S01/e1.mkv")]), ROOTS)
    assert plan.empty and not plan.waiting


def test_added_titles_are_scanned_and_removed_ones_go():
    plan = make_plan(
        library([("Up", 1, "Up")], [("Lost", 5, {"Lost": {"e1.mkv": ["1x1"], "e2.mkv": ["1x2"]}})]),
        kodi([movie(1, 9, "Old/old.mkv"), movie(2, 8, "smb://nas/Other/x/x.mkv")],
             [show(2, 5, "Lost"), show(3, 6, "Gone")],
             [episode(1, 2, 1, 1, "Lost/e1.mkv"), episode(2, 3, 1, 1, "Gone/e1.mkv")]), ROOTS)
    assert plan.scans == {("m", "Up"): "Up", ("s", "Lost"): "Lost"}
    # The movie outside Medialogue's folders is left alone.
    assert removed(plan) == {("movie", 1), ("episode", 2), ("show", 3)}


def test_an_upgrade_removes_the_old_copy_and_scans_the_new_one():
    plan = make_plan(library([("Up", 1, "Up.2160p")]), kodi([movie(1, 1, "Up.1080p/a.mkv", "Up.2160p/b.mkv")]), ROOTS)
    # Kodi filed both under one entry, so the copy that stays has to be scanned again.
    assert removed(plan) == {("movie", 1)}
    assert plan.scans == {("m", "Up.2160p"): "Up"}


def test_an_entry_with_a_version_outside_the_synced_folders_is_never_removed():
    plan = make_plan(library(), kodi([movie(1, 1, "Up/a.mkv", "smb://nas/Other/Up/b.mkv")]), ROOTS)
    assert not plan.removals and not plan.waiting


def test_a_wrong_match_is_corrected():
    plan = make_plan(
        library([("Up", 1, "Up")], [("Fallout", 7, {"Fallout": {"e1.mkv": ["1x1"]}})]),
        kodi([movie(1, 99, "Up/up.mkv")], [show(2, 70, "Fallout")], [episode(3, 2, 1, 1, "Fallout/e1.mkv")]), ROOTS)
    assert [(fix["kind"], fix["id"], fix["tmdb"]) for fix in plan.fixes] == [("movie", 1, 1), ("show", 2, 7)]


def test_an_unreadable_media_folder_changes_nothing():
    plan = make_plan(library(unavailable=("m",)), kodi([movie(1, 1, "Up/up.mkv"), movie(2, 2, "Us/us.mkv")]), ROOTS)
    assert plan.empty and not plan.waiting


def test_many_removals_at_once_wait_for_a_yes():
    many = [movie(number, number, f"M{number}/a.mkv") for number in range(1, 41)]
    wanted = library([("M", number, f"M{number}") for number in range(21, 41)])
    plan = make_plan(wanted, kodi(many), ROOTS)
    assert not plan.removals and len(plan.waiting) == 20 and not plan.scans

    keys = [item["key"] for item in plan.waiting]
    assert len(make_plan(wanted, kodi(many), ROOTS, approved=keys).removals) == 20
    kept = make_plan(wanted, kodi(many), ROOTS, keep=keys)
    assert kept.empty and not kept.waiting


def test_titles_hidden_in_medialogue_go_without_asking():
    many = [movie(number, number, f"M{number}/a.mkv") for number in range(1, 41)]
    lost = [episode(number, 2, 1, number, f"Lost/{number}.mkv") for number in range(1, 80)]
    everything = kodi(many, [show(2, 5, "Lost")], lost)
    wanted = library([("M", number, f"M{number}") for number in range(21, 41)])
    wanted["hidden"] = [{"root": "m", "name": f"M{number}"} for number in range(1, 21)] + [{"root": "s", "name": "Lost"}]
    plan = make_plan(wanted, everything, ROOTS)
    assert len(removed(plan)) == 20 + 79 + 1 and ("show", 2) in removed(plan)
    assert not plan.waiting and not plan.scans

    # Also when the person once chose to keep them on this Kodi.
    keep = [item["key"] for item in plan.removals]
    assert removed(make_plan(wanted, everything, ROOTS, keep=keep)) == removed(plan)

    # Others that go at the same time are still asked about.
    wanted["movies"] = wanted["movies"][15:]
    plan = make_plan(wanted, everything, ROOTS)
    assert len(plan.waiting) == 15 and len(removed(plan)) == 100


def test_a_hidden_title_keeps_what_you_watched_for_when_it_returns():
    memory = {}
    watched.update(memory, kodi([movie(1, 603, "Up/a.mkv", playcount=1)]))
    assert watched.update(memory, kodi()) == []
    restored = watched.update(memory, kodi([movie(7, 603, "Up/a.mkv")]))
    assert [(kind, number, state["playcount"]) for kind, number, state, _ in restored] == [("movie", 7, 1)]


def test_an_emptied_medialogue_does_not_empty_kodi():
    plan = make_plan(library(), kodi([movie(1, 1, "A/a.mkv"), movie(2, 2, "B/b.mkv")],
                                     [show(2, 5, "Lost")], [episode(1, 2, 1, 1, "Lost/1.mkv"), episode(2, 2, 1, 2, "Lost/2.mkv")]), ROOTS)
    assert not plan.removals
    assert len(plan.waiting) == 4


def test_a_new_server_address_replaces_the_old_entries_without_asking():
    old = [movie(number, number, f"dav://192.168.0.243:8080/Movies/M{number}/a.mkv") for number in range(1, 41)]
    plan = make_plan(library([("M", number, f"M{number}") for number in range(1, 41)]), kodi(old), ROOTS,
                     retired=["dav://192.168.0.243:8080/Movies/"])
    assert len(plan.removals) == 40 and not plan.waiting and len(plan.scans) == 40


def test_what_you_watched_moves_to_the_upgraded_file():
    memory = {}
    assert watched.update(memory, kodi([movie(1, 603, "Old/a.mkv", playcount=2, lastplayed="2025-01-02 03:04:05")])) == []
    restored = watched.update(memory, kodi([movie(4, 603, "New/b.mkv")]))
    assert [(kind, number, state["playcount"], state["lastplayed"]) for kind, number, state, _ in restored] == [
        ("movie", 4, 2, "2025-01-02 03:04:05")]


def test_marking_unwatched_by_hand_sticks():
    memory = {}
    watched.update(memory, kodi([movie(1, 603, "Old/a.mkv", playcount=1)]))
    assert watched.update(memory, kodi([movie(1, 603, "Old/a.mkv")])) == []
    assert memory == {}


def test_a_wrongly_matched_file_does_not_leave_its_state_on_the_wrong_title():
    memory = {}
    watched.update(memory, kodi([movie(1, 99, "Up/a.mkv", playcount=1)]))
    watched.update(memory, kodi([movie(1, 1, "Up/a.mkv", playcount=1)]))
    assert list(memory) == ["m:1"]


def test_episodes_are_remembered_by_show_and_number():
    memory = {}
    watched.update(memory, kodi([], [show(1, 5, "Lost")], [episode(1, 1, 1, 2, "Lost/old.mkv", position=300, total=1200)]))
    restored = watched.update(memory, kodi([], [show(9, 5, "Lost")], [episode(8, 9, 1, 2, "Lost/new.mkv")]))
    assert [(kind, number, state["position"]) for kind, number, state, _ in restored] == [("episode", 8, 300)]


def test_media_folders_are_found_by_what_is_in_them():
    wanted = match.wanted_names(library([("A", 1, "A"), ("B", 2, "B")], [("Lost", 5, {"Lost": {"1.mkv": ["1x1"]}})]))
    found = match.best_matches(wanted, {"dav://x/Cartoons/": {"Z"}, "dav://x/Movies/": {"A", "B", "C"}, "dav://x/Shows/": {"Lost"}})
    assert {root: path for root, (path, _) in found.items()} == {"m": "dav://x/Movies/", "s": "dav://x/Shows/"}
    assert match.library_places(kodi([movie(1, 1, "A/a.mkv")], [show(1, 5, "Lost")])) == {ROOTS["m"]: 1, ROOTS["s"]: 1}
    assert match.library_places(kodi([movie(1, 1, "x")  | {"files": ["C:\\Movies\\A\\a.mkv"]}])) == {"C:\\Movies\\": 1}


def test_skin_playlists_for_another_address_are_reported():
    values = [f"{DAV}/Movies/Movies/", f"{DAV}/Shows/", "dav://192.168.0.243:16000/Movies/Movies/"]
    assert match.unreachable_playlist_paths(values, ROOTS.values()) == ["dav://192.168.0.243:16000/Movies/Movies/"]


def test_an_address_typed_with_a_remote_gets_its_protocol():
    assert clean_url(" 192.168.0.5:8000/ ") == "http://192.168.0.5:8000"
    assert clean_url("https://media.example/") == "https://media.example"


THEATRICAL, SPECIAL = f"{DAV}/Movies/Movies/Aliens/a.mkv", f"{DAV}/Movies/Movies/Aliens.SE/b.mkv"


def with_versions(number, tmdb, default, **counts):
    """A movie with several files: {file: times watched}."""
    states = {file: {"playcount": count, "lastplayed": "", "position": 0, "total": 0} for file, count in counts["files"].items()}
    return {**movie(number, tmdb, *states), **states[default], "file": default, "versions": states}


def test_the_plan_says_which_edition_each_file_is():
    wanted = library([("Aliens", 679, "Aliens", "Aliens.SE")])
    wanted["movies"][0]["folders"][1]["edition"] = "Special Edition"
    plan = make_plan(wanted, kodi([movie(1, 679, THEATRICAL, SPECIAL, "dav://elsewhere/c.mkv")]), ROOTS)
    assert plan.editions == {THEATRICAL: None, SPECIAL: "Special Edition"}


def test_another_edition_starts_unwatched_and_the_first_keeps_its_state():
    memory, names = {}, {THEATRICAL: None, SPECIAL: "Special Edition"}
    watched.update(memory, kodi([with_versions(1, 679, THEATRICAL, files={THEATRICAL: 3})]), editions=names)
    both = with_versions(1, 679, SPECIAL, files={THEATRICAL: 3, SPECIAL: 0})
    assert watched.update(memory, kodi([both]), editions=names) == []
    # Removed and scanned again, which loses both states in Kodi.
    again = with_versions(2, 679, SPECIAL, files={THEATRICAL: 0, SPECIAL: 0})
    [(kind, number, state, file)] = watched.update(memory, kodi([again]), editions=names)
    assert (kind, number, state["playcount"], file) == ("movie", 2, 3, THEATRICAL)


def test_an_upgrade_of_one_edition_takes_over_that_editions_state():
    memory, better = {}, f"{DAV}/Movies/Movies/Aliens.SE.2160p/c.mkv"
    old = with_versions(1, 679, SPECIAL, files={THEATRICAL: 0, SPECIAL: 2})
    names = {THEATRICAL: None, SPECIAL: "Special Edition", better: "Special Edition"}
    watched.update(memory, kodi([old]), editions=names)
    new = with_versions(2, 679, better, files={THEATRICAL: 0, better: 0})
    [(_, _, state, file)] = watched.update(memory, kodi([new]), editions=names)
    assert (state["playcount"], file) == (2, None)


def kodi_database(tmp_path):
    path = tmp_path / "MyVideos149.db"
    db = sqlite3.connect(path)
    db.executescript(f"""
        CREATE TABLE path (idPath INTEGER PRIMARY KEY, strPath TEXT);
        CREATE TABLE files (idFile INTEGER PRIMARY KEY, idPath INTEGER, strFilename TEXT);
        CREATE TABLE videoversion (idFile INTEGER PRIMARY KEY, idMedia INTEGER, media_type TEXT, itemType INTEGER, idType INTEGER);
        CREATE TABLE videoversiontype (id INTEGER PRIMARY KEY, name TEXT, owner INTEGER, itemType INTEGER);
        INSERT INTO videoversiontype VALUES (40400, 'Standaardeditie', 0, 1), (40407, 'Regieversie', 0, 1), (40800, '', 0, 1);
        INSERT INTO path VALUES (1, '{DAV}/Movies/Movies/Aliens/'), (2, '{DAV}/Movies/Movies/Aliens.SE/');
        INSERT INTO files VALUES (1, 1, 'a.mkv'), (2, 2, 'b.mkv');
        INSERT INTO videoversion VALUES (1, 1, 'movie', 1, 40400), (2, 1, 'movie', 1, 40400);
    """)
    db.commit()
    return path, db


def labels(db):
    return [name for name, in db.execute(
        "SELECT name FROM videoversion JOIN videoversiontype ON id = idType ORDER BY idFile")]


def test_versions_get_medialogues_edition_and_lose_it_again(tmp_path):
    path, db = kodi_database(tmp_path)
    both = {THEATRICAL: "Director's Cut", SPECIAL: "Rogue Cut"}
    changed = editions.apply(both, {}, path)
    # Kodi's own version where it has one, in whatever language Kodi is.
    assert labels(db) == ["Regieversie", "Rogue Cut"] and len(changed) == 2
    assert editions.apply(both, both, path) == []
    editions.apply({**both, SPECIAL: None}, both, path)
    assert labels(db) == ["Regieversie", "Standaardeditie"]
    # Not one Medialogue named, so named by hand in Kodi: left alone.
    editions.apply({THEATRICAL: None, SPECIAL: None}, {}, path)
    assert labels(db) == ["Regieversie", "Standaardeditie"]


def test_an_unknown_database_is_not_changed(tmp_path):
    path, db = kodi_database(tmp_path)
    with pytest.raises(editions.EditionError):
        editions.apply({"dav://elsewhere/x.mkv": "Rogue Cut"}, {}, path)
    db.execute("ALTER TABLE videoversion RENAME COLUMN idType TO other")
    with pytest.raises(editions.EditionError):
        editions.apply({SPECIAL: "Rogue Cut"}, {}, path)
    assert db.execute("SELECT count(*) FROM videoversiontype").fetchone() == (3,)
