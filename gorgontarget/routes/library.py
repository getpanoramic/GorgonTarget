"""Translate Medusa configuration into Sonarr root folders and quality profiles."""

import asyncio
import ntpath
import posixpath

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel

from ..backend import api, config, forget, one, records, save, stable
from ..utils import get_medusa_key, parse_medusa_size

router = APIRouter(prefix="/api/v3")
auth = Depends(get_medusa_key)
lock = asyncio.Lock()


def roots(cfg):
    raw = cfg.get("main", {}).get("rootDirs") or []
    if not isinstance(raw, list):
        raise HTTPException(502, "Invalid rootDirs")
    return raw[1:] if raw and str(raw[0]).isdigit() else raw


def folders(cfg):
    spaces = cfg.get("system", {}).get("diskSpace", {}).get("rootDir", [])
    info = {s.get("location"): s for s in spaces}
    return [
        dict(
            id=stable(path),
            path=path,
            freeSpace=parse_medusa_size(info[path]["freeSpace"])
            if path in info and info[path].get("freeSpace")
            else None,
            accessible=path in info and info[path].get("freeSpace") is not False,
            unmappedFolders=[],
        )
        for path in roots(cfg)
    ]


class Folder(BaseModel):
    path: str


@router.get("/rootfolder")
async def root_folders(key: str = auth):
    return folders(await config(key))


@router.get("/rootfolder/{id}")
async def root_folder(id: int, key: str = auth):
    return one(await root_folders(key), id)


async def edit_roots(key, path=None, remove=None):
    async with lock:
        cfg = await config(key)
        paths = roots(cfg).copy()
        raw = cfg["main"].get("rootDirs") or [0]
        default = int(raw[0]) if str(raw[0]).isdigit() else 0
        if remove is not None:
            pos = paths.index(one(folders(cfg), remove)["path"])
            paths.pop(pos)
            default = 0 if default == pos else default - int(pos < default)
        else:
            if (
                not (posixpath.isabs(path) or (ntpath.splitdrive(path)[0] and ntpath.isabs(path)))
                or ".." in path.replace(chr(92), "/").split("/")
                or "|" in path
            ):
                raise HTTPException(422, "Expected an absolute root path")
            if any(ntpath.normpath(path) == ntpath.normpath(p) for p in paths):
                raise HTTPException(409, "Folder already configured")
            paths.append(path)
        root_dirs = [str(default), *paths] if paths else []
        await api(key, "PATCH", "config/main", json={"rootDirs": root_dirs})
        updated = await config(key)
        if roots(updated) != paths or (
            paths and str(updated["main"]["rootDirs"][0]) != str(default)
        ):
            raise HTTPException(502, "Medusa did not persist root folders")
        return folders(updated)


@router.post("/rootfolder", status_code=201)
async def add_folder(body: Folder, key: str = auth):
    return one(await edit_roots(key, path=body.path), stable(body.path))


@router.delete("/rootfolder/{id}", status_code=204)
async def remove_folder(id: int, key: str = auth):
    await edit_roots(key, remove=id)
    return Response(status_code=204)


def values(cfg):
    return [
        q
        for q in cfg.get("consts", {}).get("qualities", {}).get("values", [])
        if 0 < int(q["value"]) < 65536
    ]


def profile(cfg, mask):
    items = []
    for q in values(cfg):
        value = int(q["value"])
        items.append(
            {
                "id": value,
                "quality": {"id": value, "name": q["name"]},
                "allowed": bool(mask & value),
                "preferred": bool((mask >> 16) & value),
            }
        )
    return {
        "id": 1,
        "name": "Medusa",
        "items": items,
        "upgradeAllowed": bool(mask >> 16),
        "cutoff": next((i["id"] for i in items if i["preferred"]), 0),
    }


