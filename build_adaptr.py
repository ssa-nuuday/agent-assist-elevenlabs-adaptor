#!/usr/bin/env python3
"""Build & deploy the AudioHook→ElevenLabs POC to Azure App Service (idempotent).

Mirrors the Terraform topology (infra/) but via the Azure CLI:
  - Ensures the Azure footprint, creating only what's missing:
      Resource Group, ACR, Log Analytics, App Service plan (Linux B1).
  - Builds + pushes BOTH images into ACR (adapter + mock-cognigy) — remote
    `az acr build`, no local Docker.
  - Creates/updates TWO Linux Web Apps (containers): adapter and mock-cognigy,
    each with WebSockets on, Always On, and WEBSITES_PORT set to the port the
    container listens on (adapter 8080, mock 9000).
  - Wires the adapter's TRANSCRIPT_WEBHOOK_URL to the mock app's public URL.
  - Polls the adapter's https /health before exiting.

Re-running is safe: existing resources are reused, app settings/containers are
re-applied. Names are stable for a given (subscription, resource group), and use
the SAME scheme as the Terraform (so the two paths converge on the same apps).

Prereqs: Azure CLI (a bundled azure-cli-* next to this script is auto-detected),
and secrets in .env (AUDIOHOOK_API_KEY, AUDIOHOOK_CLIENT_SECRET, ELEVENLABS_API_KEY).
App Service provides managed TLS on *.azurewebsites.net — no cert work, no sidecar.

Usage:
    python build_adaptr.py                       # auto-named, deploy both apps
    RESOURCE_GROUP=my-rg python build_adaptr.py   # your own resource group
    python build_adaptr.py --no-build             # skip image builds, redeploy
    python build_adaptr.py --help
"""

from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:  # noqa: BLE001
    pass

HERE = os.path.dirname(os.path.abspath(__file__))

SECRET_ENV_KEYS = ("AUDIOHOOK_API_KEY", "AUDIOHOOK_CLIENT_SECRET", "ELEVENLABS_API_KEY")


# ---------------------------------------------------------------------------
# Console helpers (ASCII-safe; best-effort UTF-8 stdout)
# ---------------------------------------------------------------------------

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        pass


def log(msg: str) -> None:
    print(f"\033[36m>\033[0m {msg}", flush=True)


def ok(msg: str) -> None:
    print(f"\033[32m[OK]\033[0m {msg}", flush=True)


def warn(msg: str) -> None:
    print(f"\033[33m[!]\033[0m {msg}", flush=True)


def fail(msg: str) -> "NoReturn":  # type: ignore[name-defined]
    print(f"\033[31m[x] {msg}\033[0m", file=sys.stderr, flush=True)
    sys.exit(1)


# ---------------------------------------------------------------------------
# az CLI wrapper
# ---------------------------------------------------------------------------

def _find_az() -> "str | None":
    override = os.environ.get("AZ_CLI") or os.environ.get("AZ_PATH")
    if override and os.path.exists(override):
        return override
    for sub in ("bin/az.cmd", "wbin/az.cmd", "Scripts/az.bat", "bin/az"):
        matches = sorted(glob.glob(os.path.join(HERE, "azure-cli-*", sub)))
        if matches:
            return matches[-1]
    return shutil.which("az") or shutil.which("az.cmd")


_AZ = _find_az()


def az(*args: str, capture: bool = True, check: bool = True) -> subprocess.CompletedProcess:
    if not _AZ:
        fail("Azure CLI not found. Install it, set $AZ_CLI, or drop an azure-cli-* "
             "folder next to this script.")
    cmd = [_AZ, *args]
    # Force UTF-8 so the CLI's log streaming doesn't crash on a cp1252 console.
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    if capture:
        return subprocess.run(cmd, capture_output=True, text=True, check=check, env=env)
    return subprocess.run(cmd, check=check, env=env)


def az_query(*args: str) -> str:
    return az(*args, "--output", "tsv", capture=True, check=True).stdout.strip()


def az_show_ok(*args: str) -> bool:
    return az(*args, "--output", "none", capture=True, check=False).returncode == 0


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

