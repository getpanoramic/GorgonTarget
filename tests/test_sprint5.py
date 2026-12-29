"""Mocked regression tests for Sprint 5 Sonarr v3 config routes and audit fixes."""

from unittest.mock import AsyncMock, patch

import pytest

from gorgontarget.backend import stable

K = "testkey"
AUTH = {"X-Api-Key": K}

POSTPROCESSING = {
    "postProcessing": {
        "renameEpisodes": False,
        "processAutomatically": True,
        "createMissingShowDirs": True,
        "extraScripts": ["/scripts/import.py"],
        "downloadHandler": {"checkStreams": True},
        "naming": {
            "pattern": "{Series Title} - S{season:02}E{episode:02} - {Episode Title}",
            "patternAirByDate": "{Series Title} - {Air-Date} - {Episode Title}",
            "patternAnime": "{Series Title} - S{season:02}E{episode:02} - {Episode Title}",
            "multiEp": 1,
        },
    }
}


LOWERCASE_POSTPROCESSING = {
    "postprocessing": {
        "renameEpisodes": True,
        "naming": {
            "pattern": "{Series Title} - S{season:02}E{episode:02} - {Episode Title}",
        },
    }
}


def _mock_config_route(module, config):
    mock_client = AsyncMock()
    mock_client.get_system_config.return_value = config
    patcher = patch(module + ".MedusaClient", return_value=mock_client)
    patcher.start()
    return mock_client


@pytest.mark.asyncio
@patch("gorgontarget.routes.config.MedusaClient")
async def test_config_naming_uses_medusa_naming_patterns(mock_client_class, async_app_client):
    mock_client = AsyncMock()
    mock_client_class.return_value = mock_client
    mock_client.get_system_config.return_value = POSTPROCESSING

    response = await async_app_client.get("/api/v3/config/naming", headers=AUTH)
    assert response.status_code == 200
    data = response.json()
    assert data["id"] == 1
    assert data["renameEpisodes"] is False
    assert data["multiEpisodeStyle"] == 1
    assert data["standardEpisodeFormat"] == "{Series Title} - S{season:02}E{episode:02} - {Episode Title}"
    # {Air-Date} is already the Sonarr equivalent and is preserved as-is.
    assert data["dailyEpisodeFormat"] == "{Series Title} - {Air-Date} - {Episode Title}"
    assert data["animeEpisodeFormat"] == "{Series Title} - S{season:02}E{episode:02} - {Episode Title}"
    assert data["seriesFolderFormat"] == "{Series Title}"
    assert data["seasonFolderFormat"] == "Season {season:02}"
    assert data["specialsFolderFormat"] == "Specials"


@pytest.mark.asyncio
@patch("gorgontarget.routes.config.MedusaClient")
async def test_config_naming_respects_rename_episodes_false(mock_client_class, async_app_client):
    config = dict(POSTPROCESSING)
    config["postProcessing"]["renameEpisodes"] = False
    mock_client = AsyncMock()
    mock_client_class.return_value = mock_client
    mock_client.get_system_config.return_value = config

    response = await async_app_client.get("/api/v3/config/naming", headers=AUTH)
    assert response.status_code == 200
    assert response.json()["renameEpisodes"] is False


@pytest.mark.asyncio
@patch("gorgontarget.routes.config.MedusaClient")
async def test_config_naming_lowercase_postprocessing_fallback(mock_client_class, async_app_client):
    # Snake_case postprocessing must still be read (camelCase is preferred when
    # both are present, but lowercase is a valid fallback).
    mock_client = AsyncMock()
    mock_client_class.return_value = mock_client
    mock_client.get_system_config.return_value = LOWERCASE_POSTPROCESSING

    response = await async_app_client.get("/api/v3/config/naming", headers=AUTH)
    assert response.status_code == 200
    data = response.json()
    assert data["renameEpisodes"] is True
    assert data["standardEpisodeFormat"] == "{Series Title} - S{season:02}E{episode:02} - {Episode Title}"


