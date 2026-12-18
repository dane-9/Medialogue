from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import func, inspect, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import downloads as downloads_api
from app.api import indexers as indexers_api
from app.api import tmdb as tmdb_api
from app.api.dependencies import require_admin, require_csrf
from app.core.errors import AppError
from app.db.session import get_db
from app.integrations.qbittorrent import (
    magnet_announce_hosts,
    magnet_info_hash,
    torrent_announce_hosts,
    torrent_payload_info_hash,
)
from app.models.auth import AdminUser
from app.models.domain import (
    InteractiveSearchResult,
    Job,
    MediaProfileOverride,
    MediaType,
    Movie,
    QualityProfile,
    ReleaseBlocklist,
    Season,
    Show,
    StorageRoot,
    UpgradeCandidate,
)
from app.parser import parse_release
from app.schemas.jobs import JobAcceptedResponse
from app.schemas.search import (
    MovieDownloadSearchRequest,
    SearchIndexerStatus,
    SearchJobResponse,
    SearchResultDownloadRequest,
    SearchResultDownloadResponse,
    SearchResultResponse,
    ShowDownloadPreviewResponse,
    ShowDownloadSeasonPreview,
    ShowSeasonDownloadSearchRequest,
)
from app.services.events import create_event
from app.services.download_paths import join_qbit_path, show_folder_with_year
from app.services.integration_state import get_configured_download_client, get_configured_indexer
from app.core.integration_config import get_integration_config_store
from app.services.jobs import create_job, publish_job_status
from app.services.runtime_jobs import launch_runtime_job
from app.services.blocklist import blocklist_for_results, matching_blocklist_entry
from app.services.movies import create_movie_from_metadata
from app.services.title_blocklist import ensure_title_allowed
from app.services.search import SearchTarget, cleanup_expired_search_results, run_search_job
from app.services.shows import add_show_from_tmdb
from app.services.libraries import root_library_id, title_storage_root
from app.services.qbittorrent import request_poll
from app.services.tmdb import ShowMetadata, fetch_show_metadata, get_show_details, get_tmdb_configuration
from app.services.tracker_hosts import remember_tracker_hosts

router = APIRouter(tags=["interactive search"])


def search_result_order(item: InteractiveSearchResult) -> tuple:
    """Best first. Tracker order decides between equals, unless nobody seeds the preferred copy."""

    snapshot = item.custom_format_snapshot or {}
    return (
        -int(bool(snapshot.get("quality_allowed", True))),
        -int(snapshot.get("minimum_custom_format_score_met") is not False),
        -int(snapshot.get("quality_preference", 0)),
        -int(item.custom_format_score or 0),
        (item.seeders or 0) <= 0,
        int(snapshot.get("indexer_priority", 25)),
        -int(item.seeders or 0),
        item.created_at,
    )


def _search_result_response(
    row: InteractiveSearchResult,
    colors: dict[UUID, str | None] | None = None,
    blocklist: dict[UUID, ReleaseBlocklist] | None = None,
) -> SearchResultResponse:
    blocked = (blocklist or {}).get(row.id)
    return SearchResultResponse(
        id=row.id,
        job_id=row.job_id,
        indexer_id=row.indexer_id,
        indexer_color=(colors or {}).get(row.indexer_id) if row.indexer_id else None,
        indexer_name=row.indexer_name,
        media_type=row.media_type.value,
        target_entity_type=row.target_entity_type,
        title=row.title,
        size=row.size,
        seeders=row.seeders,
        leechers=row.leechers,
        published_at=row.published_at,
        quality=row.quality,
        quality_allowed=bool((row.custom_format_snapshot or {}).get("quality_allowed", True)),
        quality_preference=int((row.custom_format_snapshot or {}).get("quality_preference", 0)),
        edition=row.edition,
        release_group=row.release_group,
        custom_format_score=row.custom_format_score,
        quality_profile_id=(UUID(str((row.custom_format_snapshot or {}).get("profile_id"))) if (row.custom_format_snapshot or {}).get("profile_id") else None),
        quality_profile_name=(row.custom_format_snapshot or {}).get("profile_name"),
        minimum_quality=(row.custom_format_snapshot or {}).get("minimum_quality"),
        minimum_quality_met=(row.custom_format_snapshot or {}).get("minimum_quality_met"),
        minimum_custom_format_score=(row.custom_format_snapshot or {}).get("minimum_custom_format_score"),
        minimum_custom_format_score_met=(row.custom_format_snapshot or {}).get("minimum_custom_format_score_met"),
        custom_format_snapshot=dict(row.custom_format_snapshot or {}),
        parser=dict(row.parse_snapshot or {}),
        warnings=list(row.warnings or []),
        blocklisted=blocked is not None,
        blocklist_id=blocked.id if blocked else None,
        blocklist_reason=blocked.reason if blocked else None,
        selected_at=row.selected_at,
        selected_download_client_id=row.selected_download_client_id,
        created_at=row.created_at,
        expires_at=row.expires_at,
    )


