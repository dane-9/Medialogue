"""Connecting Kodi: pairing, the library a Kodi follows, and the add-on itself."""

from __future__ import annotations

import html
import re
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response, status
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import require_admin, require_csrf
from app.core.errors import AppError
from app.core.security import digest_token, new_token
from app.db.session import get_db, release_connection
from app.models.auth import AdminUser
from app.models.domain import KodiDevice, Library, MediaType, Movie, Show, utcnow
from app.schemas.kodi import (
    KodiDeviceResponse,
    KodiHiddenLibrary,
    KodiHiddenResponse,
    KodiHiddenTitle,
    KodiLibraryResponse,
    KodiPairingCodeResponse,
    KodiPairRequest,
    KodiPairResponse,
    KodiStatus,
    KodiVisibilityRequest,
    KodiVisibilityResponse,
)
from app.services.kodi import ADDON_ID, PAIRING_CODE_SECONDS, addon_package, build_kodi_library, pairing_codes
from app.services.shared_results import drop_shared_results, shared_result

router = APIRouter(prefix="/kodi", tags=["kodi"])
#: Not under /api: Kodi browses this like a folder to install the add-on.
download_router = APIRouter(prefix="/kodi", include_in_schema=False)


async def require_kodi(request: Request, db: AsyncSession = Depends(get_db)) -> KodiDevice:
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    device = None
    if scheme.lower() == "bearer" and token:
        device = await db.scalar(select(KodiDevice).where(KodiDevice.token_digest == digest_token(token.strip())))
    if device is None:
        raise AppError("KODI_NOT_CONNECTED", "This Kodi is not connected to Medialogue.", status_code=401)
    return device


@router.get("/devices", response_model=list[KodiDeviceResponse])
async def list_devices(_: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)) -> list[KodiDeviceResponse]:
    rows = await db.scalars(select(KodiDevice).order_by(KodiDevice.created_at))
    return [KodiDeviceResponse.model_validate(row) for row in rows]


@router.delete("/devices/{device_id}", status_code=status.HTTP_204_NO_CONTENT, response_class=Response)
async def disconnect_device(device_id: UUID, _: object = Depends(require_csrf), db: AsyncSession = Depends(get_db)) -> Response:
    device = await db.get(KodiDevice, device_id)
    if device is None:
        raise AppError("NOT_FOUND", "That Kodi is not connected.", status_code=404)
    await db.delete(device)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/pairing-code", response_model=KodiPairingCodeResponse)
async def create_pairing_code(_: object = Depends(require_csrf)) -> KodiPairingCodeResponse:
    return KodiPairingCodeResponse(code=pairing_codes.create(), expires_in=PAIRING_CODE_SECONDS)


@router.post("/pair", response_model=KodiPairResponse, status_code=status.HTTP_201_CREATED)
async def pair(payload: KodiPairRequest, db: AsyncSession = Depends(get_db)) -> KodiPairResponse:
    if not pairing_codes.redeem(payload.code):
        raise AppError("KODI_CODE_INVALID", "That code is wrong or has expired.", status_code=403)
    token = new_token()
    device = KodiDevice(name=payload.name.strip() or "Kodi", token_digest=digest_token(token), status={})
    db.add(device)
    await db.commit()
    return KodiPairResponse(token=token, device_id=device.id)


@router.get("/library", response_model=KodiLibraryResponse)
async def kodi_library(request: Request, _: KodiDevice = Depends(require_kodi), db: AsyncSession = Depends(get_db)) -> Response:
    await release_connection(db)
    library = await shared_result(("kodi",), db, build_kodi_library)
    etag = f'"{library["revision"]}"'
    # GZip marks a compressed answer's tag as weak; it is the same list.
    if etag in request.headers.get("If-None-Match", "").replace("W/", ""):
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers={"ETag": etag})
    return JSONResponse(library, headers={"ETag": etag})


