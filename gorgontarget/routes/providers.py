"""Sonarr-compatible download client and indexer routes.

Read-only projections of Medusa's provider and client responses, plus the
indexer mutations backed by Medusa's actual provider create, delete, and test
handlers.  Raw provider settings and credentials are never returned.
"""

import re
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Body, Depends, HTTPException, Request

from ..backend import api, request, stable
from ..utils import get_medusa_key

router = APIRouter(prefix="/api/v3", dependencies=[Depends(get_medusa_key)])

_TORRENT_METHODS = {
    "blackhole": ("blackhole", "Blackhole", "BlackholeSettings"),
    "deluge": ("deluge", "Deluge", "DelugeSettings"),
    "qbittorrent": ("qbittorrent", "qBittorrent", "QBittorrentSettings"),
    "rtorrent": ("rtorrent", "rTorrent", "RTorrentSettings"),
    "transmission": ("transmission", "Transmission", "TransmissionSettings"),
    "utorrent": ("utorrent", "uTorrent", "UTorrentSettings"),
    "putio": ("putio", "PutIO", "PutIOSettings"),
}

_TORRENT_CONFIG_KEYS = frozenset(
    {
        "customUrl",
        "minseed",
        "minleech",
        "ratio",
        "digest",
        "hash",
        "passkey",
        "pin",
        "pid",
        "confirmed",
        "ranked",
        "sorting",
        "freeleech",
        "cookies",
        "titleTag",
    }
)

_INDEXER_KIND_ALIASES = {
    "newznab": "newznab",
    "newznabprovider": "newznab",
    "newznabsettings": "newznab",
    "newznabindexer": "newznab",
    "torznab": "torznab",
    "torznabprovider": "torznab",
    "torznabsettings": "torznab",
    "torznabindexer": "torznab",
}

_EXPLICIT_KIND_KEYS = (
    "subType",
    "sub_type",
    "providerType",
    "provider_type",
    "type",
    "manager",
    "implementation",
    "implementationName",
    "implementation_name",
    "configContract",
    "config_contract",
)


def _payload_object(value):
    if isinstance(value, dict) and isinstance(value.get("data"), dict):
        if "torrents" not in value and "nzb" not in value:
            return value["data"]
    if not isinstance(value, dict):
        raise HTTPException(502, "Invalid Medusa config/clients response")
    return value


def _payload_list(value):
    if isinstance(value, dict):
        for name in ("providers", "data", "items"):
            if isinstance(value.get(name), list):
                return value[name]
    if not isinstance(value, list):
        raise HTTPException(502, "Invalid Medusa providers response")
    return value


