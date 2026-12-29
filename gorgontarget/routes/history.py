import json
from datetime import date as date_cls
from datetime import datetime, timezone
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

_FETCH_LIMIT = 500
_MAX_HISTORY_PAGES = 100

_EVENT_BY_NUMBER = {
    0: "unknown",
    1: "grabbed",
    2: "seriesFolderImported",
    3: "downloadFolderImported",
    4: "downloadFailed",
    5: "episodeFileDeleted",
    6: "episodeFileRenamed",
    7: "downloadIgnored",
}

_EVENT_ALIASES = {
    "unknown": "unknown",
    "grabbed": "grabbed",
    "snatched": "grabbed",
    "snatched(proper)": "grabbed",
    "snatched(any)": "grabbed",
    "seriesfolderimported": "seriesFolderImported",
    "downloadfolderimported": "downloadFolderImported",
    "downloaded": "downloadFolderImported",
    "downloadfailed": "downloadFailed",
    "failed": "downloadFailed",
    "episodefiledeleted": "episodeFileDeleted",
    "archived": "episodeFileDeleted",
    "deleted": "episodeFileDeleted",
    "episodefilerenamed": "episodeFileRenamed",
    "renamed": "episodeFileRenamed",
    "downloadignored": "downloadIgnored",
    "ignored": "downloadIgnored",
    "skipped": "downloadIgnored",
    "subtitled": "downloadFolderImported",
}


def _safe_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return default


def _tokens(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        result = []
        for item in value:
            result.extend(_tokens(item))
        return result
    text = str(value).strip()
    if not text:
        return []
    return [part.strip() for part in text.split(",") if part.strip()]


def _parse_ints(value):
    result = []
    for token in _tokens(value):
        parsed = _safe_int(token, None)
        if parsed is not None:
            result.append(parsed)
    return result


def _normalize_event_name(value):
    text = str(value).strip()
    if not text:
        return "unknown"
    key = text.lower().replace("_", "").replace("-", "").replace(" ", "")
    if key in _EVENT_ALIASES:
        return _EVENT_ALIASES[key]
    if key.startswith("snatched") or key.startswith("grabbed"):
        return "grabbed"
    if key.startswith("failed") or key.startswith("downloadfailed"):
        return "downloadFailed"
    if "folderimported" in key or key.startswith("downloaded"):
        return "downloadFolderImported"
    if key.startswith("subtitled"):
        return "downloadFolderImported"
    if "deleted" in key or key.startswith("archived"):
        return "episodeFileDeleted"
    if "renamed" in key:
        return "episodeFileRenamed"
    if "ignored" in key or key.startswith("skipped"):
        return "downloadIgnored"
    return "unknown"


def _event_type(item):
    name = item.get("statusName")
    if name is not None and str(name).strip():
        return _normalize_event_name(name)
    status = item.get("status")
    if isinstance(status, str) and not status.strip().lstrip("-").isdigit():
        return _normalize_event_name(status)
    if status is not None:
        number = _safe_int(status, None)
        if number in _EVENT_BY_NUMBER:
            return _EVENT_BY_NUMBER[number]
    return "unknown"


def _parse_event_types(value):
    result = set()
    for token in _tokens(value):
        text = token.strip()
        if not text:
            continue
        key = text.lower().replace("_", "").replace("-", "").replace(" ", "")
        if key in _EVENT_ALIASES:
            result.add(_EVENT_ALIASES[key])
            continue
        try:
            number = int(text)
        except ValueError:
            result.add(key)
            continue
        result.add(_EVENT_BY_NUMBER.get(number, f"#{number}"))
    return result


def _to_timestamp(value):
    if isinstance(value, (int, str)):
        text = str(value)
        if len(text) == 14 and text.isdigit():
            try:
                return datetime.strptime(text, "%Y%m%d%H%M%S").replace(
                    tzinfo=timezone.utc
                ).timestamp()
            except ValueError:
                return None
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date_cls):
        dt = datetime(value.year, value.month, value.day)
    else:
        if isinstance(value, (int, float)):
            number = float(value)
            return number / 1000.0 if abs(number) > 1e12 else number
        text = str(value).strip()
        if not text:
            return None
        try:
            number = float(text)
            return number / 1000.0 if abs(number) > 1e12 else number
        except ValueError:
            pass
        iso = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        try:
            dt = datetime.fromisoformat(iso)
        except ValueError:
            dt = None
            for fmt in (
                "%Y-%m-%d %H:%M:%S",
                "%Y-%m-%dT%H:%M:%S",
                "%Y-%m-%d %H:%M:%S.%f",
                "%Y-%m-%dT%H:%M:%S.%f",
                "%Y-%m-%d",
            ):
                try:
                    dt = datetime.strptime(text, fmt)
                    break
                except ValueError:
                    continue
            if dt is None:
                try:
                    parsed = parse_date_for_sort(value)
                except Exception:
                    return None
                if isinstance(parsed, datetime):
                    dt = parsed
                elif isinstance(parsed, (int, float)):
                    return float(parsed)
                else:
                    parsed_text = str(parsed).strip()
                    if parsed_text.endswith(("Z", "z")):
                        parsed_text = parsed_text[:-1] + "+00:00"
                    try:
                        dt = datetime.fromisoformat(parsed_text)
                    except ValueError:
                        try:
                            return float(parsed)
                        except (TypeError, ValueError):
                            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _header_int(headers, name):
    if not headers:
        return None
    value = headers.get(name)
    if value is None:
        target = name.lower()
        for key, item in headers.items():
            if str(key).lower() == target:
                value = item
                break
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _flatten_history(data):
    rows = []
    for group in data:
        if not isinstance(group, dict):
            continue
        group_title = group.get("showTitle")
        group_slug = group.get("showSlug") or group.get("showslug") or group.get("series")
        nested = group.get("rows")
        items = nested if isinstance(nested, list) else [group]
        for row in items:
            if not isinstance(row, dict):
                continue
            item = dict(row)
            if not item.get("showTitle"):
                item["showTitle"] = group_title or "Unknown"
            if not item.get("showSlug"):
                item["showSlug"] = group_slug or "0"
            if item.get("actionDate") is None and group.get("actionDate") is not None:
                item["actionDate"] = group.get("actionDate")
            if item.get("quality") is None and group.get("quality") is not None:
                item["quality"] = group.get("quality")
            rows.append(item)
    return rows


