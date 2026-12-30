import json
import math
import re
from datetime import UTC, datetime

from fastapi import HTTPException

from ..backend import api, config, series_id, stable
from .episodes import episode_id

PROTOCOLS = {"nzb": "usenet", "torrent": "torrent"}

# Bit flags mirroring Medusa's ClientStatusEnum
# (medusa/schedulers/download_handler.py). A history row's ``clientStatus``
# carries the OR of every flag the download client currently reports.
SNATCHED = 0
PAUSED = 1
DOWNLOADING = 2
DOWNLOADED = 4
SEEDED = 8
FAILED = 16
ABORTED = 32
EXTRACTING = 64
COMPLETED = 128
POSTPROCESSED = 256
SEEDACTION = 512
REMOVED = 1024

# Actively transferring or extracting (paused is handled separately).
ACTIVE_FLAGS = {DOWNLOADING, EXTRACTING}
# Failed and will not be re-tried automatically (ABORTED) or will be (FAILED).
FAILURE_FLAGS = {FAILED, ABORTED}
# Terminal: post-processed, seed-action taken, or removed from the client.
# These have left the active queue and are never surfaced.
TERMINAL_FLAGS = {POSTPROCESSED, SEEDACTION, REMOVED}

# Mirrors ClientStatus.download_finished: a finished download is COMPLETED, or
# SEEDED only once the client reports progress == 100 (Deluge can flag Seeded
# as soon as the ratio is met, even during a download). DOWNLOADED is not part
# of that definition, so it is never treated as completed here. Active
# (DOWNLOADING/EXTRACTING) flags outrank finished ones; see queue_state.
# Finished (``completed``) and ``failed`` rows are shown for at most this long
# after their Medusa action date so stale history is not resurrected. Active
# and paused rows are never dropped on age; an unparseable action date keeps
# the row (staleness cannot be proven).
DISPLAY_WINDOW_SECONDS = 24 * 3600


def download_handler_config(conf):
    """Return the downloadHandler config dict, tolerating both key casings.

    Medusa serialises this section under ``postprocessing`` while its patch
    API uses ``postProcessing``; accept either so the handler's ``enabled``
    flag and ``frequency`` are always found.
    """
    if not isinstance(conf, dict):
        return {}
    for section in ("postprocessing", "postProcessing"):
        value = conf.get(section)
        if isinstance(value, dict):
            handler = value.get("downloadHandler")
            if isinstance(handler, dict):
                return handler
    return {}


def snapshot_time(conf):
    freq = download_handler_config(conf).get("frequency", 5)
    if type(freq) not in (int, float) or freq <= 0:
        freq = 5
    return freq, datetime.now(UTC)


def action_date(row):
    """Parse Medusa's 14-digit UTC ``actionDate`` to an aware datetime.

    Returns ``None`` for anything malformed (wrong length, non-ASCII/digit,
    or an impossible calendar date) so callers can skip age-based rules.
    """
    text = str(row.get("actionDate"))
    if len(text) != 14 or not (text.isascii() and text.isdigit()):
        return None
    try:
        return datetime.strptime(text, "%Y%m%d%H%M%S").replace(tzinfo=UTC)
    except ValueError:
        return None


