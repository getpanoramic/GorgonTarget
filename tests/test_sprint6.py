"""Mocked regression tests for Sprint 6 Sonarr v3 config routes.

Covers the nine authenticated GETs: /config/naming/examples, the three
/qualitydefinition routes, /config/indexer, /config/indexer/{id},
/config/importlist/{id}, /tag/{id}, /tag/detail and /tag/detail/{id}.
"""

from unittest.mock import AsyncMock, patch

import pytest

K = "testkey"
AUTH = {"X-Api-Key": K}

# Medusa-style naming patterns; translate_naming_tokens maps them to Sonarr
# tokens before the examples renderer consumes them.
NAMING_CONFIG = {
    "postProcessing": {
        "renameEpisodes": True,
        "naming": {
            "pattern": "%SN - S%0SE%0E - %EN",
            "patternAirByDate": "%SN - %A-D - %EN",
            "patternAnime": "%QN - %Y %SN S%SE%E",
            "multiEp": 1,
        },
    }
}

# Medusa consts.qualities payload.  Value 0 and the combined value 65536 are
# excluded by the shared routes.library.values filter, exactly as for
# /qualityprofile.
QUALITIES_CONFIG = {
    "consts": {
        "qualities": {
            "values": [
                {"value": 0, "key": "none", "name": "None"},
                {"value": 1, "key": "unknown", "name": "Unknown"},
                {"value": 7, "key": "sdtv", "name": "SDTV"},
                {"value": 13, "key": "hdtv-1080p", "name": "HDTV-1080p"},
                {"value": 20, "key": "webdl-1080p", "name": "WEBDL-1080p"},
                {"value": 65536, "key": "any", "name": "Any"},
            ]
        }
    }
}

# Sonarr NamingConfigController.GetExamples contract: one JSON object with
# exactly these keys, all string values, in this order.
EXAMPLE_KEYS = [
    "singleEpisodeExample",
    "multiEpisodeExample",
    "dailyEpisodeExample",
    "animeEpisodeExample",
    "animeMultiEpisodeExample",
    "seriesFolderExample",
    "seasonFolderExample",
    "specialsFolderExample",
]


@pytest.mark.asyncio
@patch("gorgontarget.routes.config.MedusaClient")
async def test_naming_examples_render_translated_formats(mock_client_class, async_app_client):
    mock_client = AsyncMock()
    mock_client_class.return_value = mock_client
    mock_client.get_system_config.return_value = NAMING_CONFIG

    response = await async_app_client.get("/api/v3/config/naming/examples", headers=AUTH)
    assert response.status_code == 200
    examples = response.json()

    # Single JSON object with exactly the eight contract keys, all strings.
    assert isinstance(examples, dict)
    assert list(examples.keys()) == EXAMPLE_KEYS
    assert all(isinstance(value, str) for value in examples.values())

    # Translated Medusa tokens rendered against the deterministic sample.
    # Multi-episode examples use the distinct episode 2-3 range (S01E02-03).
    assert examples["singleEpisodeExample"] == "Gorgon Sample - S01E02 - Sample Episode"
    assert examples["multiEpisodeExample"] == "Gorgon Sample - S01E02-03 - Sample Episode"
    assert examples["dailyEpisodeExample"] == "Gorgon Sample - 2021-03-04 - Sample Episode"
    assert examples["animeEpisodeExample"] == "HDTV-1080p - 2021 Gorgon Sample S1E2"
    assert examples["animeMultiEpisodeExample"] == "HDTV-1080p - 2021 Gorgon Sample S1E2-3"
    assert examples["seriesFolderExample"] == "Gorgon Sample"
    assert examples["seasonFolderExample"] == "Season 01"
    assert examples["specialsFolderExample"] == "Specials"

    for value in examples.values():
        # No unresolved Sonarr or Medusa tokens leak into any preview.
        assert "{" not in value
        assert "%" not in value


@pytest.mark.asyncio
@patch("gorgontarget.routes.config.MedusaClient")
async def test_naming_examples_respect_format_overrides(mock_client_class, async_app_client):
    mock_client = AsyncMock()
    mock_client_class.return_value = mock_client
    mock_client.get_system_config.return_value = NAMING_CONFIG

    response = await async_app_client.get(
        "/api/v3/config/naming/examples",
        params={
            "standardEpisodeFormat": "{Series Title} S{season:02}E{episode:02}",
            "dailyEpisodeFormat": "%SN %A-D",
        },
        headers=AUTH,
    )
    assert response.status_code == 200
    examples = response.json()

    # Sonarr-native override renders as given (token translation is a no-op).
    assert examples["singleEpisodeExample"] == "Gorgon Sample S01E02"
    assert examples["multiEpisodeExample"] == "Gorgon Sample S01E02-03"
    # Medusa-style override is translated to Sonarr tokens before rendering.
    assert examples["dailyEpisodeExample"] == "Gorgon Sample 2021-03-04"
    # Untouched fields keep the configured (translated) formats.
    assert examples["animeEpisodeExample"] == "HDTV-1080p - 2021 Gorgon Sample S1E2"
    assert examples["seasonFolderExample"] == "Season 01"