def _flag(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return False


def _strict_flag(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1", "yes", "on"):
            return True
        if lowered in ("false", "0", "no", "off"):
            return False
    return None


def _present(mapping, keys):
    if not isinstance(mapping, dict):
        return False
    for name in keys:
        value = mapping.get(name)
        if value is not None and value is not False and value != "":
            return True
    return False


def _safe_name(raw, fallback):
    name = raw.get("name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    return fallback


def _provider_identity(raw):
    for name in ("id", "name"):
        value = raw.get(name)
        if isinstance(value, (str, int)) and not isinstance(value, bool):
            value = str(value).strip()
            if value:
                return value
    return None


def _medusa_provider_id(raw):
    """Return an explicit saved Medusa provider id, never a name fallback."""
    if not isinstance(raw, dict):
        return None
    value = raw.get("id")
    if isinstance(value, (str, int)) and not isinstance(value, bool):
        value = str(value).strip()
        if value:
            return value
    return None


def _provider_enabled(raw):
    config = raw.get("config")
    if isinstance(config, dict) and "enabled" in config:
        return _flag(config.get("enabled"))
    return _flag(raw.get("enabled"))


def _provider_priority(raw):
    value = raw.get("priority")
    if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 50:
        return value
    return 25


def _provider_class(raw):
    config = raw.get("config") if isinstance(raw.get("config"), dict) else {}
    hint_parts = []
    for name in ("type", "subType", "manager", "implementation", "id", "name"):
        value = raw.get(name)
        if isinstance(value, str):
            hint_parts.append(value.lower())
    hint = " ".join(hint_parts)
    protocol = raw.get("protocol")
    protocol = protocol.strip().lower() if isinstance(protocol, str) else ""
    if protocol not in ("torrent", "usenet", "unknown"):
        protocol = ""

    if "torznab" in hint:
        return "torznab", "Torznab", "TorznabSettings", "torrent"
    if "newznab" in hint:
        return "newznab", "Newznab", "NewznabSettings", "usenet"
    if "torrentrss" in hint or "torrent rss" in hint:
        return "torrentrss", "Torrent RSS", "TorrentRssSettings", "torrent"
    if "prowlarr" in hint:
        return "prowlarr", "Prowlarr", "ProwlarrSettings", protocol or "unknown"
    if any(name in config for name in _TORRENT_CONFIG_KEYS):
        return "torrent", "Torrent", "TorrentSettings", "torrent"
    if protocol:
        return "indexer", "Indexer", "IndexerSettings", protocol
    if "nzb" in hint or "usenet" in hint:
        return "usenet", "Usenet", "UsenetSettings", "usenet"
    if "torrent" in hint:
        return "torrent", "Torrent", "TorrentSettings", "torrent"
    return "indexer", "Indexer", "IndexerSettings", "unknown"


def _normalized_indexer_kind(value):
    if not isinstance(value, str):
        return None
    compact = re.sub(r"[^a-z0-9]", "", value.lower())
    return _INDEXER_KIND_ALIASES.get(compact)


def _explicit_indexer_kind(raw):
    if not isinstance(raw, dict):
        return None
    kinds = set()
    for source in (raw, raw.get("config")):
        if not isinstance(source, dict):
            continue
        for key in _EXPLICIT_KIND_KEYS:
            kind = _normalized_indexer_kind(source.get(key))
            if kind:
                kinds.add(kind)
    if len(kinds) == 1:
        return next(iter(kinds))
    return None


def _requested_indexer_kind(payload):
    if not isinstance(payload, dict):
        return None
    kinds = set()
    for key in (
        "implementation",
        "implementationName",
        "implementation_name",
        "configContract",
        "config_contract",
        "subType",
        "sub_type",
    ):
        kind = _normalized_indexer_kind(payload.get(key))
        if kind:
            kinds.add(kind)
    if len(kinds) == 1:
        return next(iter(kinds))
    return None


def _explicit_non_default(raw):
    seen = set()
    for source in (raw, raw.get("config") if isinstance(raw, dict) else None):
        if not isinstance(source, dict):
            continue
        for key in ("default", "isDefault", "is_default"):
            if key not in source:
                continue
            value = _strict_flag(source.get(key))
            if value is None:
                return False
            seen.add(value)
    return seen == {False}


def _indexer_resource(raw, schema=False, kind=None):
    identity = _provider_identity(raw)
    if identity is None:
        return None
    if kind == "torznab":
        implementation, implementation_name, config_contract, protocol = (
            "torznab",
            "Torznab",
            "TorznabSettings",
            "torrent",
        )
    elif kind == "newznab":
        implementation, implementation_name, config_contract, protocol = (
            "newznab",
            "Newznab",
            "NewznabSettings",
            "usenet",
        )
    else:
        implementation, implementation_name, config_contract, protocol = _provider_class(raw)
    enabled = False if schema else _provider_enabled(raw)
    name = _safe_name(raw, identity)
    # Only Sonarr-shaped, non-secret keys are emitted.  Raw provider config,
    # URLs, credentials, and arbitrary field values are deliberately dropped.
    return {
        "id": 0 if schema else stable("indexer:" + identity),
        "name": name,
        "fields": [],
        "implementationName": implementation_name,
        "implementation": implementation,
        "configContract": config_contract,
        "infoLink": None,
        "message": None,
        "tags": [],
        "presets": [],
        "enableRss": enabled,
        "enableAutomaticSearch": enabled,
        "enableInteractiveSearch": enabled,
        "supportsRss": True,
        "supportsSearch": True,
        "protocol": protocol,
        "priority": 25 if schema else _provider_priority(raw),
        "seasonSearchMaximumSingleEpisodeAge": 0,
        "downloadClientId": 0,
    }


def _indexer_schema_resource(raw):
    return _indexer_resource(raw, schema=True)


def _torrent_implementation(method):
    if isinstance(method, str):
        chosen = _TORRENT_METHODS.get(method.strip().lower())
        if chosen:
            return chosen
    return "torrent", "Torrent", "TorrentSettings"


def _download_client_resource(
    ident, name, implementation, implementation_name, config_contract, protocol, enabled, priority
):
    # Drop raw client settings entirely: hosts, usernames, passwords and API
    # keys never enter a response or a field value.
    return {
        "id": ident,
        "name": name,
        "fields": [],
        "implementationName": implementation_name,
        "implementation": implementation,
        "configContract": config_contract,
        "infoLink": None,
        "message": None,
        "tags": [],
        "presets": [],
        "enable": bool(enabled),
        "protocol": protocol,
        "priority": priority,
        "removeCompletedDownloads": False,
        "removeFailedDownloads": False,
    }


def _download_clients(clients, schema=False):
    clients = _payload_object(clients)
    torrents = clients.get("torrents") if isinstance(clients.get("torrents"), dict) else {}
    nzb = clients.get("nzb") if isinstance(clients.get("nzb"), dict) else {}
    nzbget = nzb.get("nzbget") if isinstance(nzb.get("nzbget"), dict) else {}
    sabnzbd = nzb.get("sabnzbd") if isinstance(nzb.get("sabnzbd"), dict) else {}

    resources = []
    if schema:
        if isinstance(clients.get("torrents"), dict):
            implementation, implementation_name, contract = _torrent_implementation(
                torrents.get("method")
            )
            resources.append(
                _download_client_resource(
                    0,
                    implementation_name,
                    implementation,
                    implementation_name,
                    contract,
                    "torrent",
                    False,
                    1,
                )
            )
        if isinstance(clients.get("nzb"), dict):
            if isinstance(nzb.get("nzbget"), dict):
                resources.append(
                    _download_client_resource(
                        0,
                        "NZBGet",
                        "nzbget",
                        "NZBGet",
                        "NZBGetSettings",
                        "usenet",
                        False,
                        2,
                    )
                )
            if isinstance(nzb.get("sabnzbd"), dict):
                resources.append(
                    _download_client_resource(
                        0,
                        "SABnzbd",
                        "sabnzbd",
                        "SABnzbd",
                        "SABnzbdSettings",
                        "usenet",
                        False,
                        3,
                    )
                )
        return resources

    torrents_enabled = _flag(torrents.get("enabled"))
    if torrents_enabled or _present(torrents, ("host", "rpcUrl", "username", "password")):
        implementation, implementation_name, contract = _torrent_implementation(
            torrents.get("method")
        )
        resources.append(
            _download_client_resource(
                stable("downloadclient:torrent"),
                implementation_name,
                implementation,
                implementation_name,
                contract,
                "torrent",
                torrents_enabled,
                1,
            )
        )

    nzb_enabled = _flag(nzb.get("enabled"))
    method = nzb.get("method").strip().lower() if isinstance(nzb.get("method"), str) else ""
    nzbget_present = _present(nzbget, ("host", "username", "password"))
    sabnzbd_present = _present(sabnzbd, ("host", "username", "password", "apiKey"))
    include_nzbget = nzbget_present or (
        nzb_enabled and ("nzbget" in method or (not method and not sabnzbd_present))
    )
    include_sabnzbd = sabnzbd_present or (
        nzb_enabled and ("sab" in method or (not method and not nzbget_present))
    )

    if include_nzbget:
        resources.append(
            _download_client_resource(
                stable("downloadclient:nzbget"),
                "NZBGet",
                "nzbget",
                "NZBGet",
                "NZBGetSettings",
                "usenet",
                nzb_enabled,
                2,
            )
        )
    if include_sabnzbd:
        resources.append(
            _download_client_resource(
                stable("downloadclient:sabnzbd"),
                "SABnzbd",
                "sabnzbd",
                "SABnzbd",
                "SABnzbdSettings",
                "usenet",
                nzb_enabled,
                3,
            )
        )
    return resources


def _indexer_entries(rows):
    entries = []
    for raw in rows:
        if not isinstance(raw, dict):
            raise HTTPException(502, "Invalid Medusa provider entry")
        resource = _indexer_resource(raw)
        if resource is not None:
            entries.append((raw, resource))
    return entries


async def _medusa_indexers(key):
    rows = _payload_list(await api(key, "GET", "providers"))
    entries = _indexer_entries(rows)
    return rows, [resource for _, resource in entries]


def _saved_indexer(rows, ident):
    matches = [
        (raw, resource) for raw, resource in _indexer_entries(rows) if resource["id"] == ident
    ]
    if not matches:
        raise HTTPException(404, "Indexer not found")
    if len(matches) > 1:
        raise HTTPException(409, "Ambiguous indexer identifier")
    return matches[0]


async def _medusa_download_clients(key):
    clients = await api(key, "GET", "config/clients")
    return clients, _download_clients(clients)


def _deletable_indexer(raw):
    kind = _explicit_indexer_kind(raw)
    provider_id = _medusa_provider_id(raw)
    if kind not in ("newznab", "torznab") or provider_id is None:
        raise HTTPException(400, "Only saved custom newznab or torznab indexers can be deleted")
    if not _explicit_non_default(raw):
        raise HTTPException(400, "Deleting default or unverified indexers is not supported")
    return kind, provider_id


async def _delete_medusa_indexer(key, target):
    kind, provider_id = target
    response = await request(
        key,
        "DELETE",
        "/api/v2/providers/{}/{}".format(kind, quote(provider_id, safe="")),
    )
    if not 200 <= response.status_code < 300:
        raise HTTPException(502, "Medusa rejected the indexer deletion")


async def _test_medusa_indexer(key, provider_id):
    # This Medusa handler can return plain text, so use request() directly
    # instead of api(), which insists on JSON.
    response = await request(
        key,
        "POST",
        "/api/v2/providers/internal/operation",
        json={"type": "TESTPROVIDER", "providerId": provider_id},
    )
    if not 200 <= response.status_code < 300:
        raise HTTPException(502, "Medusa rejected the indexer test")


def _created_indexer_raw(value):
    if isinstance(value, dict):
        result = value.get("result")
        if isinstance(result, dict):
            return result
        data = value.get("data")
        if isinstance(data, dict):
            nested = data.get("result")
            if isinstance(nested, dict):
                return nested
            if isinstance(data.get("provider"), dict):
                return data["provider"]
            if "id" in data or "name" in data:
                return data
        if isinstance(value.get("provider"), dict):
            return value["provider"]
        if "id" in value or "name" in value:
            return value
    raise HTTPException(502, "Invalid Medusa provider response")


def _create_indexer_values(payload):
    if not isinstance(payload, dict):
        raise HTTPException(400, "Invalid indexer request")
    name = payload.get("name")
    if not isinstance(name, str) or not name.strip():
        raise HTTPException(400, "Indexer name is required")
    fields = payload.get("fields")
    if not isinstance(fields, list):
        raise HTTPException(400, "Indexer fields are required")

    values = {}
    for field in fields:
        if not isinstance(field, dict):
            raise HTTPException(400, "Invalid indexer field")
        field_name = field.get("name")
        if field_name not in ("baseUrl", "apiKey"):
            continue
        if field_name in values:
            raise HTTPException(400, "Duplicate indexer field: " + field_name)
        value = field.get("value")
        if not isinstance(value, str) or not value.strip():
            raise HTTPException(400, "Indexer field {} is required".format(field_name))
        values[field_name] = value.strip()

    if "baseUrl" not in values or "apiKey" not in values:
        raise HTTPException(400, "Indexer fields baseUrl and apiKey are required")
    parsed = urlsplit(values["baseUrl"])
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise HTTPException(400, "Indexer baseUrl must be an absolute http or https URL")
    return name.strip(), values["baseUrl"], values["apiKey"]


def _bulk_indexer_ids(payload):
    if not isinstance(payload, dict):
        raise HTTPException(400, "Invalid bulk indexer request")
    raw_ids = payload.get("ids")
    if not isinstance(raw_ids, list) or not raw_ids:
        raise HTTPException(400, "Indexer ids are required")
    ids = []
    for value in raw_ids:
        if isinstance(value, bool) or not isinstance(value, int):
            raise HTTPException(400, "Indexer ids must be integers")
        if value not in ids:
            ids.append(value)
    return ids


# ---- Download clients ----------------------------------------------------


def _key(request):
    """Use the caller's API key only for Medusa's Authorization header."""
    key = request.headers.get("x-api-key") or request.headers.get("x-medusa-api-key")
    if not key:
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith(("bearer ", "apikey ")):
            key = auth[7:].strip()
    if not key:
        key = request.query_params.get("apikey") or request.query_params.get("api_key") or ""
    return key.strip()


@router.get("/downloadclient")
async def list_download_clients(request: Request):
    _, resources = await _medusa_download_clients(_key(request))
    return resources


@router.post("/downloadclient")
async def create_download_client(forceSave: bool = False):
    raise HTTPException(501, "Creating download clients is not supported")


@router.get("/downloadclient/schema")
async def download_client_schema(request: Request):
    clients = await api(_key(request), "GET", "config/clients")
    return _download_clients(clients, schema=True)


# Only these stable ids are mutable, and only through the ``enabled`` flag.
_TORRENT_CLIENT_ID = stable("downloadclient:torrent")
_NZB_CLIENT_IDS = {
    stable("downloadclient:nzbget"): "nzbget",
    stable("downloadclient:sabnzbd"): "sabnzbd",
}


async def _toggle_body(request):
    """Read a mutation body; only an ``enable`` boolean is ever accepted."""
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "Request body must be valid JSON")
    if not isinstance(body, dict):
        raise HTTPException(400, "Request body must be a JSON object")
    unknown = sorted(k for k in body if k not in ("enable", "id", "ids"))
    if unknown:
        raise HTTPException(400, "Unsupported field(s) for mutation: {}".format(", ".join(unknown)))
    if not isinstance(body.get("enable"), bool):
        raise HTTPException(400, "enable must be a boolean")
    return body


def _resolve_targets(clients, ids):
    """Validate every id before any write and map it to a config key."""
    if not ids:
        raise HTTPException(400, "No download client ids supplied")
    nzb = clients.get("nzb") if isinstance(clients.get("nzb"), dict) else {}
    method = nzb.get("method")
    method = method.strip().lower() if isinstance(method, str) else ""
    keys = []
    for ident in ids:
        if isinstance(ident, bool) or not isinstance(ident, int):
            raise HTTPException(400, "Download client ids must be integers")
        if ident == _TORRENT_CLIENT_ID:
            target = "torrents"
        elif ident in _NZB_CLIENT_IDS:
            implementation = _NZB_CLIENT_IDS[ident]
            if not nzb:
                raise HTTPException(404, "NZB download client is not configured")
            selected = (implementation == "nzbget" and "nzbget" in method) or (
                implementation == "sabnzbd" and "sab" in method
            )
            if not selected:
                raise HTTPException(
                    409,
                    "Only the currently selected NZB method can be toggled (selected: {})".format(
                        method or "none"
                    ),
                )
            target = "nzb"
        else:
            raise HTTPException(404, "Download client not found")
        if target not in keys:
            keys.append(target)
    return keys


async def _patch_enabled(key, targets, enable):
    """Toggle ``enabled`` for exactly ``targets`` and verify the result."""
    payload = {"clients": {}}
    for name in targets:
        payload["clients"][name] = {"enabled": enable}
    await api(key, "PATCH", "config/main", json=payload)
    clients = await api(key, "GET", "config/clients")
    obj = _payload_object(clients)
    for name in targets:
        section = obj.get(name)
        if not isinstance(section, dict) or _flag(section.get("enabled")) != enable:
            raise HTTPException(502, "Medusa did not apply the download client update")
    return clients


@router.put("/downloadclient/bulk")
async def bulk_update_download_clients(request: Request, forceSave: bool = False):
    body = await _toggle_body(request)
    if "id" in body:
        raise HTTPException(400, "id is not valid for a bulk update")
    ids = body.get("ids")
    if not isinstance(ids, list):
        raise HTTPException(400, "ids must be a list of download client ids")
    key = _key(request)
    clients = await api(key, "GET", "config/clients")
    targets = _resolve_targets(_payload_object(clients), ids)
    clients = await _patch_enabled(key, targets, body["enable"])
    wanted = set(ids)
    return [r for r in _download_clients(clients) if r["id"] in wanted]


@router.delete("/downloadclient/bulk")
async def bulk_delete_download_clients():
    raise HTTPException(501, "Bulk deleting download clients is not supported")


@router.post("/downloadclient/test")
async def test_download_client(forceTest: bool = False):
    # Medusa exposes no download client test endpoint.
    raise HTTPException(501, "Testing download clients is not supported")


@router.post("/downloadclient/testall")
async def test_all_download_clients():
    # Medusa exposes no download client test endpoint.
    raise HTTPException(501, "Testing all download clients is not supported")


@router.post("/downloadclient/action/{name}")
async def download_client_action(name: str):
    raise HTTPException(501, "Download client actions are not supported")


@router.get("/downloadclient/{id}")
async def get_download_client(id: int, request: Request):
    _, resources = await _medusa_download_clients(_key(request))
    for resource in resources:
        if resource["id"] == id:
            return resource
    raise HTTPException(404, "Download client not found")


@router.put("/downloadclient/{id}")
async def update_download_client(id: int, request: Request, forceSave: bool = False):
    body = await _toggle_body(request)
    if "ids" in body:
        raise HTTPException(400, "ids is not valid for a single download client update")
    if "id" in body and str(body["id"]) != str(id):
        raise HTTPException(400, "Path id does not match body id")
    key = _key(request)
    clients = await api(key, "GET", "config/clients")
    targets = _resolve_targets(_payload_object(clients), [id])
    clients = await _patch_enabled(key, targets, body["enable"])
    for resource in _download_clients(clients):
        if resource["id"] == id:
            return resource
    raise HTTPException(404, "Download client not found")


@router.delete("/downloadclient/{id}")
async def delete_download_client(id: int):
    raise HTTPException(501, "Deleting download clients is not supported")


# ---- Indexers ------------------------------------------------------------


@router.get("/indexer")
async def list_indexers(key: str = Depends(get_medusa_key)):
    _, resources = await _medusa_indexers(key)
    return resources


@router.post("/indexer")
async def create_indexer(
    payload: dict = Body(...), forceSave: bool = False, key: str = Depends(get_medusa_key)
):
    kind = _requested_indexer_kind(payload)
    if kind not in ("newznab", "torznab"):
        raise HTTPException(400, "Only newznab and torznab indexers are supported")
    name, base_url, api_key = _create_indexer_values(payload)
    created = await api(
        key,
        "POST",
        "providers/" + kind,
        json={"name": name, "url": base_url, "apikey": api_key},
    )
    raw = _created_indexer_raw(created)
    resource = _indexer_resource(raw, kind=kind)
    if resource is None:
        raise HTTPException(502, "Invalid Medusa provider response")
    return resource


@router.get("/indexer/schema")
async def indexer_schema(key: str = Depends(get_medusa_key)):
    rows = _payload_list(await api(key, "GET", "providers"))
    resources = []
    for raw in rows:
        if not isinstance(raw, dict):
            raise HTTPException(502, "Invalid Medusa provider entry")
        resource = _indexer_schema_resource(raw)
        if resource is not None:
            resources.append(resource)
    return resources


@router.put("/indexer/bulk")
async def bulk_update_indexers():
    raise HTTPException(501, "Bulk updating indexers is not supported")


@router.delete("/indexer/bulk")
async def bulk_delete_indexers(payload: dict = Body(...), key: str = Depends(get_medusa_key)):
    ids = _bulk_indexer_ids(payload)
    rows = _payload_list(await api(key, "GET", "providers"))
    targets = []
    for ident in ids:
        raw, _ = _saved_indexer(rows, ident)
        targets.append(_deletable_indexer(raw))
    for target in targets:
        await _delete_medusa_indexer(key, target)
    return None


@router.post("/indexer/test")
async def test_indexer(
    payload: dict = Body(...), forceTest: bool = False, key: str = Depends(get_medusa_key)
):
    ident = payload.get("id") if isinstance(payload, dict) else None
    if isinstance(ident, bool) or not isinstance(ident, int):
        raise HTTPException(400, "A saved indexer id is required")
    rows = _payload_list(await api(key, "GET", "providers"))
    raw, _ = _saved_indexer(rows, ident)
    provider_id = _medusa_provider_id(raw)
    if provider_id is None:
        raise HTTPException(400, "Indexer has no saved Medusa provider id")
    await _test_medusa_indexer(key, provider_id)
    return None


@router.post("/indexer/testall")
async def test_all_indexers(key: str = Depends(get_medusa_key)):
    rows = _payload_list(await api(key, "GET", "providers"))
    targets = []
    for raw in rows:
        if not isinstance(raw, dict):
            raise HTTPException(502, "Invalid Medusa provider entry")
        if not _provider_enabled(raw):
            continue
        provider_id = _medusa_provider_id(raw)
        if provider_id is None:
            raise HTTPException(400, "Enabled indexer has no saved Medusa provider id")
        if provider_id not in targets:
            targets.append(provider_id)
    for provider_id in targets:
        await _test_medusa_indexer(key, provider_id)
    return None


@router.post("/indexer/action/{name}")
async def indexer_action(name: str):
    raise HTTPException(501, "Indexer actions are not supported")


@router.get("/indexer/{id}")
async def get_indexer(id: int, key: str = Depends(get_medusa_key)):
    _, resources = await _medusa_indexers(key)
    for resource in resources:
        if resource["id"] == id:
            return resource
    raise HTTPException(404, "Indexer not found")


@router.put("/indexer/{id}")
async def update_indexer(id: int, forceSave: bool = False):
    raise HTTPException(501, "Updating indexers is not supported")


@router.delete("/indexer/{id}")
async def delete_indexer(id: int, key: str = Depends(get_medusa_key)):
    rows = _payload_list(await api(key, "GET", "providers"))
    raw, _ = _saved_indexer(rows, id)
    target = _deletable_indexer(raw)
    await _delete_medusa_indexer(key, target)
    return None
