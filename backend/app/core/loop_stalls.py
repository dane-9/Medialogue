"""Naming the code that held up the event loop.

Every request and background loop shares one event loop, so code that runs for
a second without pausing freezes every page for that second. Knowing only that
it happened does not say where, so a thread looks at what the loop is running
whenever it is late, and the log names it.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import threading
import time
from collections import Counter
from pathlib import PurePath
from types import FrameType

logger = logging.getLogger(__name__)

#: A stall this long is logged.
LOOP_STALL_MS = 250
_BEAT_SECONDS = 0.1
_SAMPLE_SECONDS = 0.05
_APP_DIRECTORY = str(PurePath(__file__).parents[1])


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


def describe_stack(frame: FrameType | None) -> str:
    """The innermost Medialogue functions of a stack, or the query or library call at its root."""

    ours: list[str] = []
    query = innermost = None
    while frame is not None:
        name = frame.f_code.co_qualname
        innermost = innermost or f"{PurePath(frame.f_code.co_filename).name}:{name}"
        if frame.f_code.co_filename.startswith(_APP_DIRECTORY):
            ours.append(f"{PurePath(frame.f_code.co_filename).stem}.{name}:{frame.f_lineno}")
        query = _query_of(frame) or query
        frame = frame.f_back
    where = " < ".join(ours[:3]) or innermost or "unknown"
    return f"{query} in {where}" if query else where


async def watch_event_loop(stop_event: asyncio.Event) -> None:
    """Log every stall of the running loop, with the code seen during it, until ``stop_event``."""

    loop_thread = threading.get_ident()
    beat = time.monotonic()
    seen: Counter[str] = Counter()
    done = threading.Event()

    def sample() -> None:
        while not done.wait(_SAMPLE_SECONDS):
            if time.monotonic() - beat < _BEAT_SECONDS + _SAMPLE_SECONDS * 2:
                continue
            try:
                seen[describe_stack(sys._current_frames().get(loop_thread))] += 1
            except Exception:  # a frame can change while it is read
                continue

    thread = threading.Thread(target=sample, name="loop-stalls", daemon=True)
    thread.start()
    try:
        while not stop_event.is_set():
            beat = time.monotonic()
            await asyncio.sleep(_BEAT_SECONDS)
            stalled_ms = (time.monotonic() - beat - _BEAT_SECONDS) * 1000
            found, seen = seen, Counter()
            if stalled_ms >= LOOP_STALL_MS:
                where = "; ".join(f"{name} ({count}x)" for name, count in found.most_common(3)) or "unknown"
                logger.warning(
                    "event loop blocked for %d ms by %s", stalled_ms, where, extra={"stalled_ms": round(stalled_ms)}
                )
    finally:
        done.set()
