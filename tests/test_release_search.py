import asyncio
import time

import httpx
import pytest

from gorgontarget import backend
from gorgontarget.main import app
from gorgontarget.routes import episodes
from gorgontarget.settings import settings



@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "state_db", str(tmp_path / "state.sqlite3"))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
        yield c


def _row(pid, ident, **extra):
    return {
        "showSlug": "tvdb42",
        "season": 1,
        "episodes": [1],
        "identifier": ident,
        "release": f"Show.S01E01.{ident}",
        "size": 100,
        **extra,
    }


def _install(monkeypatch, handler):
    c = httpx.AsyncClient(
        base_url="http://medusa", transport=httpx.MockTransport(handler)
    )
    monkeypatch.setattr(backend, "async_client", c)
    return c


def _fast_sleep(monkeypatch):
    async def noop(_delay):
        return None

    monkeypatch.setattr(asyncio, "sleep", noop)


@pytest.mark.asyncio
async def test_delayed_provider_results(monkeypatch, client):
    calls = {"a": 0, "b": 0}

    def handler(request):
        path = request.url.path
        if path == "/api/v2/search/manual":
            return httpx.Response(202, json="started")
        if path == "/api/v2/providers":
            return httpx.Response(200, json=[{"id": "a", "name": "A"}, {"id": "b", "name": "B"}])
        if path == "/api/v2/providers/a/results":
            calls["a"] += 1
            return httpx.Response(200, json=[_row("a", "r1")])
        if path == "/api/v2/providers/b/results":
            calls["b"] += 1
            if calls["b"] < 3:
                return httpx.Response(404, json="missing")
            return httpx.Response(200, json=[_row("b", "r2")])
        raise AssertionError(path)

    _install(monkeypatch, handler)
    _fast_sleep(monkeypatch)
    res = await client.get(
        "/api/v3/release?seriesId=42&seasonNumber=1", headers={"X-Api-Key": "k"}
    )
    assert res.status_code == 200
    assert {r["guid"] for r in res.json()} == {"a:r1", "b:r2"}
    assert calls["b"] >= 3


@pytest.mark.asyncio
async def test_pagination_and_stable_dedup(monkeypatch, client):
    def handler(request):
        path = request.url.path
        if path == "/api/v2/search/manual":
            return httpx.Response(202, json="started")
        if path == "/api/v2/providers":
            return httpx.Response(200, json=[{"id": "a", "name": "A"}])
        if path == "/api/v2/providers/a/results":
            page = int(request.url.params.get("page", "1"))
            if page == 1:
                return httpx.Response(
                    200,
                    json=[_row("a", "r1"), _row("a", "r2")],
                    headers={"X-Pagination-Total": "2", "X-Pagination-Count": "4"},
                )
            if page == 2:
                return httpx.Response(
                    200,
                    json=[_row("a", "r3"), _row("a", "r4")],
                    headers={"X-Pagination-Total": "2", "X-Pagination-Count": "4"},
                )
            return httpx.Response(404, json="missing")
        raise AssertionError(path)

    _install(monkeypatch, handler)
    _fast_sleep(monkeypatch)
    res = await client.get(
        "/api/v3/release?seriesId=42&seasonNumber=1", headers={"X-Api-Key": "k"}
    )
    assert res.status_code == 200
    rows = res.json()
    assert {r["guid"] for r in rows} == {"a:r1", "a:r2", "a:r3", "a:r4"}
    assert len({r["id"] for r in rows}) == 4
    assert len(episodes.records("k", "release")) == 4


@pytest.mark.asyncio
async def test_transient_error_and_initial_row_preserved(monkeypatch, client):
    calls = {"a": 0}

    def handler(request):
        path = request.url.path
        if path == "/api/v2/search/manual":
            return httpx.Response(202, json="started")
        if path == "/api/v2/providers":
            return httpx.Response(200, json=[{"id": "a"}, {"id": "b"}])
        if path == "/api/v2/providers/a/results":
            calls["a"] += 1
            if calls["a"] == 1:
                return httpx.Response(500, json="oops")
            return httpx.Response(200, json=[_row("a", "r1", size=100 if calls["a"] == 2 else 999)])
        if path == "/api/v2/providers/b/results":
            return httpx.Response(200, json=[_row("b", "r2")])
        raise AssertionError(path)

    _install(monkeypatch, handler)
    _fast_sleep(monkeypatch)
    res = await client.get(
        "/api/v3/release?seriesId=42&seasonNumber=1", headers={"X-Api-Key": "k"}
    )
    assert res.status_code == 200
    rows = {r["guid"]: r for r in res.json()}
    assert len(rows) == 2
    assert rows["a:r1"]["size"] == 100


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403, 503])
async def test_auth_and_total_failure(monkeypatch, client, status):
    def handler(request):
        path = request.url.path
        if path == "/api/v2/search/manual":
            return httpx.Response(202, json="started")
        if path == "/api/v2/providers":
            return httpx.Response(200, json=[{"id": "a"}])
        if path == "/api/v2/providers/a/results":
            return httpx.Response(status, json="bad")
        raise AssertionError(path)

    _install(monkeypatch, handler)
    _fast_sleep(monkeypatch)
    res = await client.get(
        "/api/v3/release?seriesId=42&seasonNumber=1", headers={"X-Api-Key": "k"}
    )
    assert res.status_code == status


@pytest.mark.asyncio
async def test_bounded_time(monkeypatch, client):
    calls = {"count": 0}

    async def handler(request):
        path = request.url.path
        if path == "/api/v2/search/manual":
            return httpx.Response(202, json="started")
        if path == "/api/v2/providers":
            return httpx.Response(200, json=[{"id": "a"}])
        if path == "/api/v2/providers/a/results":
            calls["count"] += 1
            await asyncio.sleep(0.05)
            return httpx.Response(404, json="missing")
        raise AssertionError(path)

    _install(monkeypatch, handler)
    started = time.monotonic()
    res = await client.get(
        "/api/v3/release?seriesId=42&seasonNumber=1", headers={"X-Api-Key": "k"}
    )
    elapsed = time.monotonic() - started
    assert res.status_code == 200
    assert res.json() == []
    assert elapsed < 8.0
    assert calls["count"] <= len(episodes.POLL_TARGETS) * episodes.PROVIDER_MAX_PAGES