@dataclass
class Settings:
    subscription: str
    location: str
    prefix: str
    resource_group: str
    image_name: str
    image_tag: str
    mock_image_name: str
    mock_image_tag: str
    service_plan_sku: str
    adapter_port: int
    mock_port: int
    do_build: bool
    wait_for_health: bool
    health_timeout: int
    # runtime config (non-secret)
    transcript_webhook_url: str
    elevenlabs_language_code: str
    log_level: str
    require_signature: str
    secrets: dict[str, str] = field(default_factory=dict)
    mic_image_name: str = "mic-ui"
    mic_port: int = 9100
    # adapter STT + hallucination/silence filter (so a recreate is identical)
    elevenlabs_model_id: str = "scribe_v2_realtime"
    elevenlabs_commit_strategy: str = "vad"
    silence_filter: str = "true"
    silence_rms_threshold: str = "250"
    silence_window_s: str = "2.0"
    audiohook_channel: str = "both"
    audio_capture: str = "false"
    # Azure OpenAI (GPT) on Azure AI Foundry for call summaries — blank = disabled.
    azure_foundry_endpoint: str = ""
    azure_foundry_api_key: str = ""
    azure_foundry_model: str = "gpt-4o"
    azure_foundry_api_version: str = "2024-12-01-preview"
    # Cognigy delivery (in addition to the monitoring page) — blank = disabled.
    cognigy_url: str = ""
    cognigy_api_key: str = ""
    # Genesys Cloud Platform API (write summary to conversation) — blank = disabled.
    genesys_region: str = ""
    genesys_client_id: str = ""
    genesys_client_secret: str = ""
    # explicit overrides ("" = auto)
    acr_name_override: str = ""
    # resolved by finalize_names()
    subscription_resolved: str = ""
    name_suffix: str = ""
    acr_name: str = ""
    law_name: str = ""
    plan_name: str = ""
    adapter_app: str = ""
    mock_app: str = ""
    mic_app: str = ""

    def finalize_names(self, subscription_id: str) -> None:
        self.subscription_resolved = subscription_id
        # SAME seed/algorithm as infra/ Terraform (substr(sha1("sub-rg"),0,6)) so
        # the CLI and Terraform paths produce identical names (idempotent).
        seed = f"{subscription_id}-{self.resource_group}".encode()
        suffix = hashlib.sha1(seed).hexdigest()[:6]
        self.name_suffix = suffix
        base = re.sub(r"[^a-z0-9]", "", self.prefix.lower()) or "adapter"
        self.acr_name = (self.acr_name_override or f"{base}{suffix}")[:50]
        self.law_name = f"{self.prefix}-law"
        self.plan_name = f"{self.prefix}-plan"
        self.adapter_app = f"{self.prefix}-adapter-{suffix}"
        self.mock_app = f"{self.prefix}-mock-{suffix}"
        self.mic_app = f"{self.prefix}-mic-{suffix}"

    @property
    def acr_login_server(self) -> str:
        return f"{self.acr_name}.azurecr.io"

    @property
    def adapter_image_ref(self) -> str:
        return f"{self.acr_login_server}/{self.image_name}:{self.image_tag}"

    @property
    def mock_image_ref(self) -> str:
        return f"{self.acr_login_server}/{self.mock_image_name}:{self.mock_image_tag}"

    @property
    def mic_image_ref(self) -> str:
        return f"{self.acr_login_server}/{self.mic_image_name}:{self.image_tag}"

    @property
    def mock_ws_url(self) -> str:
        return f"wss://{self.mock_app}.azurewebsites.net/ws"

    @property
    def mic_url(self) -> str:
        return f"https://{self.mic_app}.azurewebsites.net/"

    @property
    def adapter_hostname(self) -> str:
        return f"{self.adapter_app}.azurewebsites.net"

    @property
    def health_url(self) -> str:
        return f"https://{self.adapter_hostname}/health"

    @property
    def adapter_wss_url(self) -> str:
        return f"wss://{self.adapter_hostname}/audiohook"


