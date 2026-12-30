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
    seriesIds: list[PositiveInt] | None = None
    files: list | None = None
    importMode: str = "auto"


async def actions(key, c):
    name = c.name.lower()

    if name == "rsssync":
        return [("PUT", "search/daily", None)]

    if name == "missingepisodesearch":
        if c.episodeIds is not None or c.seasonNumber is not None:
            raise HTTPException(
                status_code=422, detail="Unsupported filters for MissingEpisodeSearch"
            )
        if c.seriesIds is not None and len(c.seriesIds) == 0:
            raise HTTPException(status_code=422, detail="seriesIds must not be empty")
        sids = []
        if c.seriesId is not None:
            sids.append(c.seriesId)
        if c.seriesIds is not None:
            for sid in c.seriesIds:
                if sid not in sids:
                    sids.append(sid)
        if not sids:
            return [("PUT", "search/backlog", None)]
        return [
            ("PUT", "search/backlog", {"showSlug": slug_for(key, sid)}) for sid in sids
        ]

    if name == "renameseries":
        sids = []
        if c.seriesId is not None:
            sids.append(c.seriesId)
        if c.seriesIds is not None:
            for sid in c.seriesIds:
                if sid not in sids:
                    sids.append(sid)
        if not sids:
            raise HTTPException(
                status_code=422, detail="RenameSeries requires seriesId or seriesIds"
            )
        return [
            ("POST", "massupdate", {"rename": [slug_for(key, sid) for sid in sids]})
        ]

    if name == "renamefiles":
        if c.seriesId is None:
            raise HTTPException(status_code=422, detail="RenameFiles requires seriesId")
        if not isinstance(c.files, list) or not c.files:
            raise HTTPException(
                status_code=422, detail="RenameFiles requires a nonempty files list"
            )
        ids = []
        for fid in c.files:
            if not isinstance(fid, int) or isinstance(fid, bool) or fid <= 0:
                raise HTTPException(
                    status_code=422, detail="File IDs must be positive integers"
                )
            if fid not in ids:
                ids.append(fid)
        refs = await find(key, ids, "file")
        for fid in ids:
            if fid not in refs or refs[fid][0] != c.seriesId:
                raise HTTPException(
                    status_code=422,
                    detail="File does not belong to the requested series",
                )
        return [
            (
                "POST",
                f"series/{slug_for(key, c.seriesId)}/operation",
                {
                    "type": "RENAME_EPISODES",
                    "episodes": [code(refs[fid][1]) for fid in ids],
                },
            )
        ]

    if name == "manualimport":
        from .manual_command import manual_actions

        return await manual_actions(key, c.files, c.importMode)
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
        return [
            (
                "POST",
                "massupdate",
                {"update" if name == "refreshseries" else "rescan": [slug]},
            )
        ]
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
    if c.name.lower() == "missingepisodesearch" and any(
        data.get(field) is not None
        for field in (
            "monitored",
            "filterKey",
            "filterValue",
            "episodeId",
            "season",
            "episodes",
        )
    ):
        raise HTTPException(422, "Unsupported missing search filters")
    if c.name.lower() == "renameseries" and (
        c.files is not None or c.seasonNumber is not None or c.episodeIds is not None
    ):
        raise HTTPException(422, "Use RenameFiles for selections")
    targets = await actions(key, c)
    await config(key)
    row = save(
        key,
        "command",
        dict(
            name=c.name,
            body=c.model_dump(
                exclude_none=True,
                exclude={"files"} if c.name.lower() == "manualimport" else set(),
            ),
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
                key,
                verb,
                "/api/v2/" + path,
                **({"json": payload} if payload is not None else {}),
            )
            data = decode(response)
            row["responses"].append(response.status_code)
            if path.startswith("search/") or path == "recommended/trakt":
                accepted = (202,)
            elif path == "system/operation" and payload.get("type") == "FORCEADH":
                # The download-handler refresh is fire-and-forget; Medusa
                # versions answer 200/201/202. Other system operations
                # (e.g. CHECKFORUPDATE) keep the strict 201-only check.
                accepted = (200, 201, 202)
            else:
                accepted = (201,)
            if response.status_code not in accepted:
                raise HTTPException(502, "Unexpected response to Medusa command")
            if path == "postprocess":
                if not isinstance(data, dict) or data.get("status") != "success":
                    raise HTTPException(502, "Medusa did not queue the file")
            if path == "massupdate" and "rename" in payload:
                rename = payload["rename"]
                totals = data.get("totals") if isinstance(data, dict) else None
                if (
                    not isinstance(rename, list)
                    or not isinstance(totals, dict)
                    or totals.get("rename") != len(rename)
                ):
                    raise HTTPException(
                        409, "Rename totals do not match submitted items"
                    )
            if path == "massupdate" and isinstance(data, dict) and data.get("shows"):
                raise HTTPException(409, "Medusa reported errors for this series")
        row.update(
            status="started",
            started=now(),
            message="Accepted by Medusa. Completion not reported.",
        )
        if (
            path.startswith("series/")
            and path.endswith("/operation")
            and payload.get("type") == "RENAME_EPISODES"
        ):
            row.update(
                status="completed",
                result="successful",
                ended=now(),
                message="Medusa finished the rename request",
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
