import asyncio
import json
import re
import time
from collections import defaultdict
from datetime import date, datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, PositiveInt

from ..backend import (
    api,
    config,
    database,
    decode,
    records,
    request,
    save,
    scope,
    series_id,
    slug_for,
    slug_of,
    stable,
)
from ..client import MedusaClient
from ..translator import MedusaTranslator
from ..utils import (
    get_medusa_key,
)

router = APIRouter()
auth = Depends(get_medusa_key)

# Medusa queues manual searches asynchronously and fills each provider's cache
# progressively. Poll within Prismarr's 8s gateway timeout with a fixed, small
# number of rounds so delayed providers and later pages are not lost.
SEARCH_BUDGET = 6.5
POLL_TARGETS = (0.15, 0.6, 1.2, 2.0, 3.0, 4.2, 5.5)
PROVIDER_REQUEST_TIMEOUT = 1.5
PROVIDER_PAGE_LIMIT = 100
PROVIDER_MAX_PAGES = 5
AUTH_STATUSES = frozenset({401, 403})
_DEFAULT_API = api


def episode_id(sid, season, number):
    return stable(f"episode:{sid}:{season}:{number}")


def identity(sid, ep):
    if type(ep.get("id")) is int and ep["id"] > 0:
        return ep["id"]
    return episode_id(sid, ep["season"], ep["episode"])


def code(ep):
    slug = ep.get("slug") or f"s{ep['season']:02d}e{ep['episode']:02d}"
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", slug):
        raise HTTPException(502, "Unexpected episode slug")
    return slug


def file_info(sid, ep):
    file = ep.get("file") or {}
    path = file.get("location")
    if not path:
        return None
    size = file.get("size") or 0
    return dict(
        id=stable(f"file:{sid}:{path}"),
        seriesId=sid,
        seasonNumber=ep["season"],
        path=path,
        relativePath=file.get("name") or path.split("/")[-1],
        size=int(size)
        if str(size).isdigit()
        else MedusaTranslator.parse_size_to_bytes(size),
        quality={
            "quality": {
                "id": ep.get("quality") or 0,
                "name": str(ep.get("quality") or "Unknown"),
            },
            "revision": {"version": 1, "real": 0, "isRepack": False},
        },
        customFormats=[],
        customFormatScore=0,
        qualityCutoffNotMet=False,
        releaseType="unknown",
    )


def render(sid, ep, include=False):
    row = MedusaTranslator.to_sonarr_episode(ep, sid)
    if not isinstance(row, dict):
        row = row.dict()
    if "season" in ep and "episode" in ep:
        file = file_info(sid, ep)
        row.update(
            id=identity(sid, ep),
            hasFile=bool(file),
            episodeFileId=file["id"] if file else 0,
            monitored=str(ep.get("status", "")).lower() not in ("ignored", "skipped"),
            episodeFile=file,
        )
    if not include:
        row.pop("episodeFile", None)
    row.pop("series", None)
    return row


async def load(key, sid, client):
    episodes = await client.get_episodes(sid)
    entries = []
    owner = scope(key)
    for ep in episodes:
        if "season" not in ep or "episode" not in ep:
            continue
        ref = json.dumps([sid, code(ep)])
        entries.append((owner, "ep", identity(sid, ep), ref))
        file = file_info(sid, ep)
        if file:
            entries.append((owner, "file", file["id"], ref))
    if entries:
        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            unique = {}
            for owner, kind, i, ref in entries:
                if kind != "ep":
                    continue
                previous = db.execute(
                    "SELECT data FROM records WHERE scope=? AND kind=? AND id=?",
                    (owner, kind, i),
                ).fetchone()
                if unique.setdefault(i, ref) != ref or (
                    previous and previous[0] != ref
                ):
                    raise HTTPException(409, "Ambiguous episode identifier")
            db.executemany("INSERT OR REPLACE INTO records VALUES (?,?,?,?)", entries)
    return episodes


