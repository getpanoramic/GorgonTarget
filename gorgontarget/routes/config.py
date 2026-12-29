import re
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from ..client import MedusaClient
from ..utils import get_medusa_key
from .config_resources import (
    find_quality_definition,
    indexer_config_data,
    naming_examples,
    quality_definition_limits,
    quality_definitions,
)

router = APIRouter()


async def get_medusa_client(api_key: str = Depends(get_medusa_key)):
    return MedusaClient(api_key)


def _ui_data():
    return {
        "id": 1,
        "firstDayOfWeek": 1,
        "calendarWeekColumnHeader": None,
        "shortDateFormat": None,
        "longDateFormat": None,
        "timeFormat": None,
        "showRelativeDates": True,
        "enableColorImpairedMode": True,
        "theme": None,
        "uiLanguage": 1,
    }


@router.get("/api/v3/config/ui", dependencies=[Depends(get_medusa_key)])
async def get_config_ui():
    return _ui_data()


@router.get("/api/v3/config/ui/{id}", dependencies=[Depends(get_medusa_key)])
async def get_config_ui_by_id(id: str):
    if not _is_default_singleton(id):
        raise HTTPException(status_code=404, detail="Resource not found")
    return _ui_data()


def _host_data(config):
    main = config.get("main", {})
    web_interface = main.get("webInterface", {})
    logs = main.get("logs", {})
    git = main.get("git", {})

    # Map Medusa config to the Sonarr host config schema. No credentials are
    # returned: passwords, API keys and certificate secrets stay nulled out.
    return {
        "id": 1,
        "bindAddress": web_interface.get("host"),
        "port": web_interface.get("port"),
        "sslPort": web_interface.get("port") if web_interface.get("httpsEnable") else 0,
        "enableSsl": web_interface.get("httpsEnable", False),
        "launchBrowser": main.get("launchBrowser", False),
        "authenticationMethod": "basic" if web_interface.get("username") else "none",
        "authenticationRequired": "enabled" if web_interface.get("username") else "disabled",
        "analyticsEnabled": True,
        "username": web_interface.get("username"),
        "password": None,
        "passwordConfirmation": None,
        "logLevel": "info",
        "logSizeLimit": logs.get("size", 20),
        "consoleLogLevel": "info",
        "branch": git.get("branch") or "master",
        "apiKey": None,
        "sslCertPath": web_interface.get("httpsCert"),
        "sslCertPassword": None,
        "urlBase": main.get("webRoot"),
        "instanceName": "GorgonTarget",
        "applicationUrl": None,
        "updateAutomatically": main.get("autoUpdate", False),
        "updateMechanism": "builtIn",
        "updateScriptPath": None,
        "proxyEnabled": bool(main.get("proxySetting")),
        "proxyType": "http",
        "proxyHostname": None,
        "proxyPort": 0,
        "proxyUsername": None,
        "proxyPassword": None,
        "proxyBypassFilter": None,
        "proxyBypassLocalAddresses": True,
        "certificateValidation": "enabled",
        "backupFolder": None,
        "backupInterval": 0,
        "backupRetention": 0,
        "trustCgnatIpAddresses": True,
    }


@router.get("/api/v3/config/host")
async def get_config_host(client: MedusaClient = Depends(get_medusa_client)):
    config = await client.get_system_config()
    return _host_data(config)


@router.get("/api/v3/config/host/{id}")
async def get_config_host_by_id(id: str, client: MedusaClient = Depends(get_medusa_client)):
    if not _is_default_singleton(id):
        raise HTTPException(status_code=404, detail="Resource not found")
    config = await client.get_system_config()
    return _host_data(config)


@router.get("/api/v3/config/indexer", dependencies=[Depends(get_medusa_key)])
async def get_config_indexer(client: MedusaClient = Depends(get_medusa_client)):
    # Legacy contract: the collection route returns the Medusa indexer
    # provider array (id, name, enabled) expected by older clients.  The
    # Sonarr IndexerConfigResource singleton lives at /config/indexer/{id}.
    config = await client.get_system_config()
    indexers = config.get("indexers", {}).get("indexers", {})
    return [
        {"id": data.get("id"), "name": name, "enabled": data.get("enabled")}
        for name, data in indexers.items()
    ]


