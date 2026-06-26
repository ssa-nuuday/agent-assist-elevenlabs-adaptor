"""ElevenLabs Scribe Realtime STT provider.

Connects to wss://api.elevenlabs.io/v1/speech-to-text/realtime per session,
streams base64-encoded audio, and emits partial + committed transcripts.

References
----------
- ElevenLabs Python SDK: elevenlabs/realtime/scribe.py, connection.py
- Confirmed endpoint + message format from SDK source (see PLAN.md §2.3)
"""

import asyncio
import base64
import json
import logging
import urllib.parse
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import websockets
import websockets.exceptions

from adapter.stt.base import ErrorCallback, STTProvider, TranscriptCallback

if TYPE_CHECKING:
    from adapter.config import Config

logger = logging.getLogger(__name__)

_BASE_URL = "wss://api.elevenlabs.io/v1/speech-to-text/realtime"

# Bounded outbound audio queue per session. Decouples the inbound AudioHook
# receive loop from ElevenLabs send latency (backpressure) and buffers the
# first frames that arrive before the WS finishes connecting. ~100 ms frames
# → 200 entries ≈ 20 s; when full we shed the OLDEST frame (realtime audio
# must not stall the call to preserve stale samples).
_AUDIO_QUEUE_MAX = 200

# Seconds to wait after requesting a final commit, so a trailing
# committed_transcript can arrive before we close the socket.
_FLUSH_GRACE_SECS = 1.0

# ElevenLabs message_types that are fatal for the session.
_FATAL_MSG_TYPES = frozenset({
    "auth_error", "quota_exceeded", "transcriber_error",
    "unaccepted_terms_error", "rate_limited", "invalid_api_key",
})

# Map AudioHook format + rate → ElevenLabs audio_format query param.
# PCMU is G.711 µ-law 8-bit; ElevenLabs "ulaw_8000" is the same encoding.
_FORMAT_MAP: dict[tuple[str, int], str] = {
    ("PCMU", 8000): "ulaw_8000",
    ("L16", 8000):  "pcm_8000",
    ("L16", 16000): "pcm_16000",
    ("L16", 22050): "pcm_22050",
    ("L16", 24000): "pcm_24000",
    ("L16", 44100): "pcm_44100",
    ("L16", 48000): "pcm_48000",
}


@dataclass
class _Session:
    session_id: str
    on_transcript: TranscriptCallback
    on_error: "ErrorCallback | None" = None
    ws: "websockets.WebSocketClientProtocol | None" = field(default=None)
    receiver_task: asyncio.Task | None = field(default=None)
    connect_task: asyncio.Task | None = field(default=None)
    sender_task: asyncio.Task | None = field(default=None)
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    audio_format: str = "ulaw_8000"
    # Frames are enqueued here (even before the WS is ready) and drained by the
    # sender task once connected — see _AUDIO_QUEUE_MAX.
    queue: "asyncio.Queue[bytes]" = field(
        default_factory=lambda: asyncio.Queue(maxsize=_AUDIO_QUEUE_MAX)
    )
    # Set during deliberate teardown so an expected WS close isn't reported as
    # a fatal error via on_error.
    closing: bool = False

    async def fire_error(self, message: str) -> None:
        if self.on_error and not self.closing:
            self.closing = True   # only surface the first fatal error
            try:
                await self.on_error(self.session_id, message)
            except Exception:      # noqa: BLE001 - error callback must not crash us
                pass


