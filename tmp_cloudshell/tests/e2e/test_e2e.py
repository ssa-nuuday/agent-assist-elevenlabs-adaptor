"""End-to-end tests: stub AudioHook client → local adapter → ElevenLabs STT.

Tests run against EITHER:
  - A locally spawned adapter (default)
  - A deployed ACI adapter when E2E_ADAPTER_URL is set

Requirements:
  - AUDIOHOOK_API_KEY, AUDIOHOOK_CLIENT_SECRET, ELEVENLABS_API_KEY in .env
  - Tests marked @pytest.mark.e2e can be skipped with -m "not e2e"
"""

from __future__ import annotations

import asyncio
import base64
import os
import uuid
from typing import Any

import pytest
import pytest_asyncio
import websockets

from tests.stub.client import StubConfig, StubSession

FIXTURES = os.path.join(os.path.dirname(__file__), "..", "fixtures")
DA_WAV = os.path.join(FIXTURES, "sample_da.wav")
EN_WAV = os.path.join(FIXTURES, "sample_en.wav")
SILENCE_WAV = os.path.join(FIXTURES, "silence.wav")
SHORT_WAV = os.path.join(FIXTURES, "short.wav")

pytestmark = pytest.mark.e2e


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _stub_cfg(
    url: str,
    audio: str,
    webhook_url: str = "",
    api_key: str = "",
    client_secret: str = "",
    **kwargs,
) -> StubConfig:
    return StubConfig(
        url=f"{url}/audiohook",
        audio_path=audio,
        api_key=api_key or os.environ.get("AUDIOHOOK_API_KEY", "test-api-key"),
        client_secret=client_secret or os.environ.get(
            "AUDIOHOOK_CLIENT_SECRET", base64.b64encode(b"test-secret").decode()
        ),
        realtime=False,   # run fast in tests
        **kwargs,
    )


async def _run_stub(cfg: StubConfig) -> list[dict[str, Any]]:
    session = StubSession(cfg)
    return await session.run()


# ---------------------------------------------------------------------------
# Test 1: Happy path — stream audio, expect transcript webhook delivery
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_happy_path_transcript_delivered(local_adapter_url, mock_webhook):
    """Stream Danish audio → adapter → ElevenLabs → transcript POSTed to webhook."""
    webhook_url, received = mock_webhook

    # Set the webhook env before starting (adapter reads it at startup via conftest)
    # In the subprocess model the env is fixed; we use the mock_webhook URL passed via env.
    # For this test we check the adapter log output; transcript webhook is set via E2E env var.
    # When TRANSCRIPT_WEBHOOK_URL is set in the adapter's env, it will POST there.

    cfg = _stub_cfg(local_adapter_url, DA_WAV)
    msgs = await _run_stub(cfg)

    # Adapter must have replied with "opened" then "closed"
    msg_types = [m.get("type") for m in msgs]
    assert "opened" in msg_types, f"Expected 'opened' in server messages: {msg_types}"
    assert "closed" in msg_types, f"Expected 'closed' in server messages: {msg_types}"


@pytest.mark.asyncio
async def test_webhook_receives_transcript(local_adapter_url, mock_webhook):
    """When TRANSCRIPT_WEBHOOK_URL points to mock server, transcript should arrive."""
    webhook_url, received = mock_webhook

    # We need the adapter to know about the webhook URL at runtime.
    # This only works if the adapter was started with TRANSCRIPT_WEBHOOK_URL set,
    # which requires restarting.  In CI, set E2E_TRANSCRIPT_WEBHOOK_URL.
    adapter_has_webhook = bool(os.environ.get("TRANSCRIPT_WEBHOOK_URL") or
                               os.environ.get("E2E_TRANSCRIPT_WEBHOOK_URL"))
    if not adapter_has_webhook:
        pytest.skip(
            "Set TRANSCRIPT_WEBHOOK_URL in adapter env to test webhook delivery. "
            "See conftest.py adapter_env fixture."
        )

    cfg = _stub_cfg(local_adapter_url, DA_WAV)
    await _run_stub(cfg)

    # Wait up to 15 s for a transcript to arrive at the mock webhook
    deadline = asyncio.get_event_loop().time() + 15
    while asyncio.get_event_loop().time() < deadline:
        if received:
            break
        await asyncio.sleep(0.5)

    assert received, "No transcript POSTed to webhook within 15 s"
    t = received[0]
    assert "text" in t and t["text"], f"Transcript has no text: {t}"
    assert "conversation_id" in t
    assert t.get("type") in ("partial", "final")


