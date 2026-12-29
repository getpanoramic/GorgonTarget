import copy
from datetime import UTC

import pytest
from fastapi import HTTPException

pytestmark = pytest.mark.asyncio


CONFIG = {"postprocessing": {"downloadHandler": {"enabled": True}}}
HEADERS = {"X-Api-Key": "testkey"}


def _entry(i, **overrides):
    entry = {
        "infoHash": f"hash-{i}",
        "showSlug": "tvdb42",
        "season": 1,
        "episode": i,
        "releaseName": "sample",
        "size": 1234,
        "providerType": "nzb",
        "clientStatus": {"status": [2]},
        "actionDate": 20261229090000,
    }
    status_names = {"paused": 1, "downloading": 2}
    for key, value in overrides.items():
        if key == "tvdb":
            entry["showSlug"] = f"tvdb{value}"
        elif key == "flags":
            flag = int(value)
            entry["clientStatus"] = {"status": [2] if flag == 0 else [2, flag]}
        elif key == "clientStatus":
            cloned = copy.deepcopy(value)
            if isinstance(cloned, dict) and isinstance(cloned.get("status"), str):
                name = cloned["status"]
                cloned["status"] = [status_names.get(name.lower(), name)]
            entry["clientStatus"] = cloned
        else:
            entry[key] = copy.deepcopy(value)
    return entry


def _setup(monkeypatch, history):
    from gorgontarget.routes import medusa_queue as mq

    async def fake_config(key):
        return copy.deepcopy(CONFIG)

    async def fake_api(key, method, path, params):
        assert key == "testkey"
        assert method == "GET"
        assert path.rstrip("/").endswith("history")
        if isinstance(history, Exception):
            raise history
        return history

    monkeypatch.setattr(mq, "config", fake_config)
    monkeypatch.setattr(mq, "api", fake_api)
    return mq


def _records(body):
    return body if isinstance(body, list) else body["records"]


async def test_queue_records_protocol_and_no_invented_eta(
    monkeypatch, async_app_client
):
    _setup(monkeypatch, [_entry(1), _entry(2, providerType="nzb")])
    response = await async_app_client.get(
        "/api/v3/queue?page=1&pageSize=10", headers=HEADERS
    )
    assert response.status_code == 200
    body = response.json()
    records = _records(body)
    assert body["totalRecords"] == 2
    assert len(records) == 2
    for record in records:
        assert record["protocol"] == "usenet"
        assert record.get("seriesId") == 42
        assert not record.get("timeleft")
        assert not record.get("eta")
        assert not record.get("estimatedCompletionTime")


async def test_terminal_flags_suppress_older_downloading(monkeypatch, async_app_client):
    _setup(
        monkeypatch,
        [
            _entry(1, infoHash="dup-a", flags=256, actionDate="2024-01-03T00:00:00Z"),
            _entry(1, infoHash="dup-a", flags=0, actionDate="2024-01-02T00:00:00Z"),
            _entry(2, infoHash="dup-b", flags=1024, actionDate="2024-01-03T00:00:00Z"),
            _entry(2, infoHash="dup-b", flags=0, actionDate="2024-01-02T00:00:00Z"),
            _entry(3, infoHash="live", flags=0),
        ],
    )
    response = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    assert response.status_code == 200
    body = response.json()
    assert body["totalRecords"] == 1
    assert len(_records(body)) == 1


async def test_missing_client_status_ignored_and_paused_batch_has_unique_stable_ids(
    monkeypatch, async_app_client
):
    missing = _entry(1, episode=1)
    missing.pop("clientStatus")
    history = [
        missing,
        _entry(
            2,
            infoHash="batch",
            season=2,
            episode=2,
            actionDate="2024-02-01T00:00:00Z",
            clientStatus={"status": "Paused"},
        ),
        _entry(
            3,
            infoHash="batch",
            season=2,
            episode=3,
            actionDate="2024-02-01T00:00:00Z",
            clientStatus={"status": "Paused"},
        ),
    ]
    _setup(monkeypatch, history)
    first = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    second = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    assert first.status_code == 200
    assert second.status_code == 200
    records = _records(first.json())
    assert first.json()["totalRecords"] == 2
    assert len(records) == 2
    first_ids = [record["id"] for record in records]
    second_ids = [record["id"] for record in _records(second.json())]
    assert len(set(first_ids)) == 2
    assert first_ids == second_ids


async def test_queue_status_total_count(monkeypatch, async_app_client):
    _setup(monkeypatch, [_entry(1), _entry(2), _entry(3)])
    response = await async_app_client.get("/api/v3/queue/status", headers=HEADERS)
    assert response.status_code == 200
    assert response.json()["totalCount"] == 3