async def _start_search(
    *,
    target: SearchTarget,
    db: AsyncSession,
    client_factory,
) -> JobAcceptedResponse:
    await cleanup_expired_search_results(db)
    job = await create_job(
        db,
        "interactive_search",
        cancellable=True,
        summary={"target": target.to_dict(), "indexers": {}, "result_count": 0},
    )
    await db.commit()
    publish_job_status(job)
    launch_runtime_job(job.id, lambda: run_search_job(job.id, client_factory=client_factory))
    return JobAcceptedResponse(job_id=job.id)


@router.post("/interactive-search/movies", response_model=JobAcceptedResponse, status_code=status.HTTP_202_ACCEPTED)
async def search_unattached_movie(
    payload: MovieDownloadSearchRequest,
    _: object = Depends(require_csrf),
    db: AsyncSession = Depends(get_db),
    client_factory=Depends(indexers_api.get_torznab_client_factory),
    tmdb_factory=Depends(tmdb_api.get_tmdb_client_factory),
) -> JobAcceptedResponse:
    if await db.scalar(select(Movie.id).where(Movie.tmdb_id == payload.tmdb_id)) is not None:
        raise AppError("MOVIE_ALREADY_EXISTS", "That TMDB Movie is already in the library.", status_code=409)
    await ensure_title_allowed(db, MediaType.MOVIES, payload.tmdb_id)
    if await db.get(QualityProfile, payload.quality_profile_id) is None:
        raise AppError("INVALID_QUALITY_PROFILE", "Quality Profile does not exist.", status_code=422)
    configuration = await get_tmdb_configuration(db)
    if configuration is None or not configuration.enabled or not configuration.api_key:
        raise AppError("TMDB_NOT_CONFIGURED", "Configure TMDB before searching for new Movies.", status_code=409)
    client = tmdb_factory(configuration.api_key)
    try:
        metadata = await client.get_movie(payload.tmdb_id)
    except Exception as exc:
        raise AppError("TMDB_UNAVAILABLE", f"TMDB Movie lookup failed: {exc}", status_code=503) from exc
    finally:
        await client.close()
    return await _start_search(
        target=SearchTarget(
            media_type=MediaType.MOVIES,
            entity_type="tmdb_movie",
            entity_id=None,
            quality_profile_id=payload.quality_profile_id,
            title=metadata.title,
            year=metadata.year,
            tmdb_id=metadata.tmdb_id,
            original_language=metadata.original_language,
            overview=metadata.overview,
            poster_ref=metadata.poster_path,
        ),
        db=db,
        client_factory=client_factory,
    )


@router.get("/interactive-search/shows/{tmdb_id}/preview", response_model=ShowDownloadPreviewResponse)
async def preview_unattached_show(
    tmdb_id: int,
    _: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    tmdb_factory=Depends(tmdb_api.get_tmdb_client_factory),
) -> ShowDownloadPreviewResponse:
    if tmdb_id <= 0:
        raise AppError("INVALID_TMDB_ID", "TMDB Show id must be positive.", status_code=422)
    if await db.scalar(select(Show.id).where(Show.tmdb_id == tmdb_id)) is not None:
        raise AppError("SHOW_ALREADY_EXISTS", "That TMDB Show is already in the library.", status_code=409)
    await ensure_title_allowed(db, MediaType.SHOWS, tmdb_id)
    details = await get_show_details(db, tmdb_id, client_factory=tmdb_factory)
    if details is None:
        raise AppError("TMDB_UNAVAILABLE", "TMDB Show lookup failed.", status_code=503)
    return ShowDownloadPreviewResponse(
        tmdb_id=details.tmdb_id,
        title=details.title,
        year=details.year,
        overview=details.overview,
        poster_ref=details.poster_path,
        seasons=[
            ShowDownloadSeasonPreview(
                season_number=season.season_number,
                title=season.title,
                episode_count=season.episode_count,
                air_date=season.air_date.isoformat() if season.air_date else None,
                poster_ref=season.poster_path,
            )
            for season in details.seasons
        ],
    )


