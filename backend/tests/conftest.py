import asyncio
import inspect
import os
import sqlite3

import pytest

# Live folder watching holds directory handles open (on Windows that blocks
# deleting a test's temporary media folders). Tests drive it directly instead.
os.environ.setdefault("MEDIALOGUE_WATCH_MEDIA_FOLDERS", "false")
# Tests change the database directly between requests; sharing computed
# results would hide those changes. One test turns it on to check it.
os.environ.setdefault("MEDIALOGUE_REPLACEMENT_RESULTS_SECONDS", "0")


@pytest.fixture
def scratch_cwd(tmp_path, monkeypatch):
    """Run in a per-test temp directory.

    Tests that build fake media roots under ``Path.cwd()`` would otherwise
    leave them in ``backend/`` whenever cleanup fails (a locked file on
    Windows, an interrupted run), and those leftovers end up committed.
    """

    monkeypatch.chdir(tmp_path)
    return tmp_path


#: What a fake qBittorrent, indexer, TMDB or Plex is asked over the network.
_SERVICE_CALLS = (
    "health", "list_categories", "list_torrents", "get_torrent", "add_torrent", "add_url", "remove_torrent",
    "start_torrents", "recheck_torrents", "export_torrent", "get_torrent_recovery_snapshot", "fetch_torrent",
    "search_movie", "get_movie", "search_show", "get_show", "get_season", "library_snapshot",
)


@pytest.fixture
def write_lock_free(request, monkeypatch):
    """Fail when the app waits on the disk or a service while it holds SQLite's one write lock.

    Every other save in the app would wait just as long. Each disk check run in
    a thread, and each call to a fake service of the test's module, first saves
    something from another connection. That also shows up work that read inside
    a transaction before the wait: SQLite refuses its next write at once.
    """

    from app.db import session as db_session  # after the settings above

    held: list[str] = []
    in_thread = asyncio.to_thread

    def save_something() -> None:
        other = sqlite3.connect(db_session.engine.url.database, isolation_level=None, timeout=2)
        try:
            other.execute("BEGIN IMMEDIATE")
            version = other.execute("PRAGMA user_version").fetchone()[0]
            other.execute(f"PRAGMA user_version = {version + 1}")
            other.execute("COMMIT")
        finally:
            other.close()

    async def check(name: str) -> None:
        try:
            await in_thread(save_something)
        except sqlite3.OperationalError as exc:
            held.append(f"{name}: {exc}")

    async def checked_to_thread(function, /, *args, **kwargs):
        await check(getattr(function, "__qualname__", repr(function)))
        return await in_thread(function, *args, **kwargs)

    def checked(owner: type, name: str):
        original = owner.__dict__[name]

        async def call(self, *args, **kwargs):
            await check(f"{owner.__name__}.{name}")
            return await original(self, *args, **kwargs)

        return call

    monkeypatch.setattr(asyncio, "to_thread", checked_to_thread)
    for owner in {item for item in vars(request.module).values() if isinstance(item, type)}:
        if owner.__module__.startswith("tests."):
            for name in _SERVICE_CALLS:
                if inspect.iscoroutinefunction(owner.__dict__.get(name)):
                    monkeypatch.setattr(owner, name, checked(owner, name))
    yield held
    assert held == []
