"""Regression checks for the single current clean-install Alembic baseline."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile

import pytest
from sqlalchemy import create_engine, inspect


def _backend_dir() -> Path:
    return Path(__file__).parents[1]


def test_upgrade_head_on_fresh_sqlite_database_matches_current_schema() -> None:
    backend_dir = _backend_dir()
    database_path = Path(tempfile.mktemp(prefix="medialogue-migrations-", suffix=".db", dir=backend_dir))
    database_url = f"sqlite:///{database_path}"
    environment = {**os.environ, "MEDIALOGUE_DATABASE_URL": database_url}
    try:
        completed = subprocess.run(
            ["alembic", "-c", str(backend_dir / "alembic.ini"), "upgrade", "head"],
            cwd=backend_dir,
            env=environment,
            capture_output=True,
            text=True,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr

        engine = create_engine(database_url)
        try:
            inspector = inspect(engine)
            tables = set(inspector.get_table_names())
            download_client_columns = {column["name"] for column in inspector.get_columns("download_clients")}
            media_directory_columns = {column["name"]: column for column in inspector.get_columns("media_directories")}
            torrent_columns = {column["name"]: column for column in inspector.get_columns("torrents")}
            movie_columns = {column["name"] for column in inspector.get_columns("movies")}
            movie_release_columns = {column["name"] for column in inspector.get_columns("movie_releases")}
            show_columns = {column["name"] for column in inspector.get_columns("shows")}
            storage_root_columns = {column["name"] for column in inspector.get_columns("storage_roots")}
            discovery_columns = {column["name"] for column in inspector.get_columns("media_discoveries")}
            schedule_columns = {column["name"] for column in inspector.get_columns("schedules")}
            job_columns = {column["name"] for column in inspector.get_columns("jobs")}
            job_indexes = {index["name"] for index in inspector.get_indexes("jobs")}
            tracker_health_columns = {
                column["name"] for column in inspector.get_columns("torrent_tracker_observations")
            }
            tracker_health_indexes = {
                index["name"] for index in inspector.get_indexes("torrent_tracker_observations")
            }
            torrent_observation_columns = {
                column["name"] for column in inspector.get_columns("torrent_client_observations")
            }
            upgrade_candidate_columns = {
                column["name"] for column in inspector.get_columns("upgrade_candidates")
            }
        finally:
            engine.dispose()
    finally:
        if engine is not None:
            engine.dispose()
        database_path.unlink(missing_ok=True)

    assert {
        "movies",
        "shows",
        "problems",
        "events",
        "jobs",
        "plex_configurations",
        "tmdb_configurations",
        "download_clients",
        "storage_roots",
        "media_directories",
        } <= tables
    assert "media_discoveries" in tables
    assert "libraries" in tables
    assert {"library_id", "category"} <= storage_root_columns
    assert "library_id" in movie_columns and "library_id" in show_columns
    assert "confirmation_nonces" in tables
    assert "release_blocklist" in tables
    assert "discovery_mode" in storage_root_columns
    assert {
        "last_health_checked_at",
        "last_success_at",
        "latency_ms",
        "last_error",
    } <= download_client_columns
    assert media_directory_columns["storage_root_id"]["nullable"] is True
    assert "BIGINT" in str(torrent_columns["total_size"]["type"]).upper()
    assert "poster_ref" in movie_columns
    assert "poster_ref" in show_columns
    assert "edition_override_active" in movie_release_columns
    assert {"edition_override_active", "manual_edition_override"} <= discovery_columns
    assert {"last_started_at", "last_finished_at", "next_run_at", "last_status", "last_duration_ms"} <= schedule_columns
    assert "schedule_id" in job_columns
    assert {"ix_jobs_created", "uq_jobs_active_schedule"} <= job_indexes
    assert {"endpoint_key", "health_state", "terminal_confirmed", "last_success_at"} <= tracker_health_columns
    assert "ix_torrent_tracker_active_state" in tracker_health_indexes
    assert {
        "download_speed",
        "upload_speed",
        "eta_seconds",
        "amount_left",
        "ratio",
        "seeds",
        "seeds_total",
        "leeches",
        "leeches_total",
        "availability",
    } <= torrent_observation_columns
    assert {
        "execution_state",
        "submitted_info_hash",
        "selected_download_client_id",
        "torrent_id",
        "incoming_release_ids",
        "cleanup_completed_at",
        "search_results",
    } <= upgrade_candidate_columns


def test_upgrade_head_offline_sql_generation_succeeds() -> None:
    backend_dir = _backend_dir()
    environment = {**os.environ, "MEDIALOGUE_DATABASE_URL": "sqlite:///offline-migration-check.db"}
    completed = subprocess.run(
        ["alembic", "-c", str(backend_dir / "alembic.ini"), "upgrade", "head", "--sql"],
        cwd=backend_dir,
        env=environment,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "CREATE TABLE download_clients" in completed.stdout
    assert "CREATE TABLE tmdb_configurations" in completed.stdout
    assert "CREATE TABLE plex_configurations" in completed.stdout
    assert "INSERT INTO alembic_version" in completed.stdout
    assert "'0007'" in completed.stdout


def test_migration_history_is_the_fresh_baseline_then_linear_revisions() -> None:
    backend_dir = _backend_dir()
    versions_dir = backend_dir / "alembic" / "versions"
    migrations = sorted(path for path in versions_dir.glob("*.py") if path.name != "__init__.py")
    assert [path.name for path in migrations] == [
        "0001_fresh_baseline.py", "0002_ui_selections.py", "0003_release_identity_confidence.py",
        "0004_upgrade_search_marks.py", "0005_remove_wrong_title_upgrades.py", "0006_indexer_tracker_hosts.py",
        "0007_ignored_folders.py", "0008_libraries.py", "0009_custom_filters.py",
        "0010_one_record_per_folder.py", "0011_upgrade_candidate_picked_at.py", "0012_discovery_selected_at.py", "0013_title_blocklist.py",
        "0014_upgrade_snoozes.py", "0015_kodi_devices.py", "0016_more_movie_editions.py",
        "0017_lookup_indexes.py", "0018_kodi_hidden.py",
    ]

    baseline = migrations[0].read_text(encoding="utf-8")
    assert 'revision = "0001"' in baseline
    assert "down_revision = None" in baseline
    assert "Base.metadata.create_all" in baseline
    # The baseline creates every current model, so later revisions must also
    # apply cleanly on top of a database that already has their tables.
    later = migrations[1].read_text(encoding="utf-8")
    assert 'down_revision = "0001"' in later
    assert "IF NOT EXISTS" in later


def test_an_existing_movie_release_gains_its_confidence_column(tmp_path) -> None:
    import sqlite3

    backend_dir = _backend_dir()
    database_path = tmp_path / "old.db"
    environment = {**os.environ, "MEDIALOGUE_DATABASE_URL": f"sqlite:///{database_path}"}

    def alembic(*arguments: str) -> None:
        done = subprocess.run(["alembic", "-c", str(backend_dir / "alembic.ini"), *arguments],
                              cwd=backend_dir, env=environment, capture_output=True, text=True)
        assert done.returncode == 0, done.stdout + done.stderr

    alembic("upgrade", "head")
    alembic("downgrade", "0002")
    connection = sqlite3.connect(database_path)
    now = "2026-01-01 00:00:00"
    for release_id, snapshot in (("a", '{"identity_confidence": 0.75}'), ("b", "{}")):
        connection.execute(
            "INSERT INTO movie_releases (id, movie_id, raw_release_name, release_state, first_seen_at, "
            "edition_override_active, parse_snapshot, created_at, updated_at) VALUES (?, 'm', 'R', 'CURRENT', ?, 0, ?, ?, ?)",
            (release_id, now, snapshot, now, now),
        )
    connection.commit()
    connection.close()

    alembic("upgrade", "head")
    connection = sqlite3.connect(database_path)
    rows = dict(connection.execute("SELECT id, identity_confidence FROM movie_releases").fetchall())
    connection.close()
    assert rows == {"a": 0.75, "b": None}


def test_0016_gives_existing_movies_the_newly_known_editions(tmp_path) -> None:
    import sqlite3

    backend_dir = _backend_dir()
    database_path = tmp_path / "old.db"
    environment = {**os.environ, "MEDIALOGUE_DATABASE_URL": f"sqlite:///{database_path}"}

    def alembic(*arguments: str) -> None:
        done = subprocess.run(["alembic", "-c", str(backend_dir / "alembic.ini"), *arguments],
                              cwd=backend_dir, env=environment, capture_output=True, text=True)
        assert done.returncode == 0, done.stdout + done.stderr

    alembic("upgrade", "0015")
    connection = sqlite3.connect(database_path)
    now = "2026-01-01 00:00:00"
    for release_id, name, override in (("a", "Mr.and.Mrs.Smith.2005.DC.1080p.BluRay-GRP", 0), ("b", "Heat.1995.1080p.BluRay-GRP", 0),
                                       ("c", "Troy.2004.DC.1080p.BluRay-GRP", 1)):
        connection.execute(
            "INSERT INTO movie_releases (id, movie_id, raw_release_name, release_state, first_seen_at, "
            "edition_override_active, parse_snapshot, created_at, updated_at) VALUES (?, 'm', ?, 'CURRENT', ?, ?, '{\"kept\": 1}', ?, ?)",
            (release_id, name, now, override, now, now),
        )
    connection.commit()
    connection.close()

    alembic("upgrade", "head")
    connection = sqlite3.connect(database_path)
    rows = dict(connection.execute("SELECT id, effective_edition FROM movie_releases").fetchall())
    [snapshot] = connection.execute("SELECT parse_snapshot FROM movie_releases WHERE id = 'a'").fetchone()
    connection.close()
    # "c" was set to no edition by hand.
    assert rows == {"a": "Director's Cut", "b": None, "c": None}
    assert '"kept": 1' in snapshot


def test_0017_creates_the_same_lookup_indexes_as_the_models(tmp_path) -> None:
    import sqlite3

    backend_dir = _backend_dir()
    database_path = tmp_path / "old.db"
    environment = {**os.environ, "MEDIALOGUE_DATABASE_URL": f"sqlite:///{database_path}"}

    def indexes() -> dict[str, str]:
        connection = sqlite3.connect(database_path)
        rows = connection.execute("SELECT name, sql FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL").fetchall()
        connection.close()
        return {name: " ".join(sql.replace("IF NOT EXISTS ", "").split()) for name, sql in rows}

    def alembic(*arguments: str) -> None:
        done = subprocess.run(["alembic", "-c", str(backend_dir / "alembic.ini"), *arguments],
                              cwd=backend_dir, env=environment, capture_output=True, text=True)
        assert done.returncode == 0, done.stdout + done.stderr

    alembic("upgrade", "head")  # 0001 creates them from the models
    from_models = indexes()
    alembic("downgrade", "0016")
    assert len(from_models) - len(indexes()) == 8
    alembic("upgrade", "head")
    assert indexes() == from_models


def test_a_database_created_before_ui_selections_gains_the_table(tmp_path) -> None:
    """Existing installs were created by 0001 without the table; 0002 adds it."""

    backend_dir = _backend_dir()
    database_path = tmp_path / "old.db"
    database_url = f"sqlite:///{database_path}"
    environment = {**os.environ, "MEDIALOGUE_DATABASE_URL": database_url}
    upgraded = subprocess.run(["alembic", "-c", str(backend_dir / "alembic.ini"), "upgrade", "head"],
                              cwd=backend_dir, env=environment, capture_output=True, text=True)
    assert upgraded.returncode == 0, upgraded.stdout + upgraded.stderr
    engine = create_engine(database_url)
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("DROP TABLE ui_selections")
            connection.exec_driver_sql("UPDATE alembic_version SET version_num = '0001'")
    finally:
        engine.dispose()
    again = subprocess.run(["alembic", "-c", str(backend_dir / "alembic.ini"), "upgrade", "head"],
                           cwd=backend_dir, env=environment, capture_output=True, text=True)
    assert again.returncode == 0, again.stdout + again.stderr
    engine = create_engine(database_url)
    try:
        assert "ui_selections" in inspect(engine).get_table_names()
    finally:
        engine.dispose()


def test_online_sqlite_migrations_use_installed_aiosqlite_driver() -> None:
    backend_dir = _backend_dir()
    source = (backend_dir / "alembic" / "env.py").read_text(encoding="utf-8")
    assert "async_engine_from_config" in source
    assert 'configuration["sqlalchemy.url"] = get_settings().database_url' in source
    assert "await connection.run_sync" in source


def test_0010_merges_duplicate_folder_records_before_making_the_path_unique() -> None:
    import uuid

    from sqlalchemy import text
    from sqlalchemy.orm import Session

    from app.models.domain import (
        AssociationType, MediaDirectory, MediaFile, Movie, MovieRelease, MovieReleaseTorrent, ReleaseState, Torrent,
    )

    backend_dir = _backend_dir()
    database_path = Path(tempfile.mktemp(prefix="medialogue-0010-", suffix=".db", dir=backend_dir))
    database_url = f"sqlite:///{database_path}"
    environment = {**os.environ, "MEDIALOGUE_DATABASE_URL": database_url}

    def alembic(*args: str) -> None:
        completed = subprocess.run(["alembic", "-c", str(backend_dir / "alembic.ini"), *args], cwd=backend_dir,
                                   env=environment, capture_output=True, text=True)
        assert completed.returncode == 0, completed.stdout + completed.stderr

    engine = None
    try:
        alembic("upgrade", "0009")
        engine = create_engine(database_url)
        with engine.begin() as connection:
            # A database from before 0010: the folder path is not unique yet.
            connection.execute(text("DROP INDEX IF EXISTS uq_media_directories_resolved_path"))
            connection.execute(text("DROP INDEX IF EXISTS uq_torrent_observations_torrent_client"))
        with Session(engine) as session:
            library_id = session.execute(text("SELECT id FROM libraries WHERE kind = 'MOVIES' LIMIT 1")).scalar()
            movie = Movie(library_id=uuid.UUID(library_id), title="Backrooms", sort_title="backrooms", year=2026,
                          tmdb_id=1, monitored=True)
            session.add(movie)
            session.flush()
            releases = [MovieRelease(movie_id=movie.id, raw_release_name="Backrooms", release_state=ReleaseState.DUPLICATE,
                                     parse_snapshot={}) for _ in range(2)]
            torrent = Torrent(info_hash="abc", name="Backrooms")
            session.add_all([*releases, torrent])
            session.flush()
            session.add(MovieReleaseTorrent(movie_release_id=releases[1].id, torrent_id=torrent.id,
                                            association_type=AssociationType.ATTACHED))
            for release in releases:
                directory = MediaDirectory(resolved_path="/movies/Backrooms", movie_release_id=release.id, exists=True)
                session.add(directory)
                session.flush()
                session.add(MediaFile(media_directory_id=directory.id, relative_path="Backrooms.mkv", filename="Backrooms.mkv", exists=True))
            session.commit()
            kept_release_id = releases[1].id.hex
        engine.dispose()

        alembic("upgrade", "head")

        engine = create_engine(database_url)
        try:
            with engine.connect() as connection:
                directories = connection.execute(text("SELECT id, movie_release_id FROM media_directories")).all()
                assert len(directories) == 1
                kept_release = directories[0][1]
                # The record whose release qBittorrent tracks keeps the folder.
                assert kept_release == kept_release_id
                states = dict(connection.execute(text("SELECT id, release_state FROM movie_releases")).all())
                assert states[kept_release] == "CURRENT"
                assert sorted(states.values()) == ["CURRENT", "REMOVED"]
                assert connection.execute(text("SELECT movie_release_id FROM movie_release_torrents")).scalar() == kept_release
                assert connection.execute(text("SELECT COUNT(*) FROM media_files")).scalar() == 1
            unique = {index["name"] for index in inspect(engine).get_indexes("media_directories") if index["unique"]}
            assert "uq_media_directories_resolved_path" in unique
        finally:
            engine.dispose()
    finally:
        if engine is not None:
            engine.dispose()
        database_path.unlink(missing_ok=True)


def test_0018_shows_every_existing_title_in_kodi(tmp_path) -> None:
    import sqlite3

    backend_dir = _backend_dir()
    database_path = tmp_path / "old.db"
    environment = {**os.environ, "MEDIALOGUE_DATABASE_URL": f"sqlite:///{database_path}"}

    def run(*steps: str) -> None:
        done = subprocess.run(["alembic", "-c", str(backend_dir / "alembic.ini"), *steps],
                              cwd=backend_dir, env=environment, capture_output=True, text=True)
        assert done.returncode == 0, done.stdout + done.stderr

    def hidden() -> list[int]:
        connection = sqlite3.connect(database_path)
        try:
            return [row[0] for row in connection.execute("SELECT kodi_hidden FROM libraries")]
        finally:
            connection.close()

    run("upgrade", "head")
    run("downgrade", "0017")
    with pytest.raises(sqlite3.OperationalError):
        hidden()
    run("upgrade", "head")
    assert hidden() == [0, 0]