@pytest.mark.asyncio
@patch("gorgontarget.routes.config.MedusaClient")
async def test_naming_examples_support_series_title_token_variants(mock_client_class, async_app_client):
    # The naming translator supports the {Series.Title} and {Series_Title}
    # spellings of the series title token, normalising them to {Series Title}.
    mock_client = AsyncMock()
    mock_client_class.return_value = mock_client
    mock_client.get_system_config.return_value = NAMING_CONFIG

    for token in ("{Series.Title}", "{Series_Title}"):
        response = await async_app_client.get(
            "/api/v3/config/naming/examples",
            params={"standardEpisodeFormat": token + " - S{season:02}E{episode:02}"},
            headers=AUTH,
        )
        assert response.status_code == 200, token
        examples = response.json()
        assert examples["singleEpisodeExample"] == "Gorgon Sample - S01E02", token
        assert examples["multiEpisodeExample"] == "Gorgon Sample - S01E02-03", token


@pytest.mark.asyncio
@patch("gorgontarget.routes.config.MedusaClient")
async def test_naming_examples_accepts_documented_inert_params(mock_client_class, async_app_client):
    # Spec parameters that GorgonTarget accepts but never lets change the
    # previews (documented adapter limitation) must not break the request.
    mock_client = AsyncMock()
    mock_client_class.return_value = mock_client
    mock_client.get_system_config.return_value = {"main": {}}

    response = await async_app_client.get(
        "/api/v3/config/naming/examples",
        params={
            "renameEpisodes": "false",
            "replaceIllegalCharacters": "true",
            "colonReplacementFormat": "1",
            "customColonReplacementFormat": "-",
            "multiEpisodeStyle": "2",
            "id": "1",
            "resourceName": "NamingConfig",
        },
        headers=AUTH,
    )
    assert response.status_code == 200
    examples = response.json()
    # Defaults from the empty Medusa config still render the sample.
    assert examples["singleEpisodeExample"] == "Gorgon Sample - S01E02 - Sample Episode"
    assert examples["multiEpisodeExample"] == "Gorgon Sample - S01E02-03 - Sample Episode"
    assert examples["dailyEpisodeExample"] == "Gorgon Sample - 2021-03-04 - Sample Episode"


@pytest.mark.asyncio
@patch("gorgontarget.routes.config.MedusaClient")
async def test_quality_definition_list_reuses_medusa_consts(mock_client_class, async_app_client):
    mock_client = AsyncMock()
    mock_client_class.return_value = mock_client
    mock_client.get_system_config.return_value = QUALITIES_CONFIG

    response = await async_app_client.get("/api/v3/qualitydefinition", headers=AUTH)
    assert response.status_code == 200
    data = response.json()

    # Ids match the shared library.values filter: 0 and combined values out.
    assert [item["id"] for item in data] == [1, 7, 13, 20]
    for item in data:
        assert set(item) == {
            "id",
            "quality",
            "title",
            "weight",
            "minSize",
            "maxSize",
            "preferredSize",
        }
        assert item["quality"] == {"id": item["id"], "name": item["title"]}
        assert item["weight"] == 1
        # No invented Medusa size policies.
        assert item["minSize"] is None
        assert item["maxSize"] is None
        assert item["preferredSize"] is None


@pytest.mark.asyncio
@patch("gorgontarget.routes.config.MedusaClient")
async def test_quality_definition_by_id_matches_consts(mock_client_class, async_app_client):
    mock_client = AsyncMock()
    mock_client_class.return_value = mock_client
    mock_client.get_system_config.return_value = QUALITIES_CONFIG

    response = await async_app_client.get("/api/v3/qualitydefinition/13", headers=AUTH)
    assert response.status_code == 200
    data = response.json()
    assert data["id"] == 13
    assert data["quality"]["name"] == "HDTV-1080p"
    assert data["title"] == "HDTV-1080p"

    # Unknown ids 404, including excluded and non-numeric ones.
    for path in (
        "/api/v3/qualitydefinition/999",
        "/api/v3/qualitydefinition/0",
        "/api/v3/qualitydefinition/65536",
        "/api/v3/qualitydefinition/abc",
    ):
        response = await async_app_client.get(path, headers=AUTH)
        assert response.status_code == 404, path


@pytest.mark.asyncio
async def test_quality_definition_limits_static_route(async_app_client):
    # "limits" must not be swallowed by /qualitydefinition/{id}: the static
    # route is registered first and answers without any Medusa call.
    response = await async_app_client.get("/api/v3/qualitydefinition/limits", headers=AUTH)
    assert response.status_code == 200
    data = response.json()
    # Sonarr QualityDefinitionLimits.cs constants: min = 0, max = 1000.
    assert data == {"min": 0, "max": 1000}
    assert isinstance(data["min"], int)
    assert isinstance(data["max"], int)


