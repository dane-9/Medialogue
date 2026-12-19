"""What a connected Kodi should show, and the code that connects one.

Kodi plays the files itself over its own path to them (WebDAV, SMB, ...), so
the list names each title's folder by media folder and folder name. The add-on
knows where each media folder is from Kodi's side.
"""

from __future__ import annotations

import hashlib
import io
import json
import secrets
import time
import zipfile
from functools import lru_cache
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.domain import (
    Episode,
    EpisodeMediaMap,
    Library,
    MediaDirectory,
    MediaFile,
    MediaRole,
    Movie,
    MovieRelease,
    ReleaseState,
    Show,
    ShowRelease,
    StorageRoot,
)

ADDON_ID = "service.medialogue"
PAIRING_CODE_SECONDS = 10 * 60
#: Wrong codes before the current one stops working: eight digits are short
#: enough to type with a remote, so they must not be guessable.
PAIRING_ATTEMPTS = 10

#: Copies on their way out are still on disk for a moment but no longer wanted.
_GONE = (ReleaseState.REPLACED, ReleaseState.REMOVED)


class PairingCodes:
    """The one code that can connect a Kodi right now. In memory, single use."""

    def __init__(self, clock=time.monotonic) -> None:
        self._clock = clock
        self._code: str | None = None
        self._expires = 0.0
        self._attempts = 0

    def create(self) -> str:
        self._code = f"{secrets.randbelow(10**8):08d}"
        self._expires = self._clock() + PAIRING_CODE_SECONDS
        self._attempts = 0
        return self._code

    def redeem(self, code: str) -> bool:
        if self._code is None or self._clock() >= self._expires:
            self._code = None
            return False
        if secrets.compare_digest(self._code.encode(), code.encode()):
            self._code = None
            return True
        self._attempts += 1
        if self._attempts >= PAIRING_ATTEMPTS:
            self._code = None
        return False


pairing_codes = PairingCodes()


def _child_of(root_path: str, directory_path: str) -> str | None:
    """The folder's name, or None if it is not directly in the media folder."""

    root = root_path.replace("\\", "/").rstrip("/")
    directory = directory_path.replace("\\", "/").rstrip("/")
    if not directory.startswith(f"{root}/"):
        return None
    name = directory[len(root) + 1:]
    return name if name and "/" not in name else None