class ElevenLabsSTT(STTProvider):
    """Stream audio to ElevenLabs Scribe and emit transcripts via callback."""

    def __init__(self, config: "Config") -> None:
        self._config = config
        self._sessions: dict[str, _Session] = {}
        self._log = logger.getChild("ElevenLabsSTT")

    # ------------------------------------------------------------------
    # STTProvider interface
    # ------------------------------------------------------------------

    async def start_session(
        self,
        session_id: str,
        audio_format: str,
        sample_rate: int,
        language: str,
        on_transcript: TranscriptCallback,
        on_error: "ErrorCallback | None" = None,
    ) -> None:
        el_format = _FORMAT_MAP.get(
            (audio_format.upper(), sample_rate),
            f"pcm_{sample_rate}",
        )
        # AudioHook carries BCP-47 (e.g. "da-DK"); ElevenLabs wants ISO-639-1/3
        # ("da"). Passing the region subtag is rejected as invalid_request.
        raw_lang = language or self._config.elevenlabs_language_code
        lang = raw_lang.split("-")[0] if raw_lang else ""

        params: dict[str, str] = {
            "model_id": self._config.elevenlabs_model_id,
            "audio_format": el_format,
            "commit_strategy": self._config.elevenlabs_commit_strategy,
        }
        if lang:
            params["language_code"] = lang

        url = f"{_BASE_URL}?{urllib.parse.urlencode(params)}"
        headers = {"xi-api-key": self._config.elevenlabs_api_key}

        sess = _Session(
            session_id=session_id,
            on_transcript=on_transcript,
            on_error=on_error,
            audio_format=el_format,
        )
        self._sessions[session_id] = sess

        # Connect in the background so the AudioHook handler can ACK "opened"
        # immediately without blocking on ElevenLabs network latency. Audio that
        # arrives before the WS is ready is buffered in sess.queue and flushed by
        # the sender task on connect, so the start of the call isn't clipped.
        sess.connect_task = asyncio.create_task(
            self._connect_and_init(sess, url, headers),
            name=f"el-connect-{session_id}",
        )

        self._log.info("ElevenLabs session queued", extra={
            "session_id": session_id,
            "el_format": el_format,
            "language": lang or "(auto)",
            "model": self._config.elevenlabs_model_id,
        })

    async def _connect_and_init(
        self, sess: _Session, url: str, headers: dict[str, str]
    ) -> None:
        try:
            ws = await websockets.connect(
                url,
                additional_headers=headers,
                max_size=10 * 1024 * 1024,
                open_timeout=10,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._log.warning(
                "ElevenLabs connect failed for %s: %s", sess.session_id, exc
            )
            sess.ready.set()
            # Surface the failure so the AudioHook session can disconnect instead
            # of streaming a whole call into a dead connection.
            await sess.fire_error(f"connect failed: {exc}")
            return

        sess.ws = ws
        sess.receiver_task = asyncio.create_task(
            self._receive_loop(sess),
            name=f"el-recv-{sess.session_id}",
        )
        sess.sender_task = asyncio.create_task(
            self._sender_loop(sess),
            name=f"el-send-{sess.session_id}",
        )
        self._log.info(
            "ElevenLabs WS connected", extra={"session_id": sess.session_id}
        )

    async def send_audio(self, session_id: str, audio: bytes) -> None:
        # Non-blocking enqueue. Never await the socket here — that would couple
        # ElevenLabs send latency to the AudioHook receive loop. When the queue
        # is full we drop the OLDEST frame (realtime audio: shed stale samples
        # rather than stall the live call).
        sess = self._sessions.get(session_id)
        if not sess:
            return
        try:
            sess.queue.put_nowait(audio)
        except asyncio.QueueFull:
            try:
                sess.queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            try:
                sess.queue.put_nowait(audio)
            except asyncio.QueueFull:
                pass

    async def _sender_loop(self, sess: _Session) -> None:
        assert sess.ws is not None
        try:
            while True:
                audio = await sess.queue.get()
                b64 = base64.b64encode(audio).decode("ascii")
                await sess.ws.send(json.dumps({
                    "message_type": "input_audio_chunk",
                    "audio_base_64": b64,
                }))
        except (asyncio.CancelledError, websockets.exceptions.ConnectionClosed):
            pass
        except Exception as exc:      # noqa: BLE001
            self._log.debug(
                "ElevenLabs sender stopped: %s", exc,
                extra={"session_id": sess.session_id},
            )

    async def end_session(self, session_id: str) -> None:
        sess = self._sessions.pop(session_id, None)
        if not sess:
            return

        # Mark deliberate teardown so the expected WS close isn't reported as a
        # fatal error to the AudioHook layer.
        sess.closing = True

        # Cancel background connect if still pending
        if sess.connect_task and not sess.connect_task.done():
            sess.connect_task.cancel()
            try:
                await asyncio.wait_for(sess.connect_task, timeout=1.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass

        # Stop sending new audio (the call has ended).
        if sess.sender_task and not sess.sender_task.done():
            sess.sender_task.cancel()
            try:
                await asyncio.wait_for(sess.sender_task, timeout=1.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass

        # Flush: ask for a final commit and let the receiver emit any trailing
        # committed_transcript before we tear the socket down. With VAD this
        # commit may be a no-op; it is strictly best-effort.
        if sess.ws:
            try:
                await asyncio.wait_for(
                    sess.ws.send(json.dumps({
                        "message_type": "input_audio_chunk",
                        "audio_base_64": "",
                        "commit": True,
                    })),
                    timeout=1.0,
                )
                await asyncio.sleep(_FLUSH_GRACE_SECS)
            except Exception:
                pass

        # Cancel the receiver before closing so it doesn't race with ws.close()
        if sess.receiver_task and not sess.receiver_task.done():
            sess.receiver_task.cancel()

        if sess.ws:
            try:
                await asyncio.wait_for(sess.ws.close(), timeout=2.0)
            except Exception:
                pass

        if sess.receiver_task:
            try:
                await asyncio.wait_for(sess.receiver_task, timeout=1.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass

        self._log.info("ElevenLabs session ended", extra={"session_id": session_id})

    async def close(self) -> None:
        for sid in list(self._sessions.keys()):
            await self.end_session(sid)

    # ------------------------------------------------------------------
    # Receive loop (background task per session)
    # ------------------------------------------------------------------

    async def _receive_loop(self, sess: _Session) -> None:
        assert sess.ws is not None
        try:
            async for raw in sess.ws:
                try:
                    data = json.loads(raw)
                except json.JSONDecodeError:
                    continue

                msg_type = data.get("message_type", "")

                if msg_type == "session_started":
                    sess.ready.set()

                elif msg_type == "partial_transcript":
                    text = data.get("text", "")
                    if text:
                        await sess.on_transcript(sess.session_id, text, False)

                elif msg_type == "committed_transcript":
                    text = data.get("text", "")
                    if text:
                        await sess.on_transcript(sess.session_id, text, True)

                elif msg_type in _FATAL_MSG_TYPES:
                    detail = data.get("message") or data.get("error") or ""
                    self._log.error("ElevenLabs error: %s — %s", msg_type, detail, extra={
                        "session_id": sess.session_id,
                    })
                    await sess.fire_error(f"{msg_type}: {detail}")

                else:
                    self._log.debug("ElevenLabs msg: %s", msg_type, extra={
                        "session_id": sess.session_id,
                    })

        except websockets.exceptions.ConnectionClosedOK:
            pass
        except asyncio.CancelledError:
            pass
        except websockets.exceptions.ConnectionClosedError as exc:
            # Abnormal close mid-call (not our deliberate teardown) — surface it.
            self._log.warning("ElevenLabs WS dropped mid-stream", extra={
                "session_id": sess.session_id,
            })
            await sess.fire_error(f"connection closed: {exc}")
        except Exception as exc:
            self._log.error("ElevenLabs receive loop error", exc_info=exc, extra={
                "session_id": sess.session_id,
            })
            await sess.fire_error(f"receive loop error: {exc}")
        finally:
            sess.ready.set()     # unblock any waiter on abnormal close
