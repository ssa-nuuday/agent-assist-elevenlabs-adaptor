"""Abstract STT provider interface.

The AudioHook layer must not import concrete STT providers directly.
All interaction goes through this interface.
"""

from abc import ABC, abstractmethod
from typing import Awaitable, Callable


TranscriptCallback = Callable[
    [str, str, bool],   # (session_id, text, is_final)
    Awaitable[None],
]

# Fired when the provider hits a fatal, non-recoverable error for a session
# (auth failure, quota exceeded, mid-call disconnect). The caller is expected
# to tear the session down — otherwise the call continues as silent dead air.
ErrorCallback = Callable[
    [str, str],         # (session_id, message)
    Awaitable[None],
]


class STTProvider(ABC):
    """Interface for speech-to-text providers."""

    @abstractmethod
    async def start_session(
        self,
        session_id: str,
        audio_format: str,              # "PCMU" | "L16"
        sample_rate: int,               # Hz, e.g. 8000
        language: str,                  # ISO-639-1 code, empty = auto
        on_transcript: TranscriptCallback,
        on_error: "ErrorCallback | None" = None,
    ) -> None:
        """Initialise STT resources for a new conversation."""

    @abstractmethod
    async def send_audio(self, session_id: str, audio: bytes) -> None:
        """Forward raw audio bytes to the STT backend."""

    @abstractmethod
    async def end_session(self, session_id: str) -> None:
        """Flush and close the STT session."""

    @abstractmethod
    async def close(self) -> None:
        """Release global resources on server shutdown."""
