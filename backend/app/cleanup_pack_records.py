"""Command: list, or with ``--delete`` remove, what repeated season pack rechecks left behind.

    python -m app.cleanup_pack_records
    python -m app.cleanup_pack_records --delete
"""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from app.db import session as db_session
from app.services.pack_record_cleanup import (
    count_name_copies,
    find_pack_leftovers,
    find_repeated_pack_events,
    remove_name_copies,
    remove_pack_leftovers,
    remove_repeated_pack_events,
)


async def run(*, delete: bool) -> int:
    database = db_session.engine.url.database
    if not database or not Path(database).is_file():
        print(f"No Medialogue database at {database}.")
        return 1
    try:
        async with db_session.async_session_factory() as db:
            found = await find_pack_leftovers(db)
            events = len(await find_repeated_pack_events(db, [gone for item in found for gone in item.leftovers]))
            names = await count_name_copies(db)
        total = sum(len(item.leftovers) for item in found)
        for item in sorted(found, key=lambda item: -len(item.leftovers)):
            print(f"{len(item.leftovers):6}  {item.title}")
        print(f"{total} leftover records of {len(found)} season packs in {database}.")
        print(f"{events} repeated \"Mapped season pack\" events.")
        print(f"{names} extra copies of parsed file names.")
        if not delete:
            if total or events or names:
                print("Nothing was changed. Make a backup, then run this again with --delete to remove them.")
            return 0
        print(f"Removed {await remove_pack_leftovers()} pack records.", flush=True)
        print(f"Removed {await remove_repeated_pack_events()} events.", flush=True)
        print(f"Removed {await remove_name_copies()} copies of file names.", flush=True)
        print("Media files and torrents were not touched.")
        return 0
    finally:
        await db_session.engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description="Remove leftover season pack records from Medialogue's database.")
    parser.add_argument("--delete", action="store_true", help="remove them; without this they are only listed")
    return asyncio.run(run(delete=parser.parse_args().delete))


if __name__ == "__main__":
    raise SystemExit(main())
