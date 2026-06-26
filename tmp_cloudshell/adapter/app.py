"""Adapter entrypoint.

FastAPI application exposing:
  GET  /health           — liveness probe
  WS   /audiohook        — Genesys AudioHook Monitor endpoint

All configuration is loaded from environment variables (see config.py).
"""

import json
import logging
import os
import sys
from contextlib import asynccontextmanager

import aiohttp
import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, WebSocket, WebSocketDisconnect

from adapter.audiohook.auth import verify_auth
from adapter.audiohook.handler import AudioHookSession
from adapter.audiohook.models import make_disconnect
from adapter.config import load_config
from adapter.stt.elevenlabs import ElevenLabsSTT

# Load .env before anything else (no-op when the file doesn't exist)
load_dotenv()

_config = load_config()

# ---------------------------------------------------------------------------
# Structured JSON logging
# ---------------------------------------------------------------------------

class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        base = {
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        # Merge any extra fields the caller passed
        for key, val in record.__dict__.items():
            if key not in logging.LogRecord.__dict__ and not key.startswith("_"):
                base[key] = val
        if record.exc_info:
            base["exc"] = self.formatException(record.exc_info)
        return json.dumps(base, default=str)


def _setup_logging(level: str) -> None:
    root = logging.getLogger()
    root.setLevel(level.upper())
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(_JsonFormatter())
    root.handlers.clear()
    root.addHandler(handler)


_setup_logging(_config.log_level)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Application lifecycle
# ---------------------------------------------------------------------------

_stt_provider: ElevenLabsSTT | None = None
_http_session: aiohttp.ClientSession | None = None


@asynccontextmanager
async def _lifespan(app: FastAPI):
    global _stt_provider, _http_session
    _stt_provider = ElevenLabsSTT(_config)
    _http_session = aiohttp.ClientSession()
    logger.info("Adapter starting", extra={"port": _config.port})
    yield
    if _stt_provider:
        await _stt_provider.close()
    if _http_session:
        await _http_session.close()
    logger.info("Adapter stopped")


app = FastAPI(title="AudioHook-ElevenLabs Adapter", lifespan=_lifespan)

# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/health")
async def health():
    return {"status": "ok", "service": "audiohook-adapter"}


@app.websocket("/audiohook")
async def audiohook_ws(websocket: WebSocket) -> None:
    headers = dict(websocket.headers)

    # @request-target must reflect what Genesys actually signed: the real
    # origin-form path plus any query string — not a hardcoded constant.
    request_target = websocket.url.path
    if websocket.url.query:
        request_target = f"{request_target}?{websocket.url.query}"

    ok, reason = verify_auth(
        method="GET",
        path=request_target,
        authority=headers.get("host", ""),
        headers=headers,
        api_key=_config.audiohook_api_key,
        client_secret_b64=_config.audiohook_client_secret,
        require_signature=_config.require_signature,
    )

    if not ok:
        logger.warning("Auth rejected: %s", reason, extra={
            "remote": headers.get("x-forwarded-for", ""),
        })
        # Accept then immediately send disconnect + close (AudioHook protocol error path)
        await websocket.accept()
        await websocket.send_text(
            json.dumps(make_disconnect("", 1, "unauthorized"))
        )
        await websocket.close(code=4401)
        return

    await websocket.accept()

    session = AudioHookSession(
        websocket=websocket,
        config=_config,
        stt_provider=_stt_provider,   # type: ignore[arg-type]
        http_session=_http_session,    # type: ignore[arg-type]
    )
    try:
        await session.run()
    except WebSocketDisconnect:
        pass


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    uvicorn.run(
        "adapter.app:app",
        host=_config.host,
        port=_config.port,
        log_config=None,   # we manage our own logging
    )
