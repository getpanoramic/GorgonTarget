"""Sprint 7: GorgonTarget Medusa DownloadHandler queue mapping.

Lightweight, fully mocked tests. No network, no qBittorrent, no Medusa
changes. They pin the real status precedence derived from Medusa's
ClientStatusEnum, stale/duplicate-history suppression, progress fields that
are never invented (``timeleft`` as a Sonarr ``[d.]hh:mm:ss`` date-span
string, UTC-normalized completion times), queue/details/status consistency +
pagination, the RefreshMonitoredDownloads trigger mapping, and the explicit
"unsupported" responses kept where upstream removal/reprocessing is unsafe.
"""

import copy
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest

pytestmark = pytest.mark.asyncio

CONFIG = {"postprocessing": {"downloadHandler": {"enabled": True, "frequency": 5}}}
HEADERS = {"X-Api-Key": "testkey"}


def fresh_action_date(minutes_ago=5):
    """A parseable 14-digit Medusa action date relative to now (UTC)."""
    stamp = datetime.now(UTC) - timedelta(minutes=minutes_ago)
    return int(stamp.strftime("%Y%m%d%H%M%S"))


def entry(i, status=None, actionDate=None, progress=None, **overrides):
    """Build a Medusa history row; ``status`` is the clientStatus flag list."""
    client = {"status": [2] if status is None else status}
    if progress is not None:
        client["progress"] = progress
    row = {
        "infoHash": f"hash-{i}",
        "showSlug": "tvdb42",
        "season": 1,
        "episode": i,
        "releaseName": f"sample-{i}",
        "size": 1000,
        "providerType": "nzb",
        "clientStatus": client,
        "actionDate": fresh_action_date() if actionDate is None else actionDate,
    }
    for key, value in overrides.items():
        row[key] = copy.deepcopy(value)
    return row


def setup(monkeypatch, history, config=None):
    from gorgontarget.routes import medusa_queue as mq

    conf = copy.deepcopy(CONFIG) if config is None else copy.deepcopy(config)

    async def fake_config(key):
        return copy.deepcopy(conf)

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


# --- status precedence -----------------------------------------------------


async def test_failed_and_aborted_map_to_failed(monkeypatch, async_app_client):
    setup(monkeypatch, [entry(1, status=[16]), entry(2, status=[32])])
    res = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    assert res.status_code == 200
    records = res.json()["records"]
    assert res.json()["totalRecords"] == 2
    assert {r["status"] for r in records} == {"failed"}
    assert all(r["trackedDownloadStatus"] == "error" for r in records)


async def test_completed_flag_maps_to_completed(monkeypatch, async_app_client):
    setup(monkeypatch, [entry(1, status=[128])])
    res = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    records = res.json()["records"]
    assert res.status_code == 200
    assert res.json()["totalRecords"] == 1
    assert records[0]["status"] == "completed"
    assert records[0]["trackedDownloadStatus"] == "ok"


async def test_seeded_and_downloaded_are_not_completed(monkeypatch, async_app_client):
    # download_finished only counts COMPLETED, or SEEDED with progress == 100.
    # Seeded alone (Deluge can flag it once the ratio is met, mid-download)
    # and DOWNLOADED must not be reported completed.
    setup(
        monkeypatch,
        [
            entry(1, status=[8]),  # seeded, no progress reported
            entry(2, status=[8], progress=42),  # seeded, partial progress
            entry(3, status=[4]),  # downloaded (not part of download_finished)
        ],
    )
    res = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    assert res.status_code == 200
    assert res.json()["totalRecords"] == 0


async def test_seeded_with_full_progress_is_completed(monkeypatch, async_app_client):
    setup(monkeypatch, [entry(1, status=[8], progress=100)])
    res = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    records = res.json()["records"]
    assert res.json()["totalRecords"] == 1
    assert records[0]["status"] == "completed"


async def test_terminal_flags_are_hidden(monkeypatch, async_app_client):
    setup(
        monkeypatch,
        [
            entry(1, status=[256]),  # post-processed
            entry(2, status=[512]),  # seed action taken
            entry(3, status=[1024]),  # removed
            entry(4, status=[2, 1024]),  # removed outranks downloading
        ],
    )
    res = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    assert res.status_code == 200
    assert res.json()["totalRecords"] == 0


