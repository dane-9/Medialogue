import asyncio
import json
from datetime import datetime
from collections.abc import AsyncIterator
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import String, case, cast, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_current_session, require_admin, require_csrf
from app.core.errors import AppError
from app.db import session as db_session
from app.db.session import get_db
from app.models.auth import AdminUser
from app.models.domain import Event, Job, JobStatus, Severity
from app.schemas.common import Collection
from app.schemas.jobs import EventResponse, JobResponse
from app.services.events import subscribe, unsubscribe
from app.services.jobs import cancel_job, publish_job_status
from app.services.runtime_jobs import cancel_runtime_job

router = APIRouter(tags=["jobs and events"])


def _like_literal(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _event_severity(value: str) -> Severity:
    try:
        return Severity(value.casefold())
    except ValueError as exc:
        raise AppError("INVALID_EVENT_SEVERITY", "Unknown event severity.", status_code=422) from exc


_SEVERITY_RANK = case(
    (Event.severity == Severity.ERROR, 0),
    (Event.severity == Severity.WARNING, 1),
    else_=2,
)

_EVENT_SORTS = {
    "created_at": Event.created_at,
    "event_type": Event.event_type,
    "severity": _SEVERITY_RANK,
}


def _event_order(sort: str):
    """Read a `field` / `-field` sort key, newest first by default."""
    descending = sort.startswith("-")
    column = _EVENT_SORTS.get(sort.lstrip("-"))
    if column is None:
        raise AppError("INVALID_EVENT_SORT", "Unknown event sort field.", status_code=422)
    primary = column.desc() if descending else column.asc()
    # A stable tiebreak, so paging through equal values cannot repeat or skip.
    return (primary, Event.created_at.desc()) if column is not Event.created_at else (primary,)

@router.get("/jobs", response_model=Collection[JobResponse])
async def list_jobs(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=1000),
    status_filter: str | None = Query(None, alias="status"),
    job_type: str | None = None,
    search: str | None = Query(None, max_length=200),
    search_job_types: list[str] = Query(default_factory=list, max_length=200),
    _: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> Collection[JobResponse]:
    """Newest first. ``search`` matches the job type, status, details and error;
    ``search_job_types`` are the types whose display name (only the UI knows
    those) matched the same text."""
    query = select(Job)
    count_query = select(func.count()).select_from(Job)
    if status_filter:
        try:
            parsed_status = JobStatus(status_filter)
        except ValueError as exc:
            raise AppError("INVALID_JOB_STATUS", f"Unknown job status: {status_filter}", status_code=422) from exc
        query = query.where(Job.status == parsed_status)
        count_query = count_query.where(Job.status == parsed_status)
    if job_type:
        query = query.where(Job.job_type == job_type)
        count_query = count_query.where(Job.job_type == job_type)
    term = (search or "").strip().casefold()
    if term:
        pattern = f"%{_like_literal(term)}%"
        typed = f"%{_like_literal(term.replace(' ', '_'))}%"
        matched = or_(
            func.lower(Job.job_type).like(typed, escape="\\"),
            func.lower(cast(Job.status, String)).like(pattern, escape="\\"),
            *(func.lower(cast(column, String)).like(pattern, escape="\\") for column in (Job.progress, Job.summary, Job.error)),
            *([Job.job_type.in_(search_job_types)] if search_job_types else []),
        )
        query = query.where(matched)
        count_query = count_query.where(matched)
    total = await db.scalar(count_query) or 0
    rows = (
        await db.scalars(
            query.order_by(Job.created_at.desc()).offset((page - 1) * page_size).limit(page_size)
        )
    ).all()
    return Collection(
        items=[JobResponse.model_validate(row) for row in rows],
        page=page,
        page_size=page_size,
        total=total,
        pages=(total + page_size - 1) // page_size,
    )


@router.get("/jobs/{job_id}", response_model=JobResponse)
async def get_job(job_id: UUID, _: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)) -> JobResponse:
    job = await db.get(Job, job_id)
    if job is None:
        raise AppError("NOT_FOUND", "Job was not found.", status_code=404)
    return JobResponse.model_validate(job)


