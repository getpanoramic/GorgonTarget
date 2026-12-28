import asyncio
import json
import secrets
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Request, WebSocket
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.websockets import WebSocketDisconnect

from ..backend import config
from .feed import events

router = APIRouter()

RECORD_SEPARATOR = "\x1e"
PING_INTERVAL = 10.0
HANDSHAKE_TIMEOUT = 10.0
PING_FRAME = '{"type":6}' + RECORD_SEPARATOR
HANDSHAKE_RESPONSE = "{}" + RECORD_SEPARATOR
MAX_HANDSHAKE_SIZE = 8192


def _extract_key(query_params: Any, headers: Any) -> Optional[str]:
    for name in ("access_token", "apikey"):
        value = query_params.get(name)
        if value:
            return value
    value = headers.get("x-api-key")
    if value:
        return value
    return None


def _negotiate_version(request: Request) -> int:
    try:
        version = int(request.query_params.get("negotiateVersion", "0"))
    except (TypeError, ValueError):
        return 0
    return version if version > 0 else 0


@router.post("/signalr/messages/negotiate")
async def negotiate(request: Request) -> dict[str, Any]:
    key = _extract_key(request.query_params, request.headers)
    if not key:
        raise HTTPException(status_code=401, detail="Unauthorized")
    await config(key)

    payload: dict[str, Any] = {
        "connectionId": secrets.token_urlsafe(32),
        "availableTransports": [
            {
                "transport": "WebSockets",
                "transferFormats": ["Text"],
            }
        ],
    }
    if _negotiate_version(request) >= 1:
        payload["connectionToken"] = secrets.token_urlsafe(32)
    return payload


async def _handshake(websocket: WebSocket) -> bool:
    buffer = ""
    try:
        while RECORD_SEPARATOR not in buffer:
            buffer += await websocket.receive_text()
            if len(buffer) > MAX_HANDSHAKE_SIZE:
                return False
    except (KeyError, WebSocketDisconnect, RuntimeError):
        return False

    raw, _, _ = buffer.partition(RECORD_SEPARATOR)
    try:
        handshake = json.loads(raw)
    except (TypeError, ValueError):
        return False

    if not isinstance(handshake, dict):
        return False
    if handshake.get("version") != 1:
        return False
    if handshake.get("protocol", "json") != "json":
        return False

    try:
        await websocket.send_text(HANDSHAKE_RESPONSE)
    except (WebSocketDisconnect, RuntimeError):
        return False
    return True


@router.websocket("/signalr/messages")
async def messages(websocket: WebSocket) -> None:
    key = _extract_key(websocket.query_params, websocket.headers)
    if not key:
        await websocket.close(code=1008)
        return

    try:
        await config(key)
    except StarletteHTTPException:
        await websocket.close(code=1008)
        return

    await websocket.accept()

    try:
        handshake_ok = await asyncio.wait_for(_handshake(websocket), timeout=HANDSHAKE_TIMEOUT)
    except asyncio.TimeoutError:
        handshake_ok = False

    if not handshake_ok:
        try:
            await websocket.close(code=1008)
        except Exception:
            pass
        return

    send_lock = asyncio.Lock()

    async def send_text(text: str) -> None:
        async with send_lock:
            await websocket.send_text(text)

    async def reader() -> None:
        try:
            while True:
                text = await websocket.receive_text()
                for record in text.split(RECORD_SEPARATOR):
                    if not record:
                        continue
                    try:
                        message = json.loads(record)
                    except (TypeError, ValueError):
                        continue
                    if isinstance(message, dict) and message.get("type") == 7:
                        return
        except (WebSocketDisconnect, RuntimeError):
            return

    async def pinger() -> None:
        while True:
            await asyncio.sleep(PING_INTERVAL)
            await send_text(PING_FRAME)

    async def forwarder() -> None:
        async for event in events(key):
            frame = (
                json.dumps(
                    {
                        "type": 1,
                        "target": "receiveMessage",
                        "arguments": [event],
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                + RECORD_SEPARATOR
            )
            await send_text(frame)

    reader_task = asyncio.create_task(reader())
    pinger_task = asyncio.create_task(pinger())
    forwarder_task = asyncio.create_task(forwarder())
    tasks = (reader_task, pinger_task, forwarder_task)

    upstream_failed = False
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if forwarder_task in done and not forwarder_task.cancelled():
            upstream_failed = forwarder_task.exception() is not None
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        try:
            await websocket.close(code=1011 if upstream_failed else 1000)
        except Exception:
            pass
