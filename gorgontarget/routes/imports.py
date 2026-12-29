"""Filesystem browsing, manual import and title parsing (Sonarr v3 shapes).

Safety rules: browsing/parsing are read-only. ``POST /manualimport`` only
re-evaluates metadata for review: it validates each submitted series and
selected episode ids and returns the corresponding candidates (with
rejections and the actual episodes). It NEVER imports, queues or
postprocesses files and must not be treated as import success.
"""

import ntpath
import posixpath
import re
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, PositiveInt

from ..backend import api, remember_shows, series_id, slug_of, stable
from ..client import MedusaClient
from ..utils import build_sonarr_images, get_medusa_key

router = APIRouter(prefix="/api/v3", tags=["ManualImport"])
auth = Depends(get_medusa_key)

MEDIA_EXTENSIONS = {
    ".avi",
    ".flv",
    ".m2ts",
    ".m4v",
    ".mkv",
    ".mov",
    ".mp4",
    ".mpeg",
    ".mpg",
    ".ts",
    ".webm",
    ".wmv",
}


def _split(path: str) -> tuple[str, str, str]:
    """Return (parent, basename, separator) honouring the path's separator."""
    sep = "\\" if "\\" in path else "/"
    mod = ntpath if sep == "\\" else posixpath
    return mod.dirname(path), mod.basename(path), sep


def _join(parent: str, name: str, sep: str) -> str:
    if not parent:
        return name
    return parent.rstrip("/\\") + sep + name


def _norm_text(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r"-?\d+", value.strip()):
        return int(value)
    return None


def _as_int_list(value: Any) -> list[int]:
    if isinstance(value, (list, tuple)):
        return [n for n in (_as_int(v) for v in value) if n is not None]
    single = _as_int(value)
    return [single] if single is not None else []


def _entry_name(entry: Any) -> str | None:
    if isinstance(entry, str):
        return entry or None
    if not isinstance(entry, dict):
        return None
    for field in ("name", "filename", "fileName", "basename"):
        value = entry.get(field)
        if isinstance(value, str) and value:
            return value
    path = _entry_path(entry)
    return _split(path)[1] if path else None


def _entry_path(entry: Any) -> str | None:
    if isinstance(entry, str):
        return entry or None
    if not isinstance(entry, dict):
        return None
    for field in ("path", "fullPath", "location"):
        value = entry.get(field)
        if isinstance(value, str) and value:
            return value
    return None


def _entry_is_dir(entry: Any) -> bool | None:
    if not isinstance(entry, dict):
        return None
    for field in ("is_dir", "isDir", "isDirectory", "directory", "dir"):
        if field in entry:
            return bool(entry[field])
    kind = str(entry.get("type") or "").lower()
    if kind in ("folder", "directory", "dir"):
        return True
    if kind in ("file", "mediafile", "media_file"):
        return False
    return None


def _listing(result: Any) -> list[Any]:
    if isinstance(result, list):
        return result
    if isinstance(result, dict):
        for field in ("files", "entries", "items", "results", "children", "data"):
            value = result.get(field)
            if isinstance(value, list):
                return value
        return [result]
    return []


async def _browser(key: str, path: str) -> list[Any]:
    try:
        return _listing(await MedusaClient(key).browser({"path": path, "includeFiles": "1"}))
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(502, "Medusa browser unavailable")


def _is_media_name(name: str) -> bool:
    lower = name.lower()
    if lower.startswith(".") or "sample" in lower:
        return False
    return (
        ntpath.splitext(lower)[1] in MEDIA_EXTENSIONS
        or posixpath.splitext(lower)[1] in MEDIA_EXTENSIONS
    )


def _media_paths(entries: list[Any], folder: str, sep: str) -> list[tuple[str, Any]]:
    found: list[tuple[str, Any]] = []
    seen: set[str] = set()
    for entry in entries:
        if _entry_is_dir(entry):
            continue
        name = _entry_name(entry)
        if not name or not _is_media_name(name):
            continue
        full = _entry_path(entry)
        if not full:
            full = _join(folder, name, sep)
        elif "/" not in full and "\\" not in full:
            full = _join(folder, full, sep)
        if full not in seen:
            seen.add(full)
            found.append((full, entry))
    return found


