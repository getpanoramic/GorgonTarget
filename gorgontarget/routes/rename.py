"""Sonarr v3 rename previews backed by Medusa's TEST_RENAME operation."""

import ntpath
import posixpath
import re

from fastapi import APIRouter, Depends, HTTPException, Query

from ..backend import api, slug_for
from ..utils import get_medusa_key
from .episodes import file_info, identity

router = APIRouter(prefix="/api/v3")
auth = Depends(get_medusa_key)

_SEP = re.compile(r"[\\/]")
_DRIVE = re.compile(r"^[A-Za-z]:")
_INVALID = re.compile(r'[<>:"|?*\x00-\x1f]')


def _windows(root):
    return bool(
        _DRIVE.match(root)
        or root.startswith("\\\\")
        or root.startswith("//")
        or ("\\" in root and not root.startswith("/"))
    )


def _root(location, windows):
    if not isinstance(location, str) or not location.strip():
        raise HTTPException(502, "Missing series root location")
    path = location.replace("/", "\\") if windows else location.replace("\\", "/")
    path = ntpath.normpath(path) if windows else posixpath.normpath(path)
    if not (ntpath.isabs(path) if windows else posixpath.isabs(path)):
        raise HTTPException(502, "Series root location is not absolute")
    return path


def _relative(proper):
    if not isinstance(proper, str) or not proper.strip():
        raise HTTPException(502, "Invalid rename target")
    if proper.startswith(("/", "\\")) or _DRIVE.match(proper):
        raise HTTPException(502, "Rename target must be relative")
    parts = _SEP.split(proper.rstrip("/\\"))
    if any(part in ("", ".", "..") or _INVALID.search(part) for part in parts):
        raise HTTPException(502, "Unsafe rename target")
    return parts


def _extension(location):
    name = _SEP.split(location)[-1]
    ext = posixpath.splitext(name)[1]
    if _INVALID.search(ext):
        raise HTTPException(502, "Invalid episode extension")
    return ext


def _within(root, path, windows):
    try:
        if windows:
            return ntpath.commonpath(
                [ntpath.normcase(root), ntpath.normcase(path)]
            ) == ntpath.normcase(root)
        return posixpath.commonpath([root, path]) == root
    except ValueError:
        return False


def _same(left, right, windows):
    return ntpath.normcase(left) == ntpath.normcase(right) if windows else left == right


async def _preview(key, sid, season=None):
    slug = slug_for(key, sid)
    series = await api(key, "GET", f"series/{slug}")
    if not isinstance(series, dict):
        raise HTTPException(502, "Invalid Medusa series")
    config = series.get("config")
    if not isinstance(config, dict):
        raise HTTPException(502, "Invalid Medusa series configuration")
    raw_root = config.get("location")
    windows = _windows(raw_root) if isinstance(raw_root, str) else False
    root = _root(raw_root, windows)
    sep = "\\" if windows else "/"
    join, norm = (ntpath.join, ntpath.normpath) if windows else (posixpath.join, posixpath.normpath)
    isabs = ntpath.isabs if windows else posixpath.isabs

    payload = {"type": "TEST_RENAME"}
    if season is not None:
        payload["season"] = season
    episodes = await api(key, "POST", f"series/{slug}/operation", json=payload)
    if not isinstance(episodes, list):
        raise HTTPException(502, "Invalid TEST_RENAME response")

    grouped = {}
    for ep in episodes:
        if not isinstance(ep, dict):
            raise HTTPException(502, "Invalid TEST_RENAME episode")
        file = ep.get("file")
        if not isinstance(file, dict):
            raise HTTPException(502, "Invalid TEST_RENAME file")
        location = file.get("location")
        if not location:
            continue
        if not isinstance(location, str) or _INVALID.search(location):
            raise HTTPException(502, "Invalid episode location")
        parts = _relative(file.get("properPath"))
        ext = _extension(location)
        existing = norm(location.replace("/", "\\") if windows else location.replace("\\", "/"))
        if not isabs(existing) or not _within(root, existing, windows):
            raise HTTPException(502, "Episode location is outside the series root")
        new = norm(join(root, sep.join(parts) + ext))
        if not _within(root, new, windows):
            raise HTTPException(502, "Rename target is outside the series root")
        info = file_info(sid, ep)
        if not info:
            raise HTTPException(502, "Missing episode file identity")
        season_num, number = ep.get("season"), ep.get("episode")
        if type(season_num) is not int or type(number) is not int:
            raise HTTPException(502, "Invalid episode number")

        ident = ntpath.normcase(existing) if windows else existing
        entry = grouped.get(ident)
        if entry is None:
            entry = {
                "id": identity(sid, ep),
                "seriesId": sid,
                "seasonNumber": season_num,
                "episodeNumbers": set(),
                "episodeFileId": info["id"],
                "existingPath": existing,
                "newPath": new,
                "_rep": (season_num, number),
            }
            grouped[ident] = entry
        entry["episodeNumbers"].add(number)
        if (season_num, number) < entry["_rep"]:
            entry["_rep"] = (season_num, number)
            entry["id"] = identity(sid, ep)
            entry["seasonNumber"] = season_num

    result = []
    targets = set()
    for entry in grouped.values():
        if _same(entry["existingPath"], entry["newPath"], windows):
            continue
        target = ntpath.normcase(entry["newPath"]) if windows else entry["newPath"]
        if target in targets:
            raise HTTPException(409, "Conflicting rename destination")
        targets.add(target)
        entry.pop("_rep")
        entry["episodeNumbers"] = sorted(entry["episodeNumbers"])
        result.append(entry)
    return sorted(
        result, key=lambda r: (r["seasonNumber"], r["episodeNumbers"][0], r["existingPath"])
    )


@router.get("/rename")
async def rename(
    seriesId: int | None = None,
    seriesid: int | None = None,
    seasonNumber: int | None = None,
    key: str = auth,
):
    sid = seriesId or seriesid
    if not sid or sid < 0:
        raise HTTPException(422, "Missing seriesId")
    return await _preview(key, sid, seasonNumber)


@router.get("/rename/bulk")
async def rename_bulk(seriesIds: list[int] | None = Query(None), key: str = auth):
    sids = list(dict.fromkeys(seriesIds or []))
    if not sids or any(sid < 0 for sid in sids):
        raise HTTPException(422, "Missing seriesIds")
    result = []
    for sid in sids:
        result.extend(await _preview(key, sid))
    return result
