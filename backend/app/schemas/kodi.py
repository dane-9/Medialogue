from datetime import datetime, timezone
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


class KodiPairingCodeResponse(BaseModel):
    code: str
    expires_in: int


class KodiPairRequest(BaseModel):
    code: str = Field(min_length=1, max_length=32)
    name: str = Field(min_length=1, max_length=128)

    @field_validator("code")
    @classmethod
    def _digits_only(cls, value: str) -> str:
        # Shown in two groups, so people type the space.
        return value.replace(" ", "").replace("-", "")


class KodiPairResponse(BaseModel):
    token: str
    device_id: UUID


class KodiStatus(BaseModel):
    """What a Kodi reports after each sync."""

    addon_version: str = Field(default="", max_length=32)
    kodi_version: str = Field(default="", max_length=64)
    movies: int = Field(default=0, ge=0)
    episodes: int = Field(default=0, ge=0)
    #: Titles it would remove but wants confirmed on the Kodi first.
    waiting_removals: int = Field(default=0, ge=0)
    #: Titles on disk that Kodi could not add.
    not_added: list[str] = Field(default_factory=list, max_length=200)
    error: str | None = Field(default=None, max_length=512)


class KodiDeviceResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    created_at: datetime
    last_seen_at: datetime | None
    status: KodiStatus

    @field_validator("created_at", "last_seen_at")
    @classmethod
    def _utc(cls, value: datetime | None) -> datetime | None:
        # SQLite drops the timezone, and a browser reads a time without one as local.
        return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value


class KodiRoot(BaseModel):
    id: UUID
    name: str
    kind: Literal["movies", "shows"]
    available: bool


class KodiFolder(BaseModel):
    root: UUID
    name: str


class KodiMovieFolder(KodiFolder):
    edition: str | None


class KodiEpisodeFile(BaseModel):
    path: str
    episodes: list[str]


class KodiShowFolder(KodiFolder):
    files: list[KodiEpisodeFile]


class KodiMovie(BaseModel):
    title: str
    year: int | None
    tmdb_id: int | None
    folders: list[KodiMovieFolder]


class KodiShow(BaseModel):
    title: str
    year: int | None
    tmdb_id: int | None
    folders: list[KodiShowFolder]


class KodiLibraryResponse(BaseModel):
    revision: str
    roots: list[KodiRoot]
    movies: list[KodiMovie]
    shows: list[KodiShow]
    #: Folders of titles hidden on purpose, so removing them needs no confirmation.
    hidden: list[KodiFolder]


class KodiVisibilityRequest(BaseModel):
    media_type: Literal["movies", "shows"]
    ids: list[UUID] = Field(min_length=1, max_length=10_000)
    hidden: bool


class KodiVisibilityResponse(BaseModel):
    updated: int


class KodiHiddenLibrary(BaseModel):
    id: UUID
    name: str
    kind: Literal["movies", "shows"]


class KodiHiddenTitle(BaseModel):
    id: UUID
    #: What the title's page is opened with.
    resource_id: str
    media_type: Literal["movies", "shows"]
    title: str
    year: int | None
    poster_ref: str | None


class KodiHiddenResponse(BaseModel):
    """Everything kept out of Kodi. Titles hidden only through their library are not listed."""

    libraries: list[KodiHiddenLibrary]
    titles: list[KodiHiddenTitle]