@pytest.mark.asyncio
@patch("gorgontarget.routes.config.MedusaClient")
async def test_config_indexer_base_route_returns_provider_array(mock_client_class, async_app_client):
    # Legacy contract: the collection route returns the Medusa indexer
    # provider array (id, name, enabled), not the Sonarr singleton.
    mock_client = AsyncMock()
    mock_client_class.return_value = mock_client
    mock_client.get_system_config.return_value = {
        "indexers": {
            "indexers": {"tvdb": {"id": 1, "enabled": True}, "tvmaze": {"id": 3, "enabled": False}}
        }
    }

    response = await async_app_client.get("/api/v3/config/indexer", headers=AUTH)
    assert response.status_code == 200
    data = response.json()
    assert len(data) == 2
    assert {"id": 1, "name": "tvdb", "enabled": True} in data
    assert {"id": 3, "name": "tvmaze", "enabled": False} in data

    # Missing or empty indexer sections yield an empty array, never an error.
    mock_client.get_system_config.return_value = {}
    response = await async_app_client.get("/api/v3/config/indexer", headers=AUTH)
    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.asyncio
@patch("gorgontarget.routes.config.MedusaClient")
async def test_config_indexer_singleton_uses_usenet_retention(mock_client_class, async_app_client):
    mock_client = AsyncMock()
    mock_client_class.return_value = mock_client
    mock_client.get_system_config.return_value = {
        "search": {"general": {"usenetRetention": "30", "apiKey": "super-secret"}}
    }

    response = await async_app_client.get("/api/v3/config/indexer/1", headers=AUTH)
    assert response.status_code == 200
    data = response.json()
    # Sonarr IndexerConfigResource singleton (id 1); retention mirrors Medusa
    # search.general.usenetRetention with safe integer coercion.
    assert data == {
        "id": 1,
        "minimumAge": 0,
        "retention": 30,
        "maximumSize": 0,
        "rssSyncInterval": 0,
    }
    # Secrets from the Medusa config are never echoed.
    assert "super-secret" not in response.text

    # Missing retention falls back to 0.
    mock_client.get_system_config.return_value = {}
    response = await async_app_client.get("/api/v3/config/indexer/1", headers=AUTH)
    assert response.status_code == 200
    assert response.json()["retention"] == 0

    # Non-numeric retention also falls back to 0.
    mock_client.get_system_config.return_value = {
        "search": {"general": {"usenetRetention": "abc"}}
    }
    response = await async_app_client.get("/api/v3/config/indexer/1", headers=AUTH)
    assert response.status_code == 200
    assert response.json()["retention"] == 0

    # Only the singleton id 1 resolves; every other id 404s.
    for path in (
        "/api/v3/config/indexer/2",
        "/api/v3/config/indexer/999",
        "/api/v3/config/indexer/abc",
    ):
        response = await async_app_client.get(path, headers=AUTH)
        assert response.status_code == 404, path


@pytest.mark.asyncio
async def test_config_importlist_by_id_matches_disabled_singleton(async_app_client):
    base = await async_app_client.get("/api/v3/config/importlist", headers=AUTH)
    assert base.status_code == 200
    assert base.json() == {"id": 1, "listSyncLevel": "disabled", "listSyncTag": 0}

    by_id = await async_app_client.get("/api/v3/config/importlist/1", headers=AUTH)
    assert by_id.status_code == 200
    assert by_id.json() == base.json()

    for path in ("/api/v3/config/importlist/2", "/api/v3/config/importlist/abc"):
        response = await async_app_client.get(path, headers=AUTH)
        assert response.status_code == 404, path


@pytest.mark.asyncio
async def test_tag_routes_are_truthful_empty(async_app_client):
    # Medusa has no tags: empty collections, 404 for every id, no simulation.
    response = await async_app_client.get("/api/v3/tag", headers=AUTH)
    assert response.status_code == 200
    assert response.json() == []

    response = await async_app_client.get("/api/v3/tag/detail", headers=AUTH)
    assert response.status_code == 200
    assert response.json() == []

    for path in (
        "/api/v3/tag/1",
        "/api/v3/tag/999",
        "/api/v3/tag/abc",
        "/api/v3/tag/detail/1",
        "/api/v3/tag/detail/999",
    ):
        response = await async_app_client.get(path, headers=AUTH)
        assert response.status_code == 404, path


@pytest.mark.asyncio
async def test_sprint6_routes_require_auth(async_app_client):
    paths = [
        "/api/v3/config/naming/examples",
        "/api/v3/qualitydefinition",
        "/api/v3/qualitydefinition/1",
        "/api/v3/qualitydefinition/limits",
        "/api/v3/config/indexer",
        "/api/v3/config/indexer/1",
        "/api/v3/config/importlist/1",
        "/api/v3/tag/1",
        "/api/v3/tag/detail",
        "/api/v3/tag/detail/1",
    ]
    for path in paths:
        response = await async_app_client.get(path)
        assert response.status_code == 401, path
        assert "Missing API Key" in response.json()["detail"]