def parse_settings() -> Settings:
    p = argparse.ArgumentParser(
        description="Idempotently deploy the adapter + mock-cognigy to Azure App Service.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--subscription", default=os.environ.get("AZURE_SUBSCRIPTION_ID", ""))
    p.add_argument("--location", default=os.environ.get("AZURE_LOCATION", "westeurope"))
    p.add_argument("--prefix", default=os.environ.get("AZURE_PREFIX", "audiohook-poc"))
    p.add_argument("--resource-group",
                   default=os.environ.get("AZURE_RESOURCE_GROUP")
                   or os.environ.get("RESOURCE_GROUP", ""),
                   help="Resource group (default: rg-<prefix>).")
    p.add_argument("--acr-name", default=os.environ.get("ACR_NAME")
                   or os.environ.get("AZURE_ACR_NAME", ""),
                   help="ACR name (default: auto, globally-unique).")
    p.add_argument("--sku", default=os.environ.get("SERVICE_PLAN_SKU", "B1"),
                   help="App Service plan SKU (B1+ for Always On + WebSockets).")
    p.add_argument("--no-build", action="store_true",
                   help="Skip the image builds; just (re)apply the Web App config.")
    p.add_argument("--no-wait", action="store_true",
                   help="Don't poll /health after deploy.")
    p.add_argument("--health-timeout", type=int, default=0,
                   help="Seconds to wait for /health=200 (0 = auto: 240).")
    args = p.parse_args()

    secrets: dict[str, str] = {}
    missing = []
    for key in SECRET_ENV_KEYS:
        val = os.environ.get(key, "")
        if not val:
            missing.append(key)
        secrets[key] = val
    if missing:
        fail("Missing required secret env vars: " + ", ".join(missing) +
             "\n  Set them in the environment or a .env file (see .env.example).")

    prefix = args.prefix
    return Settings(
        subscription=args.subscription,
        location=args.location,
        prefix=prefix,
        resource_group=args.resource_group or f"rg-{prefix}",
        image_name=os.environ.get("IMAGE_NAME", "adapter"),
        image_tag=os.environ.get("IMAGE_TAG", "poc"),
        mock_image_name=os.environ.get("MOCK_IMAGE_NAME", "mock-cognigy"),
        mock_image_tag=os.environ.get("IMAGE_TAG", "poc"),
        service_plan_sku=args.sku,
        adapter_port=int(os.environ.get("ADAPTER_PORT", "8080")),
        mock_port=int(os.environ.get("MOCK_PORT", "9000")),
        do_build=not args.no_build,
        wait_for_health=not args.no_wait,
        health_timeout=args.health_timeout,
        transcript_webhook_url=os.environ.get("TRANSCRIPT_WEBHOOK_URL", ""),
        elevenlabs_language_code=os.environ.get("ELEVENLABS_LANGUAGE_CODE", ""),
        log_level=os.environ.get("LOG_LEVEL", "INFO"),
        require_signature=os.environ.get("AUDIOHOOK_REQUIRE_SIGNATURE", "true"),
        elevenlabs_model_id=os.environ.get("ELEVENLABS_MODEL_ID", "scribe_v2_realtime"),
        elevenlabs_commit_strategy=os.environ.get("ELEVENLABS_COMMIT_STRATEGY", "vad"),
        silence_filter=os.environ.get("SILENCE_FILTER", "true"),
        silence_rms_threshold=os.environ.get("SILENCE_RMS_THRESHOLD", "250"),
        silence_window_s=os.environ.get("SILENCE_WINDOW_S", "2.0"),
        audiohook_channel=os.environ.get("AUDIOHOOK_CHANNEL", "both"),
        audio_capture=os.environ.get("AUDIO_CAPTURE", "false"),
        azure_foundry_endpoint=os.environ.get("AZURE_FOUNDRY_ENDPOINT", ""),
        azure_foundry_api_key=os.environ.get("AZURE_FOUNDRY_API_KEY", ""),
        azure_foundry_model=os.environ.get("AZURE_FOUNDRY_MODEL", "gpt-4o"),
        azure_foundry_api_version=os.environ.get("AZURE_FOUNDRY_API_VERSION", "2024-05-01-preview"),
        cognigy_url=os.environ.get("COGNIGY_ENDPOINT_URL", ""),
        cognigy_api_key=os.environ.get("COGNIGY_API_KEY", ""),
        genesys_region=os.environ.get("GENESYS_REGION", ""),
        genesys_client_id=os.environ.get("GENESYS_CLIENT_ID", ""),
        genesys_client_secret=os.environ.get("GENESYS_CLIENT_SECRET", ""),
        secrets=secrets,
        acr_name_override=args.acr_name,
    )


# ---------------------------------------------------------------------------
# Pre-flight
# ---------------------------------------------------------------------------