async def test_queue_pagination(monkeypatch, async_app_client):
    _setup(monkeypatch, [_entry(1), _entry(2), _entry(3)])
    first = await async_app_client.get(
        "/api/v3/queue?page=1&pageSize=1", headers=HEADERS
    )
    second = await async_app_client.get(
        "/api/v3/queue?page=2&pageSize=1", headers=HEADERS
    )
    assert first.status_code == 200
    assert second.status_code == 200
    first_body = first.json()
    second_body = second.json()
    assert first_body["totalRecords"] == 3
    assert second_body["totalRecords"] == 3
    assert len(first_body["records"]) == 1
    assert len(second_body["records"]) == 1
    assert first_body["records"][0]["id"] != second_body["records"][0]["id"]


async def test_details_filters_by_series_id(monkeypatch, async_app_client):
    _setup(monkeypatch, [_entry(1, tvdb=42), _entry(2, tvdb=99)])
    response = await async_app_client.get(
        "/api/v3/queue/details?seriesId=42", headers=HEADERS
    )
    assert response.status_code == 200
    records = _records(response.json())
    assert len(records) == 1
    assert records[0]["seriesId"] == 42


async def test_invalid_history_returns_502(monkeypatch, async_app_client):
    _setup(monkeypatch, {"not": "a-list"})
    response = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    assert response.status_code == 502


async def test_upstream_401_propagates(monkeypatch, async_app_client):
    _setup(monkeypatch, HTTPException(status_code=401, detail="Unauthorized"))
    response = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    assert response.status_code == 401


async def test_queue_details_embeds_series_and_episode(monkeypatch, async_app_client):
    from gorgontarget.routes import queue

    _setup(monkeypatch, [_entry(1)])

    async def _core_all_series(key):
        return [{"id": 42, "title": "Series 42", "images": []}]

    async def _get_episodes(seriesId, episodeIds, key):
        return [{"id": queue.episode_id(42, 1, 1), "title": "Episode 1"}]

    monkeypatch.setattr(queue, "core_all_series", _core_all_series)
    monkeypatch.setattr(queue, "get_episodes", _get_episodes)

    response = await async_app_client.get(
        "/api/v3/queue/details?includeSeries=true&includeEpisode=true", headers=HEADERS
    )
    assert response.status_code == 200
    body = response.json()
    assert isinstance(body, list)
    assert len(body) == 1

    item = body[0]
    assert item["series"]["id"] == 42
    assert item["series"]["title"] == "Series 42"
    assert item["series"]["images"] == []
    assert item["episode"]["id"] == queue.episode_id(42, 1, 1)
    assert item["episode"]["title"] == "Episode 1"


async def test_queue_sizeleft_only_downloading_torrent(monkeypatch, async_app_client):
    _setup(
        monkeypatch,
        [
            _entry(1, clientStatus={"status": [0]}),
            _entry(2, clientStatus={"status": [2, 1024]}),
            _entry(3, clientStatus={"status": [64]}, providerType="torrent"),
        ],
    )

    response = await async_app_client.get(
        "/api/v3/queue?sortKey=sizeleft", headers=HEADERS
    )
    assert response.status_code == 200
    body = response.json()
    items = _records(body)
    assert isinstance(items, list)
    assert len(items) == 1
    assert items[0]["protocol"] == "torrent"


async def test_medusa_queue_snapshot(monkeypatch, async_app_client):
    from datetime import datetime

    from gorgontarget.routes import medusa_queue

    first = _entry(
        1, statusName="Snatched", actionDate=20261229112455, clientStatus={"status": []}
    )
    history = [
        first,
        _entry(
            2,
            statusName="Snatched",
            actionDate=20261229102455,
            clientStatus={"status": []},
        ),
        _entry(
            3,
            statusName="Downloaded",
            actionDate=20261229112455,
            clientStatus={"status": []},
        ),
        _entry(
            4,
            statusName="Snatched",
            actionDate=20261229112455,
            clientStatus={"status": [2, 1024]},
        ),
    ]
    _setup(monkeypatch, history)
    monkeypatch.setattr(
        medusa_queue,
        "snapshot_time",
        lambda conf: (5, datetime(2026, 12, 29, 11, 26, tzinfo=UTC)),
    )

    res = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    records = res.json()["records"]
    assert len(records) == 1 and records[0]["status"] == "queued"
    item_id = records[0]["id"]
    assert (await async_app_client.get("/api/v3/queue/status", headers=HEADERS)).json()[
        "totalCount"
    ] == 1

    first["clientStatus"]["status"] = [2]
    res = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    records = res.json()["records"]
    assert (
        len(records) == 1
        and records[0]["id"] == item_id
        and records[0]["status"] == "downloading"
    )