@pytest.mark.asyncio
@patch("gorgontarget.routes.config.MedusaClient")
async def test_config_naming_camel_case_rename_episodes_false(mock_client_class, async_app_client):
    # CamelCase postProcessing (as Medusa returns it) with renameEpisodes False.
    config = dict(POSTPROCESSING)
    config["postProcessing"]["renameEpisodes"] = False
    mock_client = AsyncMock()
    mock_client_class.return_value = mock_client
    mock_client.get_system_config.return_value = config

    response = await async_app_client.get("/api/v3/config/naming", headers=AUTH)
    assert response.status_code == 200
    assert response.json()["renameEpisodes"] is False


@pytest.mark.asyncio
@patch("gorgontarget.routes.config.MedusaClient")
async def test_config_naming_translates_medusa_tokens(mock_client_class, async_app_client):
    # Medusa % tokens translate to Sonarr equivalents, longest token first
    # (%SN before %S, %EN before %E), and {Air-Date} is preserved as-is.
    config = {
        "postProcessing": {
            "renameEpisodes": True,
            "naming": {
                "pattern": "%SN - S%0SE%0E - %EN",
                "patternAirByDate": "%SN - %A-D - %EN",
                "patternAnime": "%QN - %Y-%M-%D %SN S%SE%E",
            },
        }
    }
    mock_client = AsyncMock()
    mock_client_class.return_value = mock_client
    mock_client.get_system_config.return_value = config

    response = await async_app_client.get("/api/v3/config/naming", headers=AUTH)
    assert response.status_code == 200
    data = response.json()
    assert data["standardEpisodeFormat"] == (
        "{Series Title} - S{season:00}E{episode:00} - {Episode Title}"
    )
    assert data["dailyEpisodeFormat"] == "{Series Title} - {Air-Date} - {Episode Title}"
    assert data["animeEpisodeFormat"] == "{quality} - {year}-{month}-{day} {Series Title} S{season}E{episode}"


@pytest.mark.asyncio
@patch("gorgontarget.routes.config.MedusaClient")
async def test_config_naming_by_id(mock_client_class, async_app_client):
    mock_client = AsyncMock()
    mock_client_class.return_value = mock_client
    mock_client.get_system_config.return_value = POSTPROCESSING

    response = await async_app_client.get("/api/v3/config/naming/1", headers=AUTH)
    assert response.status_code == 200
    assert response.json()["id"] == 1

    # The legacy alias still works and uses the same Medusa patterns.
    response = await async_app_client.get("/api/v3/naming", headers=AUTH)
    assert response.status_code == 200
    assert response.json()["dailyEpisodeFormat"] == "{Series Title} - {Air-Date} - {Episode Title}"


@pytest.mark.asyncio
@patch("gorgontarget.routes.config.MedusaClient")
async def test_config_naming_unknown_id_404(mock_client_class, async_app_client):
    mock_client = AsyncMock()
    mock_client_class.return_value = mock_client
    mock_client.get_system_config.return_value = POSTPROCESSING

    for path in ("/api/v3/config/naming/2", "/api/v3/config/naming/999", "/api/v3/config/naming/abc"):
        response = await async_app_client.get(path, headers=AUTH)
        assert response.status_code == 404, path


@pytest.mark.asyncio
@patch("gorgontarget.routes.config.MedusaClient")
async def test_config_mediamanagement_singleton(mock_client_class, async_app_client):
    mock_client = AsyncMock()
    mock_client_class.return_value = mock_client
    mock_client.get_system_config.return_value = POSTPROCESSING

    response = await async_app_client.get("/api/v3/config/mediamanagement", headers=AUTH)
    assert response.status_code == 200
    data = response.json()
    assert data["id"] == 1
    assert data["createEmptySeriesFolders"] is True
    assert data["useScriptImport"] is True
    assert data["enableMediaInfo"] is True
    assert data["downloadPropersAndRepacks"] == "doNotPrefer"
    assert data["fileDate"] == "none"
    assert data["rescanAfterRefresh"] == "never"
    assert data["episodeTitleRequired"] == "never"

    response = await async_app_client.get("/api/v3/config/mediamanagement/1", headers=AUTH)
    assert response.status_code == 200
    assert response.json()["id"] == 1

    response = await async_app_client.get("/api/v3/config/mediamanagement/2", headers=AUTH)
    assert response.status_code == 404


