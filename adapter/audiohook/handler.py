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


# G.711 µ-law decode table (byte -> linear 16-bit), for energy measurement.
_ULAW_TABLE = []
for _u in range(256):
    _v = ~_u & 0xFF
    _sign = _v & 0x80
    _exp = (_v >> 4) & 0x07
    _mant = _v & 0x0F
    _s = (((_mant << 3) + 0x84) << _exp) - 0x84
    _ULAW_TABLE.append(-_s if _sign else _s)


def _frame_rms(audio: bytes, fmt: str) -> float:
    """Approximate loudness (RMS) of one audio frame, for silence detection.

    Accepts PCMU (µ-law) or L16 (big-endian, as AudioHook sends it). Pure-Python
    and tiny — runs per ~100 ms frame.
    """
    if not audio:
        return 0.0
    if fmt == "PCMU":
        samples = [_ULAW_TABLE[b] for b in audio]
    else:  # L16, big-endian
        n = len(audio) // 2
        if n == 0:
            return 0.0
        samples = array.array("h")
        samples.frombytes(audio[: n * 2])
        if array.array("h", b"\x01\x00")[0] == 1:   # host is little-endian
            samples.byteswap()                       # interpret as big-endian
    total = 0
    for s in samples:
        total += s * s
    return (total / len(samples)) ** 0.5


def _lin2ulaw(sample: int) -> int:
    """Linear 16-bit -> G.711 µ-law byte."""
    BIAS = 0x84
    CLIP = 32635
    sign = 0x80 if sample < 0 else 0
    if sample < 0:
        sample = -sample
    if sample > CLIP:
        sample = CLIP
    sample += BIAS
    exp = 7
    mask = 0x4000
    while exp > 0 and not (sample & mask):
        exp -= 1
        mask >>= 1
    mant = (sample >> (exp + 3)) & 0x0F
    return (~(sign | (exp << 4) | mant)) & 0xFF


