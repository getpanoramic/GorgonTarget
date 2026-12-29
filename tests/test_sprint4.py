from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from gorgontarget.routes import command, manual_command
from gorgontarget.routes.command import Command

pytestmark = pytest.mark.asyncio
K = "testkey"
FOUND = {7: (42, {"season": 1, "episode": 3})}
EPISODES = [{"episodes": [{"seasonNumber": 1, "episodeNumber": 3}]}]
PARSED = ({"seasons": [1], "episodes": [3]}, {}, (42, {}))
ITEM = {
    "path": "/downloads/A.S01E03.mkv",
    "seriesId": 42,
    "episodeIds": [7],
    "releaseType": "singleEpisode",
}


@pytest.fixture
def manual_env(monkeypatch):
    monkeypatch.setattr(
        manual_command,
        "config",
        AsyncMock(return_value={"postprocessing": {"showDownloadDir": "/downloads"}}),
    )
    monkeypatch.setattr(
        manual_command, "manual_import_post", AsyncMock(return_value=EPISODES)
    )
    monkeypatch.setattr(
        manual_command, "filesystem_type", AsyncMock(return_value="File")
    )
    monkeypatch.setattr(
        manual_command, "_parse_release", AsyncMock(return_value=PARSED)
    )
    return manual_command


async def test_rss_sync():
    assert await command.actions(K, Command(name="RssSync")) == [
        ("PUT", "search/daily", None)
    ]


@pytest.mark.parametrize(
    "ids,expected",
    [
        (None, [("PUT", "search/backlog", None)]),
        ([42], [("PUT", "search/backlog", {"showSlug": "tvdb42"})]),
    ],
)
async def test_missing_episode_search(ids, expected):
    kw = {} if ids is None else {"seriesIds": ids}
    assert (
        await command.actions(K, Command(name="MissingEpisodeSearch", **kw)) == expected
    )


async def test_missing_episode_search_empty():
    with pytest.raises(HTTPException):
        await command.actions(K, Command(name="MissingEpisodeSearch", seriesIds=[]))


async def test_rename_series():
    assert await command.actions(
        K, Command(name="RenameSeries", seriesIds=[42, 42])
    ) == [("POST", "massupdate", {"rename": ["tvdb42"]})]


async def test_rename_files(monkeypatch):
    monkeypatch.setattr(command, "find", AsyncMock(return_value=FOUND))
    assert await command.actions(
        K, Command(name="RenameFiles", seriesId=42, files=[7])
    ) == [
        (
            "POST",
            "series/tvdb42/operation",
            {"type": "RENAME_EPISODES", "episodes": ["s01e03"]},
        )
    ]


async def test_rename_files_cross_series(monkeypatch):
    monkeypatch.setattr(
        command, "find", AsyncMock(return_value={7: (99, {"season": 1, "episode": 3})})
    )
    with pytest.raises(HTTPException):
        await command.actions(K, Command(name="RenameFiles", seriesId=42, files=[7]))


async def test_manual_import(manual_env):
    res = await manual_command.manual_actions(K, [ITEM], "copy")
    assert len(res) == 1
    method, path, payload = res[0]
    assert (method, path) == ("POST", "postprocess")
    assert payload["proc_dir"] == ITEM["path"]
    assert payload["process_method"] == "copy"
    assert payload["delete_on"] is False


@pytest.mark.parametrize(
    "item",
    [
        {**ITEM, "path": "/downloads/../etc/A.S01E03.mkv"},
        {**ITEM, "seriesId": 99},
    ],
)
async def test_manual_import_rejects(manual_env, item):
    with pytest.raises(HTTPException):
        await manual_command.manual_actions(K, [item], "copy")


async def test_provider_results_404_401(monkeypatch):
    from gorgontarget.routes import episodes

    api = AsyncMock(side_effect=HTTPException(404))
    monkeypatch.setattr(episodes, "api", api)
    assert await episodes.provider_results(K, "p", "tvdb42", {}) == []
    api.side_effect = HTTPException(401)
    with pytest.raises(HTTPException) as exc:
        await episodes.provider_results(K, "p", "tvdb42", {})
    assert exc.value.status_code == 401


async def test_release_metadata_usenet_utc_no_url():
    from gorgontarget.routes import episodes

    meta = episodes.release_metadata(
        {"type": "nzb"},
        {
            "season": 1,
            "episodes": [2],
            "pubdate": "2026-01-03T02:00:00+02:00",
            "url": "secret",
        },
    )
    assert meta["protocol"] == "usenet"
    assert meta["publishDate"] == "2026-01-03T00:00:00Z"
    assert "url" not in meta


async def test_validate_grab_rejects_409(monkeypatch):
    from gorgontarget.routes import episodes

    monkeypatch.setattr(episodes, "config", AsyncMock(return_value={}))
    with pytest.raises(HTTPException) as exc:
        await episodes.validate_grab(
            K, {"identifier": "x", "provider": "p", "expires": 1}
        )
    assert exc.value.status_code == 409


async def test_blocklist_filtered_rows_only_first(monkeypatch):
    from gorgontarget.routes import blocklist

    rows = [
        {"id": 1, "release": "Test.S01E02.720p", "provider": {"id": "p"}},
        {"id": 2, "release": "Other.S01E02", "provider": {"id": "p"}},
    ]
    monkeypatch.setattr(
        "gorgontarget.backend.api",
        AsyncMock(return_value=[{"id": "p", "type": "torrent"}]),
    )
    monkeypatch.setattr(
        "gorgontarget.client.MedusaClient.get_all_series",
        AsyncMock(return_value=[{"id": {"slug": "tvdb42"}, "title": "Test"}]),
    )
    result = await blocklist.filtered_rows(rows, K, [42], [2])
    assert [row["id"] for row in result] == [1]