def _require_path(path: str | None) -> str:
    if not path or not str(path).strip():
        raise HTTPException(422, "Missing path")
    return str(path)


@router.get("/filesystem/mediafiles", tags=["FileSystem"])
async def mediafiles(path: str = Query(...), key: str = auth):
    folder = _require_path(path)
    _, base, sep = _split(folder)
    entries = await _browser(key, folder)
    # A direct file lookup may come back as that single file.
    if (
        base
        and _is_media_name(base)
        and entries
        and _entry_name(entries[0]) == base
        and _entry_is_dir(entries[0]) is False
    ):
        return [folder]
    return [full for full, _ in _media_paths(entries, folder, sep)]


def _declared_type(entries: list[Any], target_base: str) -> str | None:
    for entry in entries:
        if _entry_name(entry) == target_base:
            is_dir = _entry_is_dir(entry)
            if is_dir is not None:
                return "Folder" if is_dir else "File"
    return None


@router.get("/filesystem/type", tags=["FileSystem"])
async def filesystem_type(path: str = Query(...), key: str = auth):
    target = _require_path(path)
    parent, base, _ = _split(target)
    if not base:
        return "Folder"  # a root path can only be a directory
    try:
        entries = await _browser(key, target)
    except HTTPException:
        entries = []
    declared = _declared_type(entries, base)
    if declared:
        return declared
    if entries:
        # Browser returned contents for this path, so it is a folder.
        first = entries[0]
        if _entry_name(first) != base or _entry_is_dir(first) is not False:
            # Single-entry listings naming the target itself describe it.
            if len(entries) == 1 and _entry_name(first) == base and _entry_is_dir(first) is False:
                return "File"
            return "Folder"
    # Lookup failed / empty: ask about the parent listing instead.
    if not parent:
        raise HTTPException(404, "Path not found")
    entries = await _browser(key, parent)
    declared = _declared_type(entries, base)
    if declared is None:
        raise HTTPException(404, "Path not found")
    return declared


# ---------------------------------------------------------------- parsing


def _unwrap(payload: Any) -> dict:
    if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
        return payload["data"]
    return payload if isinstance(payload, dict) else {}


def _first_int(value: Any) -> int | None:
    values = _as_int_list(value)
    return values[0] if values else None


def _guessit_fields(parse: dict) -> dict:
    title = parse.get("title") or parse.get("series_name") or parse.get("series")
    if isinstance(title, dict):
        title = title.get("name") or title.get("title")
    seasons = _as_int_list(parse.get("season"))
    episodes = _as_int_list(parse.get("episode") or parse.get("episodes"))
    if parse.get("season") is None and parse.get("episodes") is not None:
        episodes = _as_int_list(parse.get("episodes"))
    year = _first_int(parse.get("year"))
    return {
        "title": str(title) if title else None,
        "seasons": seasons,
        "episodes": episodes,
        "year": year,
        "quality": parse.get("quality") or parse.get("screen_size"),
        "release_group": parse.get("release_group") or parse.get("group"),
        "air_date": parse.get("air_date") or parse.get("date"),
    }


def _quality_model(raw: Any) -> dict:
    name = str(raw) if raw else "Unknown"
    return {
        "quality": {"id": 0, "name": name},
        "revision": {"version": 1, "real": 0, "isRepack": False},
    }


def _episode_id(sid: int, season: int, number: int, raw: dict | None = None) -> int:
    if raw and type(raw.get("id")) is int and raw["id"] > 0:
        return raw["id"]
    return stable(f"episode:{sid}:{season}:{number}")


def _episode_resource(sid: int, raw: dict) -> dict:
    season = _as_int(raw.get("season"))
    number = _as_int(raw.get("episode"))
    if season is None or number is None:
        raise HTTPException(502, "Invalid Medusa episode")
    return {
        "id": _episode_id(sid, season, number, raw),
        "seriesId": sid,
        "seasonNumber": season,
        "episodeNumber": number,
        "title": raw.get("name") or raw.get("title") or "",
        "airDate": raw.get("airdate") or raw.get("airDate"),
        "monitored": str(raw.get("status", "")).lower() not in ("ignored", "skipped"),
        "hasFile": bool((raw.get("file") or {}).get("location")),
    }


