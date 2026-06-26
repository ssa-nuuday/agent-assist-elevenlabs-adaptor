"""Configuration loaded entirely from environment variables."""

import os
from dataclasses import dataclass, field


@dataclass
class Config:
    audiohook_api_key: str
    audiohook_client_secret: str        # base64-encoded HMAC key
    elevenlabs_api_key: str
    transcript_webhook_url: str         # empty string disables webhook
    elevenlabs_model_id: str
    elevenlabs_language_code: str       # empty = ElevenLabs auto-detects
    elevenlabs_commit_strategy: str     # "vad" or "manual"
    require_signature: bool             # set False only for local dev
    log_level: str
    host: str
    port: int


def load_config() -> Config:
    return Config(
        audiohook_api_key=_require("AUDIOHOOK_API_KEY"),
        audiohook_client_secret=_require("AUDIOHOOK_CLIENT_SECRET"),
        elevenlabs_api_key=_require("ELEVENLABS_API_KEY"),
        transcript_webhook_url=os.environ.get("TRANSCRIPT_WEBHOOK_URL", ""),
        elevenlabs_model_id=os.environ.get("ELEVENLABS_MODEL_ID", "scribe_v2_realtime"),
        elevenlabs_language_code=os.environ.get("ELEVENLABS_LANGUAGE_CODE", ""),
        elevenlabs_commit_strategy=os.environ.get("ELEVENLABS_COMMIT_STRATEGY", "vad"),
        require_signature=os.environ.get("AUDIOHOOK_REQUIRE_SIGNATURE", "true").lower() == "true",
        log_level=os.environ.get("LOG_LEVEL", "INFO"),
        host=os.environ.get("HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "8080")),
    )


def _require(key: str) -> str:
    val = os.environ.get(key, "")
    if not val:
        raise RuntimeError(f"Required environment variable {key!r} is not set")
    return val
