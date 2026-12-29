import asyncio
from datetime import datetime, timedelta, timezone
from typing import List

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query

from ..backend import series_id as map_series
from ..models_calendar import CalendarEpisode
from ..utils import (
    build_sonarr_images,
    get_async_client,
    get_medusa_key,
    logger,
    medusa_headers,
)
from .episodes import episode_id as calendar_id

router = APIRouter()


def ensure_aware(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _parse_date(value: str | None, default: datetime) -> datetime:
    if not value:
        return default
    return ensure_aware(datetime.fromisoformat(value.replace("Z", "+00:00")))


async def _fetch_calendar(
    *,
    start_dt: datetime,
    end_dt: datetime,
    unmonitored: bool,
    includeSeries: bool,
    includeEpisodeFile: bool,
    includeEpisodeImages: bool,
    api_key: str,
    client: httpx.AsyncClient,
) -> list[dict]:
    if asyncio.iscoroutine(client):
        async_client = await client
    else:
        async_client = client

    if start_dt > end_dt:
        raise HTTPException(422, "Invalid date range")

    params = [
        ("category[]", "today"),
        ("category[]", "soon"),
        ("category[]", "later"),
        ("category[]", "missed"),
        *([("paused", "true")] if unmonitored else []),
    ]

    res = await async_client.get("/api/v2/schedule", params=params, headers=medusa_headers(api_key))
    if res.status_code != 200:
        logger.error(f"Calendar fetch failed: {res.status_code} - {res.text}")
        raise HTTPException(res.status_code, "Calendar unavailable")

    data = res.json()
    logger.debug(f"DEBUG: Calendar raw data keys: {list(data.keys())}")

    # Combine all calendar categories (including 'missed')
    combined = (
        data.get("today", [])
        + data.get("soon", [])
        + data.get("later", [])
        + data.get("missed", [])
    )

    records = []
    seen = set()
    for item in combined:
        if item.get("paused") and not unmonitored:
            continue
        logger.debug(
            f"DEBUG: Processing calendar item: {item.get('showName', 'Unknown')} - {item.get('season', '0')}x{item.get('episode', '0')}"
        )
        airdate_str = item.get("localAirTime") or item.get("airdate")
        if not airdate_str:
            logger.debug(
                f"DEBUG: Skipping item due to missing airdate: {item.get('epName', 'Unknown')}"
            )
            continue

        # Filter by start/end dates
        try:
            airdate_dt = ensure_aware(datetime.fromisoformat(airdate_str.replace("Z", "+00:00")))
        except ValueError:
            continue
        if not start_dt <= airdate_dt <= end_dt:
            continue
        series_id = (
            map_series(item["showSlug"])
            if item.get("showSlug") and item["showSlug"][-1].isdigit()
            else int(item["tvdbid"])
        )
        # Use deterministic hash based on unique components to avoid collisions
        episode_id = calendar_id(series_id, item.get("season", 0), item.get("episode", 0))

        # Construct minimal compatible CalendarResource
        record = {
            "id": episode_id,
            "seriesId": series_id,
            "seasonNumber": item.get("season", 0),
            "episodeNumber": item.get("episode", 0),
            "title": item.get("epName", "Unknown Episode"),
            "airDate": airdate_str.split("T")[0] if airdate_str else None,
            "airDateUtc": airdate_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "hasFile": False,
            "monitored": not item.get("paused", False),
            "series": {
                "id": series_id,
                "images": build_sonarr_images(series_id),
                "remotePoster": build_sonarr_images(series_id)[0]["remoteUrl"],
                "title": item.get("showName", "Unknown"),
                "status": "continuing",
                "year": item.get("year", 0),
                "monitored": not item.get("paused", False),
            }
            if includeSeries
            else None,
            "images": build_sonarr_images(series_id, api_key) if includeEpisodeImages else [],
        }
        if episode_id in seen:
            continue
        seen.add(episode_id)
        if includeEpisodeFile:
            from .episodes import episode

            detailed = await episode(episode_id, True, api_key)
            for field in ("episodeFile", "episodeFileId", "hasFile", "monitored"):
                record[field] = detailed.get(field)
        records.append(record)

    logger.debug(f"DEBUG: Returning {len(records)} calendar records.")
    return records


@router.get("/api/v3/calendar", response_model=List[CalendarEpisode])
async def get_calendar(
    start: str | None = None,
    end: str | None = None,
    unmonitored: bool = Query(False),
    includeSeries: bool = Query(True),
    includeEpisodeFile: bool = Query(False),
    includeEpisodeImages: bool = Query(False),
    tags: str = Query(None),
    api_key: str = Depends(get_medusa_key),
    client: httpx.AsyncClient = Depends(get_async_client),
):
    try:
        # Robust date parsing for filtering
        try:
            start_dt = _parse_date(
                start,
                datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0),
            )
            end_dt = _parse_date(end, start_dt + timedelta(days=2))
        except ValueError:
            raise HTTPException(422, "Invalid date range")

        return await _fetch_calendar(
            start_dt=start_dt,
            end_dt=end_dt,
            unmonitored=unmonitored,
            includeSeries=includeSeries,
            includeEpisodeFile=includeEpisodeFile,
            includeEpisodeImages=includeEpisodeImages,
            api_key=api_key,
            client=client,
        )
    except HTTPException:
        raise
    except (ValueError, TypeError, KeyError):
        raise HTTPException(502, "Invalid calendar data")


@router.get("/api/v3/calendar/{id}", response_model=CalendarEpisode)
async def get_calendar_by_id(
    id: int,
    api_key: str = Depends(get_medusa_key),
    client: httpx.AsyncClient = Depends(get_async_client),
):
    try:
        records = await _fetch_calendar(
            start_dt=datetime(1970, 1, 1, tzinfo=timezone.utc),
            end_dt=datetime(2100, 1, 1, tzinfo=timezone.utc),
            unmonitored=True,
            includeSeries=True,
            includeEpisodeFile=False,
            includeEpisodeImages=False,
            api_key=api_key,
            client=client,
        )
    except HTTPException:
        raise
    except (ValueError, TypeError, KeyError):
        raise HTTPException(502, "Invalid calendar data")

    for record in records:
        if record.get("id") == id:
            return record
    raise HTTPException(404, "Episode not found")