def finite_number(value):
    """Whether ``value`` is a real, finite number (bools are not numbers).

    ``math.isfinite`` alone would raise OverflowError on huge ints, so the
    float-only check keeps arbitrarily large (but finite) ints working.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return not isinstance(value, float) or math.isfinite(value)


def client_progress(client):
    """Return ``clientStatus.progress`` as a real 0..100 value, else ``None``.

    Booleans, non-numbers, non-finite values, negatives and values above 100
    are rejected; a missing progress is simply unknown, never assumed to be
    0 or 100.
    """
    if not isinstance(client, dict):
        return None
    progress = client.get("progress")
    if not finite_number(progress):
        return None
    if progress < 0 or progress > 100:
        return None
    return progress


def _aware(now):
    return now if now.tzinfo is not None else now.replace(tzinfo=UTC)


def within_window(row, now):
    """Whether a finished/failed row is recent enough to keep displaying."""
    when = action_date(row)
    if when is None:
        return True  # age unknown: cannot prove staleness, keep the row
    return (_aware(now) - when).total_seconds() <= DISPLAY_WINDOW_SECONDS


def queue_state(row, frequency, now):
    """Resolve one Medusa history row to a Sonarr queue status.

    Precedence mirrors ``ClientStatus.download_finished`` and the download
    handler's own treatment of mixed flags:

    1. terminal (post-processed / seed action / removed) -> hidden;
    2. failed (FAILED or ABORTED) -> ``failed`` (failure first);
    3. active (DOWNLOADING / EXTRACTING) outrank finished flags ->
       ``downloading``, or ``paused`` when PAUSED is also set
       (paused + downloading stays paused);
    4. finished -> ``completed`` only for COMPLETED, or SEEDED with a real
       ``progress == 100`` (seeded alone is not completed);
    5. paused (PAUSED, no active/finished flags) -> ``paused``;
    6. only SNATCHED / no client flags left -> ``queued`` when the history
       action date is fresh enough that the client has not picked the
       release up yet.

    ``completed``/``failed`` results are dropped once older than
    ``DISPLAY_WINDOW_SECONDS``; ``paused``/``downloading``/``queued`` are not.
    Malformed client status (missing, non-list, non-integer members) yields
    ``None`` so the row is skipped instead of crashing the snapshot.
    """
    client = row.get("clientStatus")
    if not isinstance(client, dict):
        client = {}
    status = client.get("status")
    if not isinstance(status, list) or not all(type(s) is int for s in status):
        return None
    flags = set(status)

    if flags & TERMINAL_FLAGS:
        return None

    if flags & FAILURE_FLAGS:
        return "failed" if within_window(row, now) else None

    if flags & ACTIVE_FLAGS:
        return "paused" if PAUSED in flags else "downloading"

    progress = client_progress(client)
    if COMPLETED in flags or (SEEDED in flags and progress == 100):
        return "completed" if within_window(row, now) else None

    if PAUSED in flags:
        return "paused"

    if (
        status not in ([], [SNATCHED])
        or str(row.get("statusName", "")).casefold() != "snatched"
    ):
        return None
    when = action_date(row)
    if when is None:
        return None
    age = (_aware(now) - when).total_seconds()
    freq = frequency if type(frequency) in (int, float) and frequency > 0 else 5
    return "queued" if -60 <= age <= max(10, min(60, 2 * freq)) * 60 else None


def remaining_size(row, size):
    """Expose ``sizeleft`` only from real, bounded upstream data.

    An explicit remaining-bytes value (``sizeleft``) on the row wins. Only
    when that is missing is ``sizeleft`` derived from a genuine
    ``clientStatus.progress`` percentage: ``size * (100 - progress) / 100``,
    kept within ``[0, size]``. Medusa's history currently provides neither,
    so the field is normally absent rather than invented. Booleans, negatives,
    non-numbers and out-of-range values are rejected.
    """
    left = row.get("sizeleft")
    if isinstance(left, int) and not isinstance(left, bool) and 0 <= left <= size:
        return left
    progress = client_progress(row.get("clientStatus"))
    if progress is not None and size > 0:
        derived = int(size * (100 - progress) / 100)
        if 0 <= derived <= size:
            return derived
    return None


# Sonarr QueueResource renders timeleft as a [d.]hh:mm:ss date-span string.
_TIME_SPAN = re.compile(r"(?:(\d+)\.)?(\d{2}):([0-5]\d):([0-5]\d)")


def timeleft_span(value):
    """Render ``timeleft`` as Sonarr's ``[d.]hh:mm:ss`` date-span string.

    Numeric upstream seconds are converted (``300`` -> ``'00:05:00'``, with
    days rolling into the optional ``d.`` prefix); strings must already be a
    ``[d.]hh:mm:ss`` span and are normalized on output. Booleans, negatives,
    non-finite numbers and malformed spans yield ``None`` so the field is
    omitted rather than invented.
    """
    if isinstance(value, (int, float)):
        if not finite_number(value) or value < 0:
            return None
        total = int(value)
    elif isinstance(value, str):
        match = _TIME_SPAN.fullmatch(value.strip())
        if match is None:
            return None
        days, hours, minutes, seconds = (
            int(part or 0) for part in match.groups()
        )
        total = days * 86400 + hours * 3600 + minutes * 60 + seconds
    else:
        return None
    span_days, remainder = divmod(total, 86400)
    span_hours, remainder = divmod(remainder, 3600)
    span_minutes, span_seconds = divmod(remainder, 60)
    if span_days:
        return f"{span_days}.{span_hours:02d}:{span_minutes:02d}:{span_seconds:02d}"
    return f"{span_hours:02d}:{span_minutes:02d}:{span_seconds:02d}"


def completion_time(value):
    """Validate a timezone-aware ISO timestamp and normalize it to UTC.

    Naive timestamps (no offset), malformed strings and non-strings yield
    ``None`` so the field is omitted; a timezone-aware value is converted to
    UTC and rendered ending in ``Z`` (e.g. ``2026-12-30T12:00:00Z``).
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None  # a naive timestamp is not trustworthy upstream data
    return parsed.astimezone(UTC).isoformat().replace("+00:00", "Z")