@router.get("/api/v3/config/indexer/{id}", dependencies=[Depends(get_medusa_key)])
async def get_config_indexer_by_id(id: str, client: MedusaClient = Depends(get_medusa_client)):
    # Singleton lookup only: never resolves against the provider array.
    if not _is_default_singleton(id):
        raise HTTPException(status_code=404, detail="Resource not found")
    config = await client.get_system_config()
    # Retention mirrors Medusa search.general.usenetRetention (safe integer
    # fallback 0); no provider entries, fields or secrets are ever included.
    return indexer_config_data(config)


def _get_postprocessing(config):
    """Return the post-processing section from a Medusa config payload.

    Medusa returns the section as camelCase ``postProcessing``; older payloads
    and fixtures use snake_case ``postprocessing``. CamelCase is preferred when
    both are present. Never returns None.
    """
    if not isinstance(config, dict):
        return {}
    postprocessing = config.get("postProcessing")
    if postprocessing is None:
        postprocessing = config.get("postprocessing")
    return postprocessing or {}


def _download_client_config_data(config):
    """GET /api/v3/config/downloadclient - singleton download client config."""
    postprocessing = _get_postprocessing(config)
    return {
        "id": 1,
        "downloadClientWorkingFolders": None,
        "enableCompletedDownloadHandling": bool(postprocessing.get("processAutomatically", False)),
        "autoRedownloadFailed": False,
        "autoRedownloadFailedFromInteractiveSearch": False,
    }


@router.get("/api/v3/config/downloadclient")
async def get_config_downloadclient(client: MedusaClient = Depends(get_medusa_client)):
    config = await client.get_system_config()
    return _download_client_config_data(config)


@router.get("/api/v3/config/downloadclient/{id}")
async def get_config_downloadclient_by_id(id: str, client: MedusaClient = Depends(get_medusa_client)):
    if not _is_default_singleton(id):
        raise HTTPException(status_code=404, detail="Resource not found")
    config = await client.get_system_config()
    # /{id} is the same singleton as the collection endpoint: never provider
    # details, never fields, never secrets.
    return _download_client_config_data(config)


def _importlist_config_data():
    # Medusa has no import-list concept; return a truthful disabled singleton
    # matching Sonarr's ImportListConfigResource.
    return {"id": 1, "listSyncLevel": "disabled", "listSyncTag": 0}


@router.get("/api/v3/config/importlist", dependencies=[Depends(get_medusa_key)])
async def get_config_importlist():
    return _importlist_config_data()


@router.get("/api/v3/config/importlist/{id}", dependencies=[Depends(get_medusa_key)])
async def get_config_importlist_by_id(id: str):
    # Same disabled singleton as the collection endpoint; nothing is synced
    # and no tag is ever assigned.
    if not _is_default_singleton(id):
        raise HTTPException(status_code=404, detail="Resource not found")
    return _importlist_config_data()


@router.get("/api/v3/qualitydefinition")
async def get_quality_definitions(client: MedusaClient = Depends(get_medusa_client)):
    # Ids reuse routes.library.values so they match /qualityprofile exactly;
    # sizes stay null because Medusa defines no size policies.
    config = await client.get_system_config()
    return quality_definitions(config)


@router.get("/api/v3/qualitydefinition/limits", dependencies=[Depends(get_medusa_key)])
async def get_quality_definition_limits():
    # Registered before /qualitydefinition/{id}: "limits" is a static route.
    # The bounds are the Sonarr adapter's defaults only (MB); GorgonTarget
    # never enforces size policies.
    return quality_definition_limits()


@router.get("/api/v3/qualitydefinition/{id}")
async def get_quality_definition_by_id(
    id: str, client: MedusaClient = Depends(get_medusa_client)
):
    try:
        ident = int(id)
    except (TypeError, ValueError):
        raise HTTPException(status_code=404, detail="Resource not found")
    config = await client.get_system_config()
    item = find_quality_definition(config, ident)
    if item is None:
        raise HTTPException(status_code=404, detail="Resource not found")
    return item


@router.get(
    "/api/v3/importlistexclusion/paged", dependencies=[Depends(get_medusa_key)]
)
async def get_import_list_exclusions(page: int = Query(1), pageSize: int = Query(50)):
    # No genuine import-list exclusions are available from Medusa.
    return {
        "page": page,
        "pageSize": pageSize,
        "sortKey": None,
        "sortDirection": "default",
        "totalRecords": 0,
        "records": [],
    }


@router.get("/api/v3/customfilter")
async def get_custom_filters():
    return [{"id": 1, "type": None, "label": None, "filters": [{}]}]