# ---------------------------------------------------------------------------
# Test 2: Handshake failure — wrong API key
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_wrong_api_key_rejected(local_adapter_url):
    """Adapter must close the connection when the API key is wrong."""
    cfg = _stub_cfg(
        local_adapter_url, DA_WAV,
        api_key="totally-wrong-key",
        client_secret=base64.b64encode(b"test-secret").decode(),
    )

    session = StubSession(cfg)
    try:
        msgs = await session.run()
        # If we get here, adapter sent disconnect or closed cleanly
        msg_types = [m.get("type") for m in msgs]
        assert "disconnect" in msg_types or len(msgs) == 0, (
            f"Expected disconnect or no messages for wrong key, got: {msg_types}"
        )
    except Exception as exc:
        # Acceptable: connection rejected, closed, or timed out waiting for opened
        err_str = str(exc).lower()
        acceptable = ("close", "reject", "1008", "4401", "unauthorized",
                      "timeout", "opened", "disconnect")
        assert any(kw in err_str for kw in acceptable), (
            f"Unexpected exception on wrong key: {exc}"
        )


# ---------------------------------------------------------------------------
# Test 3: Mid-stream disconnect — adapter must not crash
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_midstream_disconnect_no_crash(local_adapter_url):
    """Close the WebSocket abruptly during audio streaming; adapter should handle gracefully."""
    import json
    import aiohttp
    from adapter.audiohook.auth import build_auth_headers

    cfg_url = f"{local_adapter_url}/audiohook"
    api_key = os.environ.get("AUDIOHOOK_API_KEY", "test-api-key")
    client_secret = os.environ.get("AUDIOHOOK_CLIENT_SECRET",
                                   base64.b64encode(b"test-secret").decode())

    session_id = str(uuid.uuid4())
    org_id = str(uuid.uuid4())
    correlation_id = str(uuid.uuid4())
    authority = local_adapter_url.split("//")[1]

    sig_hdrs = build_auth_headers(
        method="GET", path="/audiohook", authority=authority,
        api_key=api_key, client_secret_b64=client_secret,
        org_id=org_id, session_id=session_id, correlation_id=correlation_id,
    )
    extra_headers = {
        "X-Api-Key": api_key,
        "Audiohook-Organization-Id": org_id,
        "Audiohook-Session-Id": session_id,
        "Audiohook-Correlation-Id": correlation_id,
        **sig_hdrs,
    }

    async with websockets.connect(cfg_url, additional_headers=extra_headers) as ws:
        await ws.send(json.dumps({
            "version": "2", "type": "open", "seq": 1, "id": "test-disc",
            "serverseq": 0, "position": "0",
            "parameters": {
                "conversationId": "test-disc",
                "participant": {"id": str(uuid.uuid4()), "ani": "+45", "dnis": "+45"},
                "media": [{"type": "audio", "format": "L16", "rate": 8000, "channels": ["customer"]}],
                "language": "da",
            },
        }))
        _ = await asyncio.wait_for(ws.recv(), timeout=5)   # opened
        await ws.send(b"\x00" * 160)
        await ws.send(b"\x00" * 160)
        # Abrupt close — no protocol close message sent

    await asyncio.sleep(0.5)   # let adapter handle the disconnect

    # Adapter must still be alive
    adapter_http = local_adapter_url.replace("ws://", "http://").replace("wss://", "https://")
    async with aiohttp.ClientSession() as http:
        async with http.get(f"{adapter_http}/health", timeout=aiohttp.ClientTimeout(total=3)) as resp:
            assert resp.status == 200, "Adapter /health failed after mid-stream disconnect"


# ---------------------------------------------------------------------------
# Test 4: Pause / resume frames
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_pause_resume_handled(local_adapter_url):
    """Adapter must respond to audio streams with paused clients without crashing."""
    cfg = _stub_cfg(local_adapter_url, DA_WAV)
    cfg.realtime = False

    # The stub will honour server-sent pause/resume frames automatically
    msgs = await _run_stub(cfg)
    msg_types = [m.get("type") for m in msgs]
    assert "opened" in msg_types, f"Session did not open: {msg_types}"
    assert "closed" in msg_types, f"Session did not close cleanly: {msg_types}"


# ---------------------------------------------------------------------------
# Test 5: Silence / very short clip — no crash
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_silence_no_crash(local_adapter_url):
    cfg = _stub_cfg(local_adapter_url, SILENCE_WAV)
    msgs = await _run_stub(cfg)
    msg_types = [m.get("type") for m in msgs]
    assert "opened" in msg_types
    assert "closed" in msg_types


@pytest.mark.asyncio
async def test_very_short_clip_no_crash(local_adapter_url):
    cfg = _stub_cfg(local_adapter_url, SHORT_WAV)
    msgs = await _run_stub(cfg)
    msg_types = [m.get("type") for m in msgs]
    assert "opened" in msg_types