async def build_kodi_library(db: AsyncSession) -> dict[str, Any]:
    """Every title with media on disk, with the folders holding it.

    Titles kept out of Kodi are only named by folder, under ``hidden``: the
    add-on then knows they left on purpose.
    """

    hidden: list[dict[str, str]] = []

    roots = {
        root.id: root
        for root in await db.scalars(
            select(StorageRoot).where(StorageRoot.active).order_by(StorageRoot.sort_order, StorageRoot.name)
        )
    }
    on_disk = (
        MediaDirectory.storage_root_id.in_(roots),
        MediaDirectory.exists.is_(True),
        MediaFile.exists.is_(True),
    )

    movies: dict[Any, dict[str, Any]] = {}
    rows = await db.execute(
        select(
            Movie.id, Movie.title, Movie.year, Movie.tmdb_id,
            MediaDirectory.storage_root_id, MediaDirectory.resolved_path, MovieRelease.effective_edition,
            or_(Movie.kodi_hidden, Library.kodi_hidden),
        )
        .join(Library, Library.id == Movie.library_id)
        .join(MovieRelease, MovieRelease.movie_id == Movie.id)
        .join(MediaDirectory, MediaDirectory.movie_release_id == MovieRelease.id)
        .join(MediaFile, MediaFile.media_directory_id == MediaDirectory.id)
        .where(*on_disk, MovieRelease.release_state.not_in(_GONE))
        .distinct()
        .order_by(Movie.sort_title, Movie.id, MediaDirectory.resolved_path)
    )
    for movie_id, title, year, tmdb_id, root_id, path, edition, is_hidden in rows:
        name = _child_of(roots[root_id].resolved_root_path, path)
        if name is None:
            continue
        if is_hidden:
            hidden.append({"root": str(root_id), "name": name})
            continue
        movie = movies.setdefault(movie_id, {"title": title, "year": year, "tmdb_id": tmdb_id, "folders": []})
        movie["folders"].append({"root": str(root_id), "name": name, "edition": (edition or "").strip() or None})

    numbers: dict[Any, list[str]] = {}
    for file_id, season, episode in await db.execute(
        select(EpisodeMediaMap.media_file_id, Episode.season_number, Episode.episode_number)
        .join(Episode, Episode.id == EpisodeMediaMap.episode_id)
        .order_by(Episode.season_number, Episode.episode_number)
    ):
        numbers.setdefault(file_id, []).append(f"{season}x{episode}")

    shows: dict[Any, dict[str, Any]] = {}
    folders: dict[Any, dict[str, Any]] = {}
    rows = await db.execute(
        select(
            Show.id, Show.title, Show.year, Show.tmdb_id,
            MediaDirectory.id, MediaDirectory.storage_root_id, MediaDirectory.resolved_path,
            MediaFile.id, MediaFile.relative_path,
            or_(Show.kodi_hidden, Library.kodi_hidden),
        )
        .join(Library, Library.id == Show.library_id)
        .join(ShowRelease, ShowRelease.show_id == Show.id)
        .join(MediaDirectory, MediaDirectory.show_release_id == ShowRelease.id)
        .join(MediaFile, MediaFile.media_directory_id == MediaDirectory.id)
        .where(
            *on_disk,
            ShowRelease.release_state.not_in(_GONE),
            MediaFile.media_role.not_in((MediaRole.DVD_STRUCTURE, MediaRole.BLURAY_STRUCTURE)),
        )
        .order_by(Show.title, Show.id, MediaDirectory.resolved_path, MediaFile.relative_path)
    )
    for show_id, title, year, tmdb_id, directory_id, root_id, path, file_id, relative_path, is_hidden in rows:
        folder = folders.get(directory_id)
        if folder is None:
            name = _child_of(roots[root_id].resolved_root_path, path)
            if name is None:
                continue
            folder = folders[directory_id] = {"root": str(root_id), "name": name, "files": []}
            if is_hidden:
                hidden.append({"root": str(root_id), "name": name})
            else:
                show = shows.setdefault(show_id, {"title": title, "year": year, "tmdb_id": tmdb_id, "folders": []})
                show["folders"].append(folder)
        # An unmapped file is listed without numbers: it is on disk, so Kodi may
        # keep it, but nothing says Kodi should be able to add it.
        folder["files"].append({"path": relative_path.replace("\\", "/"), "episodes": numbers.get(file_id, [])})

    library: dict[str, Any] = {
        "roots": [
            {
                "id": str(root.id),
                "name": root.name,
                "kind": root.media_type.value,
                # Nothing is added to or removed from a folder that cannot be read.
                "available": root.last_health != "unavailable",
            }
            for root in roots.values()
        ],
        "movies": list(movies.values()),
        "shows": list(shows.values()),
        "hidden": hidden,
    }
    digest = hashlib.sha256(json.dumps(library, sort_keys=True).encode("utf-8")).hexdigest()[:32]
    return {"revision": digest, **library}


def _addon_directory() -> Path:
    installed = Path("/app/kodi") / ADDON_ID
    return installed if installed.is_dir() else Path(__file__).resolve().parents[3] / "kodi" / ADDON_ID


@lru_cache(maxsize=1)
def addon_package() -> tuple[str, bytes]:
    """The add-on's version, and its installable ZIP."""

    directory = _addon_directory()
    version = ElementTree.parse(directory / "addon.xml").getroot().attrib["version"]
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(directory.rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts:
                archive.write(path, f"{ADDON_ID}/{path.relative_to(directory).as_posix()}")
    return version, buffer.getvalue()