async def _fetch_history_rows(
    api_key,
    target_series=None,
    sort_key="date",
    descending=True,
    since_timestamp=None,
):
    from ..backend import slug_for

    series_slug = slug_for(api_key, target_series) if target_series else None
    path = "/api/v2/history" + ("/" + series_slug if series_slug else "")
    medusa_field = {"date": "date", "eventtype": "action", "quality": "quality"}.get(
        sort_key, "date"
    )
    direction = "desc" if descending else "asc"
    sort_value = json.dumps([{"field": medusa_field, "type": direction}], separators=(",", ":"))

    rows = []
    seen_ids = set()
    previous_signature = None
    total_rows = None
    page = 1

    while True:
        params = {
            "page": page,
            "limit": _FETCH_LIMIT,
            "sort": sort_value,
            "filter": "{}",
        }
        res = await async_client.get(path, params=params, headers=medusa_headers(api_key))
        if res.status_code != 200:
            raise HTTPException(res.status_code, "History unavailable")
        try:
            data = res.json()
        except ValueError as exc:
            raise HTTPException(502, "Invalid history response") from exc
        if not isinstance(data, list):
            raise HTTPException(502, "Invalid history response")

        headers = getattr(res, "headers", {}) or {}
        if total_rows is None:
            total_rows = _header_int(headers, "X-Pagination-Count")
        total_pages = _header_int(headers, "X-Pagination-Total")

        if not data:
            break
        signature = json.dumps(data, sort_keys=True, default=str, separators=(",", ":"))
        if signature == previous_signature:
            if total_rows is not None and len(rows) < total_rows:
                raise HTTPException(502, "History pagination stalled")
            break
        previous_signature = signature

        page_rows = _flatten_history(data)
        if not page_rows:
            break
        older_found = False
        for row in page_rows:
            row_timestamp = _to_timestamp(row.get("actionDate"))
            if (
                since_timestamp is not None
                and row_timestamp is not None
                and row_timestamp < since_timestamp
            ):
                older_found = True
                break
            row_id = row.get("id")
            if row_id is not None:
                key = str(row_id)
                if key in seen_ids:
                    continue
                seen_ids.add(key)
            rows.append(row)

        if older_found:
            break
        done = False
        if total_rows is not None and len(rows) >= total_rows:
            done = True
        if total_pages is not None and page >= total_pages:
            done = True
        if total_rows is None and total_pages is None and len(data) < _FETCH_LIMIT:
            done = True
        if done:
            break
        if page >= _MAX_HISTORY_PAGES:
            raise HTTPException(502, "History pagination limit exceeded")
        page += 1

    return rows