def preflight(s: Settings) -> str:
    if not _AZ:
        fail("Azure CLI not found.")
    log(f"Using az CLI: {_AZ}")
    if az("account", "show", capture=True, check=False).returncode != 0:
        log("No active Azure session — launching `az login` (a browser window will open)...")
        if az("login", capture=False, check=False).returncode != 0:
            fail("`az login` failed or was cancelled.")
        if az("account", "show", capture=True, check=False).returncode != 0:
            fail("Still not signed in after `az login`.")
        ok("Signed in to Azure.")
    if s.subscription:
        az("account", "set", "--subscription", s.subscription)
    name = az_query("account", "show", "--query", "name")
    sub_id = az_query("account", "show", "--query", "id")
    ok(f"Using Azure subscription: {name} ({sub_id})")
    if not os.path.exists(os.path.join(HERE, "Dockerfile")):
        fail(f"Dockerfile not found in {HERE}; run from the repo root.")
    return sub_id


# Resource providers needed for App Service + ACR + Log Analytics.
_REQUIRED_PROVIDERS = (
    "Microsoft.Web",                 # App Service
    "Microsoft.ContainerRegistry",   # ACR
    "Microsoft.OperationalInsights",  # Log Analytics
)


def ensure_providers() -> None:
    for ns in _REQUIRED_PROVIDERS:
        state = az("provider", "show", "-n", ns, "--query", "registrationState",
                   "-o", "tsv", capture=True, check=False).stdout.strip()
        if state == "Registered":
            ok(f"Provider registered: {ns}")
            continue
        log(f"Registering resource provider {ns} (state={state or 'unknown'})...")
        if az("provider", "register", "--namespace", ns, "--wait",
              capture=False, check=False).returncode != 0:
            fail(f"Failed to register provider {ns}. Ask a subscription admin to run: "
                 f"az provider register --namespace {ns}")
        ok(f"Provider registered: {ns}")


# ---------------------------------------------------------------------------
# Ensure-functions (create only if missing)
# ---------------------------------------------------------------------------

def ensure_resource_group(s: Settings) -> None:
    if az_show_ok("group", "show", "--name", s.resource_group):
        ok(f"Resource group exists: {s.resource_group}")
        return
    log(f"Creating resource group {s.resource_group} in {s.location}")
    az("group", "create", "--name", s.resource_group, "--location", s.location,
       "--tags", f"project={s.prefix}")
    ok(f"Created resource group: {s.resource_group}")


def ensure_acr(s: Settings) -> None:
    if az_show_ok("acr", "show", "--name", s.acr_name):
        ok(f"ACR exists: {s.acr_name}")
    else:
        log(f"Creating ACR {s.acr_name} (Basic, admin-enabled)")
        az("acr", "create", "--name", s.acr_name, "--resource-group", s.resource_group,
           "--sku", "Basic", "--admin-enabled", "true", "--location", s.location,
           "--tags", f"project={s.prefix}")
        ok(f"Created ACR: {s.acr_name}")
    az("acr", "update", "--name", s.acr_name, "--admin-enabled", "true")


def ensure_log_analytics(s: Settings) -> None:
    if az_show_ok("monitor", "log-analytics", "workspace", "show",
                  "--resource-group", s.resource_group, "--workspace-name", s.law_name):
        ok(f"Log Analytics workspace exists: {s.law_name}")
        return
    log(f"Creating Log Analytics workspace {s.law_name}")
    az("monitor", "log-analytics", "workspace", "create",
       "--resource-group", s.resource_group, "--workspace-name", s.law_name,
       "--location", s.location, "--retention-time", "30", "--tags", f"project={s.prefix}")
    ok(f"Created Log Analytics workspace: {s.law_name}")


def ensure_service_plan(s: Settings) -> None:
    if az_show_ok("appservice", "plan", "show", "--resource-group", s.resource_group,
                  "--name", s.plan_name):
        ok(f"App Service plan exists: {s.plan_name}")
        return
    log(f"Creating App Service plan {s.plan_name} (Linux, {s.service_plan_sku})")
    az("appservice", "plan", "create", "--resource-group", s.resource_group,
       "--name", s.plan_name, "--is-linux", "--sku", s.service_plan_sku,
       "--location", s.location, "--tags", f"project={s.prefix}")
    ok(f"Created App Service plan: {s.plan_name}")


# ---------------------------------------------------------------------------
# Build images
# ---------------------------------------------------------------------------

