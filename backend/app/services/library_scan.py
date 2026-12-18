from __future__ import annotations

import logging

import asyncio
from collections import defaultdict
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import session as db_session
from app.integrations.filesystem import FilesystemObserver
from app.models.domain import Job, JobStatus, MediaType, StorageRoot
from app.services.events import create_event, publish_live_event
from app.services.jobs import create_job, publish_job_status, update_job, with_lock_retries
from app.services.reconciliation import (
    mark_absent_known_directories,
    mark_root_available,
    mark_root_unavailable,
    reconcile_movie_directory,
)
from app.services.shows import mark_absent_show_directories, reconcile_show_directory
from app.services.plex import get_plex_configuration
from app.services.plex_sync import run_plex_library_sync
from app.services.runtime_jobs import launch_runtime_job

logger = logging.getLogger(__name__)


_root_locks: defaultdict[UUID, asyncio.Lock] = defaultdict(asyncio.Lock)


def storage_root_scan_running(root_id: UUID) -> bool:
    """Return whether this process is already reconciling the root."""

    return _root_locks[root_id].locked()


async def active_storage_root_scan_job(db: AsyncSession, root_id: UUID) -> Job | None:
    """Return the newest queued/running scan for a root, if any.

    This protects against duplicate clicks and against a second request being
    queued behind the per-root runtime lock.  The summary field is inspected
    in Python so path comparison behavior stays explicit and testable.
    """

    rows = (
        await db.scalars(
            select(Job)
            .where(
                Job.job_type.in_(("storage_root_scan", "reconciliation")),
                Job.status.in_((JobStatus.QUEUED, JobStatus.RUNNING)),
            )
            .order_by(Job.created_at.desc())
        )
    ).all()
    expected = str(root_id)
    return next((job for job in rows if str((job.summary or {}).get("storage_root_id") or "") == expected), None)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


async def run_storage_root_scan(job_id: UUID, root_id: UUID) -> None:
    """Background task entry point using an independent DB session."""
    async with _root_locks[root_id]:
        async with db_session.async_session_factory() as db:
            job = await db.get(Job, job_id)
            root = await db.get(StorageRoot, root_id)
            if job is None or root is None:
                return
            if job.status in {JobStatus.CANCELLED, JobStatus.INTERRUPTED, JobStatus.COMPLETED, JobStatus.FAILED}:
                return
            if root.library_id is None:
                # Removed from its library after the scan was queued.
                await update_job(
                    db,
                    job,
                    status=JobStatus.FAILED,
                    error={"code": "STORAGE_ROOT_NOT_IN_LIBRARY", "message": f"{root.name} is not in a library."},
                )
                await db.commit()
                return
            try:
                await execute_storage_root_scan(db, root, job)
                await db.commit()
            except Exception as exc:
                logger.warning("storage root scan failed", extra={"job_id": str(job_id)}, exc_info=True)
                message = (
                    "Medialogue's database was busy with other work for too long. Try the scan again."
                    if _is_locked(exc)
                    else str(exc)
                )

                async def record_failure() -> None:
                    await db.rollback()
                    job = await db.get(Job, job_id, populate_existing=True)
                    root = await db.get(StorageRoot, root_id, populate_existing=True)
                    if job is None or job.status == JobStatus.CANCELLED:
                        return
                    await update_job(
                        db,
                        job,
                        status=JobStatus.FAILED,
                        error={"code": "SCAN_FAILED", "message": message},
                    )
                    if root is not None:
                        await create_event(
                            db,
                            "scan.failed",
                            entity_type="storage_root",
                            entity_id=root.id,
                            message=f"Scan of {root.name} failed.",
                            details={"job_id": str(job.id), "error": message},
                        )
                    await db.commit()

                await with_lock_retries(record_failure)


def _is_locked(exc: BaseException) -> bool:
    return isinstance(exc, OperationalError) and "locked" in str(exc)


async def _retry_when_locked(db: AsyncSession, root: StorageRoot, job: Job, work: Callable[[], Awaitable[Any]]) -> Any:
    """Run one step of a scan, again while another save holds the database.

    Every step starts from a commit, so rolling back drops only that step.
    """

    async def attempt() -> Any:
        try:
            return await work()
        except OperationalError as exc:
            if _is_locked(exc):
                # A rollback expires what was loaded; the next try reads these.
                await db.rollback()
                await db.refresh(root)
                await db.refresh(job)
            raise

    return await with_lock_retries(attempt)