def _map_record(item, index, target_series=None):
    from ..backend import series_id as map_id

    slug = item.get("showSlug") or item.get("showslug") or item.get("series")
    if slug is not None and str(slug).strip() not in ("", "0"):
        series_id = _safe_int(map_id(str(slug)), 0)
    else:
        series_id = 0

    show_title = item.get("showTitle") or "Unknown"
    season = _safe_int(item.get("season"), 0)
    episode = _safe_int(item.get("episode"), 0)

    raw_episode_id = item.get("episode_id")
    if raw_episode_id not in (None, "", 0, "0"):
        episode_id = _safe_int(raw_episode_id, 0)
    else:
        episode_id = _safe_int(item.get("id"), index + 1)

    if not raw_episode_id:
        has_episode_numbers = (
            "season" in item
            and "episode" in item
            and item.get("season") is not None
            and item.get("episode") is not None
        )
        if target_series or has_episode_numbers:
            from .episodes import episode_id as make_id

            episode_id = int(make_id(series_id, season, episode))

    quality_id = _safe_int(item.get("quality"), 0)
    download_id = item.get("infoHash")
    if download_id is None:
        download_id = item.get("downloadId")
    if download_id is None:
        download_id = ""

    return {
        "id": _safe_int(item.get("id"), index + 1),
        "episodeId": episode_id,
        "seriesId": series_id,
        "sourceTitle": show_title,
        "eventType": _event_type(item),
        "date": parse_date(item.get("actionDate", 0)),
        "quality": {
            "quality": {
                "id": quality_id,
                "name": "Unknown",
                "source": "unknown",
                "resolution": 0,
            },
            "revision": {"version": 1, "real": 0, "isRepack": False},
        },
        "languages": [{"id": 1, "name": "English"}],
        "downloadId": download_id,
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


def _normalize_sort(sort_key, sort_direction):
    key = str(sort_key or "date").strip().lower().replace("_", "").replace("-", "")
    key = key.replace(" ", "")
    fields = {
        "date": "date",
        "actiondate": "date",
        "airedate": "date",
        "eventtype": "eventtype",
        "event": "eventtype",
        "seriesid": "seriesid",
        "series": "seriesid",
        "episodeid": "episodeid",
        "episode": "episodeid",
        "sourcetitle": "sourcetitle",
        "title": "sourcetitle",
        "quality": "quality",
        "downloadid": "downloadid",
        "id": "id",
    }
    normalized_key = fields.get(key, "date")
    direction = str(sort_direction or "descending").strip().lower()
    descending = direction not in ("asc", "ascending")
    return normalized_key, descending


def _sort_records(items, sort_key, descending):
    def primary(pair):
        raw, record = pair
        if sort_key == "date":
            return float(_to_timestamp(raw.get("actionDate", record.get("date"))) or 0.0)
        if sort_key == "eventtype":
            return str(record.get("eventType") or "").lower()
        if sort_key == "seriesid":
            return _safe_int(record.get("seriesId"), 0)
        if sort_key == "episodeid":
            return _safe_int(record.get("episodeId"), 0)
        if sort_key == "sourcetitle":
            return str(record.get("sourceTitle") or "").lower()
        if sort_key == "quality":
            return _safe_int(record.get("quality", {}).get("quality", {}).get("id"), 0)
        if sort_key == "downloadid":
            return str(record.get("downloadId") or "").lower()
        return _safe_int(record.get("id"), 0)

    items.sort(key=lambda pair: _safe_int(pair[1].get("id"), 0))
    items.sort(key=primary, reverse=descending)


def _strip_extras(record, include_series, include_episode):
    if not include_episode:
        record.pop("episode", None)
    if not include_series:
        record.pop("series", None)
    return record


async def _fetch_history_page(
    api_key, sort_key="date", descending=True, page=1, limit=10
):
    medusa_field = {"date": "date", "eventtype": "action", "quality": "quality"}.get(
        sort_key, "date"
    )
    direction = "desc" if descending else "asc"
    sort_value = json.dumps(
        [{"field": medusa_field, "type": direction}], separators=(",", ":")
    )
    params = {"page": page, "limit": limit, "sort": sort_value, "filter": "{}"}
    res = await async_client.get(
        "/api/v2/history", params=params, headers=medusa_headers(api_key)
    )
    if res.status_code != 200:
        raise HTTPException(res.status_code, "History unavailable")
    try:
        data = res.json()
    except ValueError as exc:
        raise HTTPException(502, "Invalid history response") from exc
    if not isinstance(data, list):
        raise HTTPException(502, "Invalid history response")
    headers = getattr(res, "headers", {}) or {}
    total_rows = _header_int(headers, "X-Pagination-Count")
    if total_rows is None:
        return None
    rows = _flatten_history(data)
    if len(rows) != len(data):
        return None
    seen_ids = set()
    unique_rows = []
    for row in rows:
        row_id = row.get("id")
        if row_id is not None:
            key = str(row_id)
            if key in seen_ids:
                continue
            seen_ids.add(key)
        unique_rows.append(row)
    return unique_rows, total_rows


@router.get("/api/v3/history")
async def get_history(
    page: int = Query(1),
    pageSize: int = Query(10),
    seriesIds: Optional[list[str]] = Query(None),
    includeEpisode: bool = Query(True),
    targetSeries: Optional[int] = None,
    api_key: str = Depends(get_medusa_key),
    sortKey: Optional[str] = Query(None),
    sortDirection: Optional[str] = Query(None),
    includeSeries: bool = Query(True),
    eventType: Optional[list[str]] = Query(None),
    episodeId: Optional[int] = Query(None),
    downloadId: Optional[str] = Query(None),
    languages: Optional[list[str]] = Query(None),
    quality: Optional[list[str]] = Query(None),
):
    try:
        sort_key, descending = _normalize_sort(sortKey, sortDirection)
        page_number = max(1, _safe_int(page, 1))
        size = max(1, _safe_int(pageSize, 10))
        unfiltered = targetSeries is None and not any(
            (
                seriesIds,
                eventType,
                episodeId is not None,
                downloadId not in (None, ""),
                languages,
                quality,
            )
        )
        if unfiltered and sort_key == "date":
            paged = await _fetch_history_page(
                api_key,
                sort_key=sort_key,
                descending=descending,
                page=page_number,
                limit=size,
            )
            if paged is not None:
                page_rows, total_records = paged
                mapped = [
                    (raw, _map_record(raw, (page_number - 1) * size + index, targetSeries))
                    for index, raw in enumerate(page_rows)
                ]
                records = [
                    _strip_extras(record, includeSeries, includeEpisode)
                    for _, record in mapped
                ]
                logger.debug(f"Returning {len(records)} records to client.")
                return {
                    "page": page_number,
                    "pageSize": size,
                    "sortKey": sortKey or "date",
                    "sortDirection": "ascending" if not descending else "descending",
                    "totalRecords": total_records,
                    "records": records,
                }
        rows = await _fetch_history_rows(
            api_key, targetSeries, sort_key=sort_key, descending=descending
        )
        mapped = [(raw, _map_record(raw, index, targetSeries)) for index, raw in enumerate(rows)]

        series_filter = set(_parse_ints(seriesIds))
        event_filter = _parse_event_types(eventType)
        language_filter = set(_parse_ints(languages))
        quality_filter = set(_parse_ints(quality))
        episode_filter = _safe_int(episodeId, None) if episodeId is not None else None
        download_filter = str(downloadId) if downloadId not in (None, "") else None

        filtered = []
        for raw, record in mapped:
            if targetSeries and record["seriesId"] != targetSeries:
                continue
            if series_filter and record["seriesId"] not in series_filter:
                continue
            if event_filter and record["eventType"] not in event_filter:
                continue
            if episode_filter is not None and record["episodeId"] != episode_filter:
                continue
            if (
                download_filter is not None
                and str(record.get("downloadId") or "") != download_filter
            ):
                continue
            if language_filter:
                ids = {
                    _safe_int(lang.get("id"), -1)
                    for lang in (record.get("languages") or [])
                    if isinstance(lang, dict)
                }
                if not (ids & language_filter):
                    continue
            if quality_filter:
                record_quality = _safe_int(
                    record.get("quality", {}).get("quality", {}).get("id"), -1
                )
                if record_quality not in quality_filter:
                    continue
            filtered.append((raw, record))

        _sort_records(filtered, sort_key, descending)
        total_records = len(filtered)

        page_number = max(1, _safe_int(page, 1))
        size = max(1, _safe_int(pageSize, 10))
        start = (page_number - 1) * size
        records = [
            _strip_extras(record, includeSeries, includeEpisode)
            for _, record in filtered[start : start + size]
        ]

        logger.debug(f"Returning {len(records)} records to client.")
        return {
            "page": page_number,
            "pageSize": size,
            "sortKey": sortKey or "date",
            "sortDirection": "ascending" if not descending else "descending",
            "totalRecords": total_records,
            "records": records,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, "Unable to read history") from e


@router.get("/api/v3/history/since")
async def history_since(
    date: Optional[str] = Query(None),
    eventType: Optional[str] = Query(None),
    includeSeries: bool = Query(False),
    includeEpisode: bool = Query(False),
    api_key: str = Depends(get_medusa_key),
):
    if date is None or not str(date).strip():
        raise HTTPException(422, "date is required")
    since_timestamp = _to_timestamp(date)
    if since_timestamp is None:
        raise HTTPException(422, "Invalid date")

    try:
        rows = await _fetch_history_rows(
            api_key,
            sort_key="date",
            descending=True,
            since_timestamp=since_timestamp,
        )
        event_filter = _parse_event_types(eventType)
        matched = []
        for index, raw in enumerate(rows):
            timestamp = _to_timestamp(raw.get("actionDate"))
            if timestamp is None or timestamp < since_timestamp:
                continue
            record = _map_record(raw, index)
            if event_filter and record["eventType"] not in event_filter:
                continue
            matched.append((raw, record))

        _sort_records(matched, "date", True)
        return [_strip_extras(record, includeSeries, includeEpisode) for _, record in matched]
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
    try:
        rows = await _fetch_history_rows(api_key, seriesId, sort_key="date", descending=True)
        mapped = [(raw, _map_record(raw, index, seriesId)) for index, raw in enumerate(rows)]
        event_filter = _parse_event_types(eventType) if eventType else set()

        matched = []
        for raw, record in mapped:
            if (
                seasonNumber is not None
                and record.get("episode", {}).get("seasonNumber") != seasonNumber
            ):
                continue
            if event_filter and record["eventType"] not in event_filter:
                continue
            matched.append((raw, record))

        _sort_records(matched, "date", True)
        return [_strip_extras(record, includeSeries, includeEpisode) for _, record in matched]
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, "Unable to read history") from e


@router.post("/api/v3/history/failed/{id}")
async def mark_history_failed(id: int, api_key: str = Depends(get_medusa_key)):
    raise HTTPException(501, "Medusa cannot mark an existing history event failed")
