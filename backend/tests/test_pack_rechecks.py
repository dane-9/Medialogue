"""Checking completed season packs again records nothing new, and a busy database does not stop a scan."""

from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError

from app.db import session as db_session
from app.integrations.qbittorrent import TorrentObservation
from app.models.domain import AssociationType, Event, ParseEvidence, ReleaseScope, ReleaseState, ShowRelease, ShowReleaseTorrent
from tests.test_show_packs import (  # noqa: F401
    FakeQBitBehavior,
    client,
    configure,
    create_show_root,
    detail,
    episode_by_number,
    fake_tmdb,
    login,
    scan,
    wait_job,
)

pytestmark = pytest.mark.usefixtures("scratch_cwd", "write_lock_free")

PACK = "Dollface.S01.2160p.DSNP.WEB-DL.DDP5.1.H.265-HONE"


def add_pack(folder: Path) -> Path:
    pack = folder / PACK
    pack.mkdir(parents=True)
    for number in (1, 2, 3):
        (pack / f"Dollface.S01E{number:02d}.2160p.DSNP.WEB-DL.DDP5.1.H.265-HONE.mkv").write_bytes(b"x")
    return pack


def observed(info_hash: str, pack: Path) -> TorrentObservation:
    return TorrentObservation(
        info_hash=info_hash, name=PACK, progress=1.0, state="uploading", save_path=str(pack.parent),
        content_path=str(pack), category="shows", tags=(), tracker="https://tracker.example/announce",
        total_size=30_000, added_at=1_700_000_000, completed_at=1_700_000_100,
    )


def totals() -> dict[str, int]:
    async def read() -> dict[str, int]:
        async with db_session.async_session_factory() as db:
            return {
                "releases": await db.scalar(select(func.count()).select_from(ShowRelease).where(ShowRelease.raw_release_name == PACK)),
                "names": await db.scalar(select(func.count()).select_from(ParseEvidence)),
                "mapped": await db.scalar(
                    select(func.count()).select_from(Event).where(Event.event_type == "season_pack.mapped")
                ),
            }

    return asyncio.run(read())


def setup(client: TestClient, monkeypatch, root: Path, torrents: list[TorrentObservation]):  # noqa: F811
    from app.api import downloads as downloads_api
    from app.services import qbittorrent

    # Every poll goes through every torrent, as after ten minutes.
    monkeypatch.setattr(qbittorrent, "_FULL_REPROCESS_SECONDS", 0)
    headers = login(client)
    configure(client, headers)
    configured = create_show_root(client, headers, root)
    assert client.post("/api/v1/shows", headers=headers, json={"tmdb_id": 194764, "monitored": True}).status_code == 201
    scan(client, headers, configured["id"])
    qbit = client.post("/api/v1/download-clients", headers=headers, json={
        "name": "qbit", "url": "http://qbit.test:8080", "username": "media", "password": "secret",
        "scope": "shows", "category": "shows", "enabled": True, "poll_interval_seconds": 15,
    }).json()
    behavior = FakeQBitBehavior(torrents=torrents)
    monkeypatch.setitem(
        client.app.dependency_overrides, downloads_api.get_qbittorrent_client_factory, lambda: behavior.factory
    )

    def poll() -> None:
        response = client.post(f"/api/v1/download-clients/{qbit['id']}/poll", headers=headers)
        job = wait_job(client, response.json()["job_id"])
        assert job["status"] == "completed", job

    return headers, configured, poll


@pytest.mark.parametrize("always_full", [False, True])
def test_checking_a_shared_season_pack_again_records_nothing_new(client, monkeypatch, tmp_path, always_full):  # noqa: F811
    from app.services import torrent_reconciliation

    if always_full:
        async def never(*_args, **_kwargs):
            return False

        monkeypatch.setattr(torrent_reconciliation, "_show_torrent_unchanged", never)
    root = tmp_path / "shows"
    pack = add_pack(root / "Dollface")
    _headers, _configured, poll = setup(client, monkeypatch, root, [observed("a" * 40, pack), observed("b" * 40, pack)])
    poll()
    poll()
    settled = totals()
    poll()
    poll()
    assert totals() == settled
    show = detail(client)
    assert len({episode_by_number(show, number)["media"][0]["show_release_id"] for number in (1, 2, 3)}) == 1


