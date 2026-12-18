"""Naming the code that held up the event loop.

Every request and background loop shares one event loop, so code that runs for
a second without pausing freezes every page for that second. Knowing only that
it happened does not say where, so a thread looks at what the loop is running
whenever it is late, and the log names it.
"""

from __future__ import annotations

import asyncio
import gc
import logging
import sys
import threading
import time
from collections import Counter
from pathlib import PurePath
from types import FrameType
from typing import Any
from weakref import WeakKeyDictionary

import greenlet
from sqlalchemy import event
from sqlalchemy.engine import Engine

logger = logging.getLogger(__name__)

#: A stall this long is logged.
LOOP_STALL_MS = 250
_BEAT_SECONDS = 0.1
_SAMPLE_SECONDS = 0.05
_APP_DIRECTORY = str(PurePath(__file__).parents[1])


#: SQLAlchemy runs a query's work in a greenlet, whose stack does not show who
#: asked for it. Remembered per task, the greenlet leads back to the caller.
_query_greenlets: WeakKeyDictionary[asyncio.Task[Any], greenlet.greenlet] = WeakKeyDictionary()


@event.listens_for(Engine, "before_cursor_execute")
def _remember_query(*_args: Any) -> None:
    try:
        task = asyncio.current_task()
    except RuntimeError:
        return
    if task is not None:
        _query_greenlets[task] = greenlet.getcurrent()


def _caller_of_query(loop: asyncio.AbstractEventLoop) -> FrameType | None:
    """Where the running task is waiting for its query, when it is in one."""

    task = asyncio.current_task(loop)
    running = _query_greenlets.get(task) if task is not None else None
    if running is None or running.dead or running.parent is None:
        return None
    return running.parent.gr_frame


def _query_of(frame: FrameType) -> str | None:
    """The tables of the query a database call was given, when it is one."""

    if frame.f_code.co_name not in {"execute", "scalars", "scalar", "_execute_internal"}:
        return None
    statement = frame.f_locals.get("statement")
    try:
        names = [getattr(source, "name", None) for source in statement.get_final_froms()[:1]]  # type: ignore[union-attr]
        names = names if names[0] else [str(statement.columns_clause_froms[0])]  # type: ignore[union-attr]
        return f"query on {str(names[0])[:60]}"
    except Exception:
        return "query"


def describe_stack(frame: FrameType | None, caller: FrameType | None = None) -> str:
    """The innermost Medialogue functions of a stack, or the query or library call at its root."""

    ours: list[str] = []
    query = innermost = None
    while frame is not None or caller is not None:
        if frame is None:
            if ours:
                break
            frame, caller = caller, None
            continue
        name = frame.f_code.co_qualname
        innermost = innermost or f"{PurePath(frame.f_code.co_filename).name}:{name}"
        if frame.f_code.co_filename.startswith(_APP_DIRECTORY) and frame.f_code.co_filename != __file__:
            ours.append(f"{PurePath(frame.f_code.co_filename).stem}.{name}:{frame.f_lineno}")
        query = _query_of(frame) or query
        frame = frame.f_back
    where = " < ".join(ours[:3]) or innermost or "unknown"
    return f"{query} in {where}" if query else where


async def watch_event_loop(stop_event: asyncio.Event) -> None:
    """Log every stall of the running loop, with the code seen during it, until ``stop_event``."""

    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    beat = time.monotonic()
    seen: Counter[str] = Counter()
    done = threading.Event()
    collecting_since = collected = 0.0

    def on_collection(phase: str, _info: dict[str, int]) -> None:
        nonlocal collecting_since, collected
        if phase == "start":
            collecting_since = time.monotonic()
        else:
            collected += time.monotonic() - collecting_since

    def sample() -> None:
        woke = time.monotonic()
        while not done.wait(_SAMPLE_SECONDS):
            slept, woke = time.monotonic() - woke, time.monotonic()
            if slept * 1000 >= LOOP_STALL_MS:
                # This thread could not run either.
                seen[f"one long call, or the whole process waiting, for {slept * 1000:.0f} ms, then"] += 1
            if time.monotonic() - beat < _BEAT_SECONDS + _SAMPLE_SECONDS * 2:
                continue
            try:
                seen[describe_stack(sys._current_frames().get(loop_thread), _caller_of_query(loop))] += 1
            except Exception:  # a frame can change while it is read
                continue

    thread = threading.Thread(target=sample, name="loop-stalls", daemon=True)
    thread.start()
    gc.callbacks.append(on_collection)
    try:
        while not stop_event.is_set():
            beat = time.monotonic()
            collected = 0.0
            await asyncio.sleep(_BEAT_SECONDS)
            stalled_ms = (time.monotonic() - beat - _BEAT_SECONDS) * 1000
            found, seen = seen, Counter()
            if stalled_ms >= LOOP_STALL_MS:
                where = "; ".join(f"{name} ({count}x)" for name, count in found.most_common(3)) or "unknown"
                if collected * 1000 >= LOOP_STALL_MS / 2:
                    where += f"; garbage collection took {collected * 1000:.0f} ms of it"
                logger.warning(
                    "event loop blocked for %d ms by %s", stalled_ms, where, extra={"stalled_ms": round(stalled_ms)}
                )
    finally:
        done.set()
        gc.callbacks.remove(on_collection)