@router.post("/interactive-search/shows/seasons", response_model=JobAcceptedResponse, status_code=status.HTTP_202_ACCEPTED)
async def search_unattached_show_season(
    payload: ShowSeasonDownloadSearchRequest,
    _: object = Depends(require_csrf),
    db: AsyncSession = Depends(get_db),
    client_factory=Depends(indexers_api.get_torznab_client_factory),
    tmdb_factory=Depends(tmdb_api.get_tmdb_client_factory),
) -> JobAcceptedResponse:
    if await db.get(QualityProfile, payload.quality_profile_id) is None:
        raise AppError("INVALID_QUALITY_PROFILE", "Quality Profile does not exist.", status_code=422)
    if await db.scalar(select(Show.id).where(Show.tmdb_id == payload.tmdb_id)) is None:
        await ensure_title_allowed(db, MediaType.SHOWS, payload.tmdb_id)
    details = await get_show_details(db, payload.tmdb_id, client_factory=tmdb_factory)
    if details is None:
        raise AppError("TMDB_UNAVAILABLE", "TMDB Show lookup failed.", status_code=503)
    if not any(season.season_number == payload.season_number for season in details.seasons):
        label = "Specials" if payload.season_number == 0 else f"Season {payload.season_number}"
        raise AppError("SEASON_NOT_FOUND", f"{label} does not exist for this TMDB Show.", status_code=404)
    return await _start_search(
        target=SearchTarget(
            media_type=MediaType.SHOWS,
            entity_type="tmdb_show_season",
            entity_id=None,
            quality_profile_id=payload.quality_profile_id,
            title=details.title,
            year=details.year,
            tmdb_id=details.tmdb_id,
            original_language=details.original_language,
            overview=details.overview,
            poster_ref=details.poster_path,
            season=payload.season_number,
        ),
        db=db,
        client_factory=client_factory,
    )


@router.post("/movies/{resource_id}/interactive-search", response_model=JobAcceptedResponse, status_code=status.HTTP_202_ACCEPTED)
async def search_movie(
    resource_id: str,
    _: object = Depends(require_csrf),
    db: AsyncSession = Depends(get_db),
    client_factory=Depends(indexers_api.get_torznab_client_factory),
) -> JobAcceptedResponse:
    movie = None
    if resource_id.isdigit():
        movie = await db.scalar(select(Movie).where(Movie.tmdb_id == int(resource_id)))
    else:
        try:
            movie_id = UUID(resource_id)
        except ValueError as exc:
            raise AppError("NOT_FOUND", "Movie was not found.", status_code=404) from exc
        movie = await db.get(Movie, movie_id)
    if movie is None:
        raise AppError("NOT_FOUND", "Movie was not found.", status_code=404)
    return await _start_search(
        target=SearchTarget(
            media_type=MediaType.MOVIES,
            entity_type="movie",
            entity_id=movie.id,
            profile_entity_id=movie.id,
            title=movie.title,
            year=movie.year,
            tmdb_id=movie.tmdb_id,
            original_language=movie.original_language,
        ),
        db=db,
        client_factory=client_factory,
    )


@router.post("/seasons/{season_id}/interactive-search", response_model=JobAcceptedResponse, status_code=status.HTTP_202_ACCEPTED)
async def search_season(
    season_id: UUID,
    _: object = Depends(require_csrf),
    db: AsyncSession = Depends(get_db),
    client_factory=Depends(indexers_api.get_torznab_client_factory),
) -> JobAcceptedResponse:
    row = (
        await db.execute(
            select(Season, Show)
            .join(Show, Show.id == Season.show_id)
            .where(Season.id == season_id)
        )
    ).first()
    if row is None:
        raise AppError("NOT_FOUND", "Season was not found.", status_code=404)
    season_row, show = row
    return await _start_search(
        target=SearchTarget(
            media_type=MediaType.SHOWS,
            entity_type="season",
            entity_id=season_row.id,
            profile_entity_id=show.id,
            title=show.title,
            year=show.year,
            tmdb_id=show.tmdb_id,
            original_language=show.original_language,
            season=season_row.season_number,
        ),
        db=db,
        client_factory=client_factory,
    )