def test_a_season_pack_leaves_no_current_release_without_files(client, monkeypatch, tmp_path):  # noqa: F811
    """Those were listed as seasons without a torrent in Replace Media and Backups."""

    from app.services.backup_coverage import archive_coverage
    from app.services.replacements import release_problems
    from app.services.shows import retire_empty_releases

    root = tmp_path / "shows"
    pack = add_pack(root / "Dollface")
    _headers, _configured, poll = setup(client, monkeypatch, root, [observed("a" * 40, pack)])
    poll()

    async def torrentless() -> tuple[int, int]:
        async with db_session.async_session_factory() as db:
            problems, _movies, _shows = await release_problems(db)
            return len(problems), (await archive_coverage(db))["no_torrent"]

    assert asyncio.run(torrentless()) == (0, 0)

    # Left by an older version: put right when Medialogue starts.
    async def old_leftover() -> int:
        async with db_session.async_session_factory() as db:
            for release in (await db.scalars(select(ShowRelease).where(ShowRelease.raw_release_name != PACK))).all():
                release.release_state = ReleaseState.CURRENT
            await db.flush()
            before = len((await release_problems(db))[0])
            assert await retire_empty_releases(db) == before
            await db.commit()
            return before

    assert asyncio.run(old_leftover()) == 3
    assert asyncio.run(torrentless()) == (0, 0)


def test_a_file_with_an_unknown_episode_number_gets_no_empty_release(client, monkeypatch, tmp_path):  # noqa: F811
    """Each check recorded one more, listed as a missing season in Replace Media."""

    from app.services.replacements import release_problems
    from app.services.shows import retire_empty_releases

    root = tmp_path / "shows"
    folder = root / "Dollface"
    folder.mkdir(parents=True)
    for number in (1, 2, 99):
        (folder / f"Dollface.S01E{number:02d}.2160p.DSNP.WEB-DL.DDP5.1.H.265-HONE.mkv").write_bytes(b"x")
    headers, configured, _poll = setup(client, monkeypatch, root, [])

    async def releases() -> list[tuple[str, str]]:
        async with db_session.async_session_factory() as db:
            rows = (await db.scalars(select(ShowRelease).order_by(ShowRelease.raw_release_name))).all()
            return [(row.raw_release_name[9:15], row.release_state.value) for row in rows]

    scan(client, headers, configured["id"])
    states = dict(asyncio.run(releases()))
    assert list(states) == ["S01E01", "S01E02"] and len(asyncio.run(releases())) == 2

    # A lost file keeps its record, so its release stays missing.
    next(folder.glob("*S01E02*")).unlink()
    for _ in range(4):
        scan(client, headers, configured["id"])

    async def leftovers() -> tuple[int, int]:
        async with db_session.async_session_factory() as db:
            known = await db.scalar(select(ShowRelease).where(ShowRelease.raw_release_name.contains("S01E01")))
            for name, snapshot in (("empty", {}), ("empty", {"incoming": False}), ("arriving", {"incoming": True})):
                db.add(ShowRelease(
                    show_id=known.show_id, season_id=known.season_id, raw_release_name=name,
                    release_scope=ReleaseScope.EPISODE, release_state=ReleaseState.MISSING, parse_snapshot=snapshot,
                ))
            await db.flush()
            retired = await retire_empty_releases(db)
            await db.commit()
            missing = (await db.scalars(select(ShowRelease.raw_release_name).where(
                ShowRelease.release_state == ReleaseState.MISSING).order_by(ShowRelease.raw_release_name))).all()
            assert [name[:8] for name in missing] == ["Dollface", "arriving"]
            return retired, len((await release_problems(db))[0])

    assert asyncio.run(leftovers())[0] == 2


def test_an_unchanged_season_pack_is_not_gone_through_again(client, monkeypatch, tmp_path):  # noqa: F811
    from app.services import shows

    root = tmp_path / "shows"
    pack = add_pack(root / "Dollface")
    _headers, _configured, poll = setup(client, monkeypatch, root, [observed("a" * 40, pack)])
    poll()
    poll()
    calls: list[str] = []
    original = shows.reconcile_show_directory

    async def counting(db, root, observation, **options):
        calls.append(observation.name)
        return await original(db, root, observation, **options)

    monkeypatch.setattr(shows, "reconcile_show_directory", counting)
    poll()
    assert calls == []
    # A file that went missing is still noticed.
    next(pack.glob("*S01E03*")).unlink()
    poll()
    poll()
    assert calls
    assert episode_by_number(detail(client), 3)["presence_state"] == "missing"


def test_the_same_pack_in_two_folders_keeps_two_releases(client, monkeypatch, tmp_path):  # noqa: F811
    root = tmp_path / "shows"
    first, second = add_pack(root / "Dollface"), add_pack(root / "Dollface 2019")
    _headers, _configured, poll = setup(client, monkeypatch, root, [observed("a" * 40, first), observed("b" * 40, second)])
    poll()
    poll()
    settled = totals()
    poll()
    assert totals() == settled
    media = episode_by_number(detail(client), 1)["media"]
    assert len(media) == 2 and len({item["show_release_id"] for item in media}) == 2