def build_images(s: Settings) -> None:
    if not s.do_build:
        warn("--no-build set: skipping image builds.")
        return
    log(f"Building {s.image_name}:{s.image_tag} into ACR (remote ACR Tasks build)...")
    az("acr", "build", "--registry", s.acr_name,
       "--image", f"{s.image_name}:{s.image_tag}", HERE, capture=False)
    ok(f"Built {s.image_name}:{s.image_tag}")
    log(f"Building {s.mock_image_name}:{s.mock_image_tag} into ACR...")
    az("acr", "build", "--registry", s.acr_name,
       "--image", f"{s.mock_image_name}:{s.mock_image_tag}",
       os.path.join(HERE, "mock_cognigy"), capture=False)
    ok(f"Built {s.mock_image_name}:{s.mock_image_tag}")
    log(f"Building {s.mic_image_name}:{s.image_tag} into ACR...")
    az("acr", "build", "--registry", s.acr_name,
       "--image", f"{s.mic_image_name}:{s.image_tag}",
       os.path.join(HERE, "mic_ui"), capture=False)
    ok(f"Built {s.mic_image_name}:{s.image_tag}")


# ---------------------------------------------------------------------------
# Web App deploy
# ---------------------------------------------------------------------------

def _acr_credentials(s: Settings) -> tuple[str, str, str]:
    login_server = az_query("acr", "show", "--name", s.acr_name, "--query", "loginServer")
    username = az_query("acr", "credential", "show", "--name", s.acr_name, "--query", "username")
    password = az_query("acr", "credential", "show", "--name", s.acr_name,
                        "--query", "passwords[0].value")
    return login_server, username, password


def _digest_ref(s: Settings, image_name: str, tag: str) -> str:
    """Resolve image:tag to an immutable image@sha256:<digest> reference.

    CRITICAL: Azure App Service for Containers does NOT re-pull a mutable tag
    (e.g. adapter:poc) on restart — it keeps the cached image forever. Deploying
    by tag therefore silently runs the OLD image after every rebuild. Pinning the
    resolved digest changes the container config, forcing App Service to pull the
    freshly-built image.
    """
    digest = az_query("acr", "repository", "show", "--name", s.acr_name,
                      "--image", f"{image_name}:{tag}", "--query", "digest")
    if digest:
        return f"{s.acr_login_server}/{image_name}@{digest}"
    warn(f"Could not resolve digest for {image_name}:{tag}; falling back to tag (may not re-pull)")
    return f"{s.acr_login_server}/{image_name}:{tag}"


def _write_appsettings(settings: dict[str, str]) -> str:
    """Write app settings to a temp JSON file for `--settings @file` (keeps secrets
    off the command line). Caller deletes it."""
    fd, path = tempfile.mkstemp(prefix="appsettings-", suffix=".json", dir=HERE)
    payload = [{"name": k, "value": v, "slotSetting": False} for k, v in settings.items()]
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
    return path


def ensure_webapp(s: Settings, name: str, image_ref: str, port: int,
                  app_settings: dict[str, str],
                  login_server: str, reg_user: str, reg_pass: str,
                  health_path: str | None = None) -> None:
    exists = az_show_ok("webapp", "show", "--resource-group", s.resource_group, "--name", name)
    if exists:
        log(f"Web App {name} exists — updating container + settings")
    else:
        log(f"Creating Web App {name} (container {image_ref})")
        az("webapp", "create", "--resource-group", s.resource_group, "--plan", s.plan_name,
           "--name", name, "--deployment-container-image-name", image_ref,
           "--tags", f"project={s.prefix}")

    # Point at the ACR image with pull credentials.
    az("webapp", "config", "container", "set", "--resource-group", s.resource_group,
       "--name", name,
       "--docker-custom-image-name", image_ref,
       "--docker-registry-server-url", f"https://{login_server}",
       "--docker-registry-server-user", reg_user,
       "--docker-registry-server-password", reg_pass)

    # WebSockets + Always On (+ health check path on the adapter).
    cfg = ["webapp", "config", "set", "--resource-group", s.resource_group, "--name", name,
           "--web-sockets-enabled", "true", "--always-on", "true"]
    az(*cfg)
    if health_path:
        az("webapp", "config", "set", "--resource-group", s.resource_group, "--name", name,
           "--generic-configurations", json.dumps({"healthCheckPath": health_path}),
           check=False)

    # App settings (incl. WEBSITES_PORT) — from a temp file to avoid CLI exposure.
    full = {"WEBSITES_PORT": str(port), "PORT": str(port),
            "WEBSITES_ENABLE_APP_SERVICE_STORAGE": "false", **app_settings}
    path = _write_appsettings(full)
    try:
        az("webapp", "config", "appsettings", "set", "--resource-group", s.resource_group,
           "--name", name, "--settings", f"@{path}", "--output", "none")
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    ok(f"{'Updated' if exists else 'Created'} Web App: {name}")