@router.get("/search-jobs/{job_id}", response_model=SearchJobResponse)
async def get_search_job(
    job_id: UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(250, ge=1, le=250),
    _: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> SearchJobResponse:
    job = await db.get(Job, job_id)
    if job is None or job.job_type != "interactive_search":
        raise AppError("NOT_FOUND", "Interactive search job was not found.", status_code=404)
    await cleanup_expired_search_results(db)
    now = datetime.now(timezone.utc)
    active_clause = or_(
        InteractiveSearchResult.selected_at.is_not(None),
        InteractiveSearchResult.expires_at >= now,
    )
    total = int(
        await db.scalar(
            select(func.count())
            .select_from(InteractiveSearchResult)
            .where(InteractiveSearchResult.job_id == job.id, active_clause)
        )
        or 0
    )
    all_rows = (
        await db.scalars(
            select(InteractiveSearchResult)
            .where(InteractiveSearchResult.job_id == job.id, active_clause)
        )
    ).all()
    ordered_rows = sorted(all_rows, key=search_result_order)
    rows = ordered_rows[(page - 1) * page_size:page * page_size]
    summary = dict(job.summary or {})
    indexer_states = summary.get("indexers") or {}
    statuses = [
        SearchIndexerStatus(
            id=UUID(str(value.get("id") or key)),
            name=str(value.get("name") or "Indexer"),
            status=str(value.get("status") or "queued"),
            results=int(value.get("results") or 0),
            elapsed_ms=int(value["elapsed_ms"]) if value.get("elapsed_ms") is not None else None,
            error=str(value["error"]) if value.get("error") else None,
        )
        for key, value in indexer_states.items()
    ]
    indexer_colors = {
        item.id: item.color
        for item in get_integration_config_store().list_indexers()
    }
    result_blocklist = await blocklist_for_results(db, list(rows))
    return SearchJobResponse(
        id=job.id,
        status=job.status.value,
        target=dict(summary.get("target") or {}),
        progress=dict(job.progress or {}),
        indexers=statuses,
        results=[_search_result_response(row, indexer_colors, result_blocklist) for row in rows],
        result_total=total,
        error=dict(job.error) if job.error else None,
        created_at=job.created_at,
        started_at=job.started_at,
        finished_at=job.finished_at,
    )


@router.post("/search-results/{result_id}/download", response_model=SearchResultDownloadResponse)
async def download_search_result(
    result_id: UUID,
    payload: SearchResultDownloadRequest,
    _: object = Depends(require_csrf),
    db: AsyncSession = Depends(get_db),
    torznab_factory=Depends(indexers_api.get_torznab_client_factory),
    qbittorrent_client_factory=Depends(downloads_api.get_qbittorrent_client_factory),
    tmdb_factory=Depends(tmdb_api.get_tmdb_client_factory),
) -> SearchResultDownloadResponse:
    result = await db.scalar(
        select(InteractiveSearchResult)
        .where(InteractiveSearchResult.id == result_id)
        .with_for_update()
    )
    if result is None:
        raise AppError("NOT_FOUND", "Search result was not found.", status_code=404)
    now = datetime.now(timezone.utc)
    expires_at = result.expires_at if result.expires_at.tzinfo else result.expires_at.replace(tzinfo=timezone.utc)
    if result.selected_at is None and expires_at < now:
        raise AppError("SEARCH_RESULT_EXPIRED", "This search result has expired. Run a new search.", status_code=410)
    if not bool((result.custom_format_snapshot or {}).get("quality_allowed", True)):
        raise AppError(
            "QUALITY_NOT_ALLOWED_BY_PROFILE",
            f"{result.quality or 'This release quality'} is not enabled in the assigned Quality Profile.",
            status_code=409,
        )
    blocked = await matching_blocklist_entry(
        db,
        media_type=result.media_type,
        target_entity_type=result.target_entity_type,
        target_entity_id=result.target_entity_id,
        source_title=result.title,
        indexer_id=result.indexer_id,
        indexer_name=result.indexer_name,
    )
    if blocked is not None:
        raise AppError(
            "RELEASE_BLOCKLISTED",
            "This release previously failed. Remove it from the Blocklist before downloading it again.",
            status_code=409,
            details={"blocklist_id": str(blocked.id), "reason": blocked.reason},
        )
    indexer = await get_configured_indexer(db, result.indexer_id) if result.indexer_id else None
    if indexer is None or not indexer.api_key:
        raise AppError("INDEXER_UNAVAILABLE", "The indexer configuration for this result no longer exists.", status_code=409)
    client = await get_configured_download_client(db, payload.download_client_id)
    if client is None or not client.enabled:
        raise AppError("DOWNLOAD_CLIENT_UNAVAILABLE", "Download client is not available.", status_code=404)
    if indexer.download_client_ids and client.id not in indexer.download_client_ids:
        raise AppError(
            "DOWNLOAD_CLIENT_NOT_ALLOWED_BY_INDEXER",
            f"{indexer.name} is not configured to grab through {client.name}.",
            status_code=409,
        )
    if client.scope != result.media_type:
        raise AppError(
            "DOWNLOAD_CLIENT_SCOPE_MISMATCH",
            f"{client.name} is not eligible for {result.media_type.value} downloads.",
            status_code=409,
        )
    if result.selected_at is None and result.target_entity_id is not None and (
        (payload.replace_same_edition and result.target_entity_type == "movie")
        or (payload.replace_current_season and result.target_entity_type == "season")
    ):
        replaced = await _grab_as_upgrade(
            db, result, client.id, payload.category,
            torznab_factory=torznab_factory, qbittorrent_client_factory=qbittorrent_client_factory,
        )
        if replaced is not None:
            return replaced
    job = await db.get(Job, result.job_id)
    target = dict((job.summary or {}).get("target") or {}) if job is not None else {}
    unattached_movie = result.target_entity_id is None and result.target_entity_type == "tmdb_movie"
    unattached_show_season = result.target_entity_id is None and result.target_entity_type == "tmdb_show_season"
    target_show: Show | None = None
    target_season: Season | None = None
    target_season_number: int | None = None
    if unattached_movie:
        tmdb_id = int(target.get("tmdb_id") or 0)
        if not tmdb_id or not target.get("title"):
            raise AppError("SEARCH_TARGET_INVALID", "The TMDB search target is incomplete.", status_code=409)
        if await db.scalar(select(Movie.id).where(Movie.tmdb_id == tmdb_id)) is not None:
            raise AppError("MOVIE_ALREADY_EXISTS", "That TMDB Movie is already in the library.", status_code=409)
        # Checked before qBittorrent is asked: the movie is only created after it accepts.
        await ensure_title_allowed(db, MediaType.MOVIES, tmdb_id)
    if unattached_show_season:
        tmdb_id = int(target.get("tmdb_id") or 0)
        target_season_number = int(target["season"]) if target.get("season") is not None else None
        if not tmdb_id or not target.get("title") or target_season_number is None:
            raise AppError("SEARCH_TARGET_INVALID", "The TMDB Show season search target is incomplete.", status_code=409)
        parsed = parse_release(result.title)
        if parsed.identity.seasons != (target_season_number,) or parsed.identity.episodes:
            raise AppError(
                "NOT_A_SEASON_PACK",
                "This result is not a single-season pack for the selected season.",
                status_code=409,
            )
        target_show = await db.scalar(select(Show).where(Show.tmdb_id == tmdb_id))
        if target_show is None:
            await ensure_title_allowed(db, MediaType.SHOWS, tmdb_id)
    # The folder the download belongs in: the one picked for a new title, or
    # the one an existing title's files are in. Its category is the default.
    folder: StorageRoot | None = None
    new_title_library_id: UUID | None = None
    if unattached_movie or (unattached_show_season and target_show is None):
        if payload.storage_root_id is not None:
            folder = await db.get(StorageRoot, payload.storage_root_id)
            if folder is None or not folder.enabled:
                raise AppError("STORAGE_ROOT_UNAVAILABLE", "The selected media folder is not available.", status_code=404)
            if folder.media_type != result.media_type:
                raise AppError(
                    "STORAGE_ROOT_MEDIA_TYPE_MISMATCH",
                    f"{folder.name} holds {folder.media_type.value}, not {result.media_type.value}.",
                    status_code=409,
                )
            new_title_library_id = root_library_id(folder)
    else:
        existing_title: Movie | Show | None = target_show
        if result.target_entity_type == "movie" and result.target_entity_id is not None:
            existing_title = await db.get(Movie, result.target_entity_id)
        elif result.target_entity_type == "season" and result.target_entity_id is not None:
            season = await db.get(Season, result.target_entity_id)
            existing_title = await db.get(Show, season.show_id) if season is not None else None
        if existing_title is not None:
            folder = await title_storage_root(db, existing_title)
    requested_category = payload.category if payload.category is not None else (folder.category if folder else None)
    selected_category = requested_category.strip() if requested_category and requested_category.strip() else (client.category or None)
    if result.selected_at is not None:
        existing_category = str((result.selection_snapshot or {}).get("category") or "") or None
        if result.selected_download_client_id != client.id or (payload.category is not None and existing_category != selected_category):
            raise AppError(
                "SEARCH_RESULT_ALREADY_SELECTED",
                "This result was already submitted with a different download destination.",
                status_code=409,
            )
        existing_show_id: UUID | None = None
        existing_season_id: UUID | None = None
        if result.target_entity_type == "season" and result.target_entity_id is not None:
            existing_season = await db.get(Season, result.target_entity_id)
            if existing_season is not None:
                existing_season_id = existing_season.id
                existing_show_id = existing_season.show_id
        return SearchResultDownloadResponse(
            search_result_id=result.id,
            download_client_id=client.id,
            client_name=client.name,
            status="already_submitted",
            selected_at=result.selected_at,
            movie_id=result.target_entity_id if result.target_entity_type == "movie" else None,
            show_id=existing_show_id,
            season_id=existing_season_id,
            category=existing_category,
        )
    if not result.download_url:
        raise AppError("SEARCH_RESULT_NOT_DOWNLOADABLE", "Indexer did not provide a download URL.", status_code=409)
    qbittorrent_client = qbittorrent_client_factory(client.url, client.username or "", client.password or "")
    torznab = None
    published_at = result.published_at
    if published_at is not None and published_at.tzinfo is None:
        published_at = published_at.replace(tzinfo=timezone.utc)
    recent = bool(published_at and published_at >= now - timedelta(days=21))
    add_to_top = (client.recent_priority if recent else client.older_priority) == "first"
    category_destination: str | None = None
    show_folder_name: str | None = None
    show_save_path: str | None = None
    needs_show_destination = result.media_type == MediaType.SHOWS and (
        unattached_show_season or payload.show_folder_name is not None
    )
    if requested_category is not None or needs_show_destination:
        try:
            categories = await qbittorrent_client.list_categories()
        except Exception as exc:
            await qbittorrent_client.close()
            raise AppError("DOWNLOAD_CLIENT_UNAVAILABLE", f"Could not validate qBittorrent category: {exc}", status_code=503) from exc
        selected = next((item for item in categories if item.name == selected_category), None)
        if selected is None:
            await qbittorrent_client.close()
            raise AppError("QBITTORRENT_CATEGORY_NOT_FOUND", "The selected qBittorrent category no longer exists.", status_code=409)
        category_destination = selected.resolved_save_path or None

    if needs_show_destination:
        base_folder = payload.show_folder_name or str(target.get("title") or "")
        target_year = int(target["year"]) if target.get("year") is not None else None
        show_folder_name = show_folder_with_year(
            base_folder,
            target_year,
            payload.include_year_in_show_folder,
        )
        show_save_path = join_qbit_path(category_destination or "", show_folder_name)

    # A brand-new Show is read from TMDB now and created only once qBittorrent
    # has the torrent, as a Movie is. Created first, it would hold SQLite's only
    # write lock while the indexer and qBittorrent answer.
    show_metadata: ShowMetadata | None = None
    if unattached_show_season:
        if target_show is None:
            try:
                show_metadata = await fetch_show_metadata(db, int(target["tmdb_id"]), client_factory=tmdb_factory)
                if show_metadata is None:
                    raise RuntimeError("TMDB did not return show metadata")
            except Exception as exc:
                await qbittorrent_client.close()
                await db.rollback()
                raise AppError("TMDB_UNAVAILABLE", f"Could not prepare Show metadata: {exc}", status_code=503) from exc
            # Reading TMDB updates its health, which must not stay pending.
            await db.commit()
            season_known = any(season.season_number == target_season_number for season in show_metadata.season_plan)
        else:
            season_known = await _show_season(db, target_show, target_season_number) is not None
        if not season_known:
            await qbittorrent_client.close()
            raise AppError("SEASON_NOT_FOUND", "The selected season is not present in Show metadata.", status_code=409)
    qbittorrent_options = {
        "save_path": show_save_path,
        "category": selected_category,
        "auto_tmm": False if show_save_path else None,
        "tags": tuple(client.tags or []),
        "sequential_order": client.sequential_order,
        "first_last_first": client.first_last_first,
        "content_layout": client.content_layout,
        "add_to_top": add_to_top,
    }
    submitted_info_hash: str | None = None
    announce_hosts: tuple[str, ...] = ()
    try:
        if result.download_url.casefold().startswith("magnet:"):
            submitted_info_hash = magnet_info_hash(result.download_url)
            announce_hosts = magnet_announce_hosts(result.download_url)
            blocked = await matching_blocklist_entry(
                db, media_type=result.media_type, target_entity_type=result.target_entity_type,
                target_entity_id=result.target_entity_id, source_title=result.title,
                indexer_id=result.indexer_id, indexer_name=result.indexer_name,
                info_hash=submitted_info_hash,
            )
            if blocked is not None:
                raise AppError("RELEASE_BLOCKLISTED", "This torrent hash is blocklisted for this media.", status_code=409)
            await qbittorrent_client.add_url(
                result.download_url,
                **qbittorrent_options,
            )
        else:
            torznab = torznab_factory(
                indexer.torznab_url,
                indexer.api_key,
                timeout=float(indexer.timeout_seconds),
            )
            torrent_bytes = await torznab.fetch_torrent(result.download_url)
            submitted_info_hash = torrent_payload_info_hash(torrent_bytes)
            announce_hosts = torrent_announce_hosts(torrent_bytes)
            blocked = await matching_blocklist_entry(
                db, media_type=result.media_type, target_entity_type=result.target_entity_type,
                target_entity_id=result.target_entity_id, source_title=result.title,
                indexer_id=result.indexer_id, indexer_name=result.indexer_name,
                info_hash=submitted_info_hash,
            )
            if blocked is not None:
                raise AppError("RELEASE_BLOCKLISTED", "This torrent hash is blocklisted for this media.", status_code=409)
            safe_filename = "".join(character if character.isalnum() or character in " ._-" else "_" for character in result.title).strip()
            await qbittorrent_client.add_torrent(
                torrent_bytes,
                filename=f"{safe_filename[:180] or 'download'}.torrent",
                **qbittorrent_options,
            )
    except AppError:
        raise
    except Exception as exc:
        raise AppError("DOWNLOAD_SUBMISSION_FAILED", f"Could not submit torrent: {exc}", status_code=503) from exc
    finally:
        if torznab is not None:
            await torznab.close()
        await qbittorrent_client.close()

    committed_movie: Movie | None = None
    if unattached_movie:
        committed_movie = await create_movie_from_metadata(
            db,
            tmdb_id=int(target["tmdb_id"]),
            title=str(target["title"]),
            year=int(target["year"]) if target.get("year") is not None else None,
            overview=str(target["overview"]) if target.get("overview") is not None else None,
            poster_ref=str(target["poster_ref"]) if target.get("poster_ref") is not None else None,
            monitored=True,
            source="manual_download",
            library_id=new_title_library_id,
        )
        profile_id_raw = target.get("quality_profile_id")
        if profile_id_raw:
            profile_id = UUID(str(profile_id_raw))
            db.add(
                MediaProfileOverride(
                    media_type=MediaType.MOVIES,
                    movie_id=committed_movie.id,
                    quality_profile_id=profile_id,
                    override_definition={},
                    revision=1,
                )
            )
        result.target_entity_type = "movie"
        result.target_entity_id = committed_movie.id
    elif unattached_show_season:
        if target_show is None:
            target_show = await add_show_from_tmdb(
                db, int(target["tmdb_id"]), monitored=True, library_id=new_title_library_id, metadata=show_metadata
            )
        target_season = await _show_season(db, target_show, target_season_number)
        if target_season is None:
            raise AppError("SEARCH_TARGET_INVALID", "The Show season target could not be committed.", status_code=409)
        profile_id_raw = target.get("quality_profile_id")
        if profile_id_raw and await db.scalar(
            select(MediaProfileOverride).where(MediaProfileOverride.show_id == target_show.id)
        ) is None:
            db.add(
                MediaProfileOverride(
                    media_type=MediaType.SHOWS,
                    show_id=target_show.id,
                    quality_profile_id=UUID(str(profile_id_raw)),
                    override_definition={},
                    revision=1,
                )
            )
        result.target_entity_type = "season"
        result.target_entity_id = target_season.id

    result.selected_at = now
    result.submitted_info_hash = submitted_info_hash
    result.selected_download_client_id = client.id
    result.selection_snapshot = {
        "search_result_id": str(result.id),
        "job_id": str(result.job_id),
        "indexer_id": str(result.indexer_id) if result.indexer_id else None,
        "indexer_name": result.indexer_name,
        "release_name": result.title,
        "submitted_info_hash": submitted_info_hash,
        "size": result.size,
        "seeders": result.seeders,
        "leechers": result.leechers,
        "parser": dict(result.parse_snapshot or {}),
        "quality": result.quality,
        "edition": result.edition,
        "release_group": result.release_group,
        "custom_format_score": result.custom_format_score,
        "custom_format_snapshot": dict(result.custom_format_snapshot or {}),
        "download_client_id": str(client.id),
        "download_client_name": client.name,
        "category": selected_category,
        "category_destination": category_destination,
        "show_folder_name": show_folder_name,
        "save_path": show_save_path,
        "season_number": target_season_number if unattached_show_season else None,
        "download_client_options": {
            "recent": recent,
            "queue_position": "first" if add_to_top else "last",
            "automatic_torrent_management": False if show_save_path else None,
            "sequential_order": client.sequential_order,
            "first_last_first": client.first_last_first,
            "content_layout": client.content_layout,
            "completed_download_handling": client.completed_download_handling,
        },
        "selected_at": now.isoformat(),
    }
    await create_event(
        db,
        "search.download_submitted",
        entity_type=result.target_entity_type,
        entity_id=result.target_entity_id,
        message=f"Submitted {result.title} to {client.name}.",
        details={
            "search_result_id": str(result.id),
            "job_id": str(result.job_id),
            "indexer": result.indexer_name,
            "download_client_id": str(client.id),
            "category": selected_category,
            "save_path": show_save_path,
        },
    )
    await remember_tracker_hosts(db, result.indexer_id, announce_hosts)
    await db.commit()
    # Show the download on its title within seconds: once right away, and once
    # more after qBittorrent has had time to fetch a .torrent from the indexer.
    request_poll(client.id, after_seconds=1)
    request_poll(client.id, after_seconds=8)
    return SearchResultDownloadResponse(
        search_result_id=result.id,
        download_client_id=client.id,
        client_name=client.name,
        status="submitted",
        selected_at=now,
        movie_id=result.target_entity_id if result.target_entity_type == "movie" else None,
        show_id=target_show.id if target_show is not None else None,
        season_id=target_season.id if target_season is not None else None,
        category=selected_category,
        save_path=show_save_path,
    )


async def _show_season(db: AsyncSession, show: Show, season_number: int | None) -> Season | None:
    return await db.scalar(select(Season).where(Season.show_id == show.id, Season.season_number == season_number))


async def _undo_unsent_candidate(
    db: AsyncSession, candidate_id: UUID, earlier: dict[UUID, dict[str, object]]
) -> None:
    """Put Upgrade Media back as it was when a picked release could not be sent."""

    from app.services.upgrade_execution import execution_active

    await db.rollback()
    row = await db.get(UpgradeCandidate, candidate_id, populate_existing=True)
    if row is None or execution_active(row):
        return
    if candidate_id in earlier:
        for key, value in earlier[candidate_id].items():
            setattr(row, key, value)
    else:
        await db.delete(row)
    await db.commit()


async def _grab_as_upgrade(
    db: AsyncSession,
    result: InteractiveSearchResult,
    download_client_id: UUID,
    category: str | None,
    *,
    torznab_factory,
    qbittorrent_client_factory,
) -> SearchResultDownloadResponse | None:
    """Send a picked release as an upgrade of what it replaces.

    A movie's release replaces its file of the same edition; a season pack
    replaces the season's current files. It goes through the Upgrade Media
    pipeline, so the same checks apply and the old media is removed once the
    new one is in. None when there is nothing to replace: the caller grabs it
    as usual.
    """

    from app.services.upgrade_candidates import manual_movie_upgrade, manual_season_upgrade
    from app.services.upgrade_execution import execution_active, submit_upgrade_candidate

    owner = UpgradeCandidate.movie_id if result.target_entity_type == "movie" else UpgradeCandidate.season_id
    columns = [attribute.key for attribute in inspect(UpgradeCandidate).column_attrs]
    earlier: dict[UUID, dict[str, object]] = {
        row.id: {key: getattr(row, key) for key in columns}
        for row in (await db.scalars(select(UpgradeCandidate).where(owner == result.target_entity_id))).all()
    }
    movie: Movie | None = None
    season: Season | None = None
    if result.target_entity_type == "movie":
        movie = await db.get(Movie, result.target_entity_id)
        candidate = await manual_movie_upgrade(db, movie, result) if movie is not None else None
    else:
        season = await db.get(Season, result.target_entity_id)
        candidate = await manual_season_upgrade(db, season, result) if season is not None else None
    if candidate is None:
        return None
    replaces = candidate.current_release_name
    candidate_id = candidate.id
    if not execution_active(candidate):
        # Saved before the disk, the indexer and qBittorrent are asked, so the
        # write lock is not held meanwhile; undone below if the pick fails.
        await db.commit()
    try:
        row = await submit_upgrade_candidate(
            db,
            candidate_id,
            download_client_id=download_client_id,
            category=category,
            delete_old_media=True,
            torznab_client_factory=torznab_factory,
            qbittorrent_client_factory=qbittorrent_client_factory,
        )
    except AppError:
        await _undo_unsent_candidate(db, candidate_id, earlier)
        raise
    await db.commit()
    assert row.selected_download_client_id is not None and row.submitted_at is not None
    request_poll(row.selected_download_client_id, after_seconds=1)
    request_poll(row.selected_download_client_id, after_seconds=8)
    return SearchResultDownloadResponse(
        search_result_id=result.id,
        download_client_id=row.selected_download_client_id,
        client_name=row.selected_download_client_name or "",
        status="submitted",
        selected_at=row.submitted_at,
        movie_id=movie.id if movie is not None else None,
        show_id=season.show_id if season is not None else None,
        category=row.selected_category,
        upgrade_candidate_id=row.id,
        replaces_release=replaces,
    )
