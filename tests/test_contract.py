"""Offline contract checks against representative Medusa v2 responses."""

import asyncio
import json
from unittest.mock import patch

import httpx
import pytest

from gorgontarget import backend
from gorgontarget.routes import episodes, queue
from gorgontarget.settings import settings

_STATS = {}


@pytest.fixture
async def proxy(async_app_client, monkeypatch):
    cfg = {
        "main": {"rootDirs": ["0", "/tv"], "showDefaults": {"quality": 4}},
        "consts": {"qualities": {"values": [{"value": 4, "name": "HD"}]}},
        "system": {"diskSpace": {"rootDir": [{"location": "/tv", "freeSpace": "2 GB"}]}},
    }
    show = {
        "id": {"tvdb": 42, "slug": "tvdb42"},
        "title": "Test",
        "config": {
            "rootDir": "/tv",
            "location": "/tv/Test",
            "paused": False,
            "qualities": {"allowed": [4], "preferred": []},
        },
    }
    eps = {
        f"s01e0{i}": {
            "season": 1,
            "episode": i,
            "status": "Wanted" if i < 3 else "Downloaded",
            "title": str(i),
            "file": {} if i < 3 else {"location": "/tv/Test/shared.mkv", "size": 100},
        }
        for i in range(1, 5)
    }
    log = []

    def handler(r):
        path = r.url.path.removeprefix("/api/v2/")
        body = json.loads(r.content) if r.content else None
        log.append((r.method, path, body, dict(r.url.params)))
        if r.headers.get("x-api-key") not in {"fixture-secret", "other"}:
            return httpx.Response(401)
        if path == "config":
            return httpx.Response(200, json=cfg)
        if path == "config/main":
            cfg["main"].update(body)
            return httpx.Response(200, json=body)
        if path == "internal/searchIndexersForShowName":
            return httpx.Response(
                200,
                json={
                    "results": [
                        ["TheTVDB", 1, "url", 42, "Test", "2022-01-01", "network", "Test", True]
                    ]
                },
            )
        if path == "series":
            if r.method == "POST":
                return httpx.Response(201, json={"task": 123})
            return httpx.Response(
                200,
                json=[show] if r.url.params["page"] == "1" else [],
                headers={"X-Pagination-Total": "2"},
            )
        if path == "stats/show":
            override = _STATS.get("response")
            if isinstance(override, BaseException):
                raise override
            if override is not None:
                return override
            return httpx.Response(
                200,
                json={"stats": [{"indexerId": 1, "seriesId": 42, "epDownloaded": 3, "epTotal": 4}]},
            )
        if path == "series/tvdb42":
            if r.method == "DELETE":
                return httpx.Response(204)
            if r.method == "PATCH":
                show["config"].update(body["config"])
            return httpx.Response(200, json=show)
        if path == "series/tvdb42/episodes":
            if r.method == "PATCH":
                for slug, data in body.items():
                    if slug != "s01e02":
                        eps[slug]["status"] = "Wanted" if data["status"] == 3 else "Skipped"
                return httpx.Response(
                    207, json={s: {"status": 404 if s == "s01e02" else 200} for s in body}
                )
            return httpx.Response(200, json=list(eps.values()))
        if path.startswith("series/tvdb42/episodes/"):
            return httpx.Response(200, json=eps[path.split("/")[-1]])
        if path == "massupdate":
            return httpx.Response(201, json={"shows": {}, "totals": {"update": 1}})
        if path.startswith("search/"):
            return httpx.Response(202, json="started")
        if path == "providers":
            return httpx.Response(200, json=[{"id": "a", "name": "A"}])
        if path == "providers/a/results":
            return httpx.Response(
                200,
                json=[
                    dict(showSlug="tvdb42", season=1, episodes=[1], identifier="12", release="Test")
                ],
            )
        if path == "/home/pickManualSearch":
            return httpx.Response(200, json={"result": "success"})
        if path.startswith("history"):
            return httpx.Response(
                200,
                json=[
                    {
                        "showSlug": "tvdb42",
                        "rows": [dict(id=8, season=1, episode=1, actionDate=20250101000000)],
                    }
                ],
            )
        if path == "series/tvdb42/asset/poster":
            return httpx.Response(200, content=b"image")
        raise AssertionError(path)

    async with httpx.AsyncClient(
        base_url="http://medusa", transport=httpx.MockTransport(handler)
    ) as mock:
        monkeypatch.setattr(backend, "async_client", mock)
        from gorgontarget.routes import history, system

        monkeypatch.setattr(history, "async_client", mock)
        monkeypatch.setattr(system, "async_client", mock)
        c = async_app_client
        c.base_url = "http://proxy/api/v3/"
        c.headers["X-Api-Key"] = "fixture-secret"
        yield c, log


