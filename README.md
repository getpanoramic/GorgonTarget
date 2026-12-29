# GorgonTarget

GorgonTarget translates a subset of Sonarr v3 requests into PyMedusa v2 operations. This working version targets the Medusa handlers at revision a78bff2. The tests use simulated upstream responses.

## Run locally

Use Python 3.11 or later. Set MEDUSA_URL to the Medusa base URL without /api/v2. Supply the Medusa key in the X-Api-Key request header, including when requesting artwork without a ticket. Series metadata includes relative MediaCover paths and absolute remote URLs. Each generated ticket grants read access to a single series and artwork type for up to 24 hours. Tickets and the associated credentials live in memory in one worker. Restarting the process or evicting old entries from the 16,384-ticket cache invalidates those links. Refresh metadata to renew them. Keep ticket URLs private and redact query strings in access logs. Query keys remain accepted for older clients and can appear in access logs. Disable access logging at the proxy and any reverse proxy if those clients are used.

    python -m pip install -r requirements.txt
    python -m uvicorn gorgontarget.main:app --host 127.0.0.1 --port 8888 --workers 1 --no-access-log

Use /docs for the live route list. Restrict access to trusted clients. Series deletion accepts deleteFiles=true, which can permanently delete media. By default the proxy requests catalogue removal only.

## Docker Compose

Build from this checkout. The named volume retains the SQLite database across container replacements.

```yaml
services:
  gorgontarget:
    build: .
    ports:
      - "127.0.0.1:8888:8888"
    environment:
      MEDUSA_URL: http://medusa:8081
      STATE_DB: /data/state.sqlite3
    volumes:
      - gorgon-state:/data
    restart: unless-stopped
volumes:
  gorgon-state:
```

Replace the example Medusa hostname with one reachable from the container. A single worker is recommended. Outside Docker the default STATE_DB is ~/.gorgontarget/state.sqlite3. State is scoped by Medusa URL and key digest. Changing either creates a separate namespace. Protect and back up this file. It holds local profiles, identifier mappings, release references and command records. It does not store the API key.

## API behaviour

| Area | Support and constraints |
| --- | --- |
| Series | Compact paged library reads, expanded individual series, TVDB title lookup, addition, import from explicit paths, individual and bulk edits and removals. tvdb:ID checks tracked series first. External numeric results depend on Medusa search. |
| Creation | Use tvdbId, qualityProfileId and rootFolderPath. profileId remains accepted. Creation returns 201 after confirmation or 202 with a Location to poll. A requested deferred search retries for up to 60 seconds in-process. Restarting interrupts that retry. |
| Folders | GET, POST and DELETE update main.rootDirs and preserve the default where possible. Changes affect Medusa globally. Moving files is unsupported. |
| Quality | Profile 1 reads the Medusa default. Custom profiles are local templates using Medusa quality IDs. Use /api/v3/qualityprofile/schema to select qualities. Changing a template does not update existing series. Reading series discovers additional Medusa quality combinations as read-only profiles. An empty set cannot be used to add a series. |
| Episodes | Reads by series, episode ID and file ID. IDs are derived from series and episode coordinates. Old cached IDs may require a client refresh. Cold lookups can scan the library. |
| Monitoring | Series monitoring inverts paused. Episode toggles change Wanted to Skipped or Skipped/ Ignored to Wanted. Protected states and existing files return 409 for conflicting changes. Partial batches return 207 with per-item results. |
| Files | Read metadata derived from Medusa episode files. Episodes sharing a path share a file ID. File-only deletion, including bulk deletion, returns 501. |
| Commands | RefreshSeries, RescanSeries, SeriesSearch, SeasonSearch, EpisodeSearch and selected scheduler operations. RefreshMonitoredDownloads requests a Medusa Download Handler run (FORCEADH), which can trigger configured post-processing. A started command indicates acceptance only. Accepted work stays started when Medusa exposes no correlated completion signal. Inspect status and result. Unknown IDs return 404. DELETE cancels a queued follow-up before dispatch. Once dispatched, cancellation returns 409. |
| Calendar and history | Date filtering and series history with season and event filters. Calendar range is bounded by the Medusa schedule. Marking a historical event failed returns 501. |
| Releases | Manual episode or season searches poll provider results for a limited time. POST requires a guid returned to the same API key in the last 30 minutes. The Medusa web action must accept the request and confirm success in JSON. |
| Downloads | Read-only queue from Medusa Download Handler history by default. An explicitly configured qBittorrent adapter takes precedence. |
| Other routes | Compatibility varies. Some legacy configuration and reporting responses remain static. OpenAPI registration is not a guarantee of feature parity. |