@pytest.mark.asyncio
@patch("gorgontarget.routes.config.MedusaClient")
async def test_config_downloadclient_base_singleton_schema(mock_client_class, async_app_client):
    mock_client = AsyncMock()
    mock_client_class.return_value = mock_client
    mock_client.get_system_config.return_value = POSTPROCESSING

    response = await async_app_client.get("/api/v3/config/downloadclient", headers=AUTH)
    assert response.status_code == 200
    data = response.json()
    # Singleton object, not a protocol-keyed mapping.
    assert isinstance(data, dict) and set(data) == {
        "id",
        "downloadClientWorkingFolders",
        "enableCompletedDownloadHandling",
        "autoRedownloadFailed",
        "autoRedownloadFailedFromInteractiveSearch",
    }
    assert data["id"] == 1
    assert data["enableCompletedDownloadHandling"] is True


@pytest.mark.asyncio
@patch("gorgontarget.routes.config.MedusaClient")
async def test_config_downloadclient_singleton_identical_and_no_leaks(mock_client_class, async_app_client):
    config = {
        "postProcessing": {"processAutomatically": True},
        "clients": {
            "torrents": {
                "enabled": True,
                "host": "127.0.0.1",
                "port": 8080,
                "username": "user",
                "password": "s3cret",
                "apiKey": "must-not-leak",
            }
        },
    }
    mock_client = AsyncMock()
    mock_client_class.return_value = mock_client
    mock_client.get_system_config.return_value = config

    # The /{id} singleton must be identical to the collection endpoint.
    base_response = await async_app_client.get("/api/v3/config/downloadclient", headers=AUTH)
    assert base_response.status_code == 200
    by_id_response = await async_app_client.get("/api/v3/config/downloadclient/1", headers=AUTH)
    assert by_id_response.status_code == 200
    assert by_id_response.json() == base_response.json()

    data = by_id_response.json()
    assert data["id"] == 1
    assert data["enableCompletedDownloadHandling"] is True
    assert set(data) == {
        "id",
        "downloadClientWorkingFolders",
        "enableCompletedDownloadHandling",
        "autoRedownloadFailed",
        "autoRedownloadFailedFromInteractiveSearch",
    }

    # No provider details, no fields, and no secrets may leak.
    assert "name" not in data
    assert "implementationName" not in data
    assert "implementation" not in data
    assert "protocol" not in data
    assert "fields" not in data
    assert "enable" not in data
    for value in data.values():
        assert value != "s3cret" and value != "must-not-leak"

    response = await async_app_client.get("/api/v3/config/downloadclient/2", headers=AUTH)
    assert response.status_code == 404