async def test_series_and_artwork(proxy, caplog):
    c, log = proxy
    first = await c.get("series")
    assert first.json()[0]["qualityProfileId"] == 1
    assert len(log) == 4
    assert sum(method == "GET" and path == "stats/show" for method, path, _, _ in log) == 1
    c.base_url = "http://second/api/v3/"
    second = await c.get("series")
    assert "http://second/" in second.text and "http://proxy/" not in second.text
    assert "fixture-secret" not in first.text + second.text + caplog.text
    assert (await c.get("series", headers={"X-Api-Key": "rejected"})).status_code == 401
    assert (await c.get("mediacover/42/poster-500.jpg")).content == b"image"
    assert not log[-1][3]
    assert (await c.get("series/lookup?term=Test")).json()[0]["tvdbId"] == 42
    assert log[-1][3]["query"] == "Test"
    assert (await c.get("series/42/folder")).json() == "/tv/Test"


async def test_create_and_import(proxy):
    c, log = proxy
    data = dict(tvdbId=42, title="Test", qualityProfileId=1, rootFolderPath="/tv")
    res = await c.post("series", json=data)
    assert res.status_code == 201 and res.json()["id"] == 42
    sent = log[1][2]
    assert sent["id"] == {"tvdb": 42} and sent["options"]["quality"]["allowed"] == [4]
    assert sent["options"]["rootDir"] == "/tv"
    r = await c.post("series/import", json=[dict(data, path="/tv/Test")])
    assert r.json()[0]["id"] == 42
    assert (await c.post("series", json=dict(data, rootFolderPath="/bad"))).status_code == 422
    with (
        patch(
            "gorgontarget.routes.series.MedusaClient.get_series_by_id",
            side_effect=backend.HTTPException(404, "Waiting"),
        ),
        patch("asyncio.sleep"),
    ):
        assert (await c.post("series", json=data)).status_code == 202


async def test_edit_remove(proxy):
    c, log = proxy
    r = await c.put("series/editor", json={"seriesIds": [42], "monitored": False})
    assert r.json()[0]["monitored"] is False
    assert (await c.put("series/42", json={"monitored": True})).json()["monitored"]
    assert (await c.delete("series/42")).status_code == 204
    assert log[-1][3]["remove-files"] == "false"
    r = await c.request("DELETE", "series/editor", json={"seriesIds": [42]})
    assert r.status_code == 200 and log[-1][3]["remove-files"] == "false"


async def test_roots_and_profiles(proxy):
    c, log = proxy
    assert (await c.get("diskspace")).json()[0]["freeSpace"] == 2 * 1024**3
    assert (await c.get("rootfolder")).json()[0]["freeSpace"] == 2 * 1024**3
    root = (await c.post("rootfolder", json={"path": "/more"})).json()
    path = f"rootfolder/{root['id']}"
    assert (await c.get(path)).json()["path"] == "/more"
    assert (await c.delete(path)).status_code == 204
    assert (await c.get(path)).status_code == 404
    schema = (await c.get("qualityprofile/schema")).json()
    schema["items"][0]["allowed"] = True
    schema["name"] = "Custom"
    profile = (await c.post("qualityprofile", json=schema)).json()
    path = f"qualityprofile/{profile['id']}"
    assert (await c.get(path)).json()["name"] == "Custom"
    assert (await c.get(path, headers={"X-Api-Key": "other"})).status_code == 404
    assert (await c.put(path, json=dict(schema, name="Changed"))).json()["name"] == "Changed"
    assert (await c.delete(path)).status_code == 204
    assert len((await c.get("qualityprofile")).json()) == 1


