"""Stub AudioHook Monitor client — stands in for a real Genesys org.

Implements the full AudioHook protocol (version 2) including HMAC-SHA256
HTTP Message Signatures. Based on:
  - purecloudlabs/audiohook-reference-implementation (app/src/authenticator.ts)
  - Genesys AudioHook protocol reference

Usage (CLI)
-----------
  python -m tests.stub.client \\
      --url ws://localhost:8080/audiohook \\
      --audio tests/fixtures/sample_da.wav \\
      --api-key mykey \\
      --client-secret <base64_secret>
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
import uuid
import wave
from dataclasses import dataclass, field
from typing import AsyncIterator

import websockets
import websockets.exceptions

from adapter.audiohook.auth import build_auth_headers


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

@dataclass
class StubConfig:
    url: str
    audio_path: str
    conversation_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    api_key: str = ""
    client_secret: str = ""          # base64-encoded HMAC key
    org_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    frame_ms: int = 100              # audio chunk size in ms
    realtime: bool = True            # pace frames at real-time rate
    language: str = "da-DK"


# ---------------------------------------------------------------------------
# Audio helpers
# ---------------------------------------------------------------------------

def _read_wav_frames(path: str, frame_ms: int) -> AsyncIterator[tuple[bytes, float]]:
    """Yield (chunk_bytes, expected_duration_secs) from a WAV file."""

    async def _gen():
        with wave.open(path, "rb") as wf:
            rate = wf.getframerate()
            n_channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            frames_per_chunk = int(rate * frame_ms / 1000)
            bytes_per_frame = sampwidth * n_channels
            chunk_size_bytes = frames_per_chunk * bytes_per_frame
            actual_duration_s = frame_ms / 1000.0

            while True:
                raw = wf.readframes(frames_per_chunk)
                if not raw:
                    break
                # Pad last chunk to full size so ElevenLabs frame timing is consistent
                if len(raw) < chunk_size_bytes:
                    raw += b"\x00" * (chunk_size_bytes - len(raw))
                yield raw, actual_duration_s

    return _gen()


def _wav_media_info(path: str) -> dict:
    """Return AudioHook media descriptor from a WAV file."""
    with wave.open(path, "rb") as wf:
        rate = wf.getframerate()
        sampwidth = wf.getsampwidth()
        audio_format = "PCMU" if sampwidth == 1 else "L16"
        return {
            "type": "audio",
            "format": audio_format,
            "rate": rate,
            "channels": ["customer"],
        }


# ---------------------------------------------------------------------------
# Protocol message builders
# ---------------------------------------------------------------------------

def _open_msg(cfg: StubConfig, seq: int) -> str:
    media = _wav_media_info(cfg.audio_path)
    return json.dumps({
        "version": "2",
        "type": "open",
        "seq": seq,
        "id": cfg.conversation_id,
        "serverseq": 0,
        "position": "0",
        "parameters": {
            "conversationId": cfg.conversation_id,
            "participant": {
                "id": str(uuid.uuid4()),
                "ani": "+4500000001",
                "aniName": "Test Caller",
                "dnis": "+4500000002",
            },
            "media": [media],
            "language": cfg.language,
        },
    })


def _ping_msg(cfg: StubConfig, seq: int) -> str:
    return json.dumps({
        "version": "2",
        "type": "ping",
        "seq": seq,
        "id": cfg.conversation_id,
        "serverseq": 0,
        "position": "0",
        "parameters": {},
    })


def _close_msg(cfg: StubConfig, seq: int) -> str:
    return json.dumps({
        "version": "2",
        "type": "close",
        "seq": seq,
        "id": cfg.conversation_id,
        "serverseq": 0,
        "position": "0",
        "parameters": {"reason": "end"},
    })


def _paused_msg(cfg: StubConfig, seq: int) -> str:
    return json.dumps({
        "version": "2",
        "type": "paused",
        "seq": seq,
        "id": cfg.conversation_id,
        "serverseq": 0,
        "position": "0",
        "parameters": {},
    })


def _resumed_msg(cfg: StubConfig, seq: int) -> str:
    return json.dumps({
        "version": "2",
        "type": "resumed",
        "seq": seq,
        "id": cfg.conversation_id,
        "serverseq": 0,
        "position": "0",
        "parameters": {},
    })


# ---------------------------------------------------------------------------
# Session runner
# ---------------------------------------------------------------------------

class StubSession:
    """Manages one stub AudioHook client session."""

    def __init__(self, cfg: StubConfig) -> None:
        self.cfg = cfg
        self.seq = 0
        self.paused = False
        self.received: list[dict] = []

    def _next_seq(self) -> int:
        self.seq += 1
        return self.seq

    def _make_headers(self, session_id: str) -> dict[str, str]:
        correlation_id = str(uuid.uuid4())
        sig_hdrs = build_auth_headers(
            method="GET",
            path="/audiohook",
            authority=self.cfg.url.split("//")[1].split("/")[0],  # host:port
            api_key=self.cfg.api_key,
            client_secret_b64=self.cfg.client_secret,
            org_id=self.cfg.org_id,
            session_id=session_id,
            correlation_id=correlation_id,
        )
        return {
            "X-Api-Key": self.cfg.api_key,
            "Audiohook-Organization-Id": self.cfg.org_id,
            "Audiohook-Session-Id": session_id,
            "Audiohook-Correlation-Id": correlation_id,
            **sig_hdrs,                 # adds Signature-Input and Signature
        }

    async def run(self) -> list[dict]:
        """Connect, stream audio, close. Returns all server messages received."""
        session_id = str(uuid.uuid4())
        headers = self._make_headers(session_id)

        async with websockets.connect(
            self.cfg.url,
            additional_headers=headers,
            max_size=10 * 1024 * 1024,
        ) as ws:
            # 1) OPEN handshake
            await ws.send(_open_msg(self.cfg, self._next_seq()))
            opened = await _recv_json(ws, timeout=10)
            if opened is None:
                raise RuntimeError("No response to open")
            self.received.append(opened)
            if opened.get("type") != "opened":
                raise RuntimeError(f"Expected 'opened', got: {opened.get('type')!r}")

            # 2) Stream audio + handle server control messages concurrently
            await self._stream_audio(ws)

            # 3) CLOSE
            await ws.send(_close_msg(self.cfg, self._next_seq()))
            try:
                closed = await _recv_json(ws, timeout=10)
                if closed:
                    self.received.append(closed)
            except Exception:
                pass

        return self.received

    async def _stream_audio(self, ws) -> None:
        frames_sent = 0
        started = time.monotonic()
        ping_counter = 0

        async for chunk, dur_s in _read_wav_frames(self.cfg.audio_path, self.cfg.frame_ms):
            # Drain incoming control messages without blocking
            while True:
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=0.001)
                    msg = json.loads(raw) if isinstance(raw, str) else None
                    if msg:
                        self.received.append(msg)
                        await self._handle_server_msg(ws, msg)
                except asyncio.TimeoutError:
                    break
                except websockets.exceptions.ConnectionClosed:
                    return

            if not self.paused:
                await ws.send(chunk)
                frames_sent += 1

            if self.cfg.realtime:
                await asyncio.sleep(dur_s)

            # Send a ping every 5 seconds worth of audio
            ping_counter += 1
            if ping_counter % max(1, int(5000 / self.cfg.frame_ms)) == 0:
                await ws.send(_ping_msg(self.cfg, self._next_seq()))

        elapsed = time.monotonic() - started
        print(f"[stub] Sent {frames_sent} frames in {elapsed:.1f}s")

    async def _handle_server_msg(self, ws, msg: dict) -> None:
        t = msg.get("type", "")
        if t == "pong":
            pass
        elif t == "pause":
            self.paused = True
            await ws.send(_paused_msg(self.cfg, self._next_seq()))
        elif t == "resume":
            self.paused = False
            await ws.send(_resumed_msg(self.cfg, self._next_seq()))
        elif t in ("disconnect", "error"):
            raise RuntimeError(f"Server sent {t}: {msg.get('parameters')}")


async def _recv_json(ws, timeout: float = 5.0) -> dict | None:
    try:
        raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
        if isinstance(raw, str):
            return json.loads(raw)
        return None
    except (asyncio.TimeoutError, websockets.exceptions.ConnectionClosed):
        return None


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="AudioHook stub client")
    p.add_argument("--url", default="ws://localhost:8080/audiohook")
    p.add_argument("--audio", default="tests/fixtures/sample_da.wav")
    p.add_argument("--conversation-id", default="")
    p.add_argument("--api-key", default=os.environ.get("AUDIOHOOK_API_KEY", ""))
    p.add_argument("--client-secret", default=os.environ.get("AUDIOHOOK_CLIENT_SECRET", ""))
    p.add_argument("--language", default="da-DK")
    p.add_argument("--frame-ms", type=int, default=100)
    p.add_argument("--no-realtime", action="store_true")
    return p


async def _main() -> None:
    args = _build_parser().parse_args()
    cfg = StubConfig(
        url=args.url,
        audio_path=args.audio,
        conversation_id=args.conversation_id or str(uuid.uuid4()),
        api_key=args.api_key,
        client_secret=args.client_secret,
        frame_ms=args.frame_ms,
        realtime=not args.no_realtime,
        language=args.language,
    )
    session = StubSession(cfg)
    msgs = await session.run()
    print(f"[stub] session complete, received {len(msgs)} server messages")
    for m in msgs:
        print(f"  {m.get('type')}: {m.get('parameters', {})}")


if __name__ == "__main__":
    asyncio.run(_main())