async def test_status_precedence_when_flags_combine(monkeypatch, async_app_client):
    setup(
        monkeypatch,
        [
            entry(1, status=[1, 16]),  # failure first: failed beats paused
            entry(2, status=[2, 128]),  # active outranks finished -> downloading
            entry(3, status=[1, 64]),  # paused + extracting -> paused
            entry(4, status=[1, 2]),  # paused + downloading -> paused
            entry(5, status=[1, 128]),  # completed + paused, no active -> completed
        ],
    )
    res = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    statuses = {r["downloadId"]: r["status"] for r in res.json()["records"]}
    assert statuses == {
        "hash-1": "failed",
        "hash-2": "downloading",
        "hash-3": "paused",
        "hash-4": "paused",
        "hash-5": "completed",
    }


async def test_active_outranks_finished_flags(monkeypatch, async_app_client):
    # download_finished is False while DOWNLOADING/EXTRACTING are set.
    setup(monkeypatch, [entry(1, status=[64, 8]), entry(2, status=[2, 128, 1])])
    res = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    statuses = {r["downloadId"]: r["status"] for r in res.json()["records"]}
    # extracting + seeded -> downloading; paused + downloading + completed -> paused
    assert statuses == {"hash-1": "downloading", "hash-2": "paused"}


# --- malformed data --------------------------------------------------------


async def test_malformed_client_status_is_skipped(monkeypatch, async_app_client):
    missing = entry(4)
    missing.pop("clientStatus")
    setup(
        monkeypatch,
        [
            entry(1, status="not-a-list"),
            entry(2, status=[1, "x"]),
            entry(3, status=[True]),  # bool is not accepted as an int flag
            missing,
            entry(5, status=[2]),  # the only valid row
        ],
    )
    res = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    assert res.status_code == 200
    records = res.json()["records"]
    assert res.json()["totalRecords"] == 1
    assert records[0]["status"] == "downloading"


# --- progress fields -------------------------------------------------------


async def test_no_fabricated_rate_or_eta(monkeypatch, async_app_client):
    setup(monkeypatch, [entry(1, status=[2])])
    res = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    record = res.json()["records"][0]
    for field in ("timeleft", "eta", "estimatedCompletionTime", "sizeleft"):
        assert not record.get(field)


async def test_sizeleft_only_when_credibly_provided(monkeypatch, async_app_client):
    setup(
        monkeypatch,
        [
            entry(1, status=[2], sizeleft=400),  # valid, within total
            entry(2, status=[2], sizeleft=5000),  # larger than total -> dropped
            entry(3, status=[2], sizeleft=-5),  # negative -> dropped
        ],
    )
    res = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    records = {r["downloadId"]: r for r in res.json()["records"]}
    assert records["hash-1"].get("sizeleft") == 400
    assert "sizeleft" not in records["hash-2"]
    assert "sizeleft" not in records["hash-3"]


# --- consistency + pagination ---------------------------------------------


async def test_queue_details_and_status_consistent(monkeypatch, async_app_client):
    setup(
        monkeypatch,
        [entry(1, status=[2]), entry(2, status=[16]), entry(3, status=[128])],
    )
    queue = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    details = await async_app_client.get("/api/v3/queue/details", headers=HEADERS)
    status = await async_app_client.get("/api/v3/queue/status", headers=HEADERS)
    assert queue.json()["totalRecords"] == 3
    assert len(details.json()) == 3
    assert status.json()["totalCount"] == 3
    assert status.json()["errors"] is True  # a failed row is present


async def test_queue_status_filter(monkeypatch, async_app_client):
    setup(monkeypatch, [entry(1, status=[2]), entry(2, status=[16])])
    res = await async_app_client.get("/api/v3/queue?status=failed", headers=HEADERS)
    assert res.status_code == 200
    records = res.json()["records"]
    assert res.json()["totalRecords"] == 1
    assert records[0]["status"] == "failed"