async def test_episodes(proxy):
    c, log = proxy
    rows = (await c.get("episode?seriesId=42")).json()
    ids = [e["id"] for e in rows]
    assert len(set(ids)) == 4
    before = len(log)
    assert (await c.get(f"episode/{ids[0]}")).json()["title"] == "1"
    assert len(log) == before + 1
    r = await c.put("episode/monitor", json={"episodeIds": ids[:2], "monitored": False})
    assert (
        r.status_code == 207 and not r.json()[0]["monitored"] and r.json()[1]["statusCode"] == 404
    )
    assert (await c.put(f"episode/{ids[0]}", json={"monitored": True})).json()["monitored"]
    assert (await c.put(f"episode/{ids[2]}", json={"monitored": False})).status_code == 409
    files = (await c.get("episodefile?seriesId=42")).json()
    assert len(files) == 1 and rows[2]["episodeFileId"] == rows[3]["episodeFileId"]
    assert (await c.get("episodefile/" + str(files[0]["id"]))).json()["size"] == 100


async def test_commands(proxy):
    c, log = proxy
    rows = (await c.get("episode?seriesId=42")).json()
    cmd = dict(name="EpisodeSearch", episodeIds=[rows[0]["id"]])
    r = await c.post("command", json=cmd)
    assert log[-1][2] == dict(showSlug="tvdb42", episodes=["s01e01"])
    assert r.json()["status"] == "started" and r.json()["responses"] == [202]
    result = await asyncio.gather(
        *(
            c.post("command", json=dict(name=name, seriesId=42))
            for name in ["RefreshSeries", "RescanSeries", "SeriesSearch"]
        )
    )
    assert len({r.json()["id"] for r in result}) == 3
    assert [l[2] for l in log if l[1] == "massupdate"] == [
        {"update": ["tvdb42"]},
        {"rescan": ["tvdb42"]},
    ]
    assert (await c.get("command/1")).json()["body"]["episodeIds"] == cmd["episodeIds"]
    assert (await c.get("command/999")).status_code == 404
    assert (await c.get("command/1", headers={"X-Api-Key": "other"})).status_code == 404
    assert (await c.delete("command/1")).status_code == 409
    assert len((await c.get("command")).json()) == 4


async def test_history_release(proxy):
    c, log = proxy
    assert (await c.get("history/series?seriesId=42")).json()[0]["seriesId"] == 42
    sid = episodes.episode_id(42, 1, 1)
    rows = (await c.get(f"release?episodeId={sid}")).json()
    assert (await c.post("release", json=rows[0])).status_code == 200
    assert log[-1][3] == {"provider": "a", "identifier": "12"}


@pytest.mark.parametrize(
    "verb,path",
    [
        ("delete", "episodefile/1"),
        ("delete", "episodefile/bulk"),
        ("post", "history/failed/1"),
        ("get", "queue"),
        ("get", "queue/status"),
        ("delete", "queue/1"),
    ],
)
async def test_unsupported_is_explicit(proxy, verb, path):
    c, log = proxy
    assert (await c.request(verb, path)).status_code == 501
    if verb == "get" and path in ("queue", "queue/status", "queue/details"):
        assert log == [("GET", "config", None, {})]
    else:
        assert not log


async def test_downloads(proxy, monkeypatch):
    c, _ = proxy
    monkeypatch.setattr(settings, "qbit_url", "http://downloads")
    monkeypatch.setattr(settings, "qbit_category", "tv")
    torrents = [
        dict(
            category="tv",
            hash=str(i) * 40,
            state="downloading",
            name=str(i),
            size=10,
            amount_left=5,
        )
        for i in range(1, 4)
    ]

    def handler(r):
        if r.method == "POST":
            assert b"deleteFiles=false" in r.content and b"2" * 40 in r.content
            torrents.pop(1)
            return httpx.Response(200)
        return httpx.Response(200, json=torrents)

    factory = httpx.AsyncClient
    monkeypatch.setattr(
        queue.httpx,
        "AsyncClient",
        lambda **kw: factory(**kw, transport=httpx.MockTransport(handler)),
    )
    q = (await c.get("queue?page=2&pageSize=1")).json()
    assert q["totalRecords"] == 3 and [i["title"] for i in q["records"]] == ["2"]
    assert (await c.get("queue/status")).json()["totalCount"] == 3
    assert (await c.delete("queue/" + str(q["records"][0]["id"]))).status_code == 204
    assert (await c.get("queue/status")).json()["totalCount"] == 2