def optional_progress_fields(client, row):
    """Pass through client-reported progress fields only when real and valid.

    ``timeleft`` is exposed as Sonarr's ``[d.]hh:mm:ss`` date-span string
    (numeric upstream seconds are converted, e.g. ``300`` -> ``'00:05:00'``).
    ``estimatedCompletionTime`` must be a timezone-aware ISO timestamp and is
    normalized to UTC ending in ``Z``. ``speed`` is surfaced exactly as
    reported and only when finite and non-negative; rates are never computed
    or fabricated. Sources are checked client status first, then the history
    row; invalid values are omitted. Medusa's history does not currently
    expose these, so they are normally absent.
    """
    fields = {}
    for source in (client, row):
        if not isinstance(source, dict):
            continue
        if "estimatedCompletionTime" not in fields:
            completion = completion_time(source.get("estimatedCompletionTime"))
            if completion is not None:
                fields["estimatedCompletionTime"] = completion
        if "timeleft" not in fields:
            span = timeleft_span(source.get("timeleft"))
            if span is not None:
                fields["timeleft"] = span
        if "speed" not in fields:
            value = source.get("speed")
            if finite_number(value) and value >= 0:
                fields["speed"] = value
    return fields


async def medusa_snapshot(key):
    """Medusa download history snapshot (Sonarr-compatible rows)."""
    conf = (await config(key)) or {}
    if not download_handler_config(conf).get("enabled"):
        raise HTTPException(501, "Medusa Download Handler disabled or unavailable")
    data = await api(
        key,
        "GET",
        "history",
        params={
            "page": 1,
            "limit": 500,
            "sort": json.dumps([{"field": "date", "type": "desc"}]),
        },
    )
    if not isinstance(data, list):
        raise HTTPException(502, "Medusa history response is not a list")
    frequency, now = snapshot_time(conf)
    out, seen = [], set()
    for row in data:
        if not isinstance(row, dict):
            continue
        h = row.get("infoHash")
        slug = row.get("showSlug")
        season = row.get("season")
        episode = row.get("episode")
        # Blank (empty or whitespace-only) identifiers cannot identify a
        # record, so drop the row outright.
        if (
            not isinstance(h, str)
            or not h.strip()
            or not isinstance(slug, str)
            or not slug.strip()
        ):
            continue
        # Booleans are ints by inheritance but never a real season/episode.
        if (
            isinstance(season, bool)
            or isinstance(episode, bool)
            or not isinstance(season, int)
            or not isinstance(episode, int)
        ):
            continue
        sig = (h, slug, season, episode)
        if sig in seen:
            continue
        seen.add(sig)
        state = queue_state(row, frequency, now)
        if state is None:
            continue
        size = row.get("size")
        size = (
            size
            if isinstance(size, int) and not isinstance(size, bool) and size >= 0
            else 0
        )
        provider = row.get("providerType")
        protocol = PROTOCOLS.get(provider.lower() if isinstance(provider, str) else "")
        if protocol is None:
            continue
        sid = series_id(slug)
        record = {
            "id": stable(sig),
            "seriesId": sid,
            "episodeId": episode_id(sid, season, episode),
            "seasonNumber": season,
            "downloadId": h,
            "title": row.get("releaseName")
            or row.get("resource")
            or row.get("episodeTitle")
            or "Unknown",
            "size": size,
            "status": state,
            # Failed rows surface as Sonarr trackedDownloadStatus "error",
            # matching the qBittorrent adapter and /queue/status errors.
            "trackedDownloadStatus": "error" if state == "failed" else "ok",
            "protocol": protocol,
            "downloadClient": "Medusa",
        }
        left = remaining_size(row, size)
        if left is not None:
            record["sizeleft"] = left
        record.update(optional_progress_fields(row.get("clientStatus"), row))
        out.append(record)
    return out