async def test_queue_status_errors_follow_failed_tracked_status(
    monkeypatch, async_app_client
):
    # Failed rows carry trackedDownloadStatus "error" and /queue/status must
    # report errors from exactly that signal.
    setup(monkeypatch, [entry(1, status=[16]), entry(2, status=[2])])
    records = (
        await async_app_client.get("/api/v3/queue", headers=HEADERS)
    ).json()["records"]
    failed = next(r for r in records if r["status"] == "failed")
    assert failed["trackedDownloadStatus"] == "error"
    status = (
        await async_app_client.get("/api/v3/queue/status", headers=HEADERS)
    ).json()
    assert status["errors"] is True


async def test_pagination_is_stable_and_non_overlapping(monkeypatch, async_app_client):
    setup(monkeypatch, [entry(i, status=[2]) for i in range(1, 6)])
    first = await async_app_client.get("/api/v3/queue?page=1&pageSize=2", headers=HEADERS)
    second = await async_app_client.get("/api/v3/queue?page=2&pageSize=2", headers=HEADERS)
    first_body, second_body = first.json(), second.json()
    assert first_body["totalRecords"] == second_body["totalRecords"] == 5
    first_ids = {r["id"] for r in first_body["records"]}
    second_ids = {r["id"] for r in second_body["records"]}
    assert len(first_ids) == 2 and len(second_ids) == 2
    assert not (first_ids & second_ids)


async def test_subsequent_reads_reflect_updated_client_status(
    monkeypatch, async_app_client
):
    history = [entry(1, status=[2])]
    setup(monkeypatch, history)
    first = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    assert first.json()["records"][0]["status"] == "downloading"
    # Simulate the download handler advancing the client status in place; a
    # later read must observe it (no stale cache in the snapshot path).
    history[0]["clientStatus"]["status"] = [128]
    second = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    assert second.json()["records"][0]["status"] == "completed"


# --- RefreshMonitoredDownloads trigger -------------------------------------


async def test_refresh_monitored_downloads_maps_to_forceadh():
    from gorgontarget.routes import command
    from gorgontarget.routes.command import Command

    targets = await command.actions(
        "testkey", Command(name="RefreshMonitoredDownloads")
    )
    assert targets == [("POST", "system/operation", {"type": "FORCEADH"})]


async def test_refresh_monitored_downloads_dispatch_accepts_201(monkeypatch):
    from gorgontarget.routes import command as cmd

    async def fake_request(key, method, path, **kwargs):
        return httpx.Response(201, json={"result": "success"})

    monkeypatch.setattr(cmd, "request", fake_request)
    monkeypatch.setattr(cmd, "config", AsyncMock(return_value={}))
    result = await cmd.execute_command(
        {"name": "RefreshMonitoredDownloads"}, key="testkey"
    )
    assert result["status"] == "started"
    assert result["responses"] == [201]


@pytest.mark.parametrize("status_code", [200, 202])
async def test_forceadh_dispatch_accepts_200_and_202(monkeypatch, status_code):
    # FORCEADH is fire-and-forget; the widened 200/201/202 acceptance is
    # scoped to it specifically.
    from gorgontarget.routes import command as cmd

    async def fake_request(key, method, path, **kwargs):
        return httpx.Response(status_code, json={"result": "success"})

    monkeypatch.setattr(cmd, "request", fake_request)
    monkeypatch.setattr(cmd, "config", AsyncMock(return_value={}))
    result = await cmd.execute_command(
        {"name": "RefreshMonitoredDownloads"}, key="testkey"
    )
    assert result["status"] == "started"
    assert result["responses"] == [status_code]


@pytest.mark.parametrize("status_code", [200, 202])
async def test_checkforupdates_dispatch_still_requires_201(monkeypatch, status_code):
    # CHECKFORUPDATE must not inherit the FORCEADH widening: anything other
    # than 201 is recorded as a failed dispatch.
    from gorgontarget.routes import command as cmd

    async def fake_request(key, method, path, **kwargs):
        return httpx.Response(status_code, json={"result": "success"})

    monkeypatch.setattr(cmd, "request", fake_request)
    monkeypatch.setattr(cmd, "config", AsyncMock(return_value={}))
    result = await cmd.execute_command({"name": "CheckForUpdates"}, key="testkey")
    assert result["status"] == "failed"
    assert result["statusCode"] == 502
    assert result["responses"] == [status_code]


# --- explicit unsupported responses ----------------------------------------


