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


async def filtered_rows(rows, key, series_ids, protocols):
    import re

    from ..backend import api, series_id, slug_of
    from ..client import MedusaClient

    def as_list(value):
        if value is None:
            return []
        if isinstance(value, str) or isinstance(value, int):
            return [value]
        if not isinstance(value, (list, tuple, set)):
            raise HTTPException(status_code=422, detail="Invalid filter")
        return list(value)

    def normalize_protocol(value):
        if value is None or isinstance(value, bool):
            return None
        mapping = {
            0: "unknown",
            1: "usenet",
            2: "torrent",
            "0": "unknown",
            "1": "usenet",
            "2": "torrent",
            "unknown": "unknown",
            "usenet": "usenet",
            "nzb": "usenet",
            "torrent": "torrent",
        }
        key = value.strip().lower() if isinstance(value, str) else value
        return mapping.get(key)

    def normalize_title(value):
        return re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()

    wanted_series = set()
    for value in as_list(series_ids):
        try:
            wanted_series.add(int(value))
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="Invalid series id")

    wanted_protocols = set()
    for value in as_list(protocols):
        normalized = normalize_protocol(value)
        if normalized is None:
            raise HTTPException(status_code=422, detail="Invalid protocol")
        wanted_protocols.add(normalized)

    if not wanted_series and not wanted_protocols:
        return rows

    titles = {}
    if wanted_series:
        shows = await MedusaClient(key).get_all_series()
        if not isinstance(shows, list):
            raise HTTPException(
                status_code=502, detail="Invalid upstream series response"
            )
        for show in shows:
            if not isinstance(show, dict):
                raise HTTPException(
                    status_code=502, detail="Invalid upstream series response"
                )
            title = show.get("title")
            if not isinstance(title, str) or not title.strip():
                continue
            sid = series_id(slug_of(show))
            if sid is None:
                continue
            try:
                sid = int(sid)
            except (TypeError, ValueError):
                continue
            name = normalize_title(title)
            if not name:
                continue
            titles.setdefault(name, set()).add(sid)
        titles = {
            name: next(iter(sids)) for name, sids in titles.items() if len(sids) == 1
        }
        title_names = sorted(titles, key=len, reverse=True)

    provider_protocols = {}
    if wanted_protocols:
        providers = await api(key, "GET", "providers")
        if not isinstance(providers, list):
            raise HTTPException(
                status_code=502, detail="Invalid upstream providers response"
            )
        for provider in providers:
            if not isinstance(provider, dict) or "id" not in provider:
                raise HTTPException(
                    status_code=502, detail="Invalid upstream providers response"
                )
            provider_protocols[provider["id"]] = (
                normalize_protocol(provider.get("type")) or "unknown"
            )

    marker = re.compile(
        r"^(?:s\d{1,2}e\d{1,3}|\d{1,2}x\d{1,3}|\d{4} \d{2} \d{2})(?: |$)"
    )
    result = []
    for row in rows:
        if not isinstance(row, dict):
            raise HTTPException(status_code=502, detail="Invalid blocklist row")
        item = dict(row)
        if wanted_series:
            release = item.get("release")
            matches = set()
            if isinstance(release, str):
                normalized_release = normalize_title(release)
                for name in title_names:
                    prefix = name + " "
                    if normalized_release.startswith(prefix) and marker.match(
                        normalized_release[len(prefix) :]
                    ):
                        matches.add(titles[name])
            if len(matches) != 1 or next(iter(matches)) not in wanted_series:
                continue
            item["seriesId"] = next(iter(matches))
        if wanted_protocols:
            provider = item.get("provider")
            provider_id = provider.get("id") if isinstance(provider, dict) else None
            provider_key = (
                provider_id
                if isinstance(provider_id, (str, int, float, tuple))
                else None
            )
            protocol = provider_protocols.get(provider_key, "unknown")
            if protocol not in wanted_protocols:
                continue
            item["protocol"] = protocol
        result.append(item)
    return result


def _record(row: dict) -> dict:
    release = row.get("release") or ""
    lower = release.lower()
    name = next(
        (q for q in ("2160p", "1080p", "720p", "480p") if q in lower), "Unknown"
    )
    return {
        "id": row["id"],
        "sourceTitle": release,
        "seriesId": row.get("seriesId"),
        "protocol": row.get("protocol", "unknown"),
        "size": row.get("size"),
        "languages": [],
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
    if sortKey not in _SORT_FIELDS:
        raise HTTPException(501, f"Sorting by '{sortKey}' is unsupported")
    try:
        rows = await _failed_rows(api_key)
        rows = await filtered_rows(rows, api_key, seriesIds, protocols)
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
