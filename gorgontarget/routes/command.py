"""Dispatch Medusa actions without claiming asynchronous work has finished."""

from collections import defaultdict
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, PositiveInt, ValidationError

from ..backend import config, decode, one, records, request, save, slug_for, transition
from ..utils import get_medusa_key
from .episodes import code, find

router = APIRouter(prefix="/api/v3")
auth = Depends(get_medusa_key)


class Command(BaseModel):
    name: str
    seriesId: PositiveInt | None = None
    episodeIds: list[PositiveInt] | None = None
    seasonNumber: int | None = None


async def actions(key, c):
    name = c.name.lower()
    global_search = {
        "dailysearch": "daily",
        "backlog": "backlog",
        "properfinder": "proper",
        "subtitlesfinder": "subtitles",
    }
    if name in global_search:
        return [("PUT", "search/" + global_search[name], None)]
    if name in ("checkforupdates", "downloadhandler", "refreshmonitoreddownloads"):
        return [
            (
                "POST",
                "system/operation",
                {"type": "CHECKFORUPDATE" if name == "checkforupdates" else "FORCEADH"},
            )
        ]
    if name == "traktchecker":
        return [("POST", "recommended/trakt", {})]
    if name == "episodesearch":
        if not c.episodeIds:
            raise HTTPException(422, "episodeIds required")
        groups = defaultdict(list)
        for sid, episode in (await find(key, c.episodeIds)).values():
            if c.seriesId and c.seriesId != sid:
                raise HTTPException(422, "Episode belongs to another series")
            groups[slug_for(key, sid)].append(code(episode))
        return [
            ("PUT", "search/backlog", {"showSlug": slug, "episodes": episodes})
            for slug, episodes in groups.items()
        ]
    if name not in ("refreshseries", "rescanseries", "seriessearch", "seasonsearch"):
        raise HTTPException(501, "Unsupported Medusa command")
    if not c.seriesId:
        raise HTTPException(422, "seriesId required")
    slug = slug_for(key, c.seriesId)
    if name in ("refreshseries", "rescanseries"):
        return [("POST", "massupdate", {"update" if name == "refreshseries" else "rescan": [slug]})]
    body = {"showSlug": slug}
    if name == "seasonsearch":
        if c.seasonNumber is None or c.seasonNumber < 0:
            raise HTTPException(422, "seasonNumber required")
        body["season"] = [f"s{c.seasonNumber:02d}"]
    return [("PUT", "search/backlog", body)]


def now():
    return datetime.now(timezone.utc).isoformat()


@router.post("/command", status_code=201)
async def execute_command(command: dict, key: str = auth):
    body = command.get("body") or {}
    if not isinstance(body, dict):
        raise HTTPException(422, "Invalid command body")
    data = {**body, **command}
    data["name"] = data.get("name") or data.get("commandName")
    if not data.get("seriesId") and body.get("id"):
        data["seriesId"] = body["id"]
    try:
        c = Command.model_validate(data)
    except ValidationError:
        raise HTTPException(422, "Invalid command")
    targets = await actions(key, c)
    await config(key)
    row = save(
        key,
        "command",
        dict(
            name=c.name,
            body=c.model_dump(exclude_none=True),
            queued=now(),
            status="started",
            started=now(),
            result="unknown",
            responses=[],
        ),
        create=True,
    )
    try:
        for verb, path, payload in targets:
            response = await request(
                key, verb, "/api/v2/" + path, **({"json": payload} if payload is not None else {})
            )
            data = decode(response)
            row["responses"].append(response.status_code)
            expected = 202 if path.startswith("search/") or path == "recommended/trakt" else 201
            if response.status_code != expected:
                raise HTTPException(502, "Unexpected response to Medusa command")
            if path == "massupdate" and isinstance(data, dict) and data.get("shows"):
                raise HTTPException(409, "Medusa reported errors for this series")
        row.update(
            status="started", started=now(), message="Accepted by Medusa. Completion not reported."
        )
    except HTTPException as e:
        row.update(
            status="failed",
            result="failure",
            message=e.detail,
            ended=now(),
            statusCode=e.status_code,
        )
    return save(key, "command", row)


@router.get("/command")
async def commands(key: str = auth):
    await config(key)
    return records(key, "command")


@router.get("/command/{id}")
async def status(id: int, key: str = auth):
    await config(key)
    return one(records(key, "command", id), id)


@router.delete("/command/{id}")
async def cancel(id: int, key: str = auth):
    current = await status(id, key)
    if current["status"] == "cancelled":
        return current
    if current["status"] != "queued":
        raise HTTPException(409, "Cannot cancel a command already dispatched to Medusa")
    row = transition(
        key,
        id,
        "queued",
        status="cancelled",
        result="unsuccessful",
        ended=now(),
        message="Cancelled before dispatch",
    )
    if row is None:
        row = one(records(key, "command", id), id)
        if row["status"] != "cancelled":
            raise HTTPException(409, "Command state changed before cancellation")
    return row