@router.get("/api/v3/customformat")
async def get_custom_formats():
    return []


@router.get("/api/v3/remotepathmapping")
async def get_remote_path_mappings(client: MedusaClient = Depends(get_medusa_client)):
    # Requires custom logic to translate Medusa's path storage
    config = await client.get_system_config()
    postproc = _get_postprocessing(config)
    return [
        {
            "id": 1,
            "host": "localhost",
            "remotePath": postproc.get("showDownloadDir", "/downloads"),
            "localPath": postproc.get("showDownloadDir", "/downloads"),
        }
    ]


@router.get("/api/v3/metadata")
async def get_metadata():
    return [
        {
            "id": 1,
            "name": None,
            "fields": [
                {
                    "order": 1,
                    "name": None,
                    "label": None,
                    "unit": None,
                    "helpText": None,
                    "helpTextWarning": None,
                    "helpLink": None,
                    "value": None,
                    "type": None,
                    "advanced": True,
                    "selectOptions": [{"value": 1, "name": None, "order": 1, "hint": None}],
                    "selectOptionsProviderAction": None,
                    "section": None,
                    "hidden": None,
                    "privacy": "normal",
                    "placeholder": None,
                    "isFloat": True,
                }
            ],
            "implementationName": None,
            "implementation": None,
            "configContract": None,
            "infoLink": None,
            "message": {"message": None, "type": "info"},
            "tags": [],
            "presets": [],
            "enable": True,
        }
    ]


@router.get("/api/v3/autotagging")
async def get_autotagging():
    return [
        {
            "id": 1,
            "name": None,
            "removeTagsAutomatically": True,
            "tags": [],
            "specifications": [
                {
                    "id": 1,
                    "name": None,
                    "implementation": None,
                    "implementationName": None,
                    "negate": True,
                    "required": True,
                    "fields": [
                        {
                            "order": 1,
                            "name": None,
                            "label": None,
                            "unit": None,
                            "helpText": None,
                            "helpTextWarning": None,
                            "helpLink": None,
                            "value": None,
                            "type": None,
                            "advanced": True,
                            "selectOptions": [{"value": 1, "name": None, "order": 1, "hint": None}],
                            "selectOptionsProviderAction": None,
                            "section": None,
                            "hidden": None,
                            "privacy": "normal",
                            "placeholder": None,
                            "isFloat": True,
                        }
                    ],
                }
            ],
        }
    ]


@router.get("/api/v3/notification")
async def get_notifications(client: MedusaClient = Depends(get_medusa_client)):
    # Map to Medusa's notification settings
    await client.get_system_config()
    # Medusa notifications are usually structured within the config
    return [
        {
            "id": 1,
            "name": "Medusa-Global-Notifications",
            "enable": True,
            "implementation": "Default",
            "fields": [{"name": "enabled", "value": True}],
        }
    ]


def _is_default_singleton(id_value: str) -> bool:
    """Sonarr v3 exposes these configuration singletons at id 1."""
    try:
        return int(id_value) == 1
    except (TypeError, ValueError):
        return id_value == "1"


def _to_int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# Medusa naming tokens translated to their Sonarr v3 equivalents.
# Sorted by length (longest first) in translate_naming_tokens so that longer
# tokens such as %SN and %EN are replaced before the %S/%E they contain.
# Sonarr's {Air-Date} is already correct and is intentionally not mapped.
_NAMING_TOKEN_REPLACEMENTS = (
    ("%S.N", "{Series Title}"),
    ("%S_N", "{Series Title}"),
    ("%SN", "{Series Title}"),
    ("%0S", "{season:00}"),
    ("%0E", "{episode:00}"),
    ("%EN", "{Episode Title}"),
    ("%A-D", "{Air-Date}"),
    ("%QN", "{quality}"),
    ("%S", "{season}"),
    ("%E", "{episode}"),
    ("%Y", "{year}"),
    ("%M", "{month}"),
    ("%D", "{day}"),
    # Sonarr-native series-title spellings accepted by the naming translator.
    ("{Series.Title}", "{Series Title}"),
    ("{Series_Title}", "{Series Title}"),
)