async def find(key, ids, kind="ep"):
    if not ids:
        raise HTTPException(422, "Missing identifiers")
    client = MedusaClient(key)
    refs = {i: records(key, kind, i) for i in dict.fromkeys(ids)}
    result = {}
    if all(refs.values()):

        async def fetch(i):
            sid, slug = refs[i][0]
            raw = await api(key, "GET", f"series/{slug_for(key, sid)}/episodes/{slug}")
            ref = (
                identity(sid, raw)
                if kind == "ep"
                else (file_info(sid, raw) or {}).get("id")
            )
            if ref != i:
                raise HTTPException(404, "Stale episode or file")
            result[i] = (sid, raw)

        for offset in range(0, len(ids), 8):
            await asyncio.gather(*(fetch(i) for i in ids[offset : offset + 8]))
    else:
        shows = await client.get_all_series()
        for start in range(0, len(shows), 6):
            sids = [series_id(slug_of(x)) for x in shows[start : start + 6]]
            groups = await asyncio.gather(*(load(key, s, client) for s in sids))
            for sid, episodes in zip(sids, groups):
                for ep in episodes:
                    if kind == "file":
                        i = (file_info(sid, ep) or {}).get("id")
                    elif "season" in ep:
                        i = identity(sid, ep)
                    else:
                        i = ep.get("id")
                    if isinstance(i, int) and i in refs:
                        result[i] = (sid, ep)
            if len(result) == len(refs):
                break
    if len(result) != len(refs):
        raise HTTPException(404, "Episode or file not found")
    return {i: result[i] for i in refs}


@router.get("/api/v3/episode")
async def get_episodes(
    seriesId: int | None = None,
    seriesid: int | None = None,
    episodeIds: list[int] | None = Query(None),
    seasonNumber: int | None = None,
    includeEpisodeFile: bool = False,
    episodeFileId: int | None = None,
    includeSeries: bool = False,
    includeImages: bool = False,
    key: str = auth,
):
    sid = seriesId or seriesid
    if episodeFileId and not sid:
        sid = (await find(key, [episodeFileId], "file"))[episodeFileId][0]
    if episodeIds:
        rows = (await find(key, episodeIds)).values()
    elif sid:
        rows = [(sid, ep) for ep in await load(key, sid, MedusaClient(key))]
    else:
        return []
    result = []
    shows = {}
    for s, e in rows:
        if (
            sid
            and s != sid
            or seasonNumber is not None
            and seasonNumber != e.get("season")
        ):
            continue
        row = render(s, e, includeEpisodeFile)
        if episodeFileId and row["episodeFileId"] != episodeFileId:
            continue
        if includeSeries:
            if s not in shows:
                from ..backend import config
                from .library import profiles
                from .series import translate

                shows[s] = translate(
                    await MedusaClient(key).get_series_by_id(s),
                    profiles(key, await config(key)),
                )
            row["series"] = shows[s]
        else:
            row.pop("series", None)
        if not includeImages:
            row.pop("images", None)
        result.append(row)
    return result


class Toggle(BaseModel):
    monitored: bool


class Monitor(Toggle):
    episodeIds: list[PositiveInt] = Field(min_length=1)


