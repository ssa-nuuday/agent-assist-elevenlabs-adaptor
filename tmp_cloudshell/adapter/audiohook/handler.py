"""AudioHook Monitor session handler.

Manages one WebSocket connection from a Genesys AudioHook client (or stub).
Drives the protocol state machine and delegates audio to the STTProvider.
This module does NOT import from adapter.stt.elevenlabs — it only knows
about the STTProvider interface.
"""

import array
import asyncio
import json
import logging
import time
from enum import Enum, auto
from typing import TYPE_CHECKING, Any

import aiohttp
from fastapi import WebSocket
from pydantic import ValidationError

from adapter.audiohook.models import (
    ClientMessage,
    CloseMessage,
    MediaChannelInfo,
    OpenMessage,
    PingMessage,
    UpdateMessage,
    make_closed,
    make_disconnect,
    make_opened,
    make_pong,
)

if TYPE_CHECKING:
    from adapter.config import Config
    from adapter.stt.base import STTProvider

logger = logging.getLogger(__name__)


def _swap16(data: bytes) -> bytes:
    """Swap the byte order of 16-bit samples (big-endian <-> little-endian).

    AudioHook L16 is big-endian (RTP/RFC 3551 telephony convention); ElevenLabs
    pcm_* formats expect little-endian. Forwarding raw L16 unchanged would
    byte-swap every sample into noise.
    """
    if len(data) & 1:
        data = data[:-1]   # drop a dangling byte from a truncated frame
    a = array.array("h")
    a.frombytes(data)
    a.byteswap()
    return a.tobytes()


class SessionState(Enum):
    INIT = auto()
    OPEN = auto()
    PAUSED = auto()
    CLOSING = auto()
    CLOSED = auto()