def deploy_webapps(s: Settings) -> None:
    login_server, reg_user, reg_pass = _acr_credentials(s)

    # Mock first so the adapter can point its webhook at the mock's public URL.
    ensure_webapp(s, s.mock_app, _digest_ref(s, s.mock_image_name, s.mock_image_tag), s.mock_port,
                  app_settings={},
                  login_server=login_server, reg_user=reg_user, reg_pass=reg_pass)

    mock_host = az_query("webapp", "show", "--resource-group", s.resource_group,
                         "--name", s.mock_app, "--query", "defaultHostName")
    webhook = s.transcript_webhook_url or f"https://{mock_host}/transcript"

    adapter_settings = {
        "AUDIOHOOK_API_KEY": s.secrets["AUDIOHOOK_API_KEY"],
        "AUDIOHOOK_CLIENT_SECRET": s.secrets["AUDIOHOOK_CLIENT_SECRET"],
        "ELEVENLABS_API_KEY": s.secrets["ELEVENLABS_API_KEY"],
        "ELEVENLABS_LANGUAGE_CODE": s.elevenlabs_language_code,
        "ELEVENLABS_MODEL_ID": s.elevenlabs_model_id,
        "ELEVENLABS_COMMIT_STRATEGY": s.elevenlabs_commit_strategy,
        "LOG_LEVEL": s.log_level,
        "AUDIOHOOK_REQUIRE_SIGNATURE": s.require_signature,
        "TRANSCRIPT_WEBHOOK_URL": webhook,
        # Hallucination/silence filter (tunable; defaults reproduce current behaviour)
        "SILENCE_FILTER": s.silence_filter,
        "SILENCE_RMS_THRESHOLD": s.silence_rms_threshold,
        "SILENCE_WINDOW_S": s.silence_window_s,
        "AUDIOHOOK_CHANNEL": s.audiohook_channel,
        "AUDIO_CAPTURE": s.audio_capture,
        "AZURE_FOUNDRY_ENDPOINT": s.azure_foundry_endpoint,
        "AZURE_FOUNDRY_API_KEY": s.azure_foundry_api_key,
        "AZURE_FOUNDRY_MODEL": s.azure_foundry_model,
        "AZURE_FOUNDRY_API_VERSION": s.azure_foundry_api_version,
        "COGNIGY_ENDPOINT_URL": s.cognigy_url,
        "COGNIGY_API_KEY": s.cognigy_api_key,
        "GENESYS_REGION": s.genesys_region,
        "GENESYS_CLIENT_ID": s.genesys_client_id,
        "GENESYS_CLIENT_SECRET": s.genesys_client_secret,
    }
    ensure_webapp(s, s.adapter_app, _digest_ref(s, s.image_name, s.image_tag), s.adapter_port,
                  app_settings=adapter_settings,
                  login_server=login_server, reg_user=reg_user, reg_pass=reg_pass,
                  health_path="/health")

    # Mic UI: browser mic -> signed AudioHook bridge -> adapter; shows transcripts
    # inline by subscribing to the mock app's /ws.
    mic_settings = {
        "ADAPTER_WSS_URL": s.adapter_wss_url,
        "AUDIOHOOK_API_KEY": s.secrets["AUDIOHOOK_API_KEY"],
        "AUDIOHOOK_CLIENT_SECRET": s.secrets["AUDIOHOOK_CLIENT_SECRET"],
        "MOCK_WS_URL": s.mock_ws_url,
        "LANGUAGE": s.elevenlabs_language_code or "da",
    }
    ensure_webapp(s, s.mic_app, _digest_ref(s, s.mic_image_name, s.image_tag), s.mic_port,
                  app_settings=mic_settings,
                  login_server=login_server, reg_user=reg_user, reg_pass=reg_pass,
                  health_path="/health")