@pytest.mark.asyncio
@patch("gorgontarget.routes.config.MedusaClient")
async def test_config_host_by_id_no_credentials(mock_client_class, async_app_client):
    config = {
        "main": {
            "webInterface": {
                "host": "0.0.0.0",
                "port": 8081,
                "httpsEnable": True,
                "username": "admin",
                "password": "must-not-leak",
                "httpsCert": "/cert.pem",
                "httpsKey": "must-not-leak",
            },
            "logs": {"size": 20},
            "git": {"branch": "master"},
            "autoUpdate": False,
            "proxySetting": "http://proxy",
        }
    }
    mock_client = AsyncMock()
    mock_client_class.return_value = mock_client
    mock_client.get_system_config.return_value = config

    response = await async_app_client.get("/api/v3/config/host/1", headers=AUTH)
    assert response.status_code == 200
    data = response.json()
    assert data["id"] == 1
    assert data["enableSsl"] is True
    # Credentials must never appear in host details.
    assert data["password"] is None
    assert data["apiKey"] is None
    assert data["sslCertPassword"] is None
    assert data["proxyUsername"] is None
    assert data["proxyPassword"] is None

    response = await async_app_client.get("/api/v3/config/host/2", headers=AUTH)
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_config_ui_by_id(async_app_client):
    response = await async_app_client.get("/api/v3/config/ui/1", headers=AUTH)
    assert response.status_code == 200
    data = response.json()
    assert data["id"] == 1
    assert data["uiLanguage"] == 1

    response = await async_app_client.get("/api/v3/config/ui/2", headers=AUTH)
    assert response.status_code == 404


@pytest.mark.asyncio
@patch("gorgontarget.routes.system.MedusaClient")
async def test_system_task_by_id_reuses_stable_scheduler_ids(mock_client_class, async_app_client):
    schedulers = [
        {"key": "DailySearch", "name": "Daily Search", "cycleTime": 1440},
        {"key": "Backlog", "name": "Backlog Search", "cycleTime": 10080},
    ]
    mock_client = AsyncMock()
    mock_client_class.return_value = mock_client
    mock_client.get_system_config.return_value = {"system": {"schedulers": schedulers}}

    response = await async_app_client.get("/api/v3/system/task", headers=AUTH)
    assert response.status_code == 200
    tasks = response.json()
    assert len(tasks) == 2
    expected = [
        {"id": stable(s.get("key")), "name": s["name"], "taskName": s["key"]}
        for s in schedulers
    ]
    assert [{"id": t["id"], "name": t["name"], "taskName": t["taskName"]} for t in tasks] == expected

    daily_id = stable("DailySearch")
    response = await async_app_client.get(f"/api/v3/system/task/{daily_id}", headers=AUTH)
    assert response.status_code == 200
    assert response.json()["name"] == "Daily Search"

    response = await async_app_client.get("/api/v3/system/task/999", headers=AUTH)
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_sprint5_routes_require_auth(async_app_client):
    paths = [
        "/api/v3/config/naming",
        "/api/v3/config/naming/1",
        "/api/v3/config/mediamanagement",
        "/api/v3/config/mediamanagement/1",
        "/api/v3/config/downloadclient",
        "/api/v3/config/downloadclient/1",
        "/api/v3/config/host/1",
        "/api/v3/config/ui/1",
        "/api/v3/config/importlist",
        "/api/v3/tag",
        "/api/v3/importlistexclusion/paged",
        "/api/v3/system/task",
        "/api/v3/system/task/1",
    ]
    for path in paths:
        response = await async_app_client.get(path)
        assert response.status_code == 401, path
        assert "Missing API Key" in response.json()["detail"]


@pytest.mark.asyncio
async def test_tags_are_empty(async_app_client):
    response = await async_app_client.get("/api/v3/tag", headers=AUTH)
    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.asyncio
@patch("gorgontarget.routes.config.MedusaClient")
async def test_config_importlist_is_disabled_singleton(mock_client_class, async_app_client):
    mock_client = AsyncMock()
    mock_client_class.return_value = mock_client
    mock_client.get_system_config.return_value = {"main": {}}

    response = await async_app_client.get("/api/v3/config/importlist", headers=AUTH)
    assert response.status_code == 200
    assert response.json() == {"id": 1, "listSyncLevel": "disabled", "listSyncTag": 0}


@pytest.mark.asyncio
async def test_import_list_exclusions_are_empty(async_app_client):
    response = await async_app_client.get("/api/v3/importlistexclusion/paged", headers=AUTH)
    assert response.status_code == 200
    data = response.json()
    assert data["totalRecords"] == 0
    assert data["records"] == []