class AudioHookSession:
    """Lifecycle for one Genesys AudioHook Monitor WebSocket session."""

    def __init__(
        self,
        websocket: WebSocket,
        config: "Config",
        stt_provider: "STTProvider",
        http_session: aiohttp.ClientSession,
    ) -> None:
        self.ws = websocket
        self.config = config
        self.stt = stt_provider
        self.http = http_session

        self.state = SessionState.INIT
        self.conversation_id: str = ""
        self.server_seq: int = 0
        self.last_client_seq: int = 0
        self.audio_format: str = "PCMU"

        self._first_audio_at: float | None = None
        self._first_transcript_at: float | None = None
        self._log = logger.getChild("session")

    # ------------------------------------------------------------------
    # Main loop
    # ------------------------------------------------------------------

    async def run(self) -> None:
        try:
            await self._receive_loop()
        except Exception as exc:
            self._log.error("Session crashed", exc_info=exc, extra={
                "conversation_id": self.conversation_id,
            })
        finally:
            await self._cleanup()

    async def _receive_loop(self) -> None:
        while True:
            try:
                raw = await self.ws.receive()
            except Exception:
                break

            msg_type = raw.get("type", "")
            if msg_type == "websocket.disconnect":
                self._log.info("Client disconnected", extra={
                    "conversation_id": self.conversation_id,
                    "code": raw.get("code"),
                })
                break

            if msg_type != "websocket.receive":
                continue

            if raw.get("bytes"):
                await self._handle_audio(raw["bytes"])
            elif raw.get("text"):
                try:
                    await self._handle_text(raw["text"])
                except Exception as exc:
                    self._log.warning("Error handling text frame", exc_info=exc)

    # ------------------------------------------------------------------
    # Message routing
    # ------------------------------------------------------------------

    async def _handle_text(self, text: str) -> None:
        try:
            data: dict[str, Any] = json.loads(text)
        except json.JSONDecodeError:
            self._log.warning("Received non-JSON text frame, ignoring")
            return

        msg_kind = data.get("type", "")
        self._log.debug("← %s seq=%s", msg_kind, data.get("seq"))

        # Track the last client seq so server messages can echo it in "clientseq".
        if isinstance(data.get("seq"), int):
            self.last_client_seq = data["seq"]

        match msg_kind:
            case "open":
                await self._handle_open(data)
            case "ping":
                await self._handle_ping(data)
            case "close":
                await self._handle_close(data)
            case "update":
                await self._handle_update(data)
            case "paused":
                self.state = SessionState.PAUSED
                self._log.info("Session paused", extra={"conversation_id": self.conversation_id})
            case "resumed":
                self.state = SessionState.OPEN
                self._log.info("Session resumed", extra={"conversation_id": self.conversation_id})
            case _:
                self._log.debug("Ignoring message type: %s", msg_kind)

    async def _handle_open(self, data: dict[str, Any]) -> None:
        try:
            msg = OpenMessage.model_validate(data)
        except ValidationError as exc:
            self._log.warning("Invalid open message: %s", exc)
            await self._send_disconnect("error")
            return

        params = msg.parameters
        self.conversation_id = params.conversationId or msg.id
        media_list = params.media

        # Prefer PCMU (G.711 µ-law): it maps byte-for-byte to ElevenLabs
        # ulaw_8000 with no encoding/endianness conversion. L16 works too but is
        # big-endian and must be byte-swapped (see _handle_audio), so it's a
        # second choice. Fall back to PCMU/8000 if the client offered nothing.
        selected: MediaChannelInfo
        if media_list:
            selected = next(
                (m for m in media_list if m.format.upper() == "PCMU"),
                media_list[0],
            )
        else:
            selected = MediaChannelInfo(format="PCMU", rate=8000, channels=["external"])

        self.audio_format = selected.format.upper()
        language = params.language or self.config.elevenlabs_language_code

        try:
            await self.stt.start_session(
                session_id=self.conversation_id,
                audio_format=selected.format,
                sample_rate=selected.rate,
                language=language,
                on_transcript=self._on_transcript,
                on_error=self._on_stt_error,
            )
        except Exception as exc:
            self._log.error("Failed to start STT session", exc_info=exc)
            await self._send_disconnect("error")
            return

        self.state = SessionState.OPEN
        await self._send_json(make_opened(msg, [selected], self._next_seq()))

        self._log.info("Session opened", extra={
            "conversation_id": self.conversation_id,
            "format": selected.format,
            "rate": selected.rate,
            "language": language,
        })

    async def _handle_ping(self, data: dict[str, Any]) -> None:
        try:
            msg = PingMessage.model_validate(data)
        except ValidationError:
            msg = ClientMessage.model_validate(data)
        await self._send_json(make_pong(msg, self._next_seq()))

    async def _handle_close(self, data: dict[str, Any]) -> None:
        self.state = SessionState.CLOSING
        try:
            msg = CloseMessage.model_validate(data)
        except ValidationError:
            msg = ClientMessage.model_validate(data)

        # ACK the close immediately so the client isn't left waiting while
        # we tear down the outbound ElevenLabs connection.
        await self._send_json(make_closed(msg, self._next_seq()))
        self.state = SessionState.CLOSED

        self._log.info("Session closed normally", extra={
            "conversation_id": self.conversation_id,
        })

        if self.conversation_id:
            asyncio.create_task(
                self._teardown_stt(self.conversation_id),
                name=f"stt-teardown-{self.conversation_id}",
            )

    async def _handle_update(self, data: dict[str, Any]) -> None:
        try:
            msg = UpdateMessage.model_validate(data)
            if msg.parameters.language:
                self._log.info("Language update: %s", msg.parameters.language, extra={
                    "conversation_id": self.conversation_id,
                })
        except ValidationError:
            pass

    async def _handle_audio(self, audio: bytes) -> None:
        if self.state != SessionState.OPEN:
            return
        if not self.conversation_id:
            return

        if self._first_audio_at is None:
            self._first_audio_at = time.monotonic()

        # AudioHook L16 is big-endian; ElevenLabs pcm_* is little-endian.
        if self.audio_format == "L16":
            audio = _swap16(audio)

        try:
            await self.stt.send_audio(self.conversation_id, audio)
        except Exception as exc:
            self._log.warning("Failed to send audio to STT", exc_info=exc)

    # ------------------------------------------------------------------
    # Transcript callback (called by STTProvider)
    # ------------------------------------------------------------------

    async def _on_transcript(self, session_id: str, text: str, is_final: bool) -> None:
        if not text.strip():
            return

        now = time.monotonic()
        if self._first_transcript_at is None:
            self._first_transcript_at = now
            if self._first_audio_at is not None:
                latency_ms = (now - self._first_audio_at) * 1000
                self._log.info("First-transcript latency", extra={
                    "latency_ms": round(latency_ms, 1),
                    "conversation_id": self.conversation_id,
                })

        self._log.info("Transcript", extra={
            "text": text,
            "is_final": is_final,
            "conversation_id": self.conversation_id,
        })

        await self._post_transcript(text, is_final)

    async def _post_transcript(self, text: str, is_final: bool) -> None:
        url = self.config.transcript_webhook_url
        if not url:
            return

        payload = {
            "conversation_id": self.conversation_id,
            "type": "final" if is_final else "partial",
            "text": text,
        }
        try:
            async with self.http.post(
                url,
                json=payload,
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp:
                if resp.status >= 400:
                    self._log.warning("Webhook returned %d", resp.status, extra={
                        "url": url,
                    })
        except asyncio.TimeoutError:
            self._log.warning("Webhook POST timed out", extra={"url": url})
        except Exception as exc:
            self._log.warning("Webhook POST failed", exc_info=exc)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _next_seq(self) -> int:
        self.server_seq += 1
        return self.server_seq

    async def _send_json(self, data: dict[str, Any]) -> None:
        self._log.debug("→ %s seq=%s", data.get("type"), data.get("seq"))
        try:
            await self.ws.send_text(json.dumps(data))
        except Exception as exc:
            self._log.warning("Failed to send message", exc_info=exc)

    async def _send_disconnect(self, reason: str = "error") -> None:
        await self._send_json(
            make_disconnect(
                self.conversation_id or "unknown",
                self._next_seq(),
                reason,
                client_seq=self.last_client_seq,
            )
        )

    async def _on_stt_error(self, session_id: str, message: str) -> None:
        """Fatal STT-provider failure: tell Genesys and tear the session down.

        Without this, a provider outage would leave the AudioHook session OPEN,
        streaming a live call into a dead connection with no transcripts and no
        error signal. Invoked from the provider's receive task.
        """
        if self.state in (SessionState.CLOSING, SessionState.CLOSED):
            return
        self.state = SessionState.CLOSING
        self._log.error("STT provider error; disconnecting AudioHook session", extra={
            "conversation_id": self.conversation_id,
            "detail": message,
        })
        await self._send_disconnect("error")
        self.state = SessionState.CLOSED
        # Drop the WebSocket so the receive loop exits and _cleanup runs.
        try:
            await self.ws.close(code=1011)
        except Exception:
            pass

    async def _teardown_stt(self, conversation_id: str) -> None:
        try:
            await asyncio.wait_for(
                self.stt.end_session(conversation_id), timeout=5.0
            )
        except Exception as exc:
            self._log.warning("Error during STT teardown", exc_info=exc)

    async def _cleanup(self) -> None:
        if self.conversation_id and self.state not in (SessionState.CLOSED, SessionState.INIT):
            try:
                await asyncio.wait_for(
                    self.stt.end_session(self.conversation_id), timeout=3.0
                )
            except Exception:
                pass