def _downmix(audio: bytes, fmt: str, channels: int) -> bytes:
    """Interleaved multi-channel audio -> mono (channel average), same format.

    Genesys AudioHook sends interleaved channels (e.g. external+internal). ElevenLabs
    realtime is mono, so we average the channels into one stream — capturing both
    the caller and the agent/IVR.
    """
    if channels <= 1 or not audio:
        return audio
    # Sum the channels (with clipping) rather than average: telephony usually has
    # one party speaking at a time, so summing keeps the active speaker at full
    # volume (averaging would halve it when the other channel is silent).
    if fmt == "PCMU":
        n = (len(audio) // channels) * channels
        out = bytearray(n // channels)
        for j, i in enumerate(range(0, n, channels)):
            acc = 0
            for ch in range(channels):
                acc += _ULAW_TABLE[audio[i + ch]]
            acc = 32767 if acc > 32767 else (-32768 if acc < -32768 else acc)
            out[j] = _lin2ulaw(acc)
        return bytes(out)
    # L16 big-endian
    step = 2 * channels
    n = (len(audio) // step) * step
    a = array.array("h")
    a.frombytes(audio[:n])
    little = array.array("h", b"\x01\x00")[0] == 1
    if little:
        a.byteswap()                    # interpret incoming bytes as big-endian
    mono = array.array("h", bytes(2 * (len(a) // channels)))
    for j in range(len(mono)):
        acc = 0
        for ch in range(channels):
            acc += a[j * channels + ch]
        mono[j] = 32767 if acc > 32767 else (-32768 if acc < -32768 else acc)
    if little:
        mono.byteswap()                 # emit big-endian bytes again
    return mono.tobytes()


def _extract_channel(audio: bytes, fmt: str, channels: int, idx: int) -> bytes:
    """De-interleave one channel from interleaved multi-channel audio -> mono.

    Lets us transcribe just the caller (external) or just the agent/IVR (internal)
    instead of summing both. Isolating the caller is what makes speech intelligible
    when continuous hold music / IVR audio is present on the other channel.
    """
    if channels <= 1 or not audio or idx < 0 or idx >= channels:
        return audio
    if fmt == "PCMU":
        return audio[idx::channels]
    # L16: every `channels`-th 16-bit sample, starting at `idx` (bytes unchanged).
    step = 2 * channels
    n = (len(audio) // step) * step
    out = bytearray()
    for i in range(idx * 2, n, step):
        out += audio[i:i + 2]
    return bytes(out)


# Friendly speaker labels per Genesys channel name.
_CHANNEL_LABELS = {"external": "Caller", "internal": "Agent/IVR"}


def _label_for(channel_name: str) -> str:
    return _CHANNEL_LABELS.get(channel_name.lower(), channel_name.capitalize())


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
        summarizer: "Any | None" = None,
        registry: "dict[str, Any] | None" = None,
        summary_store: "dict[str, Any] | None" = None,
    ) -> None:
        self.ws = websocket
        self.config = config
        self.stt = stt_provider
        self.http = http_session
        self.summarizer = summarizer
        self._registry = registry  # conversation_id -> this session (for external triggers)
        self._summary_store = summary_store  # conversation_id -> list of summaries (for GET retrieval)

        self.state = SessionState.INIT
        self.conversation_id: str = ""
        self.server_seq: int = 0
        self.last_client_seq: int = 0
        self.audio_format: str = "PCMU"
        self.audio_channels: int = 1
        self.channel_names: list[str] = []   # e.g. ["external", "internal"]
        # Per-channel transcription (AUDIOHOOK_CHANNEL=both): one STT session per
        # channel so the caller and agent/IVR are transcribed + labelled separately.
        self.per_channel: bool = False
        self._stt_sessions: list[tuple[str, int, str]] = []  # (stt_session_id, channel_idx, label)
        self._labels_by_session: dict[str, str] = {}

        self._first_audio_at: float | None = None
        self._first_transcript_at: float | None = None
        # Silence filter: monotonic time of the last voice-level audio frame.
        self._last_voice_at: float = 0.0
        # Diagnostics: audio-frame + pause/resume visibility.
        self._audio_frames: int = 0
        self._audio_bytes: int = 0
        self._dropped_paused: int = 0
        self._last_audio_log: float = 0.0
        self._state_since: float = 0.0
        # Diagnostics audio capture (AUDIO_CAPTURE): cap ~60 s to bound disk.
        self._cap_raw_bytes: int = 0
        self._cap_sent_bytes: int = 0
        self._cap_limit: int = 60 * 8000 * 2   # ~60 s of 8 kHz, generous for 2ch
        # Diagnostics events are POSTed to the mock app's /event (derived from the
        # transcript webhook) so they show live on the monitoring page.
        _wh = config.transcript_webhook_url
        _base = _wh.rsplit("/transcript", 1)[0] if _wh.endswith("/transcript") else ""
        self._event_url = (_base + "/event") if _base else ""
        self._summary_url = (_base + "/summary") if _base else ""
        # Call-summary state: accumulate final transcript lines for the LLM.
        self._transcript: list[tuple[str, str]] = []   # (speaker, text)
        self._summary_lock = asyncio.Lock()
        self._last_summary_len = 0                       # lines summarised so far (debounce)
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
            # Safety net: only when the call ended via a raw WebSocket disconnect
            # (state still OPEN/PAUSED). A clean AudioHook `close` sets state=CLOSED
            # and already generated the summary, so we skip here to avoid a duplicate.
            if self.state not in (SessionState.CLOSED, SessionState.CLOSING):
                self.trigger_summary("Call ended")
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
                now = time.monotonic()
                dur = round(now - self._state_since, 1)
                self._log.info("Session paused", extra={
                    "conversation_id": self.conversation_id,
                    "was_open_for_s": dur,
                    "audio_frames_so_far": self._audio_frames,
                })
                self._emit("paused", f"Genesys PAUSED audio (was active {dur}s, {self._audio_frames} frames)")
                self.state = SessionState.PAUSED
                self._state_since = now
            case "resumed":
                now = time.monotonic()
                dur = round(now - self._state_since, 1)
                self._log.info("Session resumed (Genesys is now sending audio)", extra={
                    "conversation_id": self.conversation_id,
                    "was_paused_for_s": dur,
                })
                self._emit("resumed", f"Genesys RESUMED — audio now streaming (was paused {dur}s)")
                self.state = SessionState.OPEN
                self._state_since = now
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
        self.audio_channels = max(1, len(selected.channels))
        self.channel_names = [c.lower() for c in selected.channels]
        language = params.language or self.config.elevenlabs_language_code

        # Decide which STT session(s) to open:
        #   "both"  + multi-channel → one session PER channel (labelled), so the
        #                             caller and agent/IVR are transcribed separately.
        #   "external"/"internal"   → one session for that channel only.
        #   "mix" / single channel  → one session for the (downmixed) stream.
        self.per_channel = self.config.audiohook_channel == "both" and self.audio_channels > 1
        if self.per_channel:
            for idx, chname in enumerate(self.channel_names):
                self._stt_sessions.append(
                    (f"{self.conversation_id}:{chname}", idx, _label_for(chname)))
        else:
            self._stt_sessions.append((self.conversation_id, -1, ""))
        self._labels_by_session = {sid: label for sid, _idx, label in self._stt_sessions}

        try:
            for sid, _idx, _label in self._stt_sessions:
                await self.stt.start_session(
                    session_id=sid,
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
        self._state_since = time.monotonic()
        await self._send_json(make_opened(msg, [selected], self._next_seq()))

        self._log.info("Session opened", extra={
            "conversation_id": self.conversation_id,
            "format": selected.format,
            "rate": selected.rate,
            "language": language,
            "channels": selected.channels,
            "media_offered": len(media_list),
        })
        probe = self.conversation_id.startswith("00000000-0000")
        if self.audio_channels > 1:
            mode = self.config.audiohook_channel
            if self.per_channel:
                pick = (" → per-channel: "
                        + ", ".join(f"{c}={_label_for(c)}" for c in self.channel_names))
            elif mode in self.channel_names:
                pick = f" → transcribing '{mode}' channel only"
            else:
                pick = f" → downmix {self.audio_channels}ch to mono"
        else:
            pick = ""
        self._emit("opened",
                   ("Genesys connection probe (validation, no audio)" if probe
                    else f"Call connected · {selected.format} {selected.rate}Hz · channels {selected.channels}{pick}"))

        # Register the live session so an external trigger (e.g. a Genesys
        # conversation-event webhook on transfer) can request a summary by
        # conversation id. Skip the zero-id connection probe.
        if self._registry is not None and not probe:
            self._registry[self.conversation_id] = self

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
        self._emit("closed",
                   f"Call ended · {self._audio_frames} audio frames received"
                   + (" · NO audio (stayed paused)" if self._audio_frames == 0
                      and not self.conversation_id.startswith("00000000-0000") else ""))

        # After-call summary (Azure OpenAI on Foundry) -> sidebar.
        self.trigger_summary("Call ended")

        if self.conversation_id:
            asyncio.create_task(
                self._teardown_stt(),
                name=f"stt-teardown-{self.conversation_id}",
            )

    async def _handle_update(self, data: dict[str, Any]) -> None:
        # AudioHook has no dedicated "transfer" message; the `update` message is
        # the protocol's mid-call context-change signal (and the closest thing to
        # a transfer checkpoint), so we generate a summary of the call so far.
        lang = None
        try:
            msg = UpdateMessage.model_validate(data)
            lang = msg.parameters.language
        except ValidationError:
            pass
        if lang:
            self._log.info("Language update: %s", lang, extra={
                "conversation_id": self.conversation_id})
        self._log.info("Update received (treating as transfer/context checkpoint)", extra={
            "conversation_id": self.conversation_id})
        self._emit("transfer", "Transfer / context update — generating summary")
        self.trigger_summary("Agent transfer / context update")

    async def _handle_audio(self, audio: bytes) -> None:
        if not self.conversation_id:
            return

        # Diagnostics: audio that arrives while paused is dropped per the protocol.
        if self.state != SessionState.OPEN:
            self._dropped_paused += 1
            if self._dropped_paused == 1 or self._dropped_paused % 100 == 0:
                self._log.info("Audio received while not OPEN — dropping", extra={
                    "state": self.state.name,
                    "dropped_frames": self._dropped_paused,
                    "conversation_id": self.conversation_id,
                })
            return

        now = time.monotonic()
        if self._first_audio_at is None:
            self._first_audio_at = now
            self._log.info("First audio frame received", extra={
                "conversation_id": self.conversation_id, "bytes": len(audio),
                "channels": self.audio_channels,
            })

        # Diagnostics: capture the RAW interleaved bytes exactly as Genesys sent
        # them (before any de-interleave/downmix), so we can analyse each channel.
        if self.config.audio_capture and self._cap_raw_bytes < self._cap_limit:
            self._capture("raw", audio)
            self._cap_raw_bytes += len(audio)

        # Genesys may send interleaved multi-channel; ElevenLabs is mono. Build the
        # mono payload(s) to forward: in per-channel mode each channel goes to its
        # own STT session (caller vs agent/IVR); otherwise isolate one named channel
        # or downmix to a single stream, per AUDIOHOOK_CHANNEL.
        outputs: list[tuple[str, str, bytes]] = []   # (stt_session_id, label, bytes)
        if self.per_channel:
            for sid, idx, label in self._stt_sessions:
                outputs.append((sid, label,
                                _extract_channel(audio, self.audio_format, self.audio_channels, idx)))
        elif self.audio_channels > 1:
            mode = self.config.audiohook_channel
            if mode in self.channel_names:
                chan = _extract_channel(audio, self.audio_format, self.audio_channels,
                                        self.channel_names.index(mode))
            else:
                chan = _downmix(audio, self.audio_format, self.audio_channels)
            outputs.append((self.conversation_id, "", chan))
        else:
            outputs.append((self.conversation_id, "", audio))

        self._audio_frames += 1
        log_now = now - self._last_audio_log >= 2.0
        if log_now:
            self._last_audio_log = now

        for sid, label, chan in outputs:
            rms = _frame_rms(chan, self.audio_format)
            if rms >= self.config.silence_rms_threshold:
                self._last_voice_at = now
            self._audio_bytes += len(chan)

            if log_now:
                voice = rms >= self.config.silence_rms_threshold
                tag = f" [{label}]" if label else ""
                self._emit("audio",
                           f"Audio flowing{tag} · level {round(rms)} · {'VOICE' if voice else 'silence'}",
                           rms=round(rms), voice=voice, frames=self._audio_frames,
                           speaker=label or None)

            # AudioHook L16 is big-endian; ElevenLabs pcm_* is little-endian.
            send_bytes = _swap16(chan) if self.audio_format == "L16" else chan

            # Diagnostics capture (AUDIO_CAPTURE): exact bytes forwarded to STT.
            if self.config.audio_capture and self._cap_sent_bytes < self._cap_limit:
                self._capture(f"sent_{label or 'mono'}", send_bytes)
                self._cap_sent_bytes += len(send_bytes)

            try:
                await self.stt.send_audio(sid, send_bytes)
            except Exception as exc:
                self._log.warning("Failed to send audio to STT", exc_info=exc)

    # ------------------------------------------------------------------
    # Transcript callback (called by STTProvider)
    # ------------------------------------------------------------------

    async def _on_transcript(self, session_id: str, text: str, is_final: bool) -> None:
        if not text.strip():
            return

        now = time.monotonic()

        # Silence/hallucination filter: STT models invent words from silence/noise.
        # If no voice-level audio arrived recently, treat this transcript as a
        # hallucination and drop it.
        if self.config.silence_filter:
            if now - self._last_voice_at > self.config.silence_window_s:
                self._log.info("Suppressed likely-hallucination transcript (silence)", extra={
                    "text": text[:60],
                    "conversation_id": self.conversation_id,
                })
                self._emit("suppressed", f"Filtered (silence/no voice): \"{text[:50]}\"")
                return
        if self._first_transcript_at is None:
            self._first_transcript_at = now
            if self._first_audio_at is not None:
                latency_ms = (now - self._first_audio_at) * 1000
                self._log.info("First-transcript latency", extra={
                    "latency_ms": round(latency_ms, 1),
                    "conversation_id": self.conversation_id,
                })

        speaker = self._labels_by_session.get(session_id, "")
        self._log.info("Transcript", extra={
            "text": text,
            "is_final": is_final,
            "conversation_id": self.conversation_id,
            "speaker": speaker or None,
        })

        # Accumulate finalised lines for call summaries (ignore interim partials).
        if is_final:
            self._transcript.append((speaker or "Speaker", text.strip()))

        await self._post_transcript(text, is_final, speaker)

    async def _post_transcript(self, text: str, is_final: bool, speaker: str = "") -> None:
        payload = {
            "conversation_id": self.conversation_id,
            "type": "final" if is_final else "partial",
            "text": text,
            "speaker": speaker,
        }
        # 1) Monitoring page (partials + finals, for the live transcript view).
        url = self.config.transcript_webhook_url
        if url:
            try:
                async with self.http.post(
                    url, json=payload, timeout=aiohttp.ClientTimeout(total=5),
                ) as resp:
                    if resp.status >= 400:
                        self._log.warning("Webhook returned %d", resp.status, extra={"url": url})
            except asyncio.TimeoutError:
                self._log.warning("Webhook POST timed out", extra={"url": url})
            except Exception as exc:
                self._log.warning("Webhook POST failed", exc_info=exc)
        # 2) Cognigy — final lines only (interim partials would be noise downstream).
        if is_final:
            await self._post_cognigy("transcript", text, payload)

    # ------------------------------------------------------------------
    # Call summaries (Azure OpenAI on Foundry) -> monitoring sidebar
    # ------------------------------------------------------------------

    def trigger_summary(self, reason: str) -> None:
        """Fire-and-forget: generate a call summary and post it to the sidebar.

        Called on the AudioHook `close` (after-call), the `update` message
        (mid-call / transfer checkpoint), and external triggers.
        """
        if self.summarizer is None or not self._summary_url:
            return
        asyncio.create_task(self._make_summary(reason),
                            name=f"summary-{self.conversation_id}")

    async def _make_summary(self, reason: str) -> None:
        # Serialise + debounce: skip if nothing new has been said since last summary.
        async with self._summary_lock:
            lines = list(self._transcript)
            if len(lines) <= self._last_summary_len:
                self._log.info("Summary skipped (no new transcript)", extra={
                    "conversation_id": self.conversation_id, "reason": reason})
                return
            self._last_summary_len = len(lines)
            try:
                summary = await self.summarizer.summarize(self.http, lines, reason)
            except Exception as exc:  # noqa: BLE001
                self._log.warning("Summary generation failed", exc_info=exc)
                return
            if not summary:
                return
            self._log.info("Call summary generated", extra={
                "conversation_id": self.conversation_id, "reason": reason,
                "headline": summary.get("headline"), "sentiment": summary.get("sentiment"),
                "disposition": summary.get("disposition")})
            # Persist by conversation_id so any Genesys UI surface (Interaction
            # Widget / Script data action) can pull the right call's summary.
            summary = {**summary, "model": self.config.azure_foundry_model}
            if self._summary_store is not None and self.conversation_id:
                self._summary_store.setdefault(self.conversation_id, []).append(
                    {"reason": reason, **summary})
            await self._post_summary(reason, summary)

    async def _post_summary(self, reason: str, summary: dict) -> None:
        # summary is the structured dict from the summarizer (headline/sentiment/
        # disposition/summary/customer_intent/key_points/next_steps).
        payload = {
            "conversation_id": self.conversation_id,
            "reason": reason,
            **summary,
        }
        # 1) Monitoring page sidebar.
        try:
            async with self.http.post(
                self._summary_url, json=payload,
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp:
                if resp.status >= 400:
                    self._log.warning("Summary POST returned %d", resp.status,
                                      extra={"url": self._summary_url})
        except Exception as exc:  # noqa: BLE001
            self._log.warning("Summary POST failed", exc_info=exc)
        # 2) Cognigy (headline as the message text, full structure in data).
        await self._post_cognigy("summary", payload.get("headline") or "Call summary", payload)

    # ------------------------------------------------------------------
    # Cognigy delivery (final transcripts + summaries) — alongside the page
    # ------------------------------------------------------------------

    async def _post_cognigy(self, kind: str, text: str, data: dict) -> None:
        """POST a Cognigy-shaped event: {userId, sessionId, text, data:{...}}.

        Used for both final transcripts and call summaries. No-op when the
        Cognigy endpoint isn't configured.
        """
        url = self.config.cognigy_url
        if not url:
            return
        body = {
            "userId": self.conversation_id,
            "sessionId": self.conversation_id,
            "text": text,
            # kind ("transcript" | "summary") is authoritative — don't let the
            # transcript payload's own "type" (final/partial) clobber it.
            "data": {**data, "kind": kind},
        }
        headers = {}
        if self.config.cognigy_api_key:
            headers["Authorization"] = f"Bearer {self.config.cognigy_api_key}"
        try:
            async with self.http.post(
                url, json=body, headers=headers,
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp:
                if resp.status >= 400:
                    self._log.warning("Cognigy POST (%s) returned %d", kind, resp.status,
                                      extra={"url": url})
        except Exception as exc:  # noqa: BLE001
            self._log.warning("Cognigy POST (%s) failed", kind, exc_info=exc)

    # ------------------------------------------------------------------
    # Diagnostics events -> monitoring page (fire-and-forget, never blocks)
    # ------------------------------------------------------------------

    def _capture(self, which: str, audio: bytes) -> None:
        """Append audio bytes to /home/LogFiles/capture_<conv>_<which>.<ext>.

        /home/LogFiles is persisted and downloadable via the Kudu VFS API, so the
        captured stream can be pulled and analysed offline. Best-effort only.
        """
        ext = "ulaw" if self.audio_format == "PCMU" else "pcm"
        cid = (self.conversation_id or "unknown")[:13]
        import os
        d = self.config.capture_dir
        path = os.path.join(d, f"capture_{cid}_{which}.{ext}")
        try:
            os.makedirs(d, exist_ok=True)
            with open(path, "ab") as fh:
                fh.write(audio)
        except Exception as exc:  # noqa: BLE001 - diagnostics must never affect the call
            if self._cap_raw_bytes == 0 and self._cap_sent_bytes == 0:
                self._log.warning("Audio capture write failed: %s", exc, extra={"path": path})

    def _emit(self, kind: str, message: str, **fields: Any) -> None:
        if self._event_url:
            asyncio.create_task(self._post_event(kind, message, fields))

    async def _post_event(self, kind: str, message: str, fields: dict[str, Any]) -> None:
        payload = {
            "type": "event",
            "kind": kind,          # opened|paused|resumed|audio|suppressed|closed|error
            "message": message,
            "conversation_id": self.conversation_id,
            **fields,
        }
        try:
            async with self.http.post(
                self._event_url, json=payload,
                timeout=aiohttp.ClientTimeout(total=3),
            ):
                pass
        except Exception:  # noqa: BLE001 - diagnostics must never affect the call
            pass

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

    def _stt_session_ids(self) -> list[str]:
        return [sid for sid, _idx, _label in self._stt_sessions] or (
            [self.conversation_id] if self.conversation_id else [])

    async def _teardown_stt(self) -> None:
        for sid in self._stt_session_ids():
            try:
                await asyncio.wait_for(self.stt.end_session(sid), timeout=5.0)
            except Exception as exc:
                self._log.warning("Error during STT teardown", exc_info=exc)

    async def _cleanup(self) -> None:
        # Deregister from the live-session registry used by external summary triggers.
        if self._registry is not None and self.conversation_id:
            self._registry.pop(self.conversation_id, None)
        if self.conversation_id and self.state not in (SessionState.CLOSED, SessionState.INIT):
            for sid in self._stt_session_ids():
                try:
                    await asyncio.wait_for(self.stt.end_session(sid), timeout=3.0)
                except Exception:
                    pass
