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
    # Silence/hallucination filter: drop transcripts when no voice-level audio
    # arrived in the last `silence_window_s` seconds (STT invents words on silence).
    silence_filter: bool
    silence_rms_threshold: float
    silence_window_s: float
    # How to handle Genesys multi-channel audio:
    #   "both"     = transcribe each channel separately + label (Caller / Agent-IVR),
    #   "external" = caller only, "internal" = agent/IVR only, "mix" = both summed.
    # Default "both" gives a speaker-attributed transcript of the whole call.
    audiohook_channel: str
    # Diagnostics: when true, write the exact audio bytes forwarded to ElevenLabs
    # to /home/LogFiles/capture_<conv>.<ext> (downloadable via Kudu) so we can
    # inspect/replay what the STT actually received. Capped per session.
    audio_capture: bool
    capture_dir: str
    # Azure OpenAI (GPT) on Azure AI Foundry for call summarisation. Blank = disabled
    # (the rest of the pipeline keeps working; summaries show a "configure" notice).
    azure_foundry_endpoint: str
    azure_foundry_api_key: str
    azure_foundry_model: str
    azure_foundry_api_version: str
    # Cognigy delivery (in addition to the monitoring page). Blank = disabled.
    # Final transcripts + call summaries are POSTed here as Cognigy-shaped JSON.
    cognigy_url: str
    cognigy_api_key: str
    # Genesys Cloud Platform API (OAuth client-credentials) to write the summary
    # back onto the conversation (participant attributes). Blank = disabled.
    genesys_region: str          # e.g. "mypurecloud.de", "mypurecloud.com"
    genesys_client_id: str
    genesys_client_secret: str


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
        silence_filter=os.environ.get("SILENCE_FILTER", "true").lower() == "true",
        silence_rms_threshold=float(os.environ.get("SILENCE_RMS_THRESHOLD", "250")),
        silence_window_s=float(os.environ.get("SILENCE_WINDOW_S", "2.0")),
        audiohook_channel=os.environ.get("AUDIOHOOK_CHANNEL", "both").lower(),
        audio_capture=os.environ.get("AUDIO_CAPTURE", "false").lower() == "true",
        capture_dir=os.environ.get("CAPTURE_DIR", "/tmp/captures"),
        azure_foundry_endpoint=os.environ.get("AZURE_FOUNDRY_ENDPOINT", ""),
        azure_foundry_api_key=os.environ.get("AZURE_FOUNDRY_API_KEY", ""),
        azure_foundry_model=os.environ.get("AZURE_FOUNDRY_MODEL", "gpt-4o"),
        azure_foundry_api_version=os.environ.get("AZURE_FOUNDRY_API_VERSION", "2024-12-01-preview"),
        cognigy_url=os.environ.get("COGNIGY_ENDPOINT_URL", ""),
        cognigy_api_key=os.environ.get("COGNIGY_API_KEY", ""),
        genesys_region=os.environ.get("GENESYS_REGION", ""),
        genesys_client_id=os.environ.get("GENESYS_CLIENT_ID", ""),
        genesys_client_secret=os.environ.get("GENESYS_CLIENT_SECRET", ""),
    )


def _require(key: str) -> str:
    val = os.environ.get(key, "")
    if not val:
        raise RuntimeError(f"Required environment variable {key!r} is not set")
    return val
