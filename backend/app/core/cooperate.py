"""Letting other requests in during a long pure-Python loop.

Every request and background loop shares one event loop. A loop with no
``await`` inside runs to the end before anything else is answered, so a list
build over thousands of titles held up every page meanwhile. Pausing every few
hundred items lets small requests through without slowing the build.
"""

import asyncio
from typing import Any

from sqlalchemy import Select
from sqlalchemy.ext.asyncio import AsyncSession

#: Items handled between pauses.
PAUSE_EVERY = 250


async def pause_every(index: int, every: int = PAUSE_EVERY) -> None:
    """Give other requests a turn every ``every`` items."""

    if index and index % every == 0:
        await asyncio.sleep(0)


async def read_in_parts(db: AsyncSession, statement: Select[Any], size: int = PAUSE_EVERY) -> list[Any]:
    """All rows of a large query. Turning them into objects is done a part at a time, with a pause after each."""

    result = await db.stream(statement)
    rows: list[Any] = []
    async for part in result.partitions(size):
        rows.extend(part)
        await asyncio.sleep(0)
    return rows
