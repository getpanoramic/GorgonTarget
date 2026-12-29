"""Sonarr-compatible blocklist adapter backed by Medusa's failed downloads."""

from typing import Literal, Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from ..utils import async_client, get_medusa_key, logger, medusa_headers

router = APIRouter()

_GET_FAILED = "/api/v2/internal/getFailed"
_REMOVE_FAILED = "/api/v2/internal/removeFailed"

_QUALITIES = {
    "2160p": {"id": 1, "name": "2160p", "source": "web", "resolution": 2160},
    "1080p": {"id": 2, "name": "1080p", "source": "web", "resolution": 1080},
    "720p": {"id": 3, "name": "720p", "source": "web", "resolution": 720},
    "480p": {"id": 4, "name": "480p", "source": "web", "resolution": 480},
    "Unknown": {"id": 0, "name": "Unknown", "source": "unknown", "resolution": 0},
}


def _provider_name(row):
    provider = row.get("provider")
    return provider.get("name") if isinstance(provider, dict) else None


# Medusa exposes no timestamp; ROWID follows insertion order and serves as the date sort key.
_SORT_FIELDS = {
    "date": lambda row: row["id"],
    "id": lambda row: row["id"],
    "sourceTitle": lambda row: row.get("release"),
    "size": lambda row: row.get("size"),
    "indexer": _provider_name,
}


class BlocklistBulkResource(BaseModel):
    ids: Optional[list[int]] = None


def _error_status(res):
    return res.status_code if 400 <= res.status_code < 600 else 502


def _unexpected(exc):
    logger.error(f"Blocklist error: {exc}")
    return HTTPException(500, "Internal server error")


async def _failed_rows(api_key: str) -> list[dict]:
    """Fetch failed.db rows with their real SQLite ROWIDs (limit=0 means all)."""
    try:
        res = await async_client.get(
            _GET_FAILED, params={"limit": 0}, headers=medusa_headers(api_key)
        )
    except httpx.TimeoutException:
        raise HTTPException(504, "Medusa timed out")
    except httpx.HTTPError:
        raise HTTPException(502, "Medusa unavailable")
    if res.status_code != 200:
        logger.error(f"Blocklist fetch failed: {res.status_code}")
        raise HTTPException(_error_status(res), "Medusa rejected the request")

    try:
        payload = res.json()
    except ValueError:
        raise HTTPException(502, "Invalid response from Medusa")
    if isinstance(payload, dict):
        payload = payload.get("data")
    if not isinstance(payload, list):
        raise HTTPException(502, "Invalid Medusa collection")

    ids = set()
    for row in payload:
        if not isinstance(row, dict):
            raise HTTPException(502, "Invalid Medusa failed entry")
        ident = row.get("id")
        if isinstance(ident, bool) or not isinstance(ident, int) or ident <= 0:
            raise HTTPException(502, "Invalid Medusa ROWID")
        if ident in ids:
            raise HTTPException(502, "Duplicate Medusa ROWID")
        ids.add(ident)
    return payload


def _record(row: dict) -> dict:
    release = row.get("release") or ""
    lower = release.lower()
    name = next((q for q in ("2160p", "1080p", "720p", "480p") if q in lower), "Unknown")
    return {
        "id": row["id"],
        "sourceTitle": release,
        "languages": None,
        "quality": {
            "quality": _QUALITIES[name],
            "revision": {"version": 1, "real": 0, "isRepack": False},
        },
        "date": None,
        "indexer": _provider_name(row),
        "message": None,
    }


@router.get("/api/v3/blocklist")
async def get_blocklist(
    page: int = Query(1, ge=1),
    pageSize: int = Query(10, ge=1),
    sortKey: str = Query("date"),
    sortDirection: Literal["ascending", "descending"] = Query("descending"),
    seriesIds: Optional[list[int]] = Query(None),
    protocols: Optional[list[str]] = Query(None),
    api_key: str = Depends(get_medusa_key),
):
    if seriesIds or protocols:
        raise HTTPException(501, "Filtering by seriesIds or protocols is unsupported")
    if sortKey not in _SORT_FIELDS:
        raise HTTPException(501, f"Sorting by '{sortKey}' is unsupported")
    try:
        rows = await _failed_rows(api_key)
        extract = _SORT_FIELDS[sortKey]
        rows.sort(
            key=lambda row: (
                extract(row) is None,
                extract(row) if extract(row) is not None else "",
            ),
            reverse=sortDirection == "descending",
        )
        start = (page - 1) * pageSize
        return {
            "page": page,
            "pageSize": pageSize,
            "sortKey": sortKey,
            "sortDirection": sortDirection,
            "totalRecords": len(rows),
            "records": [_record(row) for row in rows[start : start + pageSize]],
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise _unexpected(exc)


async def _delete_failed(api_key: str, ids: list[int]) -> dict:
    targets = list(dict.fromkeys(ids))
    if not targets:
        raise HTTPException(400, "No blocklist IDs provided")
    if any(isinstance(i, bool) or i <= 0 for i in targets):
        raise HTTPException(400, "Invalid blocklist ID")

    available = {row["id"] for row in await _failed_rows(api_key)}
    missing = [i for i in targets if i not in available]
    if missing:
        raise HTTPException(404, f"Blocklist IDs not found: {missing}")

    try:
        res = await async_client.post(
            _REMOVE_FAILED, json={"remove": targets}, headers=medusa_headers(api_key)
        )
    except httpx.TimeoutException:
        raise HTTPException(504, "Medusa timed out")
    except httpx.HTTPError:
        raise HTTPException(502, "Medusa unavailable")
    if not 200 <= res.status_code < 300:
        logger.error(f"Blocklist removal failed: {res.status_code}")
        raise HTTPException(_error_status(res), "Medusa rejected the removal")

    remaining = {row["id"] for row in await _failed_rows(api_key)} & set(targets)
    if remaining:
        logger.error(f"Blocklist removal incomplete: {sorted(remaining)}")
        raise HTTPException(502, "Medusa did not remove all requested items")
    return {"status": "success"}


@router.delete("/api/v3/blocklist/bulk")
async def delete_blocklist_bulk(
    body: BlocklistBulkResource,
    api_key: str = Depends(get_medusa_key),
):
    try:
        return await _delete_failed(api_key, body.ids or [])
    except HTTPException:
        raise
    except Exception as exc:
        raise _unexpected(exc)


@router.delete("/api/v3/blocklist/{id}")
async def delete_blocklist_item(id: int, api_key: str = Depends(get_medusa_key)):
    try:
        return await _delete_failed(api_key, [id])
    except HTTPException:
        raise
    except Exception as exc:
        raise _unexpected(exc)
