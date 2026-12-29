import asyncio

from fastapi import APIRouter, Depends, HTTPException, Query

from ..backend import series_id, slug_of
from ..client import MedusaClient
from ..utils import get_medusa_key
from .episodes import load, render

router = APIRouter(prefix="/api/v3", tags=["wanted"])


def _state(ep):
    return str(ep.get("status", "")).strip().lower()


def _preferred(cfg):
    raw = ((cfg or {}).get("qualities") or {}).get("preferred") or []
    raw = raw if isinstance(raw, (list, tuple, set)) else [raw]
    values = set()
    for item in raw:
        item = item.get("id") if isinstance(item, dict) else item
        if str(item).lstrip("-").isdigit():
            values.add(int(item))
    return values


def _cutoff(row, preferred):
    if not preferred:
        return False
    try:
        quality = int((row.get("episodeFile") or {})["quality"]["quality"]["id"] or 0)
    except (KeyError, TypeError, ValueError):
        quality = 0
    return quality not in preferred and quality < max(preferred)


async def _gather(key, kind, need_config=False):
    client = MedusaClient(key)
    shows = await client.get_all_series()
    cfg = await client.get_system_config() if need_config or kind == "cutoff" else {}
    gate = asyncio.Semaphore(4)

    async def one(show):
        sid = series_id(slug_of(show))
        preferred = _preferred(show.get("config"))
        title = str(show.get("title") or show.get("seriesName") or show.get("name") or "")
        async with gate:
            episodes = await load(key, sid, client)
        found = []
        for ep in episodes:
            row = render(sid, ep, True)
            if kind == "missing":
                keep = not row.get("hasFile") and _state(ep) in {"wanted", "3"}
            else:
                keep = (
                    row.get("hasFile")
                    and _state(ep) in {"downloaded", "4"}
                    and _cutoff(row, preferred)
                )
            if keep:
                found.append((sid, title, row))
        return found

    groups = await asyncio.gather(*(one(show) for show in shows))
    return client, cfg, [item for group in groups for item in group]


_SORT_KEYS = {
    "airdateutc": "airDateUtc",
    "airdate": "airDate",
    "seriestitle": "seriesTitle",
    "title": "title",
    "seasonnumber": "seasonNumber",
    "episodenumber": "episodeNumber",
    "id": "id",
    "seriesid": "seriesId",
    "episodefileid": "episodeFileId",
    "hasfile": "hasFile",
    "monitored": "monitored",
}
_DIRECTIONS = {
    "default": ("default", False),
    "asc": ("ascending", False),
    "ascending": ("ascending", False),
    "desc": ("descending", True),
    "descending": ("descending", True),
}


def _sort(sort_key, sort_direction):
    key = _SORT_KEYS.get((sort_key or "airDateUtc").strip().lower())
    direction = _DIRECTIONS.get((sort_direction or "default").strip().lower())
    if not key or not direction:
        raise HTTPException(400, "Invalid sortKey or sortDirection")
    return key, direction


def _sort_value(item, key, titles):
    sid, title, row = item
    if key == "seriesTitle":
        return str(title or "").lower()
    if key == "title":
        return str(row.get("title") or "").lower()
    value = row.get(key)
    return "" if value is None else (int(value) if isinstance(value, bool) else value)


async def _page(
    key,
    kind,
    page,
    pageSize,
    sortKey,
    sortDirection,
    includeSeries,
    includeImages,
    includeEpisodeFile,
    monitored,
):
    field, (direction, reverse) = _sort(sortKey, sortDirection)
    client, cfg, items = await _gather(key, kind, includeSeries)
    items = [item for item in items if item[2].get("monitored") == monitored]
    titles = {sid: title for sid, title, _ in items}
    items.sort(key=lambda item: _sort_value(item, field, titles), reverse=reverse)
    rows = []
    for _, _, row in items[(page - 1) * pageSize : page * pageSize]:
        if not includeEpisodeFile:
            row.pop("episodeFile", None)
        if not includeImages:
            row.pop("images", None)
        rows.append(row)
    if includeSeries and rows:
        from .library import profiles
        from .series import translate

        gate = asyncio.Semaphore(4)

        async def series(sid):
            async with gate:
                return sid, translate(await client.get_series_by_id(sid), profiles(key, cfg))

        sids = {row["seriesId"] for row in rows}
        mapped = dict(await asyncio.gather(*(series(sid) for sid in sids)))
        for row in rows:
            row["series"] = mapped[row["seriesId"]]
    return {
        "page": page,
        "pageSize": pageSize,
        "sortKey": field,
        "sortDirection": direction,
        "totalRecords": len(items),
        "records": rows,
    }


async def _detail(key, kind, ident):
    _, _, items = await _gather(key, kind)
    for _, _, row in items:
        if row.get("id") == ident:
            return row
    raise HTTPException(404, "Episode not found")


@router.get("/wanted/missing")
async def wanted_missing(
    page: int = Query(1, ge=1),
    pageSize: int = Query(10, ge=1),
    sortKey: str = "airDateUtc",
    sortDirection: str = "default",
    includeSeries: bool = False,
    includeImages: bool = False,
    monitored: bool = True,
    key: str = Depends(get_medusa_key),
):
    return await _page(
        key,
        "missing",
        page,
        pageSize,
        sortKey,
        sortDirection,
        includeSeries,
        includeImages,
        False,
        monitored,
    )


@router.get("/wanted/missing/{id}")
async def wanted_missing_one(id: int, key: str = Depends(get_medusa_key)):
    return await _detail(key, "missing", id)


@router.get("/wanted/cutoff")
async def wanted_cutoff(
    page: int = Query(1, ge=1),
    pageSize: int = Query(10, ge=1),
    sortKey: str = "airDateUtc",
    sortDirection: str = "default",
    includeSeries: bool = False,
    includeImages: bool = False,
    includeEpisodeFile: bool = False,
    monitored: bool = True,
    key: str = Depends(get_medusa_key),
):
    return await _page(
        key,
        "cutoff",
        page,
        pageSize,
        sortKey,
        sortDirection,
        includeSeries,
        includeImages,
        includeEpisodeFile,
        monitored,
    )


@router.get("/wanted/cutoff/{id}")
async def wanted_cutoff_one(id: int, key: str = Depends(get_medusa_key)):
    return await _detail(key, "cutoff", id)
