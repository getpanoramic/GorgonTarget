"""Optional qBittorrent adapter, restricted to an explicitly configured TV category."""

import re
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import APIRouter, Body, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict

from ..backend import api, config, one, series_id, stable
from ..settings import settings
from ..utils import get_medusa_key
from .episodes import episode_id, get_episodes
from .medusa_queue import medusa_snapshot
from .series import core_all_series

router = APIRouter(prefix="/api/v3")
auth = Depends(get_medusa_key)


class QueueBulk(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ids: list[int] | None = None


@asynccontextmanager
async def session(key):
    if not settings.qbit_url or not settings.qbit_category:
        raise HTTPException(501, "Configure QBIT_URL and a dedicated QBIT_CATEGORY")
    await config(key)
    try:
        async with httpx.AsyncClient(
            base_url=settings.qbit_url.rstrip("/") + "/api/v2/", timeout=settings.timeout
        ) as client:
            if settings.qbit_username:
                r = await client.post(
                    "auth/login",
                    data={"username": settings.qbit_username, "password": settings.qbit_password},
                )
                if r.raise_for_status().text.strip() != "Ok.":
                    raise HTTPException(502, "Download client authentication failed")
            yield client
    except (httpx.HTTPError, ValueError, KeyError):
        raise HTTPException(502, "Download client unavailable or malformed response")


async def snapshot(client):
    res = await client.get(
        "torrents/info",
        params={"category": settings.qbit_category, "sort": "added_on", "reverse": "true"},
    )
    rows = []
    for torrent in res.raise_for_status().json():
        if torrent.get("category") != settings.qbit_category:
            continue
        digest = torrent["hash"].lower()
        if not re.fullmatch("[a-f0-9]{40}|[a-f0-9]{64}", digest):
            raise HTTPException(502, "Invalid download ID")
        state = torrent["state"]
        error = state in ("error", "missingFiles", "unknown")
        left = torrent["amount_left"]
        status = (
            "failed"
            if error
            else "completed"
            if not left
            else "paused"
            if state in ("pausedDL", "stoppedDL")
            else "downloading"
        )
        rows.append(
            dict(
                id=stable(digest),
                downloadId=digest,
                title=torrent["name"],
                size=torrent["size"],
                sizeleft=left,
                status=status,
                trackedDownloadStatus="error" if error else "ok",
                protocol="torrent",
                downloadClient="qBittorrent",
            )
        )
    return rows


async def annotate(key, rows):
    """Attach series/episode identifiers from Medusa history to matching rows."""
    if not rows:
        return rows
    history = await api(key, "GET", "history", params={"compact": "true", "limit": 500})
    hashes = {r["downloadId"]: r for r in rows}
    for group in history:
        for event in group.get("rows", []):
            row = hashes.get((event.get("infoHash") or "").lower())
            if row and event.get("showSlug"):
                sid = series_id(event["showSlug"])
                row.update(
                    seriesId=sid,
                    episodeId=episode_id(sid, event["season"], event["episode"]),
                    seasonNumber=event["season"],
                )
    return rows


async def queue_rows(key, with_annotate=True):
    if settings.qbit_url and settings.qbit_category:
        async with session(key) as client:
            rows = await snapshot(client)
        return await annotate(key, rows) if with_annotate else rows
    return await medusa_snapshot(key)


async def embed(key, rows, include_series, include_episode):
    if not rows:
        return rows
    sids = {row.get("seriesId") for row in rows if row.get("seriesId") is not None}
    if not sids:
        return rows
    if include_series:
        series_by_id = {
            item["id"]: item
            for item in await core_all_series(key)
            if item.get("id") is not None
        }
        for row in rows:
            sid = row.get("seriesId")
            if sid in series_by_id:
                row["series"] = series_by_id[sid]
    if include_episode:
        episodes_by_id = {}
        for sid in sorted(sids, key=str):
            for episode in await get_episodes(seriesId=sid, episodeIds=None, key=key):
                eid = episode.get("id")
                if eid is not None:
                    episodes_by_id[eid] = episode
        for row in rows:
            eid = row.get("episodeId")
            if eid in episodes_by_id:
                row["episode"] = episodes_by_id[eid]
    return rows


@router.get("/queue")
async def queue(
    page: int = Query(1, ge=1),
    pageSize: int = Query(20, ge=1),
    seriesIds: list[int] | None = Query(None),
    status: str | None = None,
    protocol: str | None = None,
    includeUnknownSeriesItems: bool = True,
    includeSeries: bool = False,
    includeEpisode: bool = False,
    sortKey: str | None = None,
    sortDirection: str = "ascending",
    key: str = auth,
):
    rows = await queue_rows(key)
    if status:
        rows = [r for r in rows if str(r.get("status") or "").lower() == status.lower()]
    if protocol:
        rows = [r for r in rows if str(r.get("protocol") or "").lower() == protocol.lower()]
    if seriesIds:
        rows = [r for r in rows if r.get("seriesId") in seriesIds]
    if not includeUnknownSeriesItems:
        rows = [r for r in rows if r.get("seriesId")]
    if sortKey in ("title", "size", "sizeleft", "status"):
        rows.sort(
            key=lambda r: (
                r.get(sortKey) is None,
                r.get(sortKey) if r.get(sortKey) is not None else "",
            ),
            reverse=sortDirection.lower() == "descending",
        )
    records = rows[(page - 1) * pageSize : page * pageSize]
    records = await embed(key, records, includeSeries, includeEpisode)
    return dict(
        page=page,
        pageSize=pageSize,
        totalRecords=len(rows),
        records=records,
    )


@router.get("/queue/details")
async def queue_details(
    seriesId: int | None = None,
    episodeIds: list[int] | None = Query(None),
    includeSeries: bool = False,
    includeEpisode: bool = False,
    key: str = auth,
):
    rows = await queue_rows(key)
    if seriesId is not None:
        rows = [r for r in rows if r.get("seriesId") == seriesId]
    if episodeIds:
        rows = [r for r in rows if r.get("episodeId") in episodeIds]
    return await embed(key, rows, includeSeries, includeEpisode)


@router.get("/queue/status")
async def queue_status(key: str = auth):
    rows = await queue_rows(key, with_annotate=False)
    return dict(
        totalCount=len(rows),
        count=len(rows),
        # Failed rows carry trackedDownloadStatus "error" in both the Medusa
        # and qBittorrent adapters; surface errors from that single signal.
        errors=any(r.get("trackedDownloadStatus") == "error" for r in rows),
        warnings=False,
    )


@router.delete("/queue/bulk", status_code=204)
async def delete_queue_bulk(
    body: QueueBulk,
    block: bool = False,
    blocklist: bool = False,
    removeFromClient: bool = True,
    changeCategory: bool = False,
    skipRedownload: bool = False,
    key: str = auth,
):
    if block or blocklist or changeCategory or skipRedownload or not removeFromClient:
        raise HTTPException(501, "Only removal from the client without deleting files is supported")
    if not body.ids:
        raise HTTPException(400, "A non-empty list of queue IDs is required")
    wanted = sorted(set(body.ids))
    async with session(key) as client:
        rows = await snapshot(client)
        found: dict[int, list[dict]] = {}
        for row in rows:
            if row["id"] in wanted:
                found.setdefault(row["id"], []).append(row)
        ambiguous = [i for i in wanted if len(found.get(i, ())) > 1]
        if ambiguous:
            raise HTTPException(409, f"Ambiguous queue ID: {ambiguous}")
        missing = [i for i in wanted if i not in found]
        if missing:
            raise HTTPException(404, f"Queue IDs not found: {missing}")
        hashes = "|".join(found[i][0]["downloadId"] for i in wanted)
        res = await client.post("torrents/delete", data={"hashes": hashes, "deleteFiles": "false"})
        res.raise_for_status()
        remaining = {r["id"] for r in await snapshot(client)}
        still_present = [i for i in wanted if i in remaining]
        if still_present:
            raise HTTPException(502, f"Removal not confirmed: {still_present}")
    return Response(status_code=204)


@router.delete("/queue/{id}", status_code=204)
async def delete_queue_item(
    id: int,
    block: bool = False,
    blocklist: bool = False,
    removeFromClient: bool = True,
    changeCategory: bool = False,
    skipRedownload: bool = False,
    key: str = auth,
):
    if block or blocklist or changeCategory or skipRedownload or not removeFromClient:
        raise HTTPException(501, "Only removal from the client without deleting files is supported")
    async with session(key) as client:
        rows = [r for r in await snapshot(client) if r["id"] == id]
        if len(rows) > 1:
            raise HTTPException(409, "Ambiguous queue ID")
        row = one(rows, id)
        (
            await client.post(
                "torrents/delete", data={"hashes": row["downloadId"], "deleteFiles": "false"}
            )
        ).raise_for_status()
        if any(r["id"] == id for r in await snapshot(client)):
            raise HTTPException(502, "Removal not confirmed")
    return Response(status_code=204)


@router.post("/queue/grab/bulk")
async def grab_queue_bulk(body: QueueBulk, key: str = auth):
    raise HTTPException(501, "qBittorrent cannot grab pending releases")


@router.post("/queue/grab/{id}")
async def grab_queue_item(id: int, key: str = auth):
    raise HTTPException(501, "qBittorrent cannot grab pending releases")


@router.post("/release/push")
async def release_push(payload: Any = Body(default=None), key: str = auth):
    raise HTTPException(501, "External release ingestion is not supported")
