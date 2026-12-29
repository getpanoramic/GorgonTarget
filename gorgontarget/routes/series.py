import asyncio
import ntpath
import re

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Request,
    Response,
)
from fastapi.responses import JSONResponse
from pydantic import AliasChoices, BaseModel, Field, PositiveInt

from ..backend import api, config, request, series_id, slug_for, slug_of
from ..client import MedusaClient
from ..translator import MedusaTranslator
from ..utils import build_sonarr_images, cover_key, get_medusa_key
from .library import profiles, quality, roots

router = APIRouter()
auth = Depends(get_medusa_key)
cover_auth = Depends(cover_key)


INDEXERS = {1: "tvdb", 3: "tvmaze", 4: "tmdb", 10: "imdb"}
STATUSES = {"continuing", "ended", "upcoming", "deleted"}
STATUS_ALIASES = {
    "returning series": "continuing",
    "returning": "continuing",
    "canceled": "ended",
    "cancelled": "ended",
}


def _int(value):
    """Non-negative integer from numeric JSON fields, including numeric strings."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value) if value >= 0 else None
    if isinstance(value, str):
        match = re.match(r"\s*(\d+)", value)
        if match:
            return int(match.group(1))
    return None


def _first(obj, show, name, default):
    for source in (obj, show):
        value = source.get(name)
        if value is not None and value != "":
            return value
    return default


def _stats_index(payload):
    """Index stats by Medusa slug ('tmdb42'), matching indexerId+seriesId exactly."""
    if not isinstance(payload, dict) or not isinstance(payload.get("stats"), list):
        return {}
    result = {}
    for row in payload["stats"]:
        if not isinstance(row, dict):
            continue
        indexer = INDEXERS.get(_int(row.get("indexerId")))
        series = _int(row.get("seriesId"))
        if not indexer or not series:
            continue
        total = _int(row.get("epTotal")) or 0
        downloaded = min(_int(row.get("epDownloaded")) or 0, total)
        result[f"{indexer}{series}"] = (downloaded, total, _int(row.get("seriesSize")))
    return result


async def _fetch_stats(key):
    try:
        return _stats_index(await asyncio.wait_for(api(key, "GET", "stats/show"), 4))
    except (HTTPException, asyncio.TimeoutError):
        return {}


def _normalize_series(obj, show):
    raw = str(_first(obj, show, "status", "")).strip().lower()
    status = STATUS_ALIASES.get(raw, raw)
    obj["status"] = status if status in STATUSES else "continuing"
    obj["ended"] = obj["status"] == "ended"
    obj["seriesType"] = str(_first(obj, show, "seriesType", "standard")).lower() or "standard"

    title = str(_first(obj, show, "title", ""))
    obj["title"] = title
    obj["network"] = str(_first(obj, show, "network", "Unknown"))
    obj["overview"] = str(_first(obj, show, "overview", ""))
    obj["runtime"] = _int(_first(obj, show, "runtime", 0)) or 0

    for name in ("tags", "genres", "alternateTitles"):
        value = obj.get(name)
        if not isinstance(value, list):
            value = show.get(name)
        obj[name] = value if isinstance(value, list) else []

    clean = re.sub(r"[^a-z0-9]+", "", title.lower())
    tvdb = _int(obj.get("tvdbId")) or 0
    obj["cleanTitle"] = str(
        _first(obj, show, "cleanTitle", "") or clean or (f"series{tvdb}" if tvdb else "series")
    )
    obj["titleSlug"] = str(
        _first(obj, show, "titleSlug", "")
        or re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
        or "series"
    )

    images = []
    for image in obj.get("images") if isinstance(obj.get("images"), list) else []:
        if not isinstance(image, dict):
            continue
        url = image.get("url") or image.get("remoteUrl")
        if not isinstance(url, str) or not url:
            continue
        remote = image.get("remoteUrl")
        if not isinstance(remote, str) or not remote:
            remote = url
        images.append(dict(image, url=url, remoteUrl=remote))
    obj["images"] = images
    return obj


def _compact_statistics(obj, downloaded=0, total=0, size=None):
    existing = obj.get("statistics") if isinstance(obj.get("statistics"), dict) else {}
    seasons = obj.get("seasons")
    season_count = _int(existing.get("seasonCount"))
    if season_count is None:
        season_count = len(seasons) if isinstance(seasons, list) else 0
    size_on_disk = size if size is not None else (_int(existing.get("sizeOnDisk")) or 0)
    release_groups = existing.get("releaseGroups")
    return {
        "seasonCount": season_count,
        "episodeFileCount": downloaded,
        "episodeCount": total,
        "totalEpisodeCount": total,
        "sizeOnDisk": size_on_disk,
        "releaseGroups": release_groups if isinstance(release_groups, list) else [],
        "percentOfEpisodes": downloaded * 100.0 / total if total else 0.0,
    }


def translate(show, available):
    sid = series_id(slug_of(show))
    obj = MedusaTranslator.to_sonarr_series(show)
    if "seasonCount" not in show:
        obj.pop("statistics", None)
    cfg = show.get("config") if isinstance(show.get("config"), dict) else {}
    q = cfg.get("qualities", {})
    externals = show.get("externals") if isinstance(show.get("externals"), dict) else {}

    def matches(p):
        return all(
            set(q.get(k, [])) == {i["quality"]["id"] for i in p["items"] if i.get(flag)}
            for k, flag in (("allowed", "allowed"), ("preferred", "preferred"))
        )

    obj.update(
        id=sid,
        tvdbId=externals.get("tvdb") or (sid if slug_of(show).startswith("tvdb") else 0),
        qualityProfileId=next((p["id"] for p in available if matches(p)), 0),
        rootFolderPath=cfg.get("rootDir") or ntpath.dirname(obj["path"] or ""),
        seasonFolder=cfg.get("seasonFolders", False),
        images=build_sonarr_images(sid),
        remotePoster=build_sonarr_images(sid)[0]["remoteUrl"],
    )
    return _normalize_series(obj, show)


@router.get("/api/v3/mediacover/{series_id}/{asset_file}")
@router.get("/mediacover/{series_id}/{asset_file}")
async def get_media_cover(series_id: int, asset_file: str, key: str = cover_auth):
    asset = asset_file.split("-")[0].split(".")[0]
    if asset not in {"poster", "banner", "fanart"}:
        raise HTTPException(404, "Unknown artwork")
    r = await request(key, "GET", f"/api/v2/series/{slug_for(key, series_id)}/asset/{asset}")
    return Response(r.content, media_type=r.headers.get("content-type", "image/jpeg"), headers={"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer"})


async def core_all_series(api_key):
    shows = await MedusaClient(api_key).get_all_series()
    available = profiles(api_key, await config(api_key), shows)
    stats = await _fetch_stats(api_key)
    rows = []
    for show in shows:
        row = translate(show, available)
        downloaded, total, size = stats.get(slug_of(show).lower(), (0, 0, None))
        row["statistics"] = _compact_statistics(row, downloaded, total, size)
        rows.append(row)
    return rows


@router.get("/api/series/")
@router.get("/api/v3/series/")
@router.get("/api/series")
@router.get("/api/v3/series")
async def get_all_series_v2(request: Request, tvdbId: int | None = None, key: str = auth):
    rows = await core_all_series(key)
    return [r for r in rows if tvdbId is None or tvdbId == r["tvdbId"]]


@router.get("/api/v3/series/lookup")
async def series_lookup(request: Request, term: str, language: str = "", key: str = auth):
    prefix, sep, number = term.strip().partition(":")
    by_id = sep and prefix.lower() == "tvdb" and number.isdigit()
    if by_id:
        try:
            return [await get_single_series(request, int(number), key)]
        except HTTPException as e:
            if e.status_code != 404:
                raise
        term = number
    data = await api(
        key,
        "GET",
        "internal/searchIndexersForShowName",
        params={"query": term, "indexerId": 0, "language": language},
    )
    result = []
    for name, index, url, ident, title, aired, network, folder, exists, *_ in data["results"]:
        if str(name).lower() not in ("tvdb", "thetvdb", "thetvdb.com", "thetvdb.com (tvdb)"):
            continue
        sid = int(ident)
        if by_id and sid != int(number):
            continue
        result.append(
            dict(
                id=sid if exists else 0,
                title=title,
                tvdbId=sid,
                network=network,
                year=int(aired[:4]) if aired and aired[:4].isdigit() else 0,
                seriesType="standard",
                images=build_sonarr_images(sid) if exists else [],
                seasons=[],
            )
        )
    return result


@router.get("/api/v3/series/{id}")
async def get_single_series(request: Request, id: int, key: str = auth):
    show = await MedusaClient(key).get_series_by_id(id)
    return translate(show, profiles(key, await config(key), [show]))


@router.get("/api/v3/series/{series_id}/folder")
async def series_folder(series_id: int, key: str = auth):
    show = await MedusaClient(key).get_series_by_id(series_id)
    return show["config"]["location"]


class NewSeries(BaseModel):
    tvdbId: PositiveInt
    qualityProfileId: PositiveInt = Field(
        validation_alias=AliasChoices("qualityProfileId", "profileId")
    )
    rootFolderPath: str | None = None
    path: str | None = None
    monitored: bool = True
    seasonFolder: bool = True
    addOptions: dict | None = None
    seriesType: str = "standard"


def payload(body, key, cfg):
    root = body.rootFolderPath or ntpath.dirname(body.path or "")
    if root not in roots(cfg):
        raise HTTPException(422, "Unknown root folder")
    options = dict(
        rootDir=root,
        quality=quality(key, cfg, body.qualityProfileId),
        paused=not body.monitored,
        seasonFolders=body.seasonFolder,
        anime=body.seriesType == "anime",
    )
    if body.path:
        if ntpath.dirname(body.path) != root or ntpath.basename(body.path) in ("", ".", ".."):
            raise HTTPException(422, "Series path must be directly under the selected folder")
        options["showDir"] = body.path
    return {"id": {"tvdb": body.tvdbId}, "options": options}


async def follow_up_search(key, ident, task):
    """Wait for an accepted addition before dispatching its requested search."""
    from ..backend import transition
    from .command import now

    ident_task = task["id"]
    expected = "queued"
    try:
        for pause in (1, 2, 4, 8, 15, 30):
            await asyncio.sleep(pause)
            try:
                show = await MedusaClient(key).get_series_by_id(ident)
            except HTTPException as error:
                if error.status_code != 404:
                    raise
                continue
            slug = slug_of(show)
            if not transition(key, ident_task, "queued", status="started", started=now()):
                return
            expected = "started"
            response = await request(key, "PUT", "/api/v2/search/backlog", json={"showSlug": slug})
            if response.status_code != 202:
                raise HTTPException(502, "Unexpected search response")
            transition(key, ident_task, expected, message="Search accepted", responses=[202])
            return
        raise HTTPException(504, "Series not visible within 60 seconds")
    except HTTPException as exc:
        transition(
            key,
            ident_task,
            expected,
            status="failed",
            result="failure",
            message=exc.detail,
            ended=now(),
        )


async def create(body, key, data, background):
    await api(key, "POST", "series", json=data)
    for delay in (0, 0.25, 0.75):
        await asyncio.sleep(delay)
        try:
            show = await MedusaClient(key).get_series_by_id(body.tvdbId)
        except HTTPException as exc:
            if exc.status_code == 404:
                continue
            raise
        if (body.addOptions or {}).get("searchForMissingEpisodes"):
            await api(key, "PUT", "search/backlog", json={"showSlug": slug_of(show)})
        return translate(show, profiles(key, await config(key), [show]))
    pending = {"tvdbId": body.tvdbId, "status": "queued"}
    if (body.addOptions or {}).get("searchForMissingEpisodes"):
        from ..backend import save
        from .command import now

        task = save(
            key,
            "command",
            dict(
                name="SeriesSearch",
                body={"seriesId": body.tvdbId},
                queued=now(),
                status="queued",
                result="unknown",
            ),
            create=True,
        )
        pending["commandId"] = task["id"]
        background.add_task(follow_up_search, key, body.tvdbId, task)
    return pending


@router.post("/api/v3/series", status_code=201)
async def add_series(body: NewSeries, background: BackgroundTasks, key: str = auth):
    row = await create(body, key, payload(body, key, await config(key)), background)
    if "id" not in row:
        return JSONResponse(
            row, status_code=202, headers={"Location": f"/api/v3/series/{body.tvdbId}"}
        )
    return row


@router.post("/api/v3/series/import")
async def import_series(body: list[NewSeries], background: BackgroundTasks, key: str = auth):
    if (
        not body
        or any(not item.path for item in body)
        or len({item.tvdbId for item in body}) != len(body)
    ):
        raise HTTPException(422, "Select distinct series with existing folders")
    cfg = await config(key)
    prepared = [payload(item, key, cfg) for item in body]
    return await batch(
        [(item.tvdbId, (item, key, data, background)) for item, data in zip(body, prepared)], create
    )


async def batch(entries, fn):
    result = []
    failed = False
    for ident, args in entries:
        try:
            result.append(await fn(*args))
        except HTTPException as e:
            failed = True
            result.append({"id": ident, "error": e.detail, "statusCode": e.status_code})
    return JSONResponse(
        result,
        status_code=207
        if failed
        else 202
        if any(r.get("status") == "queued" for r in result)
        else 200,
    )


class Changes(BaseModel):
    monitored: bool | None = None
    qualityProfileId: PositiveInt | None = None
    seasonFolder: bool | None = None
    path: str | None = None
    rootFolderPath: str | None = None
    moveFiles: bool = False


class Editor(Changes):
    seriesIds: list[PositiveInt] = Field(min_length=1)


async def edit(ident, body, key, cfg):
    client = MedusaClient(key)
    current = await client.get_series_by_id(ident)
    patch = {}
    if body.moveFiles:
        raise HTTPException(501, "Moving files is not supported")
    if body.monitored is not None:
        patch["paused"] = not body.monitored
    if body.seasonFolder is not None:
        patch["seasonFolders"] = body.seasonFolder
    if body.qualityProfileId:
        patch["qualities"] = quality(key, cfg, body.qualityProfileId)
    if body.path or body.rootFolderPath:
        path = body.path or body.rootFolderPath.rstrip("/" + chr(92)) + "/" + ntpath.basename(
            current["config"]["location"]
        )
        if ntpath.dirname(path) not in roots(cfg) or ntpath.basename(path) in ("", ".", ".."):
            raise HTTPException(422, "Unknown destination")
        patch["location"] = path
    if not patch:
        raise HTTPException(422, "No supported changes")
    await api(key, "PATCH", "series/" + slug_of(current), json={"config": patch})
    show = await client.get_series_by_id(ident)

    def applied(k, v):
        actual = show["config"].get(k)
        if k == "qualities":
            return all(
                sorted((actual or {}).get(name, [])) == sorted(items) for name, items in v.items()
            )
        return actual == v

    if not all(applied(k, v) for k, v in patch.items()):
        raise HTTPException(502, "Medusa did not apply all changes")
    return translate(show, profiles(key, cfg))


@router.put("/api/v3/series/editor")
async def edit_series_bulk(body: Editor, key: str = auth):
    cfg = await config(key)
    return await batch([(i, (i, body, key, cfg)) for i in dict.fromkeys(body.seriesIds)], edit)


@router.put("/api/v3/series/{id}")
async def edit_series(id: int, body: Changes, moveFiles: bool = False, key: str = auth):
    if moveFiles:
        raise HTTPException(501, "Moving files is not supported")
    return await edit(id, body, key, await config(key))


class Removal(BaseModel):
    seriesIds: list[PositiveInt] = Field(min_length=1)
    deleteFiles: bool = False
    addImportListExclusion: bool = False


async def remove(ident, key, files):
    await api(
        key, "DELETE", "series/" + slug_for(key, ident), params={"remove-files": str(files).lower()}
    )
    return {"id": ident}


@router.delete("/api/v3/series/editor")
async def remove_many(body: Removal, key: str = auth):
    if body.addImportListExclusion:
        raise HTTPException(501, "Import exclusions not supported")
    return await batch(
        [(i, (i, key, body.deleteFiles)) for i in dict.fromkeys(body.seriesIds)], remove
    )


@router.delete("/api/v3/series/{id}", status_code=204)
async def remove_series(
    id: int, deleteFiles: bool = False, addImportListExclusion: bool = False, key: str = auth
):
    if addImportListExclusion:
        raise HTTPException(501, "Import exclusions not supported")
    await remove(id, key, deleteFiles)
    return Response(status_code=204)