@router.post("/jobs/{job_id}/cancel", response_model=JobResponse)
async def cancel(job_id: UUID, _: object = Depends(require_csrf), db: AsyncSession = Depends(get_db)) -> JobResponse:
    job = await db.get(Job, job_id)
    if job is None:
        raise AppError("NOT_FOUND", "Job was not found.", status_code=404)
    previous = job.status
    await cancel_job(db, job)
    await db.commit()
    publish_job_status(job)
    if previous in {JobStatus.QUEUED, JobStatus.RUNNING} and job.status == JobStatus.CANCELLED:
        cancel_runtime_job(job.id)
    return JobResponse.model_validate(job)


@router.get("/events", response_model=Collection[EventResponse])
async def list_events(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=1000),
    entity_type: str | None = None,
    entity_id: UUID | None = None,
    event_type: str | None = None,
    severity: str | None = None,
    sort: str = Query("-created_at"),
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    _: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> Collection[EventResponse]:
    query = select(Event)
    count_query = select(func.count()).select_from(Event)
    filters = []
    if entity_type:
        filters.append(Event.entity_type == entity_type)
    if entity_id:
        filters.append(Event.entity_id == entity_id)
    if event_type:
        filters.append(Event.event_type == event_type)
    if severity:
        filters.append(Event.severity == _event_severity(severity))
    if date_from:
        filters.append(Event.created_at >= date_from)
    if date_to:
        filters.append(Event.created_at <= date_to)
    if filters:
        query = query.where(*filters)
        count_query = count_query.where(*filters)
    total = await db.scalar(count_query) or 0
    rows = (
        await db.scalars(
            query.order_by(*_event_order(sort)).offset((page - 1) * page_size).limit(page_size)
        )
    ).all()
    return Collection(
        items=[EventResponse.model_validate(row) for row in rows],
        page=page,
        page_size=page_size,
        total=total,
        pages=(total + page_size - 1) // page_size,
    )


@router.delete("/events")
async def delete_events(
    entity_type: str | None = None,
    entity_id: UUID | None = None,
    event_type: str | None = None,
    severity: str | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    _: object = Depends(require_csrf),
    db: AsyncSession = Depends(get_db),
) -> dict[str, int]:
    """Delete durable application history records only.

    This does not alter current media, torrents, problems, or integration state.
    """

    filters = []
    if entity_type:
        filters.append(Event.entity_type == entity_type)
    if entity_id:
        filters.append(Event.entity_id == entity_id)
    if event_type:
        filters.append(Event.event_type == event_type)
    if severity:
        filters.append(Event.severity == _event_severity(severity))
    if date_from:
        filters.append(Event.created_at >= date_from)
    if date_to:
        filters.append(Event.created_at <= date_to)
    statement = delete(Event)
    if filters:
        statement = statement.where(*filters)
    result = await db.execute(statement)
    await db.commit()
    return {"deleted": int(result.rowcount or 0)}


async def _event_stream(request: Request) -> AsyncIterator[str]:
    queue = subscribe()
    try:
        while not await request.is_disconnected():
            try:
                payload = await asyncio.wait_for(queue.get(), timeout=15)
                yield f"event: {payload['event']}\ndata: {json.dumps(payload)}\n\n"
            except TimeoutError:
                yield ": heartbeat\n\n"
    finally:
        unsubscribe(queue)


@router.get("/events/stream")
async def event_stream(request: Request) -> StreamingResponse:
    # Signed in is checked with a session of its own, closed before streaming.
    # Through Depends(get_db) the session, and its pooled connection, would
    # stay open for as long as the stream does: one connection per open tab,
    # until the pool ran dry and every request waited and failed.
    async with db_session.async_session_factory() as db:
        await get_current_session(request, db)
    return StreamingResponse(
        _event_stream(request),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-store", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )


@router.delete("/events/{event_id}")
async def delete_event(
    event_id: UUID,
    _: object = Depends(require_csrf),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    event = await db.get(Event, event_id)
    if event is None:
        raise AppError("NOT_FOUND", "Event was not found.", status_code=404)
    await db.delete(event)
    await db.commit()
    return {"id": str(event_id)}