async def test_contract_errors(proxy):
    c, log = proxy
    rejected = {"X-Api-Key": "rejected"}
    assert (await c.get("system/status", headers=rejected)).status_code == 401
    assert (await c.get("health", headers=rejected)).json()[0]["type"] == "error"
    assert (await c.get("history/series?seriesId=42", headers=rejected)).status_code == 401
    assert (await c.get("calendar?start=nonsense")).status_code == 422
    assert (await c.post("command", json={"name": "UnknownGorgonCommand"})).status_code == 501
    assert (await c.post("command", json={"name": "EpisodeSearch"})).status_code == 422
    assert (await c.post("release", json={"guid": "unseen"})).status_code == 404


async def test_multi_episode_file_and_season(proxy):
    c, log = proxy
    f = (await c.get("episodefile?seriesId=42")).json()[0]
    rows = (
        await c.get(
            "episode",
            params={"episodeFileId": f["id"], "includeSeries": True, "includeEpisodeFile": True},
        )
    ).json()
    assert [r["episodeNumber"] for r in rows] == [3, 4]
    assert all(r["series"]["id"] == 42 and r["episodeFile"]["path"] == f["path"] for r in rows)
    assert (await c.get("release?seriesId=42&seasonNumber=1")).status_code == 200
    assert any(body == {"showSlug": "tvdb42", "season": ["s01"]} for _, _, body, _ in log)
    r = await c.post(
        "command", json={"body": {"name": "SeasonSearch", "seriesId": 42, "seasonNumber": 1}}
    )
    assert r.json()["status"] == "started" and log[-1][2]["season"] == ["s01"]


async def test_command_error_and_restart(proxy):
    import os
    import subprocess
    import sys

    c, log = proxy
    with patch(
        "gorgontarget.routes.command.request", side_effect=backend.HTTPException(503, "Unavailable")
    ):
        result = await c.post("command", json={"name": "SeriesSearch", "seriesId": 42})
    assert result.json()["status"] == "failed"
    env = dict(os.environ, STATE_DB=settings.state_db, MEDUSA_URL=settings.medusa_url)
    subprocess.run(
        [
            sys.executable,
            "-c",
            "from gorgontarget.backend import records; assert records('fixture-secret','command',1)[0]['status']=='failed'; assert records('other','command',1)==[]",
        ],
        check=True,
        env=env,
    )
    assert b"fixture-secret" not in __import__("pathlib").Path(settings.state_db).read_bytes()


async def test_deferred_search(proxy):
    c, log = proxy
    missing = backend.HTTPException(404, "Queued")
    show = {"id": {"tvdb": 42, "slug": "tvdb42"}}
    body = dict(
        tvdbId=42,
        qualityProfileId=1,
        rootFolderPath="/tv",
        addOptions={"searchForMissingEpisodes": True},
    )
    with (
        patch(
            "gorgontarget.routes.series.MedusaClient.get_series_by_id",
            side_effect=[missing] * 4 + [show],
        ),
        patch("asyncio.sleep"),
    ):
        response = await c.post("series", json=body)
    assert response.status_code == 202
    command = (await c.get("command/" + str(response.json()["commandId"]))).json()
    assert command["status"] == "started" and command["responses"] == [202]
    assert [b for _, p, b, _ in log if p == "search/backlog"] == [{"showSlug": "tvdb42"}]


async def test_cancellation_race(proxy):
    from gorgontarget.routes.series import follow_up_search

    c, log = proxy
    key = c.headers["X-Api-Key"]
    row = backend.save(key, "command", {"status": "queued"}, create=True)
    reached = asyncio.Event()
    release = asyncio.Event()

    async def lookup(ident):
        reached.set()
        await release.wait()
        return {"id": {"tvdb": 42}}

    with (
        patch("asyncio.sleep"),
        patch("gorgontarget.routes.series.MedusaClient.get_series_by_id", side_effect=lookup),
    ):
        work = asyncio.create_task(follow_up_search(key, 42, row))
        await asyncio.wait_for(reached.wait(), timeout=2)
        result = await c.delete("command/1")
        release.set()
        await work
    assert result.json()["status"] == "cancelled"
    assert (await c.get("command/1")).json()["status"] == "cancelled"
    assert not any(path == "search/backlog" for _, path, _, _ in log)