def translate_naming_tokens(pattern: str) -> str:
    """Translate Medusa naming pattern tokens to Sonarr v3 equivalents.

    Tokens are applied longest first so %SN wins over %S and %EN wins over %E.
    Sonarr tokens such as {Air-Date} and {season:02} already present in the
    pattern are preserved as-is.
    """
    if not pattern:
        return pattern
    result = pattern
    for medusa_token, sonarr_token in sorted(
        _NAMING_TOKEN_REPLACEMENTS, key=lambda item: len(item[0]), reverse=True
    ):
        result = re.sub(re.escape(medusa_token), sonarr_token, result, flags=re.IGNORECASE)
    return result


def _naming_data(config):
    postprocessing = _get_postprocessing(config)
    naming = postprocessing.get("naming", {}) or {}
    default_standard = "{Series Title} - S{season:02}E{episode:02} - {Episode Title}"
    default_daily = "{Series Title} - {Air-Date} - {Episode Title}"
    default_anime = "{Series Title} - S{season:02}E{episode:02} - {Episode Title}"
    return {
        "id": 1,
        "renameEpisodes": bool(postprocessing.get("renameEpisodes", True)),
        "replaceIllegalCharacters": True,
        "colonReplacementFormat": 0,
        "customColonReplacementFormat": None,
        "multiEpisodeStyle": _to_int(naming.get("multiEp"), 0),
        "standardEpisodeFormat": translate_naming_tokens(
            naming.get("pattern") or default_standard
        ),
        "dailyEpisodeFormat": translate_naming_tokens(
            naming.get("patternAirByDate") or default_daily
        ),
        "animeEpisodeFormat": translate_naming_tokens(
            naming.get("patternAnime") or default_anime
        ),
        "seriesFolderFormat": "{Series Title}",
        "seasonFolderFormat": "Season {season:02}",
        "specialsFolderFormat": "Specials",
    }


@router.get("/api/v3/naming")
async def get_naming(client: MedusaClient = Depends(get_medusa_client)):
    """Legacy /api/v3/naming alias, backed by Medusa postProcessing.naming patterns."""
    config = await client.get_system_config()
    return _naming_data(config)


@router.get("/api/v3/config/naming")
async def get_config_naming(client: MedusaClient = Depends(get_medusa_client)):
    config = await client.get_system_config()
    return _naming_data(config)


@router.get("/api/v3/config/naming/examples", dependencies=[Depends(get_medusa_key)])
async def get_naming_examples(
    renameEpisodes: Optional[bool] = Query(None),
    replaceIllegalCharacters: Optional[bool] = Query(None),
    colonReplacementFormat: Optional[int] = Query(None),
    customColonReplacementFormat: Optional[str] = Query(None),
    multiEpisodeStyle: Optional[int] = Query(None),
    standardEpisodeFormat: Optional[str] = Query(None),
    dailyEpisodeFormat: Optional[str] = Query(None),
    animeEpisodeFormat: Optional[str] = Query(None),
    seriesFolderFormat: Optional[str] = Query(None),
    seasonFolderFormat: Optional[str] = Query(None),
    specialsFolderFormat: Optional[str] = Query(None),
    id: Optional[int] = Query(None),
    resourceName: Optional[str] = Query(None),
    client: MedusaClient = Depends(get_medusa_client),
):
    """GET /api/v3/config/naming/examples - deterministic naming previews.

    Registered before /config/naming/{id} so "examples" is not treated as an
    id.  The response mirrors Sonarr's NamingConfigController.GetExamples: a
    single JSON object with exactly the eight string-valued example keys
    (singleEpisodeExample ... specialsFolderExample), each rendered against a
    fixed local sample series (config_resources.NAMING_EXAMPLE_SAMPLE); no
    files are ever accessed.  Multi-episode examples render the episode 2-3
    range (e.g. S01E02-03).  String format overrides are respected - they
    are translated from Medusa tokens first, so both Medusa-style (%SN) and
    Sonarr-native ({Series Title}, {Series.Title}, {Series_Title}) overrides
    work.  renameEpisodes,
    replaceIllegalCharacters, colonReplacementFormat,
    customColonReplacementFormat, multiEpisodeStyle, id and resourceName are
    accepted for UI compatibility but never change the previews: examples
    always show the configured rename result (documented adapter limitation).
    """
    config = await client.get_system_config()
    base = _naming_data(config)
    overrides = {}
    for field, value in (
        ("standardEpisodeFormat", standardEpisodeFormat),
        ("dailyEpisodeFormat", dailyEpisodeFormat),
        ("animeEpisodeFormat", animeEpisodeFormat),
        ("seriesFolderFormat", seriesFolderFormat),
        ("seasonFolderFormat", seasonFolderFormat),
        ("specialsFolderFormat", specialsFolderFormat),
    ):
        if value:
            overrides[field] = translate_naming_tokens(value)
    return naming_examples(base, overrides)


