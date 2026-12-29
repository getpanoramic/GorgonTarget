import asyncio
import json
import re
from collections import defaultdict

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, PositiveInt

from ..backend import (
    api,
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
        size=int(size) if str(size).isdigit() else MedusaTranslator.parse_size_to_bytes(size),
        quality={
            "quality": {"id": ep.get("quality") or 0, "name": str(ep.get("quality") or "Unknown")},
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
                    "SELECT data FROM records WHERE scope=? AND kind=? AND id=?", (owner, kind, i)
                ).fetchone()
                if unique.setdefault(i, ref) != ref or (previous and previous[0] != ref):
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
            ref = identity(sid, raw) if kind == "ep" else (file_info(sid, raw) or {}).get("id")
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
        if sid and s != sid or seasonNumber is not None and seasonNumber != e.get("season"):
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
                    await MedusaClient(key).get_series_by_id(s), profiles(key, await config(key))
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
            raise HTTPException(409, f"Cannot change {state} episode {i} without losing state")
        patches[sid][code(ep)] = {"status": 3 if body.monitored else 5}
    failures = {}
    for sid, patch in patches.items():
        try:
            statuses = await api(key, "PATCH", f"series/{slug_for(key, sid)}/episodes", json=patch)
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
                ep = await api(key, "GET", f"series/{slug_for(key, sid)}/episodes/{slug}")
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
        raise HTTPException(json.loads(rows.body)[0]["statusCode"], "Episode change failed")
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


@router.get("/api/v3/release")
async def releases(
    episodeId: int | None = None,
    seriesId: int | None = None,
    seasonNumber: int | None = None,
    key: str = auth,
):
    if episodeId:
        sid, ep = (await find(key, [episodeId]))[episodeId]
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

    async def results(provider):
        pid = provider["id"]
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", str(pid)):
            return []
        return await api(
            key,
            "GET",
            f"providers/{pid}/results",
            params={"showslug": slug, **filters, "limit": 100},
        )

    enabled = [p for p in providers if p.get("enabled", True)]
    output = {}
    for delay in (0, 0.5, 1, 2, 4):
        if not enabled:
            break
        await asyncio.sleep(delay)
        groups = await asyncio.gather(*(results(p) for p in enabled))
        for provider, group in zip(enabled, groups):
            pid = provider["id"]
            for row in group:
                if row.get("showSlug") != slug or row.get("season") != filters["season"]:
                    continue
                if episodeId and row.get("episodes") and ep["episode"] not in row["episodes"]:
                    continue
                ident = row["identifier"]
                guid = f"{pid}:{ident}"
                mapped = stable(guid)
                save(key, "release", dict(id=mapped, guid=guid, provider=pid, identifier=ident))
                output[guid] = dict(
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
        if output:
            break
    return list(output.values())


class Grab(BaseModel):
    guid: str
    indexerId: int | None = None


@router.post("/api/v3/release")
async def grab(body: Grab, key: str = auth):
    rows = records(key, "release", stable(body.guid))
    if not rows or rows[0]["guid"] != body.guid:
        raise HTTPException(404, "Unknown release")
    ref = rows[0]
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