async def test_cancel_between_lookup_and_claim(proxy):
    from gorgontarget.routes import command, series

    c, log = proxy
    key = c.headers["X-Api-Key"]
    row = backend.save(key, "command", {"status": "queued"}, create=True)
    transition = backend.transition

    def cancel_before_claim(key, ident, expected, **changes):
        assert changes["status"] == "started"
        # Another process wins after the worker read the series and before its transaction.
        assert transition(key, ident, "queued", status="cancelled", ended=command.now())
        return transition(key, ident, expected, **changes)

    with (
        patch("asyncio.sleep"),
        patch("gorgontarget.backend.transition", side_effect=cancel_before_claim),
    ):
        await series.follow_up_search(key, 42, row)
    assert log[-1][1] == "series/tvdb42"
    assert not any(path == "search/backlog" for _, path, _, _ in log)
    first = await c.delete("command/1")
    second = await c.delete("command/1")
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json() and first.json()["status"] == "cancelled"


async def test_dispatch_wins_race(proxy):
    from gorgontarget.routes import series

    c, log = proxy
    key = c.headers["X-Api-Key"]
    row = backend.save(key, "command", {"status": "queued"}, create=True)

    async def put(*args, **kwargs):
        assert (await c.delete("command/1")).status_code == 409
        return await backend.request(*args, **kwargs)

    with patch("asyncio.sleep"), patch("gorgontarget.routes.series.request", side_effect=put):
        await series.follow_up_search(key, 42, row)
    assert sum(path == "search/backlog" for _, path, _, _ in log) == 1
    assert (await c.get("command/1")).json()["status"] == "started"


async def test_denied_credential_cannot_reuse_local_data(proxy):
    c, _ = proxy
    await c.post("command", json={"name": "RefreshSeries", "seriesId": 42})
    for path in [
        "command",
        "command/1",
        "qualityprofile",
        "rootfolder",
        "series/42",
        "episode?seriesId=42",
    ]:
        assert (await c.get(path, headers={"X-Api-Key": "rejected"})).status_code == 401


async def test_expired_deferred_search_is_not_a_success(proxy):
    from gorgontarget.routes import series

    c, log = proxy
    row = backend.save(c.headers["X-Api-Key"], "command", {"status": "queued"}, create=True)
    with (
        patch("asyncio.sleep"),
        patch.object(
            series.MedusaClient,
            "get_series_by_id",
            side_effect=backend.HTTPException(404, "Pending"),
        ),
    ):
        await series.follow_up_search(c.headers["X-Api-Key"], 42, row)
    assert (await c.get("command/1")).json()["status"] == "failed"
    assert not any(path == "search/backlog" for _, path, _, _ in log)


@pytest.mark.parametrize("path", ["/more", "C:/media", r"C:\media", r"\\server\share\TV"])
async def test_absolute_root_paths(proxy, path):
    c, _ = proxy
    response = await c.post("rootfolder", json={"path": path})
    assert response.status_code == 201
    assert response.json()["path"] == path


@pytest.mark.parametrize("path", ["more", "../more", "/tv/../more", r"C:relative", r"\relative"])
async def test_reject_relative_roots(proxy, path):
    c, log = proxy
    assert (await c.post("rootfolder", json={"path": path})).status_code == 422
    assert not any(method == "PATCH" for method, *_ in log)