async def _resolve_series(key: str, show: Any) -> tuple[int, dict] | None:
    if not isinstance(show, dict) or not show:
        return None
    slug = slug_of(show)
    sid = series_id(slug)
    remember_shows(key, [show])
    detailed = await MedusaClient(key).get_series_by_id(sid)
    if not isinstance(detailed, dict) or slug_of(detailed) != slug:
        raise HTTPException(502, "Medusa returned a different series")
    year = detailed.get("year")
    if isinstance(year, dict):
        year = year.get("start")
    series = {
        "id": sid,
        "title": detailed.get("name")
        or detailed.get("title")
        or show.get("name")
        or show.get("title"),
        "year": _as_int(year) or 0,
        "status": str(detailed.get("status") or "continuing").lower(),
        "genres": detailed.get("genres") or [],
        "path": detailed.get("location") or detailed.get("path"),
        "alternateTitles": [],
        "images": build_sonarr_images(sid),
        "seasons": [],
        "tags": [],
    }
    return sid, series


async def _resolve_episodes(
    key: str, sid: int, seasons: list[int], numbers: list[int]
) -> list[dict]:
    if not numbers:
        return []
    season = seasons[0] if seasons else 0
    raw_episodes = await MedusaClient(key).get_episodes(sid)
    resolved = []
    for number in numbers:
        match = next(
            (
                ep
                for ep in raw_episodes
                if _as_int(ep.get("season")) == season and _as_int(ep.get("episode")) == number
            ),
            None,
        )
        if match is None:
            raise HTTPException(404, f"Episode S{season:02d}E{number:02d} not found")
        resolved.append(_episode_resource(sid, match))
    return resolved


async def _parse_release(
    key: str, release: str
) -> tuple[dict, dict | None, tuple[int, dict] | None]:
    data = _unwrap(await api(key, "GET", "guessit", params={"release": release}))
    parse = data.get("parse") if isinstance(data.get("parse"), dict) else {}
    if not parse and isinstance(data.get("vanillaGuessit"), dict):
        parse = data["vanillaGuessit"]
    if not parse and isinstance(data.get("vanilla_guessit"), dict):
        parse = data["vanilla_guessit"]
    fields = _guessit_fields(parse)
    resolved = await _resolve_series(key, data.get("show"))
    return fields, parse, resolved


@router.get("/parse", tags=["Parse"])
async def parse(title: str | None = None, path: str | None = None, key: str = auth):
    release = title or (_split(path)[1] if path else None) or path
    if not release or not str(release).strip():
        raise HTTPException(422, "Missing title or path")
    release = str(release)
    fields, _raw, resolved = await _parse_release(key, release)
    sid = resolved[0] if resolved else None
    episodes = []
    if sid is not None:
        episodes = await _resolve_episodes(key, sid, fields["seasons"], fields["episodes"])
    series_title = (resolved[1].get("title") if resolved else None) or fields["title"]
    all_titles = [t for t in (series_title, fields["title"]) if t]
    info = {
        "releaseTitle": release,
        "seriesTitle": series_title,
        "seriesTitleInfo": {
            "title": series_title,
            "titleWithoutYear": series_title,
            "year": fields["year"] or (resolved[1].get("year") if resolved else 0),
            "allTitles": list(dict.fromkeys(all_titles)),
        },
        "quality": _quality_model(fields["quality"]),
        "seasonNumbers": fields["seasons"] or None,
        "seasonNumber": fields["seasons"][0] if fields["seasons"] else 0,
        "episodeNumbers": fields["episodes"] or None,
        "absoluteEpisodeNumbers": None,
        "specialAbsoluteEpisodeNumbers": None,
        "airDate": fields["air_date"],
        "languages": [],
        "fullSeason": bool(fields["seasons"]) and not fields["episodes"],
        "isPartialSeason": False,
        "isMultiSeason": len(fields["seasons"]) > 1,
        "isSeasonExtra": False,
        "isSplitEpisode": False,
        "isMiniSeries": False,
        "special": False,
        "releaseGroup": fields["release_group"],
        "releaseHash": None,
        "seasonPart": 0,
        "releaseTokens": None,
        "dailyPart": None,
        "isDaily": fields["air_date"] is not None,
        "isAbsoluteNumbering": False,
        "isPossibleSpecialEpisode": False,
        "isPossibleSceneSeasonSpecial": False,
        "releaseType": "episode" if fields["episodes"] else "unknown",
    }
    return {
        "id": stable("parse:" + release),
        "title": release,
        "parsedEpisodeInfo": info,
        "series": resolved[1] if resolved else None,
        "episodes": episodes,
        "languages": [],
        "customFormats": [],
        "customFormatScore": 0,
    }