async def test_queue_removal_unsupported_for_medusa_only(async_app_client):
    # qbit_url is unset (conftest), so client removal has no safe upstream.
    res = await async_app_client.request("DELETE", "/api/v3/queue/1", headers=HEADERS)
    assert res.status_code == 501


async def test_queue_grab_unsupported(async_app_client):
    res = await async_app_client.post(
        "/api/v3/queue/grab/bulk", headers=HEADERS, json={"ids": [1]}
    )
    assert res.status_code == 501


# --- stale history window --------------------------------------------------


async def test_stale_completed_and_failed_are_hidden(monkeypatch, async_app_client):
    old = fresh_action_date(minutes_ago=60 * 25)  # 25h > 24h display window
    setup(
        monkeypatch,
        [entry(1, status=[128], actionDate=old), entry(2, status=[16], actionDate=old)],
    )
    res = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    assert res.status_code == 200
    assert res.json()["totalRecords"] == 0


async def test_fresh_completed_and_failed_are_shown(monkeypatch, async_app_client):
    setup(monkeypatch, [entry(1, status=[128]), entry(2, status=[16])])
    res = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    assert res.json()["totalRecords"] == 2


async def test_active_and_paused_ignore_age(monkeypatch, async_app_client):
    old = fresh_action_date(minutes_ago=60 * 48)  # no cutoff for these states
    setup(
        monkeypatch,
        [entry(1, status=[2], actionDate=old), entry(2, status=[1], actionDate=old)],
    )
    res = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    statuses = {r["downloadId"]: r["status"] for r in res.json()["records"]}
    assert statuses == {"hash-1": "downloading", "hash-2": "paused"}


# --- progress-derived sizeleft ---------------------------------------------


async def test_sizeleft_from_progress_percent(monkeypatch, async_app_client):
    setup(
        monkeypatch,
        [
            entry(1, status=[2], progress=50),  # 50% left of 1000
            entry(2, status=[2], progress=0),  # nothing done -> 1000 left
            entry(3, status=[2], progress=100),  # done -> 0 left
        ],
    )
    res = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    records = {r["downloadId"]: r for r in res.json()["records"]}
    assert records["hash-1"].get("sizeleft") == 500
    assert records["hash-2"].get("sizeleft") == 1000
    assert records["hash-3"].get("sizeleft") == 0


async def test_explicit_sizeleft_wins_over_progress(monkeypatch, async_app_client):
    setup(monkeypatch, [entry(1, status=[2], progress=50, sizeleft=123)])
    res = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    assert res.json()["records"][0].get("sizeleft") == 123


async def test_invalid_progress_is_rejected(monkeypatch, async_app_client):
    setup(
        monkeypatch,
        [
            entry(1, status=[2], progress=True),  # bool
            entry(2, status=[2], progress=-10),  # negative
            entry(3, status=[2], progress=150),  # above 100
            entry(4, status=[2], progress="50"),  # non-number
        ],
    )
    res = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    records = {r["downloadId"]: r for r in res.json()["records"]}
    assert res.json()["totalRecords"] == 4  # all still downloading
    for record in records.values():
        assert "sizeleft" not in record


# --- row identity and size hygiene ------------------------------------------


async def test_bool_season_episode_and_blank_ids_are_rejected(
    monkeypatch, async_app_client
):
    # bool is a subclass of int, so season=True / episode=False would slip
    # through a bare isinstance(int) check; blank identifiers cannot map to
    # a series/episode at all.
    setup(
        monkeypatch,
        [
            entry(1, season=True),  # bool season
            entry(2, episode=False),  # bool episode
            entry(3, infoHash="   "),  # blank info hash
            entry(4, showSlug=""),  # blank show slug
            entry(5, status=[2]),  # the only valid row
        ],
    )
    res = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    records = res.json()["records"]
    assert res.json()["totalRecords"] == 1
    assert records[0]["downloadId"] == "hash-5"


async def test_negative_size_is_normalized_to_zero(monkeypatch, async_app_client):
    setup(monkeypatch, [entry(1, status=[2], size=-500)])
    res = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    record = res.json()["records"][0]
    assert record["size"] == 0
    assert "sizeleft" not in record


# --- optional client-reported fields ---------------------------------------


