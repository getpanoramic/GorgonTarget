import glob
import json
import os
import re

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import StreamingResponse

from ..backend import stable
from ..client import MedusaClient
from ..utils import (
    async_client,
    get_medusa_key,
    logger,
    medusa_headers,
    parse_medusa_size,
)

router = APIRouter()


# Dependency helper
async def get_medusa_client(api_key: str = Depends(get_medusa_key)):
    return MedusaClient(api_key)


@router.get("/api/v3/language")
async def get_languages():
    return [
        {"id": 1, "name": "English", "nameLower": "english"},
        {"id": 2, "name": "French", "nameLower": "french"},
        {"id": 3, "name": "German", "nameLower": "german"},
        {"id": 4, "name": "Spanish", "nameLower": "spanish"},
    ]


def _system_task_rows(config):
    """Build the Sonarr v3 task rows from Medusa system schedulers (stable ids)."""
    schedulers = config.get("system", {}).get("schedulers", []) or []
    return [
        {
            "id": stable(s.get("key") or s.get("name") or f"scheduler:{i}"),
            "name": s.get("name"),
            "taskName": s.get("key"),
            "interval": s.get("cycleTime"),
            "lastExecution": s.get("lastRun"),
            "lastStartTime": s.get("lastRun"),
            "nextExecution": s.get("nextRun"),
            "lastDuration": s.get("lastDuration"),
        }
        for i, s in enumerate(schedulers)
    ]


@router.get("/api/v3/system/task")
async def get_system_tasks(api_key: str = Depends(get_medusa_key)):
    client = MedusaClient(api_key)
    config = await client.get_system_config()
    return _system_task_rows(config)


@router.get("/api/v3/system/task/{id}")
async def get_system_task_by_id(id: str, api_key: str = Depends(get_medusa_key)):
    client = MedusaClient(api_key)
    config = await client.get_system_config()
    try:
        wanted = int(id)
    except (TypeError, ValueError):
        raise HTTPException(status_code=404, detail="Task not found")
    for row in _system_task_rows(config):
        if row["id"] == wanted:
            return row
    raise HTTPException(status_code=404, detail="Task not found")


@router.post("/api/v3/system/task/{task_name}")
async def trigger_task(task_name: str, api_key: str = Depends(get_medusa_key)):
    headers = medusa_headers(api_key)

    # Task mapping to Medusa API
    mapping = {
        "dailySearch": ("/api/v2/search/daily", "PUT"),
        "backlog": ("/api/v2/search/backlog", "PUT"),
        "properFinder": ("/api/v2/search/proper", "PUT"),
        "subtitlesFinder": ("/api/v2/search/subtitles", "PUT"),
        "downloadHandler": ("/api/v2/system/operation", "POST"),
        "traktChecker": ("/api/v2/recommended/trakt", "POST"),
    }

    if task_name not in mapping:
        raise HTTPException(status_code=404, detail="Task not found")

    path, method = mapping[task_name]

    payload = {}
    if task_name == "downloadHandler":
        payload = {"type": "FORCEADH"}

    if method == "PUT":
        res = await async_client.put(path, headers=headers)
    else:
        res = await async_client.post(path, json=payload, headers=headers)

    if res.status_code not in [200, 201, 202]:
        raise HTTPException(status_code=500, detail="Failed to trigger task")

    return {"status": "success"}


@router.get("/api/system/status")
@router.get("/api/v3/system/status")
async def get_system_status(client: MedusaClient = Depends(get_medusa_client)):
    # Retrieve system configuration from Medusa
    config = await client.get_system_config()
    system_data = config.get("system", {})
    os_name = system_data.get("os", "").lower()

    # Map Medusa status to Sonarr v3 schema
    return {
        "appName": "Sonarr",
        "instanceName": "GorgonTarget",
        "version": system_data.get("release", "4.0.0"),
        "buildTime": system_data.get("lastUpdate"),
        "isDebug": False,
        "isProduction": True,
        "isAdmin": False,
        "isUserInteractive": False,
        "startupPath": system_data.get("programDir", "/opt/medusa"),
        "appData": system_data.get("dataDir", "/opt/medusa"),
        "osName": system_data.get("os", "Linux"),
        "osVersion": system_data.get("os"),
        "isNetCore": False,
        "isLinux": "linux" in os_name,
        "isOsx": "darwin" in os_name or "macos" in os_name,
        "isWindows": "windows" in os_name,
        "isDocker": system_data.get("runsInDocker", False),
        "mode": "console",
        "branch": system_data.get("branch", "develop"),
        "authentication": "none",
        "sqliteVersion": system_data.get("sqliteVersion"),
        "migrationVersion": system_data.get("databaseVersion", {}).get("major", 1),
        "urlBase": system_data.get("webRoot", ""),
        "runtimeVersion": system_data.get("pythonVersion", "3.11"),
        "runtimeName": "python",
        "startTime": system_data.get("startTime"),
        "packageVersion": system_data.get("release", "4.0.0"),
        "packageAuthor": "GorgonTarget",
        "packageUpdateMechanism": "builtIn",
        "packageUpdateMechanismMessage": None,
        "databaseVersion": str(system_data.get("databaseVersion", {}).get("major", 1)),
        "databaseType": "sqLite",
    }


@router.get("/api/v3/health")
async def get_health_proxy(api_key: str = Depends(get_medusa_key)):
    """Maps system health status."""
    # Ping the config to check backend responsiveness with a shorter timeout
    try:
        # Report upstream failures separately from empty health data.
        res = await async_client.get(
            "/api/v2/config", headers=medusa_headers(api_key), timeout=10.0
        )
        status = "ok" if res.status_code == 200 else "error"
        return [
            {
                "source": "Medusa",
                "type": status,
                "message": "Backend operational"
                if status == "ok"
                else f"Medusa returned {res.status_code}",
            }
        ]
    except Exception as e:
        logger.error(f"Health check failed: {e}")
        return [{"source": "Medusa", "type": "error", "message": "Backend unreachable"}]


