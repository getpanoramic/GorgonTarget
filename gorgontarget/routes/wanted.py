import asyncio
import hashlib
import threading
import weakref

from fastapi import APIRouter, Depends, HTTPException, Query

from ..backend import scope, series_id, slug_of
from ..client import MedusaClient
from ..settings import settings
from ..utils import get_medusa_key
from . import wanted_cache
from .episodes import load, render

router = APIRouter(prefix="/api/v3", tags=["wanted"])

_READ_CONCURRENCY = 4
_SHOW_BATCH = 32
_GATES = weakref.WeakKeyDictionary()
_GATES_LOCK = threading.Lock()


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


_FILE_STATES = {"downloaded", "snatched", "archived"}
_MISSING_STATES = {"wanted", "3"}
_CUTOFF_STATES = {"downloaded", "4"}


def _episode_fields(ep):
    return "season" in ep and "episode" in ep


def _raw_has_file(ep):
    if _episode_fields(ep):
        return bool((ep.get("file") or {}).get("location"))
    return _state(ep) in _FILE_STATES


def _raw_quality(ep):
    if _episode_fields(ep):
        raw = ep.get("quality") or 0
        try:
            return int(raw)
        except (KeyError, TypeError, ValueError):
            return 0
    # Renderer default for downloaded episodes without season/episode fields.
    return 1


def _gate():
    loop = asyncio.get_running_loop()
    with _GATES_LOCK:
        gate = _GATES.get(loop)
        if gate is None:
            gate = asyncio.Semaphore(_READ_CONCURRENCY)
            _GATES[loop] = gate
    return gate


def _tenant(key):
    # Cache raw snapshots per Medusa tenant and local state database. Keeping
    # the state DB in the key ensures cached raw episode inputs are not reused
    # after the local identifier-record store has been replaced.
    state = hashlib.sha256(str(settings.state_db).encode()).hexdigest()[:16]
    return f"{scope(key)}:{state}"


def invalidate_wanted(key=None):
    """Synchronously invalidate cached wanted inputs for one API key (or all)."""
    wanted_cache.invalidate(None if key is None else _tenant(key))


def _weight(value, factor):
    try:
        size = len(value)
    except TypeError:
        size = 1
    return max(1, size * factor)


async def _cached(key, entry_key, loader, factor):
    async def bounded():
        async with _gate():
            return await loader()

    return await wanted_cache.get_or_load(
        _tenant(key),
        entry_key,
        bounded,
        weight_fn=lambda value: _weight(value, factor),
        ttl=wanted_cache.ttl_seconds(),
    )


async def _shows(key, client):
    return await _cached(key, ("shows",), client.get_all_series, 8)


async def _config(key, client):
    return await _cached(key, ("config",), client.get_system_config, 8)


async def _episodes(key, sid, client):
    return await _cached(
        key, ("episodes", sid), lambda: load(key, sid, client), 4
    )


async def _series(key, sid, client):
    return await _cached(
        key, ("series", sid), lambda: client.get_series_by_id(sid), 8
    )


async def _gather(key, kind, need_config=False):
    client = MedusaClient(key)
    shows = await _shows(key, client)
    cfg = await _config(key, client) if need_config else {}
    is_missing = kind == "missing"

    async def one(show):
        sid = series_id(slug_of(show))
        preferred = _preferred(show.get("config"))
        if not is_missing and not preferred:
            return []
        title = str(show.get("title") or show.get("seriesName") or show.get("name") or "")
        episodes = await _episodes(key, sid, client)
        max_preferred = max(preferred) if preferred else 0
        found = []
        for ep in episodes:
            state = _state(ep)
            if is_missing:
                if state not in _MISSING_STATES or _raw_has_file(ep):
                    continue
            else:
                if state not in _CUTOFF_STATES or not _raw_has_file(ep):
                    continue
                quality = _raw_quality(ep)
                if quality in preferred or quality >= max_preferred:
                    continue
            row = render(sid, ep, True)
            found.append((sid, title, row))
        return found

    shows = shows if isinstance(shows, list) else list(shows)
    groups = []
    for offset in range(0, len(shows), _SHOW_BATCH):
        batch = shows[offset : offset + _SHOW_BATCH]
        groups.extend(await asyncio.gather(*(one(show) for show in batch)))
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

        sids = {row["seriesId"] for row in rows}

        async def series(sid):
            return sid, translate(await _series(key, sid, client), profiles(key, cfg))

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