async def test_optional_fields_propagated_when_valid(monkeypatch, async_app_client):
    setup(
        monkeypatch,
        [
            entry(
                1,
                status=[2],
                timeleft=300,
                speed=1024,
                estimatedCompletionTime="2026-12-30T12:00:00Z",
            )
        ],
    )
    res = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    record = res.json()["records"][0]
    # Numeric upstream seconds are rendered as Sonarr's date-span string.
    assert record["timeleft"] == "00:05:00"
    assert record["speed"] == 1024
    assert record["estimatedCompletionTime"] == "2026-12-30T12:00:00Z"


async def test_optional_fields_reject_invalid(monkeypatch, async_app_client):
    setup(
        monkeypatch,
        [
            entry(
                1,
                status=[2],
                timeleft=-5,
                speed=True,
                estimatedCompletionTime="   ",
            )
        ],
    )
    res = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    record = res.json()["records"][0]
    assert "timeleft" not in record  # negative rejected
    assert "speed" not in record  # bool rejected
    assert "estimatedCompletionTime" not in record  # blank rejected


# --- timeleft date-span rendering -------------------------------------------


async def test_timeleft_numeric_seconds_render_as_date_span(
    monkeypatch, async_app_client
):
    # Sonarr's QueueResource.timeleft is a string; numeric upstream seconds
    # are rendered as [d.]hh:mm:ss and never exposed as raw numbers.
    setup(
        monkeypatch,
        [
            entry(1, status=[2], timeleft=300),  # 5 minutes
            entry(2, status=[2], timeleft=3661),  # 1h 1m 1s
            entry(3, status=[2], timeleft=90061),  # rolls into the day prefix
            entry(4, status=[2], timeleft=3661.9),  # sub-second truncated
        ],
    )
    res = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    records = {r["downloadId"]: r for r in res.json()["records"]}
    assert records["hash-1"]["timeleft"] == "00:05:00"
    assert records["hash-2"]["timeleft"] == "01:01:01"
    assert records["hash-3"]["timeleft"] == "1.01:01:01"
    assert records["hash-4"]["timeleft"] == "01:01:01"


async def test_timeleft_string_spans_supported_and_normalized(
    monkeypatch, async_app_client
):
    setup(
        monkeypatch,
        [
            entry(1, status=[2], timeleft="00:05:00"),  # already canonical
            entry(2, status=[2], timeleft="1.02:03:04"),  # with day prefix
            entry(3, status=[2], timeleft=" 00:30:00 "),  # surrounding space
            entry(4, status=[2], timeleft="0.05:00:00"),  # zero days dropped
        ],
    )
    res = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    records = {r["downloadId"]: r for r in res.json()["records"]}
    assert records["hash-1"]["timeleft"] == "00:05:00"
    assert records["hash-2"]["timeleft"] == "1.02:03:04"
    assert records["hash-3"]["timeleft"] == "00:30:00"
    assert records["hash-4"]["timeleft"] == "05:00:00"


async def test_invalid_timeleft_values_are_omitted(monkeypatch, async_app_client):
    setup(
        monkeypatch,
        [
            entry(1, status=[2], timeleft="300"),  # bare number, not a span
            entry(2, status=[2], timeleft="5:30"),  # malformed span
            entry(3, status=[2], timeleft="-00:05:00"),  # negative
            entry(4, status=[2], timeleft="00:75:00"),  # invalid minutes
            entry(5, status=[2], timeleft=True),  # bool
            entry(6, status=[2], timeleft=-5),  # negative seconds
            entry(7, status=[2], timeleft=float("nan")),  # non-finite
            entry(8, status=[2], timeleft=float("inf")),  # non-finite
        ],
    )
    res = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    records = res.json()["records"]
    assert res.json()["totalRecords"] == 8  # rows survive; the field is dropped
    for record in records:
        assert "timeleft" not in record


# --- estimated completion time ----------------------------------------------


