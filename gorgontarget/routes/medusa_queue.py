import json

from fastapi import HTTPException

from ..backend import api, config, series_id, stable
from .episodes import episode_id

PROTOCOLS = {"nzb": "usenet", "torrent": "torrent"}
ACTIVE_FLAGS = {1, 2, 64}


async def medusa_snapshot(key):
    """Medusa download history snapshot (Sonarr-compatible rows)."""
    conf = (await config(key)) or {}
    if not conf.get("postprocessing", {}).get("downloadHandler", {}).get("enabled"):
        raise HTTPException(501, "Medusa Download Handler disabled or unavailable")
    data = await api(
        key,
        "GET",
        "history",
        params={
            "page": 1,
            "limit": 500,
            "sort": json.dumps([{"field": "date", "type": "desc"}]),
        },
    )
    if not isinstance(data, list):
        raise HTTPException(502, "Medusa history response is not a list")
    out, seen = [], set()
    for row in data:
        if not isinstance(row, dict):
            continue
        h = row.get("infoHash")
        slug = row.get("showSlug")
        season = row.get("season")
        episode = row.get("episode")
        if not isinstance(h, str) or not h or not isinstance(slug, str) or not slug:
            continue
        if not isinstance(season, int) or not isinstance(episode, int):
            continue
        sig = (h, slug, season, episode)
        if sig in seen:
            continue
        seen.add(sig)
        cs = row.get("clientStatus")
        nums = cs.get("status") if isinstance(cs, dict) else None
        if not isinstance(nums, list) or not nums:
            continue
        if not all(isinstance(n, int) for n in nums) or not set(nums) <= ACTIVE_FLAGS:
            continue
        size = row.get("size")
        size = size if isinstance(size, int) and not isinstance(size, bool) else 0
        provider = row.get("providerType")
        protocol = PROTOCOLS.get(provider.lower() if isinstance(provider, str) else "")
        if protocol is None:
            continue
        sid = series_id(slug)
        out.append(
            {
                "id": stable(sig),
                "seriesId": sid,
                "episodeId": episode_id(sid, season, episode),
                "seasonNumber": season,
                "downloadId": h,
                "title": row.get("releaseName")
                or row.get("resource")
                or row.get("episodeTitle")
                or "Unknown",
                "size": size,
                "status": "paused" if 1 in nums else "downloading",
                "trackedDownloadStatus": "ok",
                "protocol": protocol,
                "downloadClient": "Medusa",
            }
        )
    return out