@router.get("/api/v3/config/naming/{id}")
async def get_config_naming_by_id(id: str, client: MedusaClient = Depends(get_medusa_client)):
    if not _is_default_singleton(id):
        raise HTTPException(status_code=404, detail="Resource not found")
    config = await client.get_system_config()
    return _naming_data(config)


def _mediamanagement_data(config):
    postprocessing = _get_postprocessing(config)
    download_handler = postprocessing.get("downloadHandler", {}) or {}
    return {
        "id": 1,
        "autoUnmonitorPreviouslyDownloadedEpisodes": False,
        "recycleBin": None,
        "recycleBinCleanupDays": 0,
        "downloadPropersAndRepacks": "doNotPrefer",
        "createEmptySeriesFolders": bool(postprocessing.get("createMissingShowDirs", False)),
        "deleteEmptyFolders": False,
        "fileDate": "none",
        "rescanAfterRefresh": "never",
        "setPermissionsLinux": False,
        "chmodFolder": None,
        "chownGroup": None,
        "episodeTitleRequired": "never",
        "skipFreeSpaceCheckWhenImporting": False,
        "minimumFreeSpaceWhenImporting": 0,
        "copyUsingHardlinks": False,
        "useScriptImport": bool(postprocessing.get("extraScripts")),
        "scriptImportPath": None,
        "importExtraFiles": False,
        "extraFileExtensions": None,
        "enableMediaInfo": bool(download_handler.get("checkStreams", False)),
    }


@router.get("/api/v3/config/mediamanagement")
async def get_config_mediamanagement(client: MedusaClient = Depends(get_medusa_client)):
    config = await client.get_system_config()
    return _mediamanagement_data(config)


@router.get("/api/v3/config/mediamanagement/{id}")
async def get_config_mediamanagement_by_id(
    id: str, client: MedusaClient = Depends(get_medusa_client)
):
    if not _is_default_singleton(id):
        raise HTTPException(status_code=404, detail="Resource not found")
    config = await client.get_system_config()
    return _mediamanagement_data(config)


@router.get("/api/v3/delayprofile")
async def get_delay_profiles(client: MedusaClient = Depends(get_medusa_client)):
    config = await client.get_system_config()
    search = config.get("search", {})
    return [
        {
            "id": 1,
            "enableUsenet": True,
            "enableTorrent": True,
            "usenetDelay": 0,
            "torrentDelay": search.get("backlogDays", 0),
            "order": 1,
        }
    ]


# Registered before /tag/{id}: "detail" is a static route.
@router.get("/api/v3/tag/detail", dependencies=[Depends(get_medusa_key)])
async def get_tag_details():
    # Medusa has no tags: truthful empty collection, never simulated.
    return []


@router.get("/api/v3/tag/detail/{id}", dependencies=[Depends(get_medusa_key)])
async def get_tag_detail_by_id(id: str):
    # No tags exist, so every id is absent; tag usage is never simulated.
    raise HTTPException(status_code=404, detail="Resource not found")


@router.get("/api/v3/tag/{id}", dependencies=[Depends(get_medusa_key)])
async def get_tag_by_id(id: str):
    # Medusa has no tags: no id can resolve and nothing is simulated.
    raise HTTPException(status_code=404, detail="Resource not found")


@router.get("/api/v3/tag", dependencies=[Depends(get_medusa_key)])
async def get_tags():
    # No genuine tags are available from Medusa; return a truthful empty collection.
    return []


@router.get("/api/v3/languageprofile")
async def get_language_profiles(client: MedusaClient = Depends(get_medusa_client)):
    config = await client.get_system_config()
    subtitles = config.get("subtitles", {})
    wanted_langs = subtitles.get("wantedLanguages", [])

    # Map Medusa's wantedLanguages to the requested schema
    languages = []
    for i, lang in enumerate(wanted_langs):
        languages.append(
            {"id": i + 1, "language": {"id": i + 1, "name": lang.get("name")}, "allowed": True}
        )

    return [
        {
            "id": 1,
            "name": "Default Language Profile",
            "upgradeAllowed": True,
            "cutoff": {"id": 1, "name": "English"},
            "languages": languages,
        }
    ]
