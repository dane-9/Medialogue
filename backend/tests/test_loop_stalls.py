"""Freezes of the event loop are logged with the code that caused them."""

import asyncio
import logging
import time

from app.core import loop_stalls
from app.core.cooperate import read_in_parts


def test_a_freeze_names_the_function_that_caused_it(caplog, monkeypatch) -> None:
    from pathlib import Path

    monkeypatch.setattr(loop_stalls, "_APP_DIRECTORY", str(Path(__file__).parent))

    def slow_work() -> None:
        time.sleep(0.6)

    async def run() -> None:
        stop = asyncio.Event()
        watcher = asyncio.create_task(loop_stalls.watch_event_loop(stop))
        await asyncio.sleep(0.25)
        slow_work()
        await asyncio.sleep(0.25)
        stop.set()
        await watcher

    with caplog.at_level(logging.WARNING, logger=loop_stalls.logger.name):
        asyncio.run(run())
    [record] = caplog.records
    assert record.stalled_ms >= loop_stalls.LOOP_STALL_MS
    assert "slow_work" in record.getMessage()


def test_waiting_is_not_a_freeze(caplog) -> None:
    async def run() -> None:
        stop = asyncio.Event()
        watcher = asyncio.create_task(loop_stalls.watch_event_loop(stop))
        await asyncio.sleep(0.6)
        stop.set()
        await watcher

    with caplog.at_level(logging.WARNING, logger=loop_stalls.logger.name):
        asyncio.run(run())
    assert caplog.records == []


def test_a_query_read_in_parts_returns_every_row_in_order(tmp_path) -> None:
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    from app.db.base import Base
    from app.models.domain import Tag

    async def run() -> list[str]:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'parts.db'}")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with AsyncSession(engine) as db:
            db.add_all([Tag(name=f"tag-{index}") for index in range(7)])
            await db.commit()
            rows = await read_in_parts(db, select(Tag.name).order_by(Tag.name), size=3)
        await engine.dispose()
        return [name for name, in rows]

    assert asyncio.run(run()) == [f"tag-{index}" for index in range(7)]


def test_a_freeze_while_reading_rows_names_the_query_and_who_asked(tmp_path, caplog, monkeypatch) -> None:
    from pathlib import Path

    from sqlalchemy import TypeDecorator, String, column, select, table
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    monkeypatch.setattr(loop_stalls, "_APP_DIRECTORY", str(Path(__file__).parent))

    class SlowToDecode(TypeDecorator):
        impl = String
        cache_ok = True

        def process_result_value(self, value, _dialect):
            time.sleep(0.2)
            return value

    async def load_titles(db) -> None:
        (await db.execute(select(column("name", SlowToDecode)).select_from(table("titles")))).all()

    async def run() -> None:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'slow.db'}")
        async with engine.begin() as connection:
            await connection.exec_driver_sql("CREATE TABLE titles (name TEXT)")
            await connection.exec_driver_sql("INSERT INTO titles VALUES ('a'), ('b'), ('c'), ('d')")
        stop = asyncio.Event()
        watcher = asyncio.create_task(loop_stalls.watch_event_loop(stop))
        await asyncio.sleep(0.25)
        async with AsyncSession(engine) as db:
            await load_titles(db)
        await asyncio.sleep(0.25)
        stop.set()
        await watcher
        await engine.dispose()

    with caplog.at_level(logging.WARNING, logger=loop_stalls.logger.name):
        asyncio.run(run())
    assert any("load_titles" in record.getMessage() for record in caplog.records), caplog.messages
