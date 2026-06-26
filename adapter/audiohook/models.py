"""Pydantic models for the Genesys AudioHook protocol (version 2).

Field names follow the AudioHook wire format exactly (camelCase).
Source: https://developer.genesys.cloud/devapps/audiohook/protocol-reference
        Azure-Samples/azure-genesys-audiohook server/python/app/models.py
"""

from typing import Any, Literal
from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# Shared sub-structures
# ---------------------------------------------------------------------------

class ParticipantInfo(BaseModel):
    id: str
    ani: str = ""
    aniName: str = ""
    dnis: str = ""


class MediaChannelInfo(BaseModel):
    type: str = "audio"
    format: str                         # "PCMU" | "L16"
    rate: int = 8000
    channels: list[str]                 # e.g. ["customer"] or ["customer","agent"]


# ---------------------------------------------------------------------------
# Base
# ---------------------------------------------------------------------------

class MessageBase(BaseModel):
    version: str = "2"
    type: str
    seq: int = 0
    id: str = ""
    parameters: dict[str, Any] = Field(default_factory=dict)


class ClientMessage(MessageBase):
    serverseq: int = 0
    position: str = ""


class ServerMessage(MessageBase):
    clientseq: int = 0
    position: str = ""


# ---------------------------------------------------------------------------
# Client → Server messages (typed parameters)
# ---------------------------------------------------------------------------

class OpenMessageParameters(BaseModel):
    conversationId: str
    participant: ParticipantInfo = Field(default_factory=lambda: ParticipantInfo(id="unknown"))
    media: list[MediaChannelInfo] = Field(default_factory=list)
    language: str = ""


class OpenMessage(ClientMessage):
    type: Literal["open"] = "open"
    parameters: OpenMessageParameters  # type: ignore[assignment]


class PingMessageParameters(BaseModel):
    rtt: int | None = None              # optional round-trip time measurement


class PingMessage(ClientMessage):
    type: Literal["ping"] = "ping"
    parameters: PingMessageParameters = Field(default_factory=PingMessageParameters)


class CloseMessageParameters(BaseModel):
    reason: str = "end"


class CloseMessage(ClientMessage):
    type: Literal["close"] = "close"
    parameters: CloseMessageParameters = Field(default_factory=CloseMessageParameters)


class UpdateMessageParameters(BaseModel):
    language: str = ""


class UpdateMessage(ClientMessage):
    type: Literal["update"] = "update"
    parameters: UpdateMessageParameters = Field(default_factory=UpdateMessageParameters)


# ---------------------------------------------------------------------------
# Server → Client messages
# ---------------------------------------------------------------------------

class OpenedMessageParameters(BaseModel):
    startPaused: bool = False
    media: list[MediaChannelInfo] = Field(default_factory=list)


def make_opened(client_msg: ClientMessage, media: list[MediaChannelInfo], server_seq: int) -> dict[str, Any]:
    return {
        "version": "2",
        "type": "opened",
        "seq": server_seq,
        "clientseq": client_msg.seq,
        "id": client_msg.id,
        "parameters": {
            "startPaused": False,
            "media": [m.model_dump() for m in media],
        },
    }


def make_pong(client_msg: ClientMessage, server_seq: int) -> dict[str, Any]:
    return {
        "version": "2",
        "type": "pong",
        "seq": server_seq,
        "clientseq": client_msg.seq,
        "id": client_msg.id,
        "parameters": {},
    }


def make_closed(client_msg: ClientMessage, server_seq: int) -> dict[str, Any]:
    return {
        "version": "2",
        "type": "closed",
        "seq": server_seq,
        "clientseq": client_msg.seq,
        "id": client_msg.id,
        "parameters": {},
    }


# NOTE: every server→client message carries the required "clientseq" field
# (the seq of the last client message the server has seen). 0 is valid before
# any client message has been received (e.g. the auth-reject disconnect path).

def make_pause(conversation_id: str, server_seq: int, client_seq: int = 0) -> dict[str, Any]:
    return {
        "version": "2",
        "type": "pause",
        "seq": server_seq,
        "clientseq": client_seq,
        "id": conversation_id,
        "parameters": {},
    }


def make_resume(conversation_id: str, server_seq: int, client_seq: int = 0) -> dict[str, Any]:
    return {
        "version": "2",
        "type": "resume",
        "seq": server_seq,
        "clientseq": client_seq,
        "id": conversation_id,
        "parameters": {},
    }


def make_disconnect(
    conversation_id: str, server_seq: int, reason: str = "error", client_seq: int = 0
) -> dict[str, Any]:
    return {
        "version": "2",
        "type": "disconnect",
        "seq": server_seq,
        "clientseq": client_seq,
        "id": conversation_id,
        "parameters": {"reason": reason},
    }
