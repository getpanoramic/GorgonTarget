import logging
import re
import sys
import tempfile
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

import httpx
from fastapi import Header, HTTPException, Query, Request

from .artwork import artwork_context, origin_for, resolve_ticket
from .artwork import build_sonarr_images as build_sonarr_images
from .settings import settings

# Determine log path - use /tmp/ as a safe, writable location
log_path = str(Path(tempfile.gettempdir()) / "gorgontarget.log")

# Setup logging
try:
    # Use RotatingFileHandler to keep logs manageable and prevent truncation
    # Max size: 5MB, Keep: 3 files
    file_handler = RotatingFileHandler(
        log_path, maxBytes=5 * 1024 * 1024, backupCount=3
    )

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[logging.StreamHandler(sys.stderr), file_handler],
    )
except Exception as e:
    # Fallback if file logging fails (e.g., permissions)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[logging.StreamHandler(sys.stderr)],
    )
    print(f"Warning: Could not setup file logging: {e}")

logger = logging.getLogger("GorgonTarget")
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("asyncio").setLevel(logging.WARNING)


# Shared HTTP client for proxying
async_client = httpx.AsyncClient(base_url=settings.medusa_url, timeout=settings.timeout)


async def get_async_client() -> httpx.AsyncClient:
    return async_client


# Authentication
async def get_medusa_key(
    request: Request,
    x_api_key: Optional[str] = Header(None),
    apikey: Optional[str] = Query(None),
    api_key: Optional[str] = Query(None),
):
    key = next(
        (
            candidate
            for candidate in (x_api_key, apikey, api_key)
            if candidate and candidate.strip()
        ),
        None,
    )
    if not key:
        raise HTTPException(status_code=401, detail="Missing API Key")
    token = artwork_context.set((key, origin_for(request)))
    try:
        yield key
    finally:
        artwork_context.reset(token)


async def cover_key(
    series_id: int,
    asset_file: str,
    ticket: Optional[str] = Query(None),
    x_api_key: Optional[str] = Header(None),
    apikey: Optional[str] = Query(None),
    api_key: Optional[str] = Query(None),
):
    key = next(
        (
            candidate
            for candidate in (x_api_key, apikey, api_key)
            if candidate and candidate.strip()
        ),
        None,
    )
    if key:
        return key
    if ticket:
        return resolve_ticket(ticket, series_id, asset_file.split("-")[0].split(".")[0])
    raise HTTPException(status_code=401, detail="Missing API Key")


def medusa_headers(api_key: str) -> dict:
    return {"x-api-key": api_key, "Content-Type": "application/json"}


# Helpers
def format_date_to_iso(date_str: Optional[str]) -> Optional[str]:
    if not date_str:
        return None
    try:
        # Check if it has time component
        if "T" in date_str:
            return date_str.replace("+00:00", "Z")
        # If just date
        return f"{date_str}T00:00:00Z"
    except:
        return date_str


def extract_clean_integer_id(show_node: dict) -> int:
    raw_id = show_node.get("id")
    if isinstance(raw_id, dict):
        raw_id = raw_id.get("medusa") or raw_id.get("tvdb") or raw_id.get("tmdb")
    try:
        return int(raw_id)
    except (ValueError, TypeError):
        return 0


def extract_clean_year(show_node: dict) -> int:
    raw_year = show_node.get("year") or show_node.get("startYear")
    if isinstance(raw_year, dict):
        raw_year = (
            raw_year.get("year") or raw_year.get("value") or list(raw_year.values())[0]
        )
    try:
        if raw_year is not None:
            return int(raw_year)
    except (ValueError, TypeError):
        pass
    return 0


def parse_date(date_int: int) -> str:
    try:
        return datetime.strptime(str(date_int), "%Y%m%d%H%M%S").isoformat() + "Z"
    except:
        return "2026-01-01T00:00:00Z"


def parse_date_for_sort(date_int: int) -> datetime:
    try:
        return datetime.strptime(str(date_int), "%Y%m%d%H%M%S")
    except:
        return datetime(2026, 1, 1)


def parse_medusa_size(size_str):
    """Medusa pretty_file_size uses powers of 1024 even for the labels GB and TB."""
    if isinstance(size_str, (int, float)):
        return max(0, int(size_str))
    try:
        value, unit = (size_str or "").split()
        exponent = ("B", "KB", "MB", "GB", "TB", "PB").index(unit.upper())
        return max(0, round(float(value) * 1024**exponent))
    except (ValueError, TypeError, OverflowError):
        return 0


def extract_id_from_str(id_str: str) -> int:
    """Extract numeric ID from strings like 'tvdb71663' or 'tmdb75219'."""
    match = re.search(r"\d+", str(id_str))
    return int(match.group()) if match else 0


def map_event_type(status: str) -> int:
    mapping = {"Snatched": 2, "Downloaded": 4, "Failed": 10}
    return mapping.get(status, 1)


def generate_deterministic_id(input_str: str) -> int:
    """Generates a deterministic 32-bit signed integer ID from a string."""
    import hashlib

    hash_val = hashlib.md5(input_str.encode("utf-8")).hexdigest()
    # Use first 8 hex chars (32 bits) to form an integer
    return int(hash_val[:8], 16) & 0x7FFFFFFF
