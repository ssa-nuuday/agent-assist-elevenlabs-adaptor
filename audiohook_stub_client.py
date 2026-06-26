"""
tests/stub/audiohook_stub_client.py

Starter sketch of a *stub* Genesys AudioHook Monitor client for the POC.
It stands in for a real Genesys org: it connects to the adapter's WSS endpoint,
performs the AudioHook open handshake, streams an audio fixture as AudioHook
frames at real-time pace, then closes.

THIS IS A SKELETON. The exact wire format (message JSON schemas, the binary audio
frame layout, and the HTTP-signature handshake) MUST be taken from:
  - Genesys protocol reference:
      https://developer.genesys.cloud/devapps/audiohook/protocol-reference
  - Genesys reference implementation (the `audiohook` library shows signatures + framing):
      https://github.com/purecloudlabs/audiohook-reference-implementation
Every `TODO(confirm)` below marks something to verify against those sources before relying on it.

Run (example):
    python tests/stub/audiohook_stub_client.py \
        --url ws://localhost:8080/audiohook \
        --audio tests/fixtures/sample_da.wav \
        --conversation-id poc-0001
"""

import argparse
import asyncio
import json
import time
import uuid
import wave
from dataclasses import dataclass

import websockets  # pip install websockets


# --- AudioHook message types we expect to send/receive. TODO(confirm) exact set + casing. ---
CLIENT_MSGS = {"open", "ping", "close"}
SERVER_MSGS = {"opened", "pong", "closed", "pause", "resume", "error", "discarded"}


@dataclass
class StubConfig:
    url: str
    audio_path: str
    conversation_id: str
    api_key: str = "replace-me"
    client_secret: str = "replace-me-base64"
    frame_ms: int = 100
    realtime: bool = True


def build_auth_headers(cfg: StubConfig) -> dict:
    """
    AudioHook authenticates the WebSocket upgrade with an HTTP message signature
    derived from the API key + base64 client secret.
    TODO(confirm): implement the exact signature scheme (signature-input, signature,
    and any x-api-key header) per the protocol reference / reference-impl audiohook lib.
    For an early local run against your own adapter you may temporarily accept a simple
    api-key header, but real Genesys requires the full signed handshake.
    """
    return {
        "X-API-KEY": cfg.api_key,
        # "Signature-Input": "...",   # TODO(confirm)
        # "Signature": "...",         # TODO(confirm)
        "Audiohook-Organization-Id": "poc-org",   # TODO(confirm header name)
        "Audiohook-Correlation-Id": str(uuid.uuid4()),
    }


def open_message(cfg: StubConfig, seq: int) -> dict:
    """
    The 'open' message tells the server the session params + media format.
    TODO(confirm) the full schema (participant, media list, language, position, etc.).
    """
    return {
        "version": "2",                      # TODO(confirm) protocol version
        "type": "open",
        "seq": seq,
        "id": cfg.conversation_id,           # TODO(confirm) which id field carries the conversation id
        "parameters": {
            "conversationId": cfg.conversation_id,
            "participant": {"id": str(uuid.uuid4()), "ani": "+4500000000", "dnis": "+4511111111"},
            "media": [
                {
                    "type": "audio",
                    "format": "PCMU",        # TODO(confirm) PCMU | L16
                    "rate": 8000,            # TODO(confirm)
                    "channels": ["customer"] # mono customer leg for Monitor; TODO(confirm)
                }
            ],
        },
    }


def close_message(seq: int, conversation_id: str) -> dict:
    return {"version": "2", "type": "close", "seq": seq, "id": conversation_id, "parameters": {"reason": "end"}}


def ping_message(seq: int, conversation_id: str) -> dict:
    return {"version": "2", "type": "ping", "seq": seq, "id": conversation_id, "parameters": {}}


def read_audio_frames(path: str, frame_ms: int):
    """
    Yield raw audio chunks of frame_ms each from a WAV file.
    TODO(confirm): match the encoding/rate/channels the adapter+ElevenLabs expect; transcode the
    fixture beforehand (e.g. to 8 kHz u-law mono) if needed so the stub mimics Genesys output.
    Audio is sent as BINARY WebSocket frames (not JSON). TODO(confirm) any per-frame header.
    """
    with wave.open(path, "rb") as wf:
        rate = wf.getframerate()
        bytes_per_sample = wf.getsampwidth() * wf.getnchannels()
        frames_per_chunk = int(rate * (frame_ms / 1000.0))
        chunk_bytes = frames_per_chunk * bytes_per_sample
        while True:
            data = wf.readframes(frames_per_chunk)
            if not data:
                break
            yield data, (len(data) / chunk_bytes) * (frame_ms / 1000.0)


async def run(cfg: StubConfig):
    headers = build_auth_headers(cfg)
    print(f"[stub] connecting to {cfg.url}")
    async with websockets.connect(cfg.url, extra_headers=headers, max_size=None) as ws:
        seq = 1

        # 1) OPEN handshake
        await ws.send(json.dumps(open_message(cfg, seq)))
        seq += 1
        opened = json.loads(await ws.recv())
        print(f"[stub] server replied: {opened.get('type')}")
        # TODO(confirm) assert opened['type'] == 'opened' and read any negotiated params

        # 2) Stream audio frames as BINARY messages, optionally at real-time pace
        first_sent = time.monotonic()
        sent = 0
        for chunk, dur_s in read_audio_frames(cfg.audio_path, cfg.frame_ms):
            await ws.send(chunk)                      # binary frame
            sent += 1
            if cfg.realtime:
                await asyncio.sleep(dur_s)
            # Drain any server control messages without blocking (pause/resume/error)
            try:
                msg = await asyncio.wait_for(ws.recv(), timeout=0)
                _handle_server(msg)
            except asyncio.TimeoutError:
                pass
        print(f"[stub] streamed {sent} frames in {time.monotonic()-first_sent:.1f}s")

        # 3) CLOSE
        await ws.send(json.dumps(close_message(seq, cfg.conversation_id)))
        try:
            closed = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
            print(f"[stub] server replied: {closed.get('type')}")
        except asyncio.TimeoutError:
            print("[stub] no closed ack (ok for early POC)")


def _handle_server(msg):
    if isinstance(msg, bytes):
        return  # Monitor server should not send audio back; ignore
    try:
        data = json.loads(msg)
    except ValueError:
        return
    t = data.get("type")
    if t in ("pause", "resume", "error", "discarded"):
        print(f"[stub] <- {t}: {data.get('parameters')}")
    # TODO(confirm) respond to ping with pong if the server pings the client


def parse_args() -> StubConfig:
    p = argparse.ArgumentParser()
    p.add_argument("--url", default="ws://localhost:8080/audiohook")
    p.add_argument("--audio", default="tests/fixtures/sample_da.wav")
    p.add_argument("--conversation-id", default="poc-0001")
    p.add_argument("--frame-ms", type=int, default=100)
    p.add_argument("--no-realtime", action="store_true")
    a = p.parse_args()
    return StubConfig(
        url=a.url, audio_path=a.audio, conversation_id=a.conversation_id,
        frame_ms=a.frame_ms, realtime=not a.no_realtime,
    )


if __name__ == "__main__":
    asyncio.run(run(parse_args()))