def locked() -> OperationalError:
    return OperationalError("UPDATE media_directories", {}, sqlite3.OperationalError("database is locked"))


def test_a_scan_tries_a_folder_again_when_the_database_is_busy(client, monkeypatch, tmp_path):  # noqa: F811
    from app.services import jobs, library_scan

    monkeypatch.setattr(jobs, "_LOCK_RETRY_SECONDS", 0)
    root = tmp_path / "shows"
    add_pack(root / "Dollface")
    (root / "Other").mkdir()
    (root / "Other" / "Dollface.S01E01.1080p.WEB-DL.H.264-X.mkv").write_bytes(b"x")
    headers, configured, _poll = setup(client, monkeypatch, root, [])
    original = library_scan.reconcile_show_directory
    failed: set[str] = set()

    async def busy_once(db, root, observation, **options):
        result = await original(db, root, observation, **options)
        if observation.name not in failed:
            failed.add(observation.name)
            raise locked()
        return result

    monkeypatch.setattr(library_scan, "reconcile_show_directory", busy_once)
    job = scan(client, headers, configured["id"])
    assert failed == {"Dollface", "Other"}
    assert job["summary"]["matched"] + job["summary"]["review"] == 2, job


def test_a_scan_that_stays_locked_out_says_so_plainly(client, monkeypatch, tmp_path):  # noqa: F811
    from app.services import jobs, library_scan

    monkeypatch.setattr(jobs, "_LOCK_RETRY_SECONDS", 0)
    root = tmp_path / "shows"
    add_pack(root / "Dollface")
    headers, configured, _poll = setup(client, monkeypatch, root, [])

    async def always_busy(*_args, **_kwargs):
        raise locked()

    monkeypatch.setattr(library_scan, "reconcile_show_directory", always_busy)
    response = client.post(f"/api/v1/storage-roots/{configured['id']}/scan", headers=headers)
    job = wait_job(client, response.json()["job_id"])
    assert job["status"] == "failed"
    assert "busy" in job["error"]["message"] and "SQL" not in job["error"]["message"]


def named(info_hash: str, path: Path, name: str) -> TorrentObservation:
    return replace(observed(info_hash, path), name=name)


@pytest.mark.parametrize("folder", ["Dollface.S01-S02.1080p.BluRay.x264-GRP", "Dollface.2019.Complete.Series.1080p.BluRay.x264-GRP"])
def test_a_torrent_of_several_seasons_belongs_to_each_of_them(client, monkeypatch, tmp_path, folder):  # noqa: F811
    root = tmp_path / "shows"
    for season in (1, 2):
        (root / folder / f"Season {season}").mkdir(parents=True)
        for number in (1, 2):
            (root / folder / f"Season {season}" / f"Dollface.S0{season}E0{number}.1080p.BluRay.x264-GRP.mkv").write_bytes(b"x")
    _headers, _configured, poll = setup(client, monkeypatch, root, [named("a" * 40, root / folder, folder)])
    poll()
    for season in detail(client)["seasons"]:
        media = [item for episode in season["episodes"] for item in episode["media"]]
        assert len(media) == 2
        assert all(item["torrent_status"]["present_torrent_count"] == 1 for item in media)


def test_episode_torrents_belong_to_files_a_scan_found_first(client, monkeypatch, tmp_path):  # noqa: F811
    folder = tmp_path / "shows" / "Dollface (2019)"
    folder.mkdir(parents=True)
    files = [folder / f"Dollface.S01E0{number}.1080p.BluRay.x264-GRP.mkv" for number in (1, 2)]
    for file in files:
        file.write_bytes(b"x")
    _headers, _configured, poll = setup(
        client, monkeypatch, tmp_path / "shows", [named(str(index) * 40, file, file.stem) for index, file in enumerate(files)]
    )
    poll()
    poll()
    show = detail(client)
    for number in (1, 2):
        media = episode_by_number(show, number)["media"]
        # Its own torrent only, not the one of the other episode.
        assert [(item["torrent_status"]["torrent_count"], item["torrent_status"]["present_torrent_count"]) for item in media] == [(1, 1)]

    async def waiting() -> int:
        async with db_session.async_session_factory() as db:
            return await db.scalar(select(func.count()).select_from(ShowReleaseTorrent).where(
                ShowReleaseTorrent.association_type == AssociationType.INCOMING
            ))

    assert asyncio.run(waiting()) == 0
