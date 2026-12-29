from unittest.mock import AsyncMock, patch

import httpx
import pytest

from gorgontarget.main import app
from gorgontarget.utils import get_async_client

AUTH = {"X-Api-Key": "testkey"}


@pytest.mark.asyncio
async def test_delete_blocklist_bulk(async_app_client):
    get_mock = AsyncMock(
        side_effect=[
            httpx.Response(200, json=[{"id": 42, "release": "a"}]),
            httpx.Response(200, json=[]),
        ]
    )
    post_mock = AsyncMock(return_value=httpx.Response(200, json={}))
    with (
        patch("gorgontarget.routes.blocklist.async_client.get", get_mock),
        patch("gorgontarget.routes.blocklist.async_client.post", post_mock),
    ):
        resp = await async_app_client.request(
            "DELETE",
            "/api/v3/blocklist/bulk",
            headers=AUTH,
            json={"ids": [42]},
        )
    assert resp.status_code == 200
    post_mock.assert_awaited_once()
    assert post_mock.await_args.kwargs["json"] == {"remove": [42]}


@pytest.mark.asyncio
async def test_delete_blocklist_bulk_unknown_id(async_app_client):
    get_mock = AsyncMock(return_value=httpx.Response(200, json=[{"id": 42, "release": "a"}]))
    post_mock = AsyncMock(return_value=httpx.Response(200, json={}))
    with (
        patch("gorgontarget.routes.blocklist.async_client.get", get_mock),
        patch("gorgontarget.routes.blocklist.async_client.post", post_mock),
    ):
        resp = await async_app_client.request(
            "DELETE",
            "/api/v3/blocklist/bulk",
            headers=AUTH,
            json={"ids": [999]},
        )
    assert resp.status_code == 404
    post_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_calendar_unknown_returns_404(async_app_client):
    mock_client = AsyncMock()
    mock_client.get.return_value = httpx.Response(200, json={})
    app.dependency_overrides[get_async_client] = lambda: mock_client
    try:
        resp = await async_app_client.get("/api/v3/calendar/999", headers=AUTH)
        assert resp.status_code == 404
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_rename_series(async_app_client):
    mock_api = AsyncMock(
        side_effect=[
            {"config": {"location": "/tv/X"}},
            [],
        ]
    )
    with patch("gorgontarget.routes.rename.api", mock_api):
        resp = await async_app_client.get("/api/v3/rename?seriesId=42", headers=AUTH)
    assert resp.status_code == 200
    assert resp.json() == []
    assert mock_api.await_args_list[1].kwargs["json"]["type"] == "TEST_RENAME"