## Searches, renames and imports

Use POST /api/v3/command with a name and the fields below. Check the returned command status and result even when the HTTP response is 201.

| Command | Medusa operation and limits |
|---|---|
| RssSync | Triggers Medusa daily search. Medusa controls the providers and selection rules. |
| MissingEpisodeSearch | Runs Medusa backlog search. Supply seriesId or seriesIds to restrict it. Omitting both runs the full backlog and can trigger downloads or upgrades. |
| RenameFiles | Supply seriesId and a nonempty files array of episode file IDs. Medusa applies its naming rules to the corresponding episodes. A completed request does not verify each new path. |
| RenameSeries | Supply seriesIds or seriesId. Medusa queues a rename of all episodes in the selected series. |
| ManualImport | Supply files with path, seriesId and episodeIds. Supports auto, copy and move. Auto uses the Medusa default. Only single-episode files under the configured POSIX download directory are eligible. Medusa must identify the same series and episode from the filename. Existing file reassignment is unsupported. |

POST /api/v3/manualimport remains a preview. The ManualImport command validates the entire batch before submitting separate post-processing jobs. A later job can fail after earlier jobs have been accepted. Check Medusa before retrying.

GET /api/v3/releaseprofile and /api/v3/release/profile expose global word filters as a read-only profile. Preferred words use a uniform score. An empty configuration returns an empty list.

GET /api/v3/blocklist uses the failed-download database. Protocol filtering matches provider IDs. Series filtering infers a unique library title followed by an episode or date marker, so ambiguous and unrecognized titles are excluded. Deletion uses Medusa row IDs and verifies removal.

## Medusa download queue

With Medusa's Download Handler enabled, GET /api/v3/queue, /api/v3/queue/details and /api/v3/queue/status use the latest 500 flat history events. Each active episode counts once per download. Paused, downloading and extracting items appear until a terminal state is recorded. A recent Snatched event with an empty or zero status appears as queued for two handler intervals (minimum 10 minutes, maximum 60). This grace period assumes Medusa stores its history in UTC. Other entries without an actionable client status are excluded.

The queue reflects the last handler update. Older transfers outside the window can be missing. Remaining bytes and ETA are unavailable. Reads never force a refresh or change the client. If the handler is disabled or absent, these routes return HTTP 501. Removing, grabbing or retrying downloads through this source is unsupported.

## Optional qBittorrent adapter

Configure QBIT_URL with the Web UI base URL and QBIT_CATEGORY with a dedicated Medusa TV category. Set QBIT_USERNAME and QBIT_PASSWORD through the process environment when authentication is required. Leave the URL or category unset to disable the adapter. Queue reads then use Medusa.

Only torrents in the selected category are shown. Matching to episodes uses infoHash from recent Medusa history, so a transfer may have no episode metadata. DELETE removes the selected torrent from qBittorrent with deleteFiles=false. Blocklisting and category changes are unsupported. Any valid Medusa key can operate on this category. Use a dedicated category and trusted clients.

## Tests

    python -m pip install -r requirements.txt pytest pytest-asyncio
    python -m pytest -q

The contract tests use HTTPX MockTransport and a temporary SQLite database. Before deploying, verify creation, monitoring, command status, folder writes and queue actions with disposable data on the intended versions of both services.