@router.put("/api/v3/episode/monitor")
async def monitor(body: Monitor, key: str = auth):
    selected = await find(key, body.episodeIds)
    patches = defaultdict(dict)
    for i, (sid, ep) in selected.items():
        state = str(ep.get("status", "")).lower()
        if render(sid, ep)["monitored"] == body.monitored:
            continue
        if state not in {"wanted", "skipped", "ignored"} or file_info(sid, ep):
            raise HTTPException(
                409, f"Cannot change {state} episode {i} without losing state"
            )
        patches[sid][code(ep)] = {"status": 3 if body.monitored else 5}
    failures = {}
    for sid, patch in patches.items():
        try:
            statuses = await api(
                key, "PATCH", f"series/{slug_for(key, sid)}/episodes", json=patch
            )
            for slug in patch:
                status = (statuses or {}).get(slug, {}).get("status", 502)
                if status != 200:
                    failures[sid, slug] = status
        except HTTPException as e:
            for slug in patch:
                failures[sid, slug] = e.status_code
    output = []
    for i, (sid, ep) in selected.items():
        slug = code(ep)
        if slug in patches[sid] and (sid, slug) not in failures:
            try:
                ep = await api(
                    key, "GET", f"series/{slug_for(key, sid)}/episodes/{slug}"
                )
                if render(sid, ep)["monitored"] != body.monitored:
                    failures[sid, slug] = 502
            except HTTPException as e:
                failures[sid, slug] = e.status_code
        output.append(
            {"id": i, "statusCode": failures[sid, slug]}
            if (sid, slug) in failures
            else render(sid, ep)
        )
    if failures:
        return JSONResponse(output, status_code=207)
    return output


@router.put("/api/v3/episode/{id}")
async def edit_episode(id: PositiveInt, body: Toggle, key: str = auth):
    rows = await monitor(Monitor(episodeIds=[id], monitored=body.monitored), key)
    if isinstance(rows, JSONResponse):
        raise HTTPException(
            json.loads(rows.body)[0]["statusCode"], "Episode change failed"
        )
    return rows[0]


@router.get("/api/v3/episode/{id}")
async def episode(id: int, includeEpisodeFile: bool = False, key: str = auth):
    return render(*(await find(key, [id]))[id], includeEpisodeFile)


@router.get("/api/v3/episodefile")
async def files(
    seriesId: int | None = None,
    seriesid: int | None = None,
    episodeFileIds: list[int] | None = Query(None),
    key: str = auth,
):
    sid = seriesId or seriesid
    if episodeFileIds:
        rows = (await find(key, episodeFileIds, "file")).values()
    elif sid:
        rows = [(sid, ep) for ep in await load(key, sid, MedusaClient(key))]
    else:
        return []
    return list({f["id"]: f for s, ep in rows if (f := file_info(s, ep))}.values())


@router.delete("/api/v3/episodefile/bulk")
async def delete_bulk(key: str = auth):
    raise HTTPException(501, "Medusa does not provide file-only deletion")


@router.delete("/api/v3/episodefile/{id}")
async def delete_file(id: int, key: str = auth):
    return await delete_bulk(key)


@router.get("/api/v3/episodefile/{id}")
async def get_file(id: int, key: str = auth):
    return file_info(*(await find(key, [id], "file"))[id])


def _field(obj, name, default=None):
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _words(value):
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, (list, tuple, set)):
        return [
            str(item).strip()
            for item in value
            if item is not None and str(item).strip()
        ]
    return []


def _preferred_words(value):
    result = []
    if isinstance(value, dict):
        raw_items = list(value.keys())
    elif isinstance(value, (list, tuple, set)):
        raw_items = list(value)
    elif isinstance(value, str):
        raw_items = [value]
    else:
        raw_items = []
    for item in raw_items:
        if isinstance(item, dict):
            word = item.get("key")
            if word is None:
                candidate = item.get("value")
                word = candidate if isinstance(candidate, str) else None
        else:
            word = item
        text = str(word).strip() if word is not None else ""
        if text:
            result.append({"key": text, "value": 1})
    return result


@router.get("/api/v3/release/profile")
@router.get("/api/v3/releaseprofile")
async def release_profile(key: str = auth):
    settings = await config(key)
    search = _field(settings, "search") or {}
    filters = _field(search, "filters") or {}
    required = _words(_field(filters, "required"))
    ignored = _words(_field(filters, "ignored"))
    preferred = _preferred_words(_field(filters, "preferred"))
    if not required and not ignored and not preferred:
        return []
    return [
        {
            "id": 1,
            "name": "Medusa",
            "enabled": True,
            "required": required,
            "ignored": ignored,
            "preferred": preferred,
            "includePreferredWhenRenaming": False,
            "indexerId": 0,
            "tags": [],
        }
    ]


