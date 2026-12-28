"""Poll Sonarr series state and emit Bazarr-style SignalR events."""

import asyncio

from .series import core_all_series

POLL_INTERVAL = 60
STATS_KEYS = ("episodeFileCount", "sizeOnDisk")


def _series_list(payload):
    if isinstance(payload, dict):
        payload = payload.get("series", payload.get("items", []))
    return list(payload or [])


def _stats(series):
    stats = series.get("statistics") or {}
    return tuple(series.get(k, stats.get(k, 0)) or 0 for k in STATS_KEYS)


def _metadata(series):
    return {
        k: (
            {sk: sv for sk, sv in v.items() if sk not in STATS_KEYS}
            if k == "statistics" and isinstance(v, dict)
            else v
        )
        for k, v in series.items()
        if k not in STATS_KEYS
    }


def _event(action, series, *, episodes_changed=False):
    resource = {
        "id": series.get("id"),
        "title": series.get("title"),
        "year": series.get("year"),
    }
    if episodes_changed:
        resource["episodesChanged"] = True
    return {"name": "series", "body": {"action": action, "resource": resource}}


def _diff(previous, current):
    for series_id, series in current.items():
        old = previous.get(series_id)
        if old is None:
            yield _event("updated", series)
            continue
        episodes_changed = _stats(old) != _stats(series)
        if episodes_changed or _metadata(old) != _metadata(series):
            yield _event("updated", series, episodes_changed=episodes_changed)


async def events(key):
    """Yield series events for ``key``, polling every 60s with a silent baseline."""
    previous = None
    had_stats = False
    while True:
        current = _series_list(await core_all_series(key))
        if current:
            stats_now = any(any(_stats(s)) for s in current)
            if not (had_stats and not stats_now):
                by_id = {s.get("id"): s for s in current}
                if previous is not None:
                    for event in _diff(previous, by_id):
                        yield event
                previous = by_id
                had_stats = had_stats or stats_now
        await asyncio.sleep(POLL_INTERVAL)
