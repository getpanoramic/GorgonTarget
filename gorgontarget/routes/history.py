from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from ..utils import (
    async_client,
    build_sonarr_images,
    get_medusa_key,
    logger,
    medusa_headers,
    parse_date,
    parse_date_for_sort,
)

router = APIRouter()


@router.get("/api/v3/history")
async def get_history(
    page: int = Query(1),
    pageSize: int = Query(100),
    seriesIds: Optional[str] = Query(None),  # Comma-separated IDs
    includeEpisode: bool = Query(False),
    targetSeries: Optional[int] = None,
    api_key: str = Depends(get_medusa_key),
):
    try:
        # Resolve requested series IDs
        target_series_ids = set()
        if seriesIds:
            target_series_ids = {
                int(i.strip()) for i in seriesIds.split(",") if i.strip().isdigit()
            }

        # Medusa's history endpoint with specific query params
        params = {
            "page": page,
            "limit": pageSize,
            "sort": '[{"field":"date","type":"desc"}]',
            "filter": "{}",
            **({} if targetSeries else {"compact": "true"}),
        }
        from ..backend import slug_for

        seriesSlug = slug_for(api_key, targetSeries) if targetSeries else None
        res = await async_client.get(
            "/api/v2/history" + ("/" + seriesSlug if seriesSlug else ""),
            params=params,
            headers=medusa_headers(api_key),
        )
        if res.status_code != 200:
            raise HTTPException(res.status_code, "History unavailable")

        data = res.json()

        # Filter and transform
        filtered_records = []

        # Medusa returns a list of grouped items, need to flatten them first
        all_records = []
        for group in data:
            for row in group.get("rows", [group]):
                # Enrich row with data from group
                row["showTitle"] = group.get("showTitle") or row.get("showTitle", "Unknown")
                row["showSlug"] = group.get("showSlug") or row.get("showSlug", "0")
                all_records.append(row)

        # Before transforming, sort the raw data to ensure chronological order from Medusa
        all_records.sort(key=lambda x: parse_date_for_sort(x.get("actionDate", 0)), reverse=True)

        for i, item in enumerate(all_records):
            # Extract identifiers - use showSlug for series mapping
            series_id_str = item.get("showSlug", "0")
            from ..backend import series_id as map_id

            series_id = map_id(series_id_str) if series_id_str else 0

            show_title = item.get("showTitle", "Unknown")
            season = item.get("season", 0)
            episode = item.get("episode", 0)

            # If episode_id is missing, use the unique history item id as a proxy
            episode_id = (
                int(item.get("episode_id", 0))
                if item.get("episode_id")
                else int(item.get("id", i + 1))
            )

            if targetSeries or (
                "season" in item and "episode" in item and not item.get("episode_id")
            ):
                from .episodes import episode_id as make_id

                episode_id = make_id(series_id, season, episode)
            if target_series_ids and series_id not in target_series_ids:
                continue

            filtered_records.append(
                {
                    "id": int(item.get("id", i + 1)),
                    "episodeId": episode_id,
                    "seriesId": series_id,
                    "sourceTitle": show_title,
                    "eventType": "grabbed"
                    if item.get("statusName") == "Snatched"
                    else "downloadFailed"
                    if item.get("statusName") == "Failed"
                    else "downloadFolderImported",
                    "date": parse_date(item.get("actionDate", 0)),
                    "quality": {
                        "quality": {
                            "id": int(item.get("quality", 0)),
                            "name": "Unknown",
                            "source": "unknown",
                            "resolution": 0,
                        },
                        "revision": {"version": 1, "real": 0, "isRepack": False},
                    },
                    "languages": [{"id": 1, "name": "English"}],
                    "downloadId": item.get("infoHash", ""),
                    "customFormats": [],
                    "customFormatScore": 0,
                    "qualityCutoffNotMet": False,
                    "series": {
                        "id": series_id,
                        "title": show_title,
                        "status": "continuing",
                        "images": build_sonarr_images(series_id),
                    },
                    "episode": {
                        "id": episode_id,
                        "seriesId": series_id,
                        "seasonNumber": season,
                        "episodeNumber": episode,
                        "title": item.get("episodeTitle", "Unknown Episode"),
                        "hasFile": True,
                        "monitored": True,
                        "series": {
                            "id": series_id,
                            "title": show_title,
                            "status": "continuing",
                            "images": build_sonarr_images(series_id),
                        },
                        "images": build_sonarr_images(series_id),
                    },
                    "data": {"seriesId": series_id, "episodeId": episode_id},
                }
            )

        logger.debug(f"Returning {len(filtered_records)} records to client.")

        return {
            "page": page,
            "pageSize": pageSize,
            "totalRecords": int(res.headers.get("X-Pagination-Count", len(filtered_records))),
            "records": filtered_records,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, "Unable to read history") from e


@router.get("/api/v3/history/series")
async def series_history(
    seriesId: int,
    seasonNumber: int | None = None,
    eventType: str | None = None,
    includeEpisode: bool = False,
    includeSeries: bool = False,
    api_key: str = Depends(get_medusa_key),
):
    rows = []
    page = 1
    while True:
        data = await get_history(page, 100, None, True, seriesId, api_key)
        chunk = data["records"]
        if not chunk:
            break
        rows.extend(
            r
            for r in chunk
            if seasonNumber is None or r.get("episode", {}).get("seasonNumber") == seasonNumber
        )
        if len(chunk) < 100 or len(chunk) + 100 * (page - 1) >= data["totalRecords"]:
            break
        page += 1
    if eventType:
        name = {"1": "grabbed", "3": "downloadFolderImported", "4": "downloadFailed"}.get(
            eventType, eventType
        )
        rows = [r for r in rows if r["eventType"] == name]
    for row in rows:
        if not includeEpisode:
            row.pop("episode", None)
        if not includeSeries:
            row.pop("series", None)
    return rows


@router.post("/api/v3/history/failed/{id}")
async def mark_history_failed(id: int, api_key: str = Depends(get_medusa_key)):
    raise HTTPException(501, "Medusa cannot mark an existing history event failed")