def _to_int(value, default=0):
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _episode_numbers(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        raw_items = list(value)
    else:
        raw_items = [value]
    result = []
    for item in raw_items:
        if item is None or isinstance(item, bool):
            continue
        if isinstance(item, int):
            result.append(item)
            continue
        text = str(item).strip()
        if text.isdigit():
            result.append(int(text))
    return result


def _protocol(provider, row):
    raw = None
    if isinstance(provider, str):
        raw = provider
    else:
        raw = (
            _field(provider, "protocol")
            or _field(provider, "providerType")
            or _field(provider, "type")
        )
    if not raw:
        raw = (
            _field(row, "protocol")
            or _field(row, "providerType")
            or _field(row, "type")
        )
    value = str(raw or "").strip().lower()
    if value in ("nzb", "usenet"):
        return "usenet"
    if value in ("torrent", "torrents"):
        return "torrent"
    return "unknown"


def _format_utc(dt):
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _publish_date(value):
    if value is None or value == "" or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            return _format_utc(datetime.fromtimestamp(float(value), tz=timezone.utc))
        except (ValueError, OSError, OverflowError):
            return None
    if isinstance(value, datetime):
        return _format_utc(value)
    if isinstance(value, date):
        return _format_utc(datetime(value.year, value.month, value.day))
    text = str(value).strip()
    if not text:
        return None
    iso_text = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        return _format_utc(datetime.fromisoformat(iso_text))
    except ValueError:
        pass
    formats = (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
        "%Y-%m-%dT%H:%M:%S.%f%z",
        "%a, %d %b %Y %H:%M:%S %z",
        "%a, %d %b %Y %H:%M:%S GMT",
    )
    for fmt in formats:
        try:
            return _format_utc(datetime.strptime(text, fmt))
        except ValueError:
            continue
    try:
        return _format_utc(datetime.fromtimestamp(float(text), tz=timezone.utc))
    except (ValueError, OSError, OverflowError):
        return None


def release_metadata(provider, row):
    row = row or {}
    episodes_raw = _field(row, "episodes")
    if episodes_raw is None:
        episodes_raw = _field(row, "episodeNumbers")
    episode_numbers = _episode_numbers(episodes_raw)
    season_pack = bool(_field(row, "seasonPack"))
    season_raw = _field(row, "seasonNumber")
    if season_raw is None:
        season_raw = _field(row, "season")
    group = _field(row, "releaseGroup")
    if group is None:
        group = _field(row, "release_group")
    if isinstance(group, str):
        group = group.strip() or None
    published_raw = (
        _field(row, "pubdate") or _field(row, "time") or _field(row, "dateAdded")
    )
    return {
        "protocol": _protocol(provider, row),
        "fullSeason": bool(season_pack and not episode_numbers),
        "seasonNumber": _to_int(season_raw, 0),
        "episodeNumbers": episode_numbers,
        "releaseGroup": group,
        "rejected": False,
        "rejections": [],
        "downloadAllowed": True,
        "languages": [],
        "customFormats": [],
        "customFormatScore": 0,
        "indexerFlags": [],
        "publishDate": _publish_date(published_raw),
    }


def _header_int(headers, name):
    try:
        value = headers.get(name)
        return int(value) if value is not None else None
    except (AttributeError, TypeError, ValueError):
        return None


def _status_of(exc):
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None


def _is_missing(exc):
    return _status_of(exc) == 404


async def provider_results(key, pid, slug, filters):
    """Collect a provider's cached results, following pagination when available.

    A 404 means Medusa has no cached results for this provider yet (the queued
    manual search is still running), so it is an empty poll rather than an error.
    """
    params = {"showslug": slug}
    if isinstance(filters, dict):
        params.update(filters)
    params["limit"] = PROVIDER_PAGE_LIMIT
    # Keep honouring injected `api` implementations (e.g. unit test doubles).
    injected = api is not _DEFAULT_API
    rows = []
    page = 1
    total_pages = None
    total_count = None
    while page <= PROVIDER_MAX_PAGES:
        call_params = dict(params, page=page)
        headers = {}
        try:
            if injected:
                data = await api(
                    key, "GET", f"providers/{pid}/results", params=call_params
                )
            else:
                res = await request(
                    key,
                    "GET",
                    f"/api/v2/providers/{pid}/results",
                    params=call_params,
                    timeout=PROVIDER_REQUEST_TIMEOUT,
                )
                headers = getattr(res, "headers", {}) or {}
                data = decode(res)
        except Exception as exc:
            if _is_missing(exc):
                break
            raise
        if not isinstance(data, list):
            if page == 1:
                raise HTTPException(502, "Invalid provider results payload")
            break
        rows.extend(data)
        if not data:
            break
        if total_pages is None:
            total_pages = _header_int(headers, "X-Pagination-Total")
        if total_count is None:
            total_count = _header_int(headers, "X-Pagination-Count")
        if total_pages is not None:
            if page >= total_pages:
                break
        elif total_count is not None:
            if len(rows) >= total_count:
                break
        elif len(data) < PROVIDER_PAGE_LIMIT:
            break
        page += 1
    return rows


def _enabled_providers(providers):
    enabled = []
    for provider in providers:
        if not isinstance(provider, dict):
            continue
        pid = provider.get("id")
        if not pid or not re.fullmatch(r"[a-zA-Z0-9_-]+", str(pid)):
            continue
        settings_ = provider.get("config")
        if isinstance(settings_, dict):
            flag = settings_.get("enabled", provider.get("enabled", True))
        else:
            flag = provider.get("enabled", True)
        if flag:
            enabled.append(provider)
    return enabled


async def _poll_provider(key, provider, slug, filters, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return []
    try:
        return await asyncio.wait_for(
            provider_results(key, provider["id"], slug, filters),
            timeout=remaining,
        )
    except asyncio.TimeoutError as exc:
        raise HTTPException(504, "Medusa timed out") from exc


def _collect_release(
    key,
    sid,
    pid,
    provider,
    row,
    slug,
    filters,
    episodeId,
    ep,
    seasonNumber,
    output,
    seen,
):
    if not isinstance(row, dict):
        return
    if not row.get("identifier") or not row.get("release"):
        return
    if "episodes" in row and not isinstance(row["episodes"], list):
        return
    if row.get("showSlug") != slug or row.get("season") != filters["season"]:
        return
    if episodeId and row.get("episodes") and ep["episode"] not in row["episodes"]:
        return
    ident = row["identifier"]
    guid = f"{pid}:{ident}"
    mapped = stable(guid)
    # First observation wins: later polls or overlapping pages must not
    # displace an already collected release or duplicate its stable id.
    if guid in seen or mapped in output:
        return
    seen.add(guid)
    save(
        key,
        "release",
        dict(
            id=mapped,
            guid=guid,
            provider=pid,
            identifier=ident,
            expires=int(time.time()) + 1800,
        ),
    )
    entry = dict(
        id=mapped,
        guid=guid,
        indexer=provider.get("name", str(pid)),
        indexerId=stable(pid),
        title=row.get("release"),
        seriesId=sid,
        episodeIds=[episodeId]
        if episodeId
        else [episode_id(sid, seasonNumber, n) for n in row.get("episodes", [])],
        size=row.get("size"),
        publishDate=row.get("pubdate"),
        seeders=row.get("seeders"),
        leechers=row.get("leechers"),
        quality={
            "quality": {
                "id": row.get("quality") or 0,
                "name": str(row.get("quality") or "Unknown"),
            }
        },
    )
    entry.update(release_metadata(provider, row))
    output[mapped] = entry


def _raise_total_failure(failures):
    for exc in failures.values():
        if isinstance(exc, HTTPException):
            raise HTTPException(exc.status_code, exc.detail or "Provider search failed")
    raise HTTPException(502, "Provider search failed")


@router.get("/api/v3/release")
async def releases(
    episodeId: int | None = None,
    seriesId: int | None = None,
    seasonNumber: int | None = None,
    key: str = auth,
):
    started = time.monotonic()
    deadline = started + SEARCH_BUDGET
    ep = None
    if episodeId:
        sid, ep = (await find(key, [episodeId]))[episodeId]
        if seriesId is not None and sid != seriesId:
            raise HTTPException(409, "Episode belongs to another series")
        search = {"episodes": [code(ep)]}
        filters = {"season": ep["season"], "episode": ep["episode"]}
    elif seriesId and seasonNumber is not None and seasonNumber >= 0:
        sid = seriesId
        search = {"season": [f"s{seasonNumber:02d}"]}
        filters = {"season": seasonNumber}
    else:
        raise HTTPException(422, "Select an episode or a series and season")
    slug = slug_for(key, sid)
    await api(key, "PUT", "search/manual", json={"showSlug": slug, **search})
    providers = await api(key, "GET", "providers")
    if not isinstance(providers, list):
        raise HTTPException(502, "Invalid provider list")
    enabled = _enabled_providers(providers)
    if not enabled:
        return []
    output = {}
    seen = set()
    failures = {}
    succeeded = False
    for target in POLL_TARGETS:
        now = time.monotonic()
        if now >= deadline:
            break
        delay = min(max(0.0, target - (now - started)), max(0.0, deadline - now))
        if delay > 0:
            await asyncio.sleep(delay)
        if time.monotonic() >= deadline:
            break
        groups = await asyncio.gather(
            *(_poll_provider(key, p, slug, filters, deadline) for p in enabled),
            return_exceptions=True,
        )
        for provider, group in zip(enabled, groups):
            pid = provider["id"]
            if isinstance(group, BaseException):
                status = _status_of(group)
                if status in AUTH_STATUSES:
                    if isinstance(group, HTTPException):
                        raise group
                    raise HTTPException(status, "Medusa authentication failed")
                failures[pid] = group
                continue
            succeeded = True
            failures.pop(pid, None)
            rows = group if isinstance(group, list) else []
            for row in rows:
                _collect_release(
                    key,
                    sid,
                    pid,
                    provider,
                    row,
                    slug,
                    filters,
                    episodeId,
                    ep,
                    seasonNumber,
                    output,
                    seen,
                )
    if not succeeded and failures:
        _raise_total_failure(failures)
    return list(output.values())


async def validate_grab(key, ref):
    await config(key)
    if (
        not ref.get("provider")
        or not ref.get("identifier")
        or int(ref.get("expires") or 0) <= time.time()
    ):
        raise HTTPException(409, "Refresh release search before grabbing")


class Grab(BaseModel):
    guid: str
    indexerId: int | None = None


@router.post("/api/v3/release")
async def grab(body: Grab, key: str = auth):
    rows = records(key, "release", stable(body.guid))
    if not rows or rows[0]["guid"] != body.guid:
        raise HTTPException(404, "Unknown release")
    ref = rows[0]
    await validate_grab(key, ref)
    if body.indexerId is not None and body.indexerId != stable(ref["provider"]):
        raise HTTPException(409, "Provider mismatch")
    res = await request(
        key,
        "GET",
        "/home/pickManualSearch",
        params={"provider": ref["provider"], "identifier": ref["identifier"]},
    )
    data = decode(res)
    if not isinstance(data, dict) or data.get("result") != "success":
        raise HTTPException(502, "Medusa did not confirm the download")
    return body