async def test_estimated_completion_time_normalized_to_utc(
    monkeypatch, async_app_client
):
    setup(
        monkeypatch,
        [
            entry(1, status=[2], estimatedCompletionTime="2026-12-30T12:00:00Z"),
            entry(2, status=[2], estimatedCompletionTime="2026-12-30T14:00:00+02:00"),
            entry(3, status=[2], estimatedCompletionTime="2026-12-30T12:00:00+00:00"),
        ],
    )
    res = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    records = {r["downloadId"]: r for r in res.json()["records"]}
    assert records["hash-1"]["estimatedCompletionTime"] == "2026-12-30T12:00:00Z"
    assert records["hash-2"]["estimatedCompletionTime"] == "2026-12-30T12:00:00Z"
    assert records["hash-3"]["estimatedCompletionTime"] == "2026-12-30T12:00:00Z"


async def test_naive_or_invalid_completion_time_is_omitted(
    monkeypatch, async_app_client
):
    setup(
        monkeypatch,
        [
            entry(1, status=[2], estimatedCompletionTime="2026-12-30T12:00:00"),
            entry(2, status=[2], estimatedCompletionTime="not-a-timestamp"),
            entry(3, status=[2], estimatedCompletionTime=""),
            entry(4, status=[2], estimatedCompletionTime=300),  # non-string
        ],
    )
    res = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    records = res.json()["records"]
    assert res.json()["totalRecords"] == 4
    for record in records:
        assert "estimatedCompletionTime" not in record


# --- speed passthrough -------------------------------------------------------


async def test_speed_passthrough_rejects_invalid(monkeypatch, async_app_client):
    setup(
        monkeypatch,
        [
            entry(1, status=[2], speed=0),  # zero is a real rate
            entry(2, status=[2], speed=1024.5),  # floats pass through
            entry(3, status=[2], speed=-1),  # negative
            entry(4, status=[2], speed=float("nan")),  # non-finite
            entry(5, status=[2], speed=float("inf")),  # non-finite
        ],
    )
    res = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    records = {r["downloadId"]: r for r in res.json()["records"]}
    assert res.json()["totalRecords"] == 5
    assert records["hash-1"]["speed"] == 0
    assert records["hash-2"]["speed"] == 1024.5
    assert "speed" not in records["hash-3"]
    assert "speed" not in records["hash-4"]
    assert "speed" not in records["hash-5"]


# --- multi-episode association ---------------------------------------------


async def test_multi_episode_hash_gets_distinct_ids(monkeypatch, async_app_client):
    # One season-pack hash spanning several episodes -> one record per episode,
    # each with its own stable id and episode association.
    def pack_row(episode):
        return {
            "infoHash": "pack",
            "showSlug": "tvdb42",
            "season": 1,
            "episode": episode,
            "releaseName": "pack",
            "size": 1000,
            "providerType": "nzb",
            "clientStatus": {"status": [2]},
            "actionDate": fresh_action_date(),
        }

    setup(monkeypatch, [pack_row(1), pack_row(2), pack_row(3)])
    res = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    records = res.json()["records"]
    assert res.json()["totalRecords"] == 3
    assert len({r["id"] for r in records}) == 3  # distinct stable ids
    assert len({r["downloadId"] for r in records}) == 1  # same hash
    assert len({r["episodeId"] for r in records}) == 3  # distinct episodes
    assert len({r["seasonNumber"] for r in records}) == 1


# --- download handler config ------------------------------------------------


async def test_download_handler_config_accepts_both_casings():
    from gorgontarget.routes import medusa_queue as mq

    lower = {"postprocessing": {"downloadHandler": {"enabled": True, "frequency": 5}}}
    upper = {"postProcessing": {"downloadHandler": {"enabled": True, "frequency": 9}}}
    assert mq.download_handler_config(lower).get("frequency") == 5
    assert mq.download_handler_config(upper).get("frequency") == 9
    assert mq.download_handler_config({}) == {}
    assert mq.download_handler_config(None) == {}


async def test_handler_disabled_under_either_casing_returns_501(
    monkeypatch, async_app_client
):
    conf = {"postProcessing": {"downloadHandler": {"enabled": False}}}
    setup(monkeypatch, [], config=conf)
    res = await async_app_client.get("/api/v3/queue", headers=HEADERS)
    assert res.status_code == 501


async def test_queue_status_errors_false_without_failures(monkeypatch, async_app_client):
    setup(monkeypatch, [entry(1, status=[2]), entry(2, status=[128])])
    status = await async_app_client.get("/api/v3/queue/status", headers=HEADERS)
    assert status.json()["errors"] is False