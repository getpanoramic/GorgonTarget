import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, PositiveInt

from ..client import MedusaClient
from ..utils import get_medusa_key
from .episodes import Monitor, file_info, identity, load, monitor, render

router = APIRouter(prefix="/api/v3")
auth = Depends(get_medusa_key)

RECENT_DAYS = 90
CHANGEABLE_STATES = {"wanted", "skipped", "ignored"}
SPECIALS_MODES = frozenset({"monitorSpecials", "unmonitorSpecials"})
SUPPORTED_MODES = frozenset(
    {
        "all",
        "future",
        "missing",
        "none",
        "pilot",
        "firstSeason",
        "lastSeason",
        "latestSeason",
        "recent",
        "monitorSpecials",
        "unmonitorSpecials",
    }
)


class SeasonTarget(BaseModel):
    seasonNumber: int = Field(ge=0)
    monitored: bool

    class Config:
        extra = "ignore"


class SeriesTarget(BaseModel):
    id: PositiveInt
    monitored: bool | None = None
    seasons: list[SeasonTarget] | None = None

    class Config:
        extra = "forbid"


class MonitoringOptions(BaseModel):
    ignoreEpisodesWithFiles: bool = False
    ignoreEpisodesWithoutFiles: bool = False
    monitor: str

    class Config:
        extra = "forbid"


class SeasonPassResource(BaseModel):
    series: list[SeriesTarget] = Field(min_length=1)
    monitoringOptions: MonitoringOptions

    class Config:
        extra = "forbid"


def air_time(episode):
    value = episode.get("airDateUtc") or episode.get("airdate") or episode.get("airDate")
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        if len(text) == 10:
            parsed = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        else:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def season_scope(episodes, now):
    regular = sorted(
        {ep["season"] for ep in episodes if type(ep.get("season")) is int and ep["season"] > 0}
    )
    aired = {
        ep["season"]
        for ep in episodes
        if type(ep.get("season")) is int
        and ep["season"] > 0
        and (aired_at := air_time(ep)) is not None
        and aired_at <= now
    }
    last = regular[-1] if regular else None
    return {
        "first": regular[0] if regular else None,
        "last": last,
        "latest": max(aired) if aired else last,
    }


def matches(mode, episode, scope, now):
    if mode in {"all", "missing", "monitorSpecials"}:
        return True
    if mode == "none":
        return False
    if mode == "future":
        aired_at = air_time(episode)
        return aired_at is not None and aired_at > now
    if mode == "recent":
        aired_at = air_time(episode)
        return aired_at is not None and now - timedelta(days=RECENT_DAYS) <= aired_at <= now
    if mode == "pilot":
        return episode.get("season") == 1 and episode.get("episode") == 1
    if mode == "firstSeason":
        return scope["first"] is not None and episode.get("season") == scope["first"]
    if mode == "lastSeason":
        return scope["last"] is not None and episode.get("season") == scope["last"]
    if mode == "latestSeason":
        return scope["latest"] is not None and episode.get("season") == scope["latest"]
    return False


def collect_targets(body):
    targets = {}
    seen = {}
    for series in body.series:
        if series.id in targets:
            raise HTTPException(409, f"Duplicate series target {series.id}")
        seasons = {}
        for season in series.seasons or []:
            key = (series.id, season.seasonNumber)
            if key in seen:
                if seen[key] != season.monitored:
                    raise HTTPException(409, "Conflicting season targets")
                continue
            seen[key] = season.monitored
            seasons[season.seasonNumber] = season.monitored
        targets[series.id] = (series.monitored, seasons or None)
    return targets


@router.post("/seasonpass")
async def seasonpass(body: SeasonPassResource, key: str = auth):
    mode = body.monitoringOptions.monitor
    if mode not in SUPPORTED_MODES:
        raise HTTPException(422, f"Unsupported monitor mode: {mode}")
    if not body.series:
        raise HTTPException(422, "series must not be empty")

    targets = collect_targets(body)

    client = MedusaClient(key)
    loaded = {sid: await load(key, sid, client) for sid in targets}

    now = datetime.now(timezone.utc)
    plans = defaultdict(lambda: defaultdict(list))
    specials_mode = mode in SPECIALS_MODES
    monitor_specials = mode == "monitorSpecials"

    for sid, (series_monitored, explicit_seasons) in targets.items():
        episodes = [
            ep
            for ep in (loaded[sid] or [])
            if isinstance(ep, dict) and type(ep.get("season")) is int and "episode" in ep
        ]
        by_season = defaultdict(list)
        for episode in episodes:
            by_season[episode["season"]].append(episode)
        scope = season_scope(episodes, now)

        if explicit_seasons:
            for season_number, season_monitored in explicit_seasons.items():
                if season_number not in by_season:
                    raise HTTPException(404, f"Season {season_number} not found for series {sid}")
                if specials_mode and (season_number != 0 or season_monitored != monitor_specials):
                    raise HTTPException(409, f"{mode} only applies to season zero")

        if specials_mode:
            selected = [(0, monitor_specials)] if 0 in by_season else []
        elif explicit_seasons:
            selected = list(explicit_seasons.items())
        else:
            selected = [(number, True) for number in by_season]

        for season_number, season_monitored in selected:
            for episode in by_season[season_number]:
                # Acquired episodes are never modified, regardless of ignore flags.
                if file_info(sid, episode) is not None:
                    continue
                if series_monitored is False:
                    desired = False
                elif season_monitored:
                    desired = matches(mode, episode, scope, now)
                    if desired and body.monitoringOptions.ignoreEpisodesWithoutFiles:
                        continue
                else:
                    desired = False
                if render(sid, episode)["monitored"] == desired:
                    continue

                state = str(episode.get("status", "")).lower()
                if state not in CHANGEABLE_STATES:
                    raise HTTPException(
                        409,
                        f"Cannot change {state} episode {identity(sid, episode)} without losing state",
                    )
                plans[sid][desired].append(identity(sid, episode))

    results = []
    failures = []
    succeeded = False
    multi_status = False
    for sid, groups in plans.items():
        for desired, episode_ids in groups.items():
            if not episode_ids:
                continue
            try:
                result = await monitor(Monitor(monitored=desired, episodeIds=episode_ids), key)
            except HTTPException as exc:
                failure = {
                    "seriesId": sid,
                    "monitored": desired,
                    "statusCode": exc.status_code,
                    "detail": exc.detail,
                }
                failures.append(failure)
                results.append(failure)
                continue

            if isinstance(result, JSONResponse):
                try:
                    rows = json.loads(result.body)
                except (TypeError, ValueError):
                    rows = []
                if not isinstance(rows, list):
                    rows = [rows] if rows else []
                group_failures = [
                    row
                    for row in rows
                    if isinstance(row, dict) and row.get("statusCode", 200) != 200
                ]
                if result.status_code != 200:
                    multi_status = multi_status or result.status_code == 207
                    if not group_failures:
                        group_failures = [
                            {
                                "seriesId": sid,
                                "monitored": desired,
                                "statusCode": result.status_code,
                            }
                        ]
                results.extend(rows or group_failures)
                failures.extend(group_failures)
                if not group_failures:
                    succeeded = True
            else:
                if isinstance(result, list):
                    results.extend(result)
                elif result is not None:
                    results.append(result)
                succeeded = True

    if failures:
        if succeeded or multi_status or len(failures) > 1:
            return JSONResponse(results, status_code=207)
        first = failures[0]
        raise HTTPException(first["statusCode"], first.get("detail", "Episode change failed"))
    return None
