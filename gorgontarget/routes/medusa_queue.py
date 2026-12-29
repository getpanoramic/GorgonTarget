import json
from datetime import UTC, datetime

from fastapi import HTTPException

from ..backend import api, config, series_id, stable
from .episodes import episode_id

PROTOCOLS = {"nzb": "usenet", "torrent": "torrent"}
ACTIVE_FLAGS = {1, 2, 64}


def snapshot_time(conf):
    try:
        freq = conf["postprocessing"]["downloadHandler"].get("frequency", 5)
    except (AttributeError, KeyError, TypeError):
        freq = 5
    if type(freq) not in (int, float) or freq <= 0:
        freq = 5
    return freq, datetime.now(UTC)


def queue_state(row, frequency, now):
    client = row.get("clientStatus")
    status = client.get("status") if isinstance(client, dict) else None
    if not isinstance(status, list) or not all(type(s) is int for s in status):
        return None
    flags = set(status) & ACTIVE_FLAGS
    if flags and set(status) <= ACTIVE_FLAGS:
        return "paused" if 1 in flags else "downloading"
    if (
        status not in ([], [0])
        or str(row.get("statusName", "")).casefold() != "snatched"
    ):
        return None
    text = str(row.get("actionDate"))
    if len(text) != 14 or not (text.isascii() and text.isdigit()):
        return None
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    try:
        age = (
            now - datetime.strptime(text, "%Y%m%d%H%M%S").replace(tzinfo=UTC)
        ).total_seconds()
    except ValueError:
        return None
    freq = frequency if type(frequency) in (int, float) and frequency > 0 else 5
    return "queued" if -60 <= age <= max(10, min(60, 2 * freq)) * 60 else None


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
    frequency, now = snapshot_time(conf)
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
        state = queue_state(row, frequency, now)
        if state is None:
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
                "status": state,
                "trackedDownloadStatus": "ok",
                "protocol": protocol,
                "downloadClient": "Medusa",
            }
        )
    return out
