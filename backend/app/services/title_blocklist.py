"""Movies and shows that are never added to the library.

An entry is keyed by TMDB id. Scans pass over a blocked title's folders, and
adding it by hand (Add, interactive search, New Media, change match) is refused
until the entry is removed.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.models.domain import MediaType, TitleBlocklist
from app.services.events import queue_live_event


async def blocked_title(db: AsyncSession, media_type: MediaType, tmdb_id: int | None) -> TitleBlocklist | None:
    if tmdb_id is None:
        return None
    with db.no_autoflush:
        return await db.scalar(
            select(TitleBlocklist).where(TitleBlocklist.media_type == media_type, TitleBlocklist.tmdb_id == int(tmdb_id))
        )


async def ensure_title_allowed(db: AsyncSession, media_type: MediaType, tmdb_id: int | None) -> None:
    """Refuse to add a blocked title, naming it and where to unblock it."""

    entry = await blocked_title(db, media_type, tmdb_id)
    if entry is None:
        return
    noun = "movie" if media_type == MediaType.MOVIES else "show"
    name = f"{entry.title} ({entry.year})" if entry.year else entry.title
    raise AppError(
        "TITLE_BLOCKLISTED",
        f"{name} is on the Blocklist, so this {noun} is not added to the library. Unblock it on the Blocklist page first.",
        status_code=409,
        details={"blocklist_id": str(entry.id), "media_type": media_type.value, "tmdb_id": entry.tmdb_id},
    )


async def block_title(
    db: AsyncSession,
    *,
    media_type: MediaType,
    tmdb_id: int,
    title: str,
    year: int | None = None,
    poster_ref: str | None = None,
    reason: str | None = None,
) -> TitleBlocklist:
    """Add a title to the Blocklist; an existing entry keeps its date and gains any new details."""

    entry = await blocked_title(db, media_type, tmdb_id)
    if entry is None:
        entry = TitleBlocklist(media_type=media_type, tmdb_id=int(tmdb_id), title=title, year=year,
                               poster_ref=poster_ref, reason=reason)
        db.add(entry)
    else:
        entry.title = title or entry.title
        entry.year = year if year is not None else entry.year
        entry.poster_ref = poster_ref or entry.poster_ref
        entry.reason = reason or entry.reason
    await db.flush()
    queue_live_event(db, "blocklist.changed", entity_type="title_blocklist", entity_id=entry.id, data={"media_type": media_type.value})
    return entry