# ------------------------------------------------------------ manual import


@router.get("/manualimport")
async def manual_import(
    folder: str | None = None,
    downloadId: str | None = None,
    seriesId: PositiveInt | None = None,
    seasonNumber: int | None = None,
    filterExistingFiles: bool = True,
    key: str = auth,
):
    if seasonNumber is not None and seasonNumber < 0:
        raise HTTPException(422, "seasonNumber must be >= 0")
    folder = _require_path(folder)
    parent, _, sep = _split(folder)
    entries = await _browser(key, folder)
    candidates = _media_paths(entries, folder, sep)
    client = MedusaClient(key)
    forced_series = None
    if seriesId is not None:
        forced_series = await _resolve_series(key, await client.get_series_by_id(seriesId))
        if forced_series is None or forced_series[0] != seriesId:
            raise HTTPException(404, "Series not found")

    results = []
    raw_cache: dict[int, list[dict]] = {}

    async def episodes_for(sid: int, seasons: list[int], numbers: list[int]) -> list[dict]:
        if sid not in raw_cache:
            raw_cache[sid] = await client.get_episodes(sid)
        season = seasons[0] if seasons else 0
        out = []
        for number in numbers:
            match = next(
                (
                    ep
                    for ep in raw_cache[sid]
                    if _as_int(ep.get("season")) == season and _as_int(ep.get("episode")) == number
                ),
                None,
            )
            if match is None:
                raise HTTPException(404, "Episode not found")
            out.append(_episode_resource(sid, match))
        return out

    for full, entry in candidates:
        dir_name, base, _ = _split(full)
        rejections: list[dict] = []
        series = forced_series
        episodes: list[dict] = []
        season_value = seasonNumber
        try:
            fields, _raw, parsed_series = await _parse_release(key, base)
            if series is None:
                series = parsed_series
            if series is None:
                rejections.append({"reason": "Series could not be resolved from the file name"})
            else:
                seasons = fields["seasons"]
                if season_value is not None:
                    seasons = [season_value]
                if not fields["episodes"]:
                    rejections.append(
                        {"reason": "No episode number could be resolved from the file name"}
                    )
                else:
                    episodes = await episodes_for(series[0], seasons, fields["episodes"])
                    season_value = episodes[0]["seasonNumber"]
        except HTTPException as exc:
            rejections.append({"reason": exc.detail})
            series = series or forced_series
        if seasonNumber is not None and episodes and episodes[0]["seasonNumber"] != seasonNumber:
            rejections.append({"reason": "Parsed season does not match the requested season"})
            episodes = []
        size = _as_int(entry.get("size")) if isinstance(entry, dict) else None
        results.append(
            {
                "id": stable("manual:" + full),
                "path": full,
                "relativePath": base,
                "folderName": _split(dir_name)[1] if dir_name else None,
                "name": posixpath.splitext(ntpath.splitext(base)[0])[0],
                "size": size or 0,
                "series": series[1] if series else None,
                "seasonNumber": season_value,
                "episodes": episodes,
                "episodeFileId": None,
                "releaseGroup": None,
                "quality": _quality_model(None),
                "languages": [],
                "qualityWeight": 0,
                "downloadId": downloadId,
                "customFormats": [],
                "customFormatScore": 0,
                "indexerFlags": 0,
                "releaseType": "episode",
                "rejections": rejections or None,
            }
        )
    return results