@router.get("/api/v3/diskspace")
async def get_diskspace(api_key: str = Depends(get_medusa_key)):
    client = MedusaClient(api_key)
    config = await client.get_system_config()
    disk_space = config.get("system", config).get("diskSpace", {})

    output = []

    # Map TV Download Directory
    tv_download = disk_space.get("tvDownloadDir", {})
    if tv_download:
        free_bytes = parse_medusa_size(tv_download.get("freeSpace", "0 GB"))
        output.append(
            {
                "id": 1,
                "path": tv_download.get("location"),
                "label": tv_download.get("type"),
                "freeSpace": free_bytes,
                "totalSpace": parse_medusa_size(tv_download.get("totalSpace")),
            }
        )

    # Map Root Directories
    root_dirs = disk_space.get("rootDir", [])
    for i, d in enumerate(root_dirs):
        free_bytes = parse_medusa_size(d.get("freeSpace", "0 GB"))
        output.append(
            {
                "id": i + 2,
                "path": d.get("location"),
                "label": d.get("type"),
                "freeSpace": free_bytes,
                "totalSpace": parse_medusa_size(d.get("totalSpace")),
            }
        )

    return output


@router.get("/api/v3/log")
async def get_logs(page: int = 1, pageSize: int = 100, api_key: str = Depends(get_medusa_key)):
    res = await async_client.get(
        "/api/v2/log", params={"raw": "true", "limit": 1000}, headers=medusa_headers(api_key)
    )

    if res.status_code != 200:
        return {"page": page, "pageSize": pageSize, "totalRecords": 0, "records": []}

    try:
        # Regex to extract the first valid JSON array or object from the dirty response
        match = re.search(r"\[.*\]", res.text)
        if match:
            logs = json.loads(match.group(0))
        else:
            logs = []

        return {
            "page": page,
            "pageSize": pageSize,
            "totalRecords": len(logs),
            "records": [
                {"time": l.get("time"), "level": l.get("level"), "message": l.get("message")}
                for l in logs
            ],
        }
    except Exception:
        # Silently fail for logs to prevent UI crashes
        return {"page": page, "pageSize": pageSize, "totalRecords": 0, "records": []}


@router.get("/api/v3/log/file")
async def get_log_files():
    raise HTTPException(status_code=501, detail="Log file inventory is not available")


MEDIA_EXTENSIONS = (
    ".mkv",
    ".mp4",
    ".avi",
    ".ts",
    ".m4v",
    ".mov",
    ".wmv",
    ".flv",
    ".webm",
    ".mpg",
    ".mpeg",
    ".m2ts",
    ".m4p",
    ".mp3",
    ".aac",
    ".flac",
    ".ogg",
    ".mka",
)


@router.get("/api/v3/filesystem")
async def get_filesystem(
    path: str = Query(""), includeFiles: bool = Query(True), api_key: str = Depends(get_medusa_key)
):
    client = MedusaClient(api_key)
    # Map the Bazarr request to Medusa's browser API
    # Medusa's browser API uses 'path' and 'includeFiles=0/1'
    params = {"path": path, "includeFiles": "1" if includeFiles else "0"}

    data = await client.browser(params)

    # Map Medusa response to Sonarr/Bazarr schema
    directories = []
    files = []

    for item in data:
        # Skip the current path item if it exists
        if "currentPath" in item:
            continue

        item_path = item.get("path") or ""
        name = item.get("name") or ""
        lower_path = item_path.lower()
        is_directory = (
            item.get("isFile") is False
            or item.get("type") == "dir"
            or lower_path.endswith(("/", "\\"))
        )
        is_file = (not is_directory) and (
            item.get("isFile") is True
            or item.get("type") == "file"
            or lower_path.endswith(MEDIA_EXTENSIONS)
            or (includeFiles and bool(name))
        )
        entry_type = "file" if is_file else "directory"
        formatted_item = {
            "name": name,
            "path": item_path,
            "type": entry_type,
        }

        if entry_type == "file":
            files.append(formatted_item)
        else:
            directories.append(formatted_item)

    return {"path": path, "directories": directories, "files": files}


@router.get("/api/v3/logs/download")
async def download_logs(api_key: str = Depends(get_medusa_key)):
    from ..backend import config

    await config(api_key)
    from ..utils import log_path

    log_base = log_path
    # Find all rotated log files: gorgontarget.log, gorgontarget.log.1, etc.
    log_files = glob.glob(f"{log_base}*")

    # Sort files: current log should be last, rotated logs should be in order
    # The rotating handler keeps .1 as newest, then .2, etc.
    # We want .3 -> .2 -> .1 -> ""
    def get_log_index(filename):
        if filename == log_base:
            return 0
        return int(filename.split(".")[-1])

    # Sort files by index: .3, .2, .1, (base)
    log_files.sort(key=get_log_index, reverse=True)

    if not log_files:
        return Response(content="Log file not found.", media_type="text/plain", status_code=404)

    def iter_files():
        for log_file in log_files:
            if os.path.exists(log_file):
                with open(log_file, mode="rb") as file_like:
                    yield from file_like

    return StreamingResponse(
        iter_files(),
        media_type="text/plain",
        headers={"Content-Disposition": "attachment; filename=gorgontarget_full.log"},
    )


@router.get("/api/v3/system/backup")
async def get_backups(api_key: str = Depends(get_medusa_key)):
    res = await async_client.get("/api/v2/config/backup", headers=medusa_headers(api_key))
    return res.json() if res.status_code == 200 else []
