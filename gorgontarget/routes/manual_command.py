import posixpath

from fastapi import HTTPException
from pydantic import ValidationError

from ..backend import config
from .imports import (
    ManualImportItem,
    _parse_release,
    filesystem_type,
    manual_import_post,
)


def normalize_file(entry):
    if not isinstance(entry, dict):
        raise HTTPException(422, "Entry must be a dict")
    entry = dict(entry)
    if entry.pop("episodeFileId", 0):
        raise HTTPException(501, "Existing file reassignment unsupported")
    if entry.get("releaseType") == "singleEpisode":
        entry["releaseType"] = "episode"
    return entry


async def manual_actions(key, files, mode):
    if not isinstance(files, list) or not files or len(files) > 50:
        raise HTTPException(status_code=422, detail="invalid files")

    try:
        items = [
            ManualImportItem.model_validate(normalize_file(entry)) for entry in files
        ]
    except ValidationError:
        raise HTTPException(status_code=422, detail="invalid item") from None

    if not isinstance(mode, str):
        raise HTTPException(status_code=422, detail="invalid mode")
    mode = mode.lower()
    if mode not in ("auto", "copy", "move"):
        raise HTTPException(status_code=422, detail="invalid mode")

    root = ((await config(key)).get("postprocessing") or {}).get("showDownloadDir")
    if not isinstance(root, str) or not root.startswith("/"):
        raise HTTPException(status_code=422, detail="invalid root")
    root = posixpath.normpath(root)
    if root == "/":
        raise HTTPException(status_code=422, detail="invalid root")

    seen = set()
    for item in items:
        path = item.path
        if not isinstance(path, str) or not path.startswith("/"):
            raise HTTPException(status_code=422, detail="invalid path")
        if "\\" in path or "\x00" in path:
            raise HTTPException(status_code=422, detail="invalid path")
        if posixpath.normpath(path) != path or ".." in path.split("/"):
            raise HTTPException(status_code=422, detail="invalid path")
        if path == root or not path.startswith(root + "/"):
            raise HTTPException(status_code=422, detail="invalid path")
        if path in seen:
            raise HTTPException(status_code=422, detail="duplicate path")
        seen.add(path)

    results = await manual_import_post(items, key)
    if not isinstance(results, list) or len(results) != len(items):
        raise HTTPException(status_code=422, detail="import failed")

    for result in results:
        if not isinstance(result, dict) or result.get("rejections"):
            raise HTTPException(status_code=422, detail="import rejected")
        episodes = result.get("episodes")
        if not isinstance(episodes, list) or len(episodes) != 1:
            raise HTTPException(status_code=422, detail="episode count")
        if not isinstance(episodes[0], dict):
            raise HTTPException(status_code=422, detail="episode count")

    for item, result in zip(items, results):
        if await filesystem_type(path=item.path, key=key) != "File":
            raise HTTPException(status_code=422, detail="not a file")
        episode = result["episodes"][0]
        fields, _, resolved = await _parse_release(key, posixpath.basename(item.path))
        if not resolved or resolved[0] != item.seriesId:
            raise HTTPException(status_code=422, detail="release mismatch")
        if not isinstance(fields, dict):
            raise HTTPException(status_code=422, detail="release mismatch")
        if fields.get("seasons") != [episode.get("seasonNumber")]:
            raise HTTPException(status_code=422, detail="episode mismatch")
        if fields.get("episodes") != [episode.get("episodeNumber")]:
            raise HTTPException(status_code=422, detail="episode mismatch")

    prepared = []
    for item in items:
        payload = {
            "proc_dir": item.path,
            "force": False,
            "delete_on": False,
            "is_priority": False,
        }
        if mode in ("copy", "move"):
            payload["process_method"] = mode
        prepared.append(("POST", "postprocess", payload))
    return prepared