class EpisodeRef(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: PositiveInt | None = None
    seasonNumber: int | None = Field(default=None, ge=0)
    episodeNumber: int | None = Field(default=None, ge=0)


class ManualImportItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: int | None = None
    path: str | None = None
    size: int | None = None
    seriesId: PositiveInt
    seasonNumber: int | None = Field(default=None, ge=0)
    episodes: list[Any] | None = None
    episodeIds: list[PositiveInt] | None = None
    quality: Any = None
    languages: Any = None
    releaseGroup: str | None = None
    downloadId: str | None = None
    customFormats: Any = None
    customFormatScore: int | None = None
    indexerFlags: int | None = None
    releaseType: Any = None
    rejections: list[Any] | None = None


def _selected_refs(item: ManualImportItem) -> tuple[list[int], list[tuple[int, int]]]:
    """Normalise episodeIds / episode objects to (ids, (season, number) pairs)."""
    ids: list[int] = []
    numbers: list[tuple[int, int]] = []
    for ref in item.episodes or []:
        if isinstance(ref, bool) or not isinstance(ref, (int, dict)):
            raise ValueError("Unsupported episode reference")
        if isinstance(ref, int):
            if ref <= 0:
                raise ValueError("Unsupported episode reference")
            ids.append(ref)
            continue
        try:
            parsed = EpisodeRef(**ref)
        except Exception:
            raise ValueError("Unsupported episode reference")
        if parsed.id is not None:
            ids.append(parsed.id)
        if parsed.episodeNumber is not None:
            ref_season = (
                parsed.seasonNumber if parsed.seasonNumber is not None else item.seasonNumber
            )
            if ref_season is None:
                raise ValueError("Episode seasonNumber is required")
            numbers.append((ref_season, parsed.episodeNumber))
    ids = list(dict.fromkeys([*ids, *(item.episodeIds or [])]))
    return ids, list(dict.fromkeys(numbers))


def _input_rejections(item: ManualImportItem) -> list[dict]:
    out: list[dict] = []
    for rejection in item.rejections or []:
        if isinstance(rejection, dict):
            reason = rejection.get("reason") or rejection.get("detail") or str(rejection)
            out.append({"reason": str(reason)})
        else:
            out.append({"reason": str(rejection)})
    return out


def _item_quality_name(raw: Any) -> Any:
    if isinstance(raw, dict):
        quality = raw.get("quality")
        if isinstance(quality, dict):
            return quality.get("name")
        return quality
    return raw


@router.post("/manualimport")
async def manual_import_post(body: list[ManualImportItem], key: str = auth):
    """Review only: validate each item and return candidates for review.

    ``POST /manualimport`` in Sonarr only re-evaluates metadata; it never
    imports or queues files. This handler therefore performs no import,
    queueing or postprocessing and returns no success/queued status: each
    candidate carries its validated series, the actual episodes resolved
    from Medusa, and any rejections.
    """
    if not body:
        raise HTTPException(422, "Select at least one file to import")
    client = MedusaClient(key)
    raw_cache: dict[int, list[dict]] = {}
    seen_paths: set[str] = set()
    results: list[dict] = []
    for item in body:
        rejections = _input_rejections(item)
        path = item.path.strip() if isinstance(item.path, str) else ""
        parent, base, _ = _split(path) if path else ("", "", "/")
        structural = False
        if not path or not parent or not base or path.endswith(("/", "\\")):
            rejections.append({"reason": f"Not a single file path: {path}"})
            structural = True
        elif not _is_media_name(base):
            rejections.append({"reason": f"Unsupported file type: {base}"})
            structural = True
        if path and path in seen_paths:
            rejections.append({"reason": f"Duplicate file selected: {path}"})
            structural = True
        if path:
            seen_paths.add(path)
        release_type = str(item.releaseType).lower() if item.releaseType is not None else ""
        if release_type in ("season", "series", "fullseason", "full_season"):
            rejections.append({"reason": "Only single-episode files can be imported here"})
            structural = True
        elif release_type and release_type not in ("episode", "unknown", "0", "1"):
            rejections.append({"reason": f"Unsupported releaseType: {item.releaseType}"})
            structural = True

        series: tuple[int, dict] | None = None
        episodes: list[dict] = []
        if not structural:
            try:
                resolved = await _resolve_series(key, await client.get_series_by_id(item.seriesId))
            except HTTPException as exc:
                rejections.append({"reason": exc.detail})
            else:
                if resolved is None or resolved[0] != item.seriesId:
                    rejections.append({"reason": "Series not found"})
                else:
                    series = resolved
            if series is not None:
                try:
                    ids, numbers = _selected_refs(item)
                except ValueError as exc:
                    rejections.append({"reason": str(exc)})
                else:
                    if ids:
                        if item.seriesId not in raw_cache:
                            try:
                                raw_cache[item.seriesId] = await client.get_episodes(item.seriesId)
                            except HTTPException as exc:
                                rejections.append({"reason": exc.detail})
                                raw_cache[item.seriesId] = []
                        seen_ep_ids: set[int] = set()
                        for episode_id in ids:
                            match = next(
                                (
                                    ep
                                    for ep in raw_cache[item.seriesId]
                                    if _episode_id(
                                        item.seriesId,
                                        _as_int(ep.get("season")) or 0,
                                        _as_int(ep.get("episode")) or 0,
                                        ep,
                                    )
                                    == episode_id
                                ),
                                None,
                            )
                            if match is None:
                                rejections.append(
                                    {
                                        "reason": f"Selected episode id {episode_id} not found for this series"
                                    }
                                )
                                continue
                            try:
                                episode = _episode_resource(item.seriesId, match)
                            except HTTPException as exc:
                                rejections.append({"reason": exc.detail})
                                continue
                            if (
                                item.seasonNumber is not None
                                and episode["seasonNumber"] != item.seasonNumber
                            ):
                                rejections.append(
                                    {
                                        "reason": "Selected episode season does not match seasonNumber"
                                    }
                                )
                                continue
                            if episode["id"] not in seen_ep_ids:
                                seen_ep_ids.add(episode["id"])
                                episodes.append(episode)
                    elif numbers:
                        grouped: dict[int, list[int]] = {}
                        for ref_season, ref_number in numbers:
                            grouped.setdefault(ref_season, []).append(ref_number)
                        seen_ep_ids = set()
                        for ref_season, ref_numbers in grouped.items():
                            if item.seasonNumber is not None and ref_season != item.seasonNumber:
                                rejections.append(
                                    {
                                        "reason": "Selected episode season does not match seasonNumber"
                                    }
                                )
                                continue
                            try:
                                resolved_episodes = await _resolve_episodes(
                                    key, item.seriesId, [ref_season], ref_numbers
                                )
                            except HTTPException as exc:
                                rejections.append({"reason": exc.detail})
                                continue
                            for episode in resolved_episodes:
                                if episode["id"] not in seen_ep_ids:
                                    seen_ep_ids.add(episode["id"])
                                    episodes.append(episode)
                    else:
                        rejections.append({"reason": "Select at least one episode per file"})

        dir_name = parent
        results.append(
            {
                "id": stable("manual:" + path),
                "path": path,
                "relativePath": base,
                "folderName": _split(dir_name)[1] if dir_name else None,
                "name": posixpath.splitext(ntpath.splitext(base)[0])[0] if base else None,
                "size": item.size or 0,
                "series": series[1] if series else None,
                "seasonNumber": episodes[0]["seasonNumber"] if episodes else item.seasonNumber,
                "episodes": episodes,
                "episodeFileId": None,
                "releaseGroup": item.releaseGroup,
                "quality": _quality_model(_item_quality_name(item.quality)),
                "languages": item.languages or [],
                "qualityWeight": 0,
                "downloadId": item.downloadId,
                "customFormats": item.customFormats or [],
                "customFormatScore": item.customFormatScore or 0,
                "indexerFlags": item.indexerFlags or 0,
                "releaseType": item.releaseType
                if isinstance(item.releaseType, str) and release_type in ("episode", "unknown")
                else "episode",
                "rejections": rejections or None,
            }
        )
    return results
