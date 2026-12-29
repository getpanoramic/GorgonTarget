from urllib.parse import parse_qsl, urlparse
from unittest.mock import patch

import httpx
import pytest

HISTORY_GET = "gorgontarget.routes.history.async_client.get"
PAGINATION_HEADERS = {"X-Pagination-Count": "1000", "X-Pagination-Total": "1000"}


def make_record(record_id, action_date):
    return {
        "id": record_id,
        "showSlug": "example-show",
        "tvdbId": 71663,
        "statusName": "Downloaded",
        "actionDate": action_date,
    }


def backend_params(mock_get):
    call = mock_get.call_args
    url = call.args[0] if call.args else call.kwargs.get("url", "")
    params = dict(parse_qsl(urlparse(str(url)).query))
    params.update(call.kwargs.get("params") or {})
    return params


@pytest.mark.asyncio
async def test_history_page(async_app_client):
    backend = httpx.Response(200, json=[make_record(101, 20261225120000)], headers=PAGINATION_HEADERS)
    with patch(HISTORY_GET, return_value=backend) as mock_get:
        response = await async_app_client.get("/api/v3/history?page=2&pageSize=1", headers={"X-Api-Key": "testkey"})
    assert response.status_code == 200
    body = response.json()
    assert body["totalRecords"] == 1000
    assert len(body["records"]) == 1
    assert body["records"][0]["id"] == 101
    assert mock_get.call_count == 1
    params = backend_params(mock_get)
    assert int(params["page"]) == 2
    assert int(params["limit"]) == 1


@pytest.mark.asyncio
async def test_history_since(async_app_client):
    backend = httpx.Response(
        200,
        json=[make_record(202, 20261226120000), make_record(201, 20261224120000)],
        headers={"X-Pagination-Count": "2", "X-Pagination-Total": "2"},
    )
    with patch(HISTORY_GET, return_value=backend) as mock_get:
        response = await async_app_client.get("/api/v3/history/since?date=2026-12-25T00:00:00Z", headers={"X-Api-Key": "testkey"})
    assert response.status_code == 200
    records = response.json()
    assert isinstance(records, list)
    assert len(records) == 1
    first = records[0]
    assert (first if isinstance(first, int) else first["id"]) == 202
    assert mock_get.call_count == 1
