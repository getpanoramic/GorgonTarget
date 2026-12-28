"""Medusa transport and opaque identifiers shared by the v3 routes."""

import hashlib
import json
import re
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

import httpx
from fastapi import HTTPException

from .settings import settings
from .utils import async_client, medusa_headers


def stable(value):
    return int.from_bytes(hashlib.sha256(str(value).encode()).digest()[:4], "big") % 2147483646 + 1


def scope(key):
    return hashlib.sha256((settings.medusa_url + "\0" + key).encode()).hexdigest()


@contextmanager
def database():
    path = Path(settings.state_db).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS records(scope TEXT, kind TEXT, id INTEGER, data TEXT, PRIMARY KEY(scope,kind,id))"
        )
        yield db


def records(key, kind, ident=None):
    with database() as db:
        rows = db.execute(
            "SELECT data FROM records WHERE scope=? AND kind=? AND (? IS NULL OR id=?) ORDER BY id",
            (scope(key), kind, ident, ident),
        )
        return [json.loads(r[0]) for r in rows]


def save(key, kind, row, create=False):
    with database() as db:
        if create:
            db.execute("BEGIN IMMEDIATE")
            row["id"] = db.execute(
                "SELECT coalesce(max(id),0)+1 FROM records WHERE scope=? AND kind=?",
                (scope(key), kind),
            ).fetchone()[0]
        db.execute(
            "INSERT OR REPLACE INTO records VALUES (?,?,?,?)",
            (scope(key), kind, row["id"], json.dumps(row)),
        )
    return row


def transition(key, ident, expected, **changes):
    """Claim a command before dispatch. No network I/O inside this transaction."""
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        args = (scope(key), "command", ident)
        current = db.execute(
            "SELECT data FROM records WHERE scope=? AND kind=? AND id=?", args
        ).fetchone()
        if not current:
            return None
        row = json.loads(current[0])
        if row["status"] != expected:
            return None
        row.update(changes)
        db.execute(
            "UPDATE records SET data=? WHERE scope=? AND kind=? AND id=?", (json.dumps(row), *args)
        )
        return row


def forget(key, kind, ident):
    with database() as db:
        db.execute(
            "DELETE FROM records WHERE scope=? AND kind=? AND id=?", (scope(key), kind, ident)
        )


def one(rows, ident):
    for row in rows:
        if row["id"] == ident:
            return row
    raise HTTPException(404, "Resource not found")


async def request(key, method, path, **kwargs):
    try:
        res = await async_client.request(method, path, headers=medusa_headers(key), **kwargs)
    except httpx.TimeoutException:
        raise HTTPException(504, "Medusa timed out")
    except httpx.HTTPError:
        raise HTTPException(502, "Medusa unavailable")
    if not 200 <= res.status_code < 300:
        raise HTTPException(
            res.status_code if 400 <= res.status_code < 600 else 502, "Medusa rejected the request"
        )
    return res


def decode(res):
    try:
        return res.json() if res.content else None
    except ValueError:
        raise HTTPException(502, "Expected a JSON response from Medusa")


async def api(key, method, path, **kwargs):
    return decode(await request(key, method, "/api/v2/" + path, **kwargs))


async def pages(key, path, **params):
    result = []
    page = 1
    while True:
        res = await request(
            key, "GET", "/api/v2/" + path, params=dict(params, page=page, limit=500)
        )
        rows = decode(res)
        if not isinstance(rows, list):
            raise HTTPException(502, "Invalid Medusa collection")
        result.extend(rows)
        if not rows or page >= int(res.headers.get("X-Pagination-Total") or 1):
            return result
        page += 1


def slug_of(show):
    ids = show.get("id", {})
    if not isinstance(ids, dict):
        ids = {"tvdb": ids}
    index = show.get("indexer") or next(
        (i for i in ("tvdb", "tmdb", "tvmaze") if ids.get(i)), "tvdb"
    )
    slug = ids.get("slug") or f"{index}{ids.get(index, '')}"
    if not re.fullmatch(r"[a-zA-Z]+[0-9]+", slug):
        raise HTTPException(502, "Invalid Medusa series identifier")
    return slug


def series_id(slug):
    return int(slug[4:]) if re.fullmatch(r"tvdb\d+", slug) else stable("series:" + slug)


def remember_shows(key, shows):
    ids = {}
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        for show in shows:
            slug = slug_of(show)
            i = series_id(slug)
            previous = db.execute(
                "SELECT data FROM records WHERE scope=? AND kind=? AND id=?",
                (scope(key), "slug", i),
            ).fetchone()
            if (previous and json.loads(previous[0]) != slug) or (i in ids and ids[i] != slug):
                raise HTTPException(409, "Ambiguous series ID")
            ids[i] = slug
            db.execute(
                "INSERT OR REPLACE INTO records VALUES (?,?,?,?)",
                (scope(key), "slug", i, json.dumps(slug)),
            )


def slug_for(key, i):
    if i <= 0:
        raise HTTPException(404, "Invalid series ID")
    return next(iter(records(key, "slug", i)), f"tvdb{i}")


async def config(key):
    value = await api(key, "GET", "config")
    if not isinstance(value, dict):
        raise HTTPException(502, "Invalid configuration")
    return value