async def execute_storage_root_scan(
    db: AsyncSession,
    root: StorageRoot,
    job: Job,
    *,
    observer: FilesystemObserver | None = None,
) -> dict[str, int]:
    observer = observer or FilesystemObserver()
    if job.status in {JobStatus.CANCELLED, JobStatus.INTERRUPTED, JobStatus.COMPLETED, JobStatus.FAILED}:
        return {"matched": 0, "review": 0, "duplicates": 0}
    await update_job(db, job, status=JobStatus.RUNNING, progress={"current": 0, "total": 0, "percent": 0, "stage": "enumerating"})
    await db.commit()
    publish_job_status(job)
    publish_live_event(
        "scan.progress",
        entity_type="storage_root",
        entity_id=root.id,
        data={"job_id": str(job.id), "current": 0, "total": 0, "percent": 0, "summary": {}},
    )

    root_path = Path(root.resolved_root_path)
    root.last_health_checked_at = utcnow()
    if not await asyncio.to_thread(root_path.is_dir):
        affected = await mark_root_unavailable(db, root)
        await update_job(
            db,
            job,
            status=JobStatus.FAILED,
            error={
                "code": "ROOT_UNREACHABLE",
                "message": "The configured root is unavailable.",
                "affected_count": affected,
            },
        )
        await db.commit()
        publish_job_status(job)
        return {"matched": 0, "review": 0, "duplicates": 0, "affected": affected}

    observations = await asyncio.to_thread(observer.scan_root, root.resolved_root_path)
    seen_paths = {item.path for item in observations}

    async def mark_absent() -> None:
        await mark_root_available(db, root)
        if root.media_type == MediaType.SHOWS:
            await mark_absent_show_directories(db, root, seen_paths)
        else:
            await mark_absent_known_directories(db, root, seen_paths)
        await db.commit()

    await _retry_when_locked(db, root, job, mark_absent)
    await db.refresh(job)
    if job.status == JobStatus.CANCELLED:
        return {"matched": 0, "review": 0, "duplicates": 0}

    summary = {"matched": 0, "review": 0, "duplicates": 0}
    total = len(observations)
    for index, observation in enumerate(observations, start=1):
        progress = {"current": index, "total": total, "percent": round(index * 100 / total, 1) if total else 100, "stage": "checking_folders"}

        async def check_folder() -> dict[str, int] | None:
            """The counts with this folder included, or None once the scan is cancelled."""

            await db.refresh(job)
            if job.status == JobStatus.CANCELLED:
                return None
            result = (
                await reconcile_show_directory(db, root, observation)
                if root.media_type == MediaType.SHOWS
                else await reconcile_movie_directory(db, root, observation)
            )
            counts = {**summary, result: summary[result] + 1} if result in summary else summary
            await update_job(
                db,
                job,
                progress=progress,
                summary={**counts, "storage_root_id": str(root.id)},
            )
            # Each directory is its own durable checkpoint.  Besides making
            # progress visible, this releases the Job row so Cancel can commit
            # immediately instead of waiting for the full scan transaction.
            await db.commit()
            return counts

        counts = await _retry_when_locked(db, root, job, check_folder)
        if counts is None:
            return summary
        summary = counts
        publish_job_status(job)
        publish_live_event(
            "scan.progress",
            entity_type="storage_root",
            entity_id=root.id,
            data={"job_id": str(job.id), **progress, "summary": dict(summary)},
        )

    root.last_scan_at = utcnow()
    await update_job(
        db,
        job,
        status=JobStatus.COMPLETED,
        progress={"current": total, "total": total, "percent": 100},
        summary={**summary, "storage_root_id": str(root.id)},
    )
    await create_event(
        db,
        "scan.completed",
        entity_type="storage_root",
        entity_id=root.id,
        message=f"Scan of {root.name} completed.",
        details=summary,
    )
    # A manual root scan also schedules a read-only Plex verification pass for
    # media observed under that root when Plex is configured. This queries
    # Plex's existing library state only; it never triggers a Plex library scan.
    plex_configuration = await get_plex_configuration(db)
    plex_job = None
    if plex_configuration is not None and plex_configuration.enabled and plex_configuration.token:
        plex_job = await create_job(
            db,
            "plex_library_sync",
            summary={"scope": "storage_root", "storage_root_id": str(root.id)},
        )
        await update_job(
            db,
            job,
            summary={**dict(job.summary or {}), "followup_job_ids": [str(plex_job.id)]},
        )
    await db.commit()
    publish_job_status(job)
    if plex_job is not None:
        publish_job_status(plex_job)
        launch_runtime_job(plex_job.id, lambda: run_plex_library_sync(plex_job.id, root.id))
    return summary