@router.get("/hidden", response_model=KodiHiddenResponse)
async def list_hidden(_: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)) -> KodiHiddenResponse:
    libraries = await db.scalars(select(Library).where(Library.kodi_hidden).order_by(Library.sort_order, Library.name))
    titles: list[KodiHiddenTitle] = []
    for model, media_type in ((Movie, "movies"), (Show, "shows")):
        rows = await db.execute(
            select(model.id, model.tmdb_id, model.title, model.year, model.poster_ref).where(model.kodi_hidden)
        )
        titles += [
            KodiHiddenTitle(
                id=title_id, resource_id=str(tmdb_id or title_id), media_type=media_type, title=title, year=year, poster_ref=poster,
            )
            for title_id, tmdb_id, title, year, poster in rows
        ]
    return KodiHiddenResponse(
        libraries=[KodiHiddenLibrary(id=row.id, name=row.name, kind=row.kind.value) for row in libraries],
        titles=sorted(titles, key=lambda item: (item.title.casefold(), item.year or 0)),
    )


@router.put("/visibility", response_model=KodiVisibilityResponse)
async def set_visibility(
    payload: KodiVisibilityRequest, _: object = Depends(require_csrf), db: AsyncSession = Depends(get_db)
) -> KodiVisibilityResponse:
    """Keep titles out of Kodi, or let them back in. Nothing else about them changes."""

    model = Movie if payload.media_type == MediaType.MOVIES.value else Show
    ids = list(dict.fromkeys(payload.ids))
    updated = 0
    for index in range(0, len(ids), 500):
        result = await db.execute(
            update(model)
            .where(model.id.in_(ids[index:index + 500]), model.kodi_hidden.is_not(payload.hidden))
            .values(kodi_hidden=payload.hidden)
            .execution_options(synchronize_session=False)
        )
        updated += int(result.rowcount or 0)
    await db.commit()
    # Only these show it; main.py leaves the Replace and Upgrade queues alone for this path.
    drop_shared_results("kodi", payload.media_type)
    return KodiVisibilityResponse(updated=updated)


@router.put("/status", status_code=status.HTTP_204_NO_CONTENT, response_class=Response)
async def report_status(payload: KodiStatus, device: KodiDevice = Depends(require_kodi), db: AsyncSession = Depends(get_db)) -> Response:
    device.status = payload.model_dump()
    device.last_seen_at = utcnow()
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@download_router.get("/")
async def addon_folder() -> HTMLResponse:
    """A folder listing Kodi's file manager can read, holding only the add-on."""

    name = html.escape(f"{ADDON_ID}-{addon_package()[0]}.zip")
    return HTMLResponse(f'<html><head><title>Index of /kodi/</title></head><body><a href="{name}">{name}</a></body></html>')


@download_router.api_route(f"/{ADDON_ID}-{{version}}.zip", methods=["GET", "HEAD"])
async def addon_zip(version: str, request: Request) -> Response:
    current, package = addon_package()
    if version != current:
        raise AppError("NOT_FOUND", "That version of the add-on is not available.", status_code=404)
    # Kodi opens a ZIP over HTTP by seeking in it, so it needs byte ranges, and
    # the bytes as they are: naming an encoding keeps GZip off them.
    headers = {"Accept-Ranges": "bytes", "Content-Encoding": "identity"}
    size = len(package)
    asked = re.fullmatch(r"bytes=(\d*)-(\d*)", request.headers.get("Range", "").strip())
    if asked is None or not any(asked.groups()):
        return Response(package, media_type="application/zip", headers=headers)
    first, last = asked.groups()
    start = int(first) if first else max(0, size - int(last))
    end = min(int(last), size - 1) if first and last else size - 1
    if start > end:
        return Response(status_code=416, headers={**headers, "Content-Range": f"bytes */{size}"})
    headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    return Response(package[start:end + 1], status_code=206, media_type="application/zip", headers=headers)