# ---------------------------------------------------------------------------
# Health poll
# ---------------------------------------------------------------------------

def wait_for_health(s: Settings) -> bool:
    total = s.health_timeout or 240
    url = s.health_url
    log(f"Waiting for {url} to return 200 (up to {total}s; App Service container cold start)...")
    ctx = ssl.create_default_context()
    deadline = time.monotonic() + total
    attempt = 0
    last = "no response yet"
    while time.monotonic() < deadline:
        attempt += 1
        try:
            with urllib.request.urlopen(urllib.request.Request(url), timeout=10, context=ctx) as r:
                if r.status == 200:
                    body = r.read(200).decode("utf-8", "replace").strip()
                    ok(f"Health check passed after {attempt} attempt(s): 200 {body}")
                    return True
                last = f"HTTP {r.status}"
        except urllib.error.HTTPError as exc:
            last = f"HTTP {exc.code}"
        except (urllib.error.URLError, ssl.SSLError, OSError) as exc:
            last = getattr(exc, "reason", None) or str(exc)
        if attempt % 6 == 0:
            log(f"  still waiting... last: {last} (~{int(deadline - time.monotonic())}s left)")
        time.sleep(10)
    warn(f"Health check did NOT pass within {total}s (last: {last}).")
    warn(f"Inspect logs: az webapp log tail -g {s.resource_group} -n {s.adapter_app}")
    return False


# ---------------------------------------------------------------------------
# Deploy state + summary
# ---------------------------------------------------------------------------

def write_deploy_state(s: Settings) -> None:
    path = os.path.join(HERE, ".deploy.env")
    lines = [
        "# Generated by build_adaptr.py - resolved Azure resource names. Do not commit.",
        f"RG_NAME={s.resource_group}",
        f"ACR_NAME={s.acr_name}",
        f"ADAPTER_APP={s.adapter_app}",
        f"MOCK_APP={s.mock_app}",
        f"MIC_APP={s.mic_app}",
        f"DEPLOY_ADAPTER_WSS_URL={s.adapter_wss_url}",
        f"DEPLOY_ADAPTER_HEALTH_URL={s.health_url}",
        f"DEPLOY_DEMO_URL=https://{s.mock_app}.azurewebsites.net/",
        f"DEPLOY_MIC_URL={s.mic_url}",
    ]
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    ok("Wrote resolved names to .deploy.env")


def print_summary(s: Settings) -> None:
    print()
    ok("Deployment complete (App Service).")
    print("  Resource group : " + s.resource_group)
    print("  App Service plan: " + s.plan_name)
    print("  Adapter app    : " + s.adapter_app)
    print("  Mock app       : " + s.mock_app)
    print("  Adapter WSS URL: " + s.adapter_wss_url)
    print("  Adapter health : " + s.health_url)
    print("  Demo page URL  : " + f"https://{s.mock_app}.azurewebsites.net/")
    print("  Mic UI URL     : " + s.mic_url + "  (speak in the browser)")
    print()
    print("  Tail logs: az webapp log tail -g %s -n %s" % (s.resource_group, s.adapter_app))


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    s = parse_settings()
    sub_id = preflight(s)
    s.finalize_names(sub_id)
    log(f"Target: rg={s.resource_group} region={s.location} (suffix={s.name_suffix})")
    log(f"  acr={s.acr_name} plan={s.plan_name} adapter={s.adapter_app} mock={s.mock_app}")

    # 1. Ensure the Azure footprint.
    ensure_providers()
    ensure_resource_group(s)
    ensure_acr(s)
    ensure_log_analytics(s)
    ensure_service_plan(s)

    # 2. Build + push both images.
    build_images(s)

    # 3. Create/update both Web Apps.
    deploy_webapps(s)

    write_deploy_state(s)
    print_summary(s)

    # 4. Gate on health.
    if s.wait_for_health:
        if not wait_for_health(s):
            fail("Deployment finished but the adapter never became healthy.")
    else:
        warn("--no-wait set: skipping the post-deploy /health poll.")


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip() if hasattr(exc, "stderr") else ""
        fail(f"Azure CLI command failed (exit {exc.returncode}).\n{detail}")
    except KeyboardInterrupt:
        fail("Interrupted.")
