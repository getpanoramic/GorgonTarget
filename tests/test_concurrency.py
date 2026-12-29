import asyncio
from unittest.mock import AsyncMock, patch

import pytest


@pytest.mark.asyncio
async def test_get_episodes_concurrency(async_app_client):
    started = set()
    both_started = asyncio.Event()

    async def get_episodes(sid):
        started.add(sid)
        if len(started) == 2:
            both_started.set()
        await both_started.wait()
        return [{"id": sid * 10, "season": 1, "episode": 1}]

    medusa_client = AsyncMock()
    medusa_client.get_all_series.return_value = [
        {"id": {"tvdb": 1}},
        {"id": {"tvdb": 2}},
    ]
    medusa_client.get_episodes.side_effect = get_episodes
    medusa_client.__aenter__.return_value = medusa_client

    def to_sonarr_episode(ep, sid=None, *args, **kwargs):
        if sid is None:
            sid = args[0] if args else kwargs.get("seriesId", kwargs.get("series_id"))
        return {"id": ep["id"], "seriesId": sid}

    with (
        patch(
            "gorgontarget.routes.episodes.MedusaClient",
            return_value=medusa_client,
        ),
        patch(
            "gorgontarget.routes.episodes.MedusaTranslator.to_sonarr_episode",
            side_effect=to_sonarr_episode,
        ),
    ):
        response = await asyncio.wait_for(
            async_app_client.get(
                "/api/v3/episode?episodeIds=10&episodeIds=20",
                headers={"X-Api-Key": "testkey"},
            ),
            timeout=5,
        )

    assert response.status_code == 200
    payload = response.json()
    episodes = payload["episodes"] if isinstance(payload, dict) else payload
    assert {ep["id"] for ep in episodes} == {10, 20}
    assert medusa_client.get_episodes.await_count == 2
    assert {call.args[0] for call in medusa_client.get_episodes.await_args_list} == {1, 2}
