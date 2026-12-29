import secrets
import threading
import time
from collections import OrderedDict
from contextvars import ContextVar
from urllib.parse import urlsplit, urlunsplit

from fastapi import HTTPException

_MAX = 16384
_TTL = 86400
_ASSETS = ("poster", "banner", "fanart")
_LOCK = threading.Lock()
_BY_COMBO = OrderedDict()
_BY_TOKEN = OrderedDict()
artwork_context = ContextVar("artwork_context", default=None)


def _drop(combo, token):
    _BY_COMBO.pop(combo, None)
    _BY_TOKEN.pop(token, None)


def _purge(now):
    while _BY_TOKEN:
        _, (combo, exp) = next(iter(_BY_TOKEN.items()))
        if exp > now:
            break
        _BY_TOKEN.popitem(last=False)
        _BY_COMBO.pop(combo, None)


def _grant(key, series_id, asset):
    with _LOCK:
        now = time.monotonic()
        _purge(now)
        combo = (key, str(series_id), asset)
        if combo in _BY_COMBO:
            token, _ = _BY_COMBO[combo]
            return token
        if len(_BY_TOKEN) >= _MAX:
            old_token, (old_combo, _) = next(iter(_BY_TOKEN.items()))
            _drop(old_combo, old_token)
        token = secrets.token_urlsafe(24)
        exp = now + _TTL
        _BY_TOKEN[token] = (combo, exp)
        _BY_COMBO[combo] = (token, exp)
        return token


def resolve_ticket(ticket, series_id, asset):
    with _LOCK:
        now = time.monotonic()
        _purge(now)
        entry = _BY_TOKEN.get(ticket)
        if entry is None:
            raise HTTPException(status_code=401, detail="Invalid ticket")
        combo, _ = entry
        if combo[1] != str(series_id) or combo[2] != asset:
            raise HTTPException(status_code=401, detail="Invalid ticket")
        return combo[0]


def build_sonarr_images(series_id, api_key=""):
    ctx = artwork_context.get()
    images = []
    for asset in _ASSETS:
        relative = f"/MediaCover/{series_id}/{asset}.jpg"
        if ctx:
            relative += "?ticket=" + _grant(ctx[0], series_id, asset)
        remote_url = ctx[1].rstrip("/") + relative if ctx else relative
        images.append({"coverType": asset, "url": relative, "remoteUrl": remote_url})
    return images


def origin_for(request):
    raw = str(request.base_url).rstrip("/")
    parts = urlsplit(raw)
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise HTTPException(status_code=400, detail="Invalid origin")
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    scheme = "https" if proto == "https" else (parts.scheme or "http")
    return urlunsplit((scheme, parts.netloc, "", "", ""))