def profiles(key, cfg, shows=()):
    """Expose the actual per-series quality combinations as immutable templates."""
    mask = int(cfg.get("main", {}).get("showDefaults", {}).get("quality") or 0)
    available = [profile(cfg, mask), *records(key, "profile"), *records(key, "discovered")]
    if not shows:
        return available
    signatures = {
        tuple(
            tuple(sorted(i["quality"]["id"] for i in p["items"] if i.get(flag)))
            for flag in ("allowed", "preferred")
        )
        for p in available
    }
    valid = {int(q["value"]) for q in values(cfg)}
    for show in shows:
        quality = show.get("config", {}).get("qualities")
        if not quality:
            continue
        signature = tuple(tuple(sorted(quality.get(k) or [])) for k in ("allowed", "preferred"))
        if signature in signatures or any(q not in valid for group in signature for q in group):
            continue
        mask = 0
        for index, group in enumerate(signature):
            for value in group:
                mask |= value << (16 * index)
        ident = 1000000000 + stable(f"quality:{mask}") % 1000000000
        if any(p["id"] == ident for p in available):
            raise HTTPException(409, "Ambiguous quality profile")
        row = profile(cfg, mask)
        name = f"Medusa {mask:08X}" if mask else "Medusa (no qualities selected)"
        row.update(id=ident, name=name, readOnly=True)
        available.append(save(key, "discovered", row))
        signatures.add(signature)
    return available


def quality(key, cfg, ident):
    p = one(profiles(key, cfg), ident)
    allowed = [i["quality"]["id"] for i in p["items"] if i["allowed"]]
    preferred = [i["quality"]["id"] for i in p["items"] if i.get("preferred")]
    if not allowed:
        raise HTTPException(422, "No allowed Medusa qualities in profile")
    return {"allowed": allowed, "preferred": preferred}


class Item(BaseModel):
    quality: dict
    allowed: bool
    preferred: bool = False


class Profile(BaseModel):
    name: str
    items: list[Item]
    cutoff: int = 0
    upgradeAllowed: bool = False


@router.get("/qualityprofile")
async def list_profiles(key: str = auth):
    return profiles(key, await config(key))


@router.get("/qualityprofile/schema")
async def profile_schema(key: str = auth):
    return dict(profile(await config(key), 0), id=0, name="")


@router.get("/qualityprofile/{id}")
async def get_profile(id: int, key: str = auth):
    return one(await list_profiles(key), id)


async def write_profile(key, body, ident=None):
    async with lock:
        cfg = await config(key)
        old = profiles(key, cfg)
        if ident is not None:
            one(old, ident)
            if ident == 1 or ident >= 1000000000:
                raise HTTPException(409, "Medusa source profile is read-only")
        if not body.name.strip() or any(
            p["id"] != ident and p["name"].casefold() == body.name.casefold() for p in old
        ):
            raise HTTPException(409, "Invalid or duplicate name")
        valid = {int(q["value"]) for q in values(cfg)}
        ids = [i.quality.get("id") for i in body.items]
        if (
            any(type(i) is not int for i in ids)
            or len(set(ids)) != len(ids)
            or not set(ids) <= valid
            or not any(i.allowed for i in body.items)
        ):
            raise HTTPException(422, "Select valid, distinct Medusa qualities")
        if body.upgradeAllowed and body.cutoff not in ids:
            raise HTTPException(422, "Invalid cutoff")
        mask = 0
        for item, i in zip(body.items, ids):
            if item.allowed:
                mask |= i
            if body.upgradeAllowed and (item.preferred or i == body.cutoff):
                mask |= i << 16
        p = profile(cfg, mask)
        p.update(
            id=ident or max(i["id"] for i in old if i["id"] < 1000000000) + 1,
            name=body.name,
            cutoff=body.cutoff,
        )
        return save(key, "profile", p)


@router.post("/qualityprofile", status_code=201)
async def create_profile(body: Profile, key: str = auth):
    return await write_profile(key, body)


@router.put("/qualityprofile/{id}")
async def update_profile(id: int, body: Profile, key: str = auth):
    return await write_profile(key, body, id)


@router.delete("/qualityprofile/{id}", status_code=204)
async def delete_profile(id: int, key: str = auth):
    async with lock:
        one(await list_profiles(key), id)
        if id == 1 or id >= 1000000000:
            raise HTTPException(409, "Medusa source profile is read-only")
        forget(key, "profile", id)
    return Response(status_code=204)
