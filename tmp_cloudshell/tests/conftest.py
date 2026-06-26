"""Shared pytest fixtures for unit and E2E tests.

Provides:
  - adapter_server:    starts the FastAPI adapter in a background thread,
                       yields the base URL, tears down after the test.
  - mock_webhook:      starts an aiohttp server that captures POSTed
                       transcripts; yields (url, received_list).
  - audio_fixtures:    generates WAV files if they don't exist yet.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
import time
from collections.abc import AsyncGenerator, Generator
from typing import Any

import pytest
import pytest_asyncio
from aiohttp import web

# ---------------------------------------------------------------------------
# Audio fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session", autouse=True)
def audio_fixtures():
    """Generate synthetic WAV fixtures once per session."""
    fixtures_dir = os.path.join(os.path.dirname(__file__), "fixtures")
    if not os.path.exists(os.path.join(fixtures_dir, "sample_da.wav")):
        from tests.fixtures.generate import main
        main()


# ---------------------------------------------------------------------------
# Mock webhook server
# ---------------------------------------------------------------------------

@pytest_asyncio.fixture
async def mock_webhook() -> AsyncGenerator[tuple[str, list[dict[str, Any]]], None]:
    """
    Starts a local HTTP server on a random port that collects transcript POSTs.
    Yields (url, received_list).
    """
    received: list[dict[str, Any]] = []
    event = asyncio.Event()

    async def _handle(request: web.Request) -> web.Response:
        body = await request.json()
        received.append(body)
        event.set()
        return web.Response(status=200)

    app = web.Application()
    app.router.add_post("/transcript", _handle)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()

    port = runner.addresses[0][1]
    url = f"http://127.0.0.1:{port}/transcript"

    yield url, received

    await runner.cleanup()


# ---------------------------------------------------------------------------
# Adapter process
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session")
def adapter_env(tmp_path_factory) -> dict[str, str]:
    """Environment vars for the adapter (pulled from .env or os.environ)."""
    from dotenv import dotenv_values
    env = {**os.environ}
    local_env = dotenv_values(os.path.join(os.path.dirname(__file__), "..", ".env"))
    env.update({k: v for k, v in local_env.items() if v})

    env.setdefault("AUDIOHOOK_API_KEY", "test-api-key")
    env.setdefault("AUDIOHOOK_CLIENT_SECRET", "dGVzdC1zZWNyZXQ=")  # base64("test-secret")
    env.setdefault("ELEVENLABS_API_KEY", "test-el-key")
    env.setdefault("LOG_LEVEL", "WARNING")
    # Disable HMAC sig verification in tests — the stub still signs correctly,
    # but clock-skew or missing headers during test setup should not block tests.
    env.setdefault("AUDIOHOOK_REQUIRE_SIGNATURE", "false")
    return env


@pytest.fixture(scope="module")
def local_adapter_url(adapter_env) -> Generator[str, None, None]:
    """
    Start the adapter on a random port in a subprocess.
    Yields ws://127.0.0.1:<port>.

    Set E2E_ADAPTER_URL to skip spawning a local adapter and test against
    a deployed endpoint instead.
    """
    remote_url = os.environ.get("E2E_ADAPTER_URL", "")
    if remote_url:
        yield remote_url
        return

    port = _find_free_port()
    env = {**adapter_env, "PORT": str(port)}

    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "adapter.app:app",
         "--host", "127.0.0.1", "--port", str(port), "--log-level", "error"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    # Wait for the server to be ready
    for _ in range(30):
        import socket
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                break
        except OSError:
            time.sleep(0.2)
    else:
        proc.kill()
        raise RuntimeError("Adapter did not start in time")

    yield f"ws://127.0.0.1:{port}"

    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()


def _find_free_port() -> int:
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