async def test_compact_collections_and_detail(proxy):
    c, log = proxy
    response = await c.get("series")
    row = response.json()[0]
    stats = row["statistics"]
    assert stats is not None
    for key in (
        "seasonCount",
        "episodeFileCount",
        "episodeCount",
        "totalEpisodeCount",
        "sizeOnDisk",
        "releaseGroups",
        "percentOfEpisodes",
    ):
        assert stats[key] is not None
    assert stats["episodeFileCount"] == 3
    assert stats["episodeCount"] == stats["totalEpisodeCount"] == 4
    assert stats["percentOfEpisodes"] == 75
    assert row["seriesType"] == "standard" and row["ended"] is False
    for key in (
        "network",
        "overview",
        "runtime",
        "tags",
        "genres",
        "alternateTitles",
        "cleanTitle",
        "titleSlug",
        "images",
    ):
        assert row[key] is not None
    images = row["images"]
    if isinstance(images, dict):
        images = [images]
    assert images and all(i["url"].startswith("/MediaCover/") and "?ticket=" in i["remoteUrl"] for i in images)
    await c.get("series/42")
    await c.get("episode?seriesId=42")
    for _, path, _, params in log:
        if path in ("series", "series/tvdb42/episodes"):
            assert params["detailed"] == "false"
        if path == "series/tvdb42":
            assert params["detailed"] == "true"


@pytest.mark.parametrize(
    "status,expected,ended",
    [("Returning Series", "continuing", False), ("Canceled", "ended", True)],
)
async def test_status_normalization(proxy, status, expected, ended):
    c, _ = proxy
    show = {
        "id": {"tvdb": 42, "slug": "tvdb42"},
        "title": "Test",
        "status": status,
        "config": {
            "rootDir": "/tv",
            "location": "/tv/Test",
            "paused": False,
            "qualities": {"allowed": [4], "preferred": []},
        },
    }
    with patch("gorgontarget.routes.series.MedusaClient.get_all_series", return_value=[show]):
        row = (await c.get("series")).json()[0]
    assert row["status"] == expected and row["ended"] is ended


@pytest.mark.parametrize(
    "override",
    [
        httpx.Response(404),
        httpx.Response(200, json={"stats": []}),
        httpx.Response(200, text="not-json"),
        httpx.Response(
            200,
            json={
                "stats": [
                    {"indexerId": 2, "seriesId": 42, "epDownloaded": 3, "epTotal": 4},
                    {"indexerId": 1, "seriesId": 99, "epDownloaded": 3, "epTotal": 4},
                ]
            },
        ),
        httpx.TimeoutException("timeout"),
    ],
    ids=["404", "absent", "malformed", "wrong-indexer", "timeout"],
)
async def test_stats_fallback(proxy, monkeypatch, override):
    c, _ = proxy
    monkeypatch.setitem(_STATS, "response", override)
    response = await c.get("series")
    assert response.status_code == 200
    stats = response.json()[0]["statistics"]
    assert stats["seasonCount"] == stats["episodeFileCount"] == 0
    assert stats["episodeCount"] == stats["totalEpisodeCount"] == 0
    assert stats["sizeOnDisk"] == stats["percentOfEpisodes"] == 0
    assert not stats["releaseGroups"]


async def test_stats_join_by_slug_for_all_indexers(proxy, monkeypatch):
    c, _ = proxy
    indexers = [(1, "tvdb"), (3, "tvmaze"), (4, "tmdb"), (10, "imdb")]
    shows = [
        {
            "id": {"slug": f"{provider}42", provider: 42},
            "title": provider,
            "config": {
                "rootDir": "/tv",
                "location": f"/tv/{provider}",
                "paused": False,
                "qualities": {"allowed": [4], "preferred": []},
            },
        }
        for _, provider in indexers
    ]
    rows = [
        {
            "indexerId": indexer if indexer == 1 else str(indexer),
            "seriesId": 42 if indexer == 1 else "42",
            "epDownloaded": indexer,
            "epTotal": indexer + 10,
            "seriesSize": indexer * 1000,
        }
        for indexer, _ in indexers
    ]
    monkeypatch.setitem(_STATS, "response", httpx.Response(200, json={"stats": rows}))
    with patch("gorgontarget.routes.series.MedusaClient.get_all_series", return_value=shows):
        series = (await c.get("series")).json()
    assert len(series) == 4
    by_title = {row["title"]: row["statistics"] for row in series}
    for indexer, provider in indexers:
        stats = by_title[provider]
        assert stats["episodeFileCount"] == indexer
        assert stats["episodeCount"] == stats["totalEpisodeCount"] == indexer + 10
        assert stats["sizeOnDisk"] == indexer * 1000


async def test_discovered_profiles(proxy):
    c, _ = proxy
    show = {
        "id": {"tvdb": 42},
        "title": "Sample",
        "config": {"qualities": {"allowed": [4], "preferred": [4]}},
    }
    with patch("gorgontarget.routes.series.MedusaClient.get_all_series", return_value=[show]):
        profile_id = (await c.get("series")).json()[0]["qualityProfileId"]
        assert profile_id > 1
        assert (await c.get("series")).json()[0]["qualityProfileId"] == profile_id
    path = f"qualityprofile/{profile_id}"
    row = (await c.get(path)).json()
    assert row["readOnly"] and row["items"][0]["preferred"]
    assert (await c.delete(path)).status_code == 409
    assert (await c.get(path, headers={"X-Api-Key": "other"})).status_code == 404
    assert (await c.post("qualityprofile", json=dict(row, name="copy"))).json()["id"] == 2


def test_artwork_expiry_and_isolation(monkeypatch):
    import time
    import types
    from collections import OrderedDict

    import pytest
    from fastapi import HTTPException

    import gorgontarget.artwork as a

    clock = [time.monotonic()]
    monkeypatch.setattr(a, "time", types.SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(a, "_BY_TOKEN", OrderedDict())
    monkeypatch.setattr(a, "_BY_COMBO", OrderedDict())

    key, series_id, asset = "key-1", 42, "poster.jpg"
    token = a._grant(key, series_id, asset)
    assert a._grant(key, series_id, asset) == token
    assert a._grant("key-2", series_id, asset) != token
    assert a._grant(key, 43, asset) != token
    assert a._grant(key, series_id, "fanart.jpg") != token

    with pytest.raises(HTTPException):
        a.resolve_ticket(token, series_id, "wrong.jpg")
    assert a._grant(key, series_id, asset) == token
    assert token in a._BY_TOKEN

    clock[0] += a._TTL + 1
    assert a._grant(key, series_id, asset) != token
    assert token not in a._BY_TOKEN


async def test_series_images_are_rewritten_to_ticketed_proxy_urls(proxy):
    from urllib.parse import parse_qs, urlsplit

    c, log = proxy
    response = await c.get("series")
    assert response.status_code == 200
    series_list = response.json()
    assert isinstance(series_list, list)
    series = next(item for item in series_list if item["id"] == 42)
    assert "fixture-secret" not in response.text
    images = series["images"]
    assert isinstance(images, list)
    assert {image["coverType"] for image in images} == {
        "poster",
        "banner",
        "fanart",
    }
    for image in images:
        cover_type = image["coverType"]
        relative = urlsplit(image["url"])
        absolute = urlsplit(image["remoteUrl"])
        assert relative.scheme == ""
        assert relative.netloc == ""
        assert relative.path.startswith("/MediaCover/42/")
        assert cover_type in relative.path
        assert absolute.scheme == "http"
        assert absolute.netloc == "proxy"
        assert absolute.path == relative.path
        assert relative.query
        assert absolute.query
        assert parse_qs(relative.query).get("ticket")
        assert parse_qs(absolute.query).get("ticket")
        assert "fixture-secret" not in image["url"]
        assert "fixture-secret" not in image["remoteUrl"]
    poster = next(image for image in images if image["coverType"] == "poster")
    assert poster["url"].startswith("/MediaCover/42/poster.jpg?ticket=")
    assert poster["remoteUrl"].startswith(
        "http://proxy/MediaCover/42/poster.jpg?ticket="
    )
    assert series["remotePoster"].startswith(
        "http://proxy/MediaCover/42/poster.jpg?ticket="
    )
    remote_poster = urlsplit(series["remotePoster"])
    assert remote_poster.netloc == "proxy"
    assert parse_qs(remote_poster.query).get("ticket")
    assert "fixture-secret" not in series["remotePoster"]


async def test_ticketed_image_url_is_scoped_and_works_without_api_key(proxy):
    from urllib.parse import parse_qs, urlsplit, urlunsplit

    c, log = proxy
    response = await c.get("series")
    assert response.status_code == 200
    series = next(item for item in response.json() if item["id"] == 42)
    poster = next(
        image for image in series["images"] if image["coverType"] == "poster"
    )
    poster_url = poster["remoteUrl"]
    poster_parts = urlsplit(poster_url)
    ticket = parse_qs(poster_parts.query)["ticket"][0]
    assert ticket

    del c.headers["X-Api-Key"]

    image_response = await c.get(poster_url)
    assert image_response.status_code == 200
    assert isinstance(image_response.content, bytes)
    assert image_response.content

    wrong_series_path = poster_parts.path.replace(
        "/MediaCover/42/", "/MediaCover/43/", 1
    )
    assert wrong_series_path != poster_parts.path
    wrong_series_url = urlunsplit(
        (
            poster_parts.scheme,
            poster_parts.netloc,
            wrong_series_path,
            poster_parts.query,
            "",
        )
    )
    wrong_series_response = await c.get(wrong_series_url)
    assert wrong_series_response.status_code == 401

    banner = next(
        image for image in series["images"] if image["coverType"] == "banner"
    )
    banner_path = urlsplit(banner["url"]).path
    wrong_asset_url = urlunsplit(
        (
            poster_parts.scheme,
            poster_parts.netloc,
            banner_path,
            poster_parts.query,
            "",
        )
    )
    assert wrong_asset_url != poster_url
    wrong_asset_response = await c.get(wrong_asset_url)
    assert wrong_asset_response.status_code == 401

    missing_ticket_url = urlunsplit(
        (poster_parts.scheme, poster_parts.netloc, poster_parts.path, "", "")
    )
    missing_ticket_response = await c.get(missing_ticket_url)
    assert missing_ticket_response.status_code == 401

    series_with_header_token = await c.get(
        "series", headers={"X-Api-Key": ticket}
    )
    assert series_with_header_token.status_code == 401
    series_with_query_token = await c.get("series", params={"apikey": ticket})
    assert series_with_query_token.status_code == 401
    series_with_ticket_query = await c.get("series", params={"ticket": ticket})
    assert series_with_ticket_query.status_code == 401

    c.headers["X-Api-Key"] = "fixture-secret"


async def test_series_image_urls_respect_https_forwarded_proto(proxy):
    from urllib.parse import parse_qs, urlsplit

    c, log = proxy
    response = await c.get("series", headers={"X-Forwarded-Proto": "https"})
    assert response.status_code == 200
    assert "fixture-secret" not in response.text
    series = next(item for item in response.json() if item["id"] == 42)
    for image in series["images"]:
        assert image["url"].startswith("/MediaCover/42/")
        assert image["remoteUrl"].startswith("https://proxy/MediaCover/42/")
        parts = urlsplit(image["remoteUrl"])
        assert parts.scheme == "https"
        assert parts.netloc == "proxy"
        assert parse_qs(parts.query).get("ticket")
        assert "fixture-secret" not in image["remoteUrl"]
    poster = next(
        image for image in series["images"] if image["coverType"] == "poster"
    )
    assert poster["remoteUrl"].startswith(
        "https://proxy/MediaCover/42/poster.jpg?ticket="
    )
    assert series["remotePoster"].startswith(
        "https://proxy/MediaCover/42/poster.jpg?ticket="
    )


async def test_refresh_monitored_downloads_command_translates_to_upstream_operation(
    monkeypatch, proxy
):
    import httpx

    calls = []

    async def fake_request(key, verb, path, **kwargs):
        calls.append((key, verb, path, kwargs))
        return httpx.Response(201, json={})

    monkeypatch.setattr("gorgontarget.routes.command.request", fake_request)
    c, log = proxy
    response = await c.post(
        "command", json={"name": "RefreshMonitoredDownloads"}
    )
    assert response.status_code == 201
    body = response.json()
    assert body["name"] == "RefreshMonitoredDownloads"
    assert body["status"] == "started"
    assert "id" in body
    assert body["id"] is not None
    assert len(calls) == 1
    key, verb, path, kwargs = calls[0]
    assert verb.upper() == "POST"
    assert path == "/api/v2/system/operation"
    assert kwargs["json"] == {"type": "FORCEADH"}
