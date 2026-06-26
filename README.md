# Genesys AudioHook → ElevenLabs STT → AI Call Summaries

POC of a real-time contact-center pipeline:

**Genesys AudioHook Monitor → adapter → ElevenLabs Scribe (per-channel STT) → live
transcripts + AI call summaries → Genesys agent UI, a monitoring page, and Cognigy.**

Hosted on **Azure App Service for Containers** — three Web Apps on
`*.azurewebsites.net` (managed public-CA TLS, WebSockets, reachable through a
corporate proxy that allows `azurewebsites.net` but blocks `azurecontainer.io`).

```
                          *.azurewebsites.net  (managed TLS · WebSockets)

  Genesys Cloud ─signed wss─►┐
   (AudioHook Monitor)       │
                             ▼
  mic-ui (browser mic) ─wss─►[ ADAPTER ]──per-channel wss──► ElevenLabs Scribe v2 (STT)
                             │  │
                             │  ├─ transcripts  (Caller / Agent-IVR, labelled)
                             │  │      ├─► mock-cognigy  (live page + /ws)
                             │  │      └─► Cognigy endpoint (REST, finals only)
                             │  │
                             │  └─ AI call summary  (Azure OpenAI · GPT)
                             │         on TRANSFER + on DISCONNECT
                             │         ├─► page sidebar (headline · sentiment · disposition)
                             │         └─► Cognigy endpoint
                             ▼
  Genesys agent desktop ◄─ Interaction Widget:  GET /widget?conversationId={{gcConversationId}}
                            └─ pulls GET /summary/{id} · agent can edit · push back to Genesys
```

| App | Role | Port (`WEBSITES_PORT`) |
|---|---|---|
| **adapter** | AudioHook server → ElevenLabs; summaries; Genesys widget + APIs | 8080 |
| **mock-cognigy** | Live transcript page + summary sidebar (`/transcript`, `/summary`, `/event`, `/ws`) | 9000 |
| **mic-ui** | Browser mic → signed AudioHook bridge → adapter | 9100 |

> **Why App Service?** The corporate proxy allows `*.azurewebsites.net` but blocks
> `*.azurecontainer.io` (ACI). App Service is reachable, gives managed TLS (also
> satisfies real Genesys's public-CA requirement) and WebSockets — no TLS sidecar.

---

## Contents
- [What it does](#what-it-does)
- [Repository layout](#repository-layout)
- [Live deployment](#live-deployment)
- [Configuration (`.env`)](#configuration-env)
- [Deploy / tear down](#deploy--tear-down)
- [Adapter endpoints](#adapter-endpoints)
- [Using it](#using-it)
- [Call summaries (Azure OpenAI / GPT)](#call-summaries-azure-openai--gpt)
- [Genesys agent UI — Interaction Widget](#genesys-agent-ui--interaction-widget)
- [Cognigy delivery](#cognigy-delivery)
- [Correlation across parallel calls](#correlation-across-parallel-calls)
- [Local development & tests](#local-development--tests)
- [Environment variable reference](#environment-variable-reference)
- [Operations & diagnostics](#operations--diagnostics)
- [App Service gotchas (read before deploying)](#app-service-gotchas-read-before-deploying)
- [Design decisions](#design-decisions)

---

## What it does

1. **Receives** a Genesys AudioHook Monitor stream (signed WSS, dual interleaved
   channels `external`=caller, `internal`=agent/IVR).
2. **Transcribes per channel** with ElevenLabs Scribe v2 realtime — one STT session
   per channel — and labels every line **Caller** or **Agent/IVR**.
3. **Streams transcripts** live to a monitoring page (chat-style: caller left, agent
   right, grouped per call) and to a **Cognigy** REST endpoint.
4. **Generates AI call summaries** with **GPT via Azure OpenAI (Azure AI Foundry)**,
   on **agent transfer** and at **call disconnect** — structured (headline, sentiment,
   disposition, key points, next steps).
5. **Surfaces the summary in the Genesys agent UI** via an **Interaction Widget**,
   correlated to the live call by `conversationId`. Agents can **edit** the summary
   and **push it back onto the Genesys conversation** (participant attributes).

---

## Repository layout

```
adapter/                  AudioHook server → ElevenLabs + summaries + Genesys APIs
  app.py                  FastAPI: health, /audiohook (WS), /widget, /summary, /summarize,
                          /conversation/{id}/note, /eltest, /captures
  config.py               All config from environment variables
  audiohook/              auth (HMAC sigs), models, handler (session state machine,
                          per-channel de-interleave, summary triggers)
  stt/                    STTProvider interface + ElevenLabsSTT (reconnect supervisor)
  summarizer.py           Azure OpenAI (GPT) structured summaries
  genesys.py              Genesys Platform API write-back (participant attributes)
  eltest_sample.ulaw      Bundled speech sample for the /eltest egress self-test
mock_cognigy/             Monitoring UI — live transcript + AI summary sidebar
  app.py                  FastAPI: /transcript, /summary, /event, /ws, / (page)   (:9000)
  Dockerfile
mic_ui/                   Speak-in-the-browser client
  app.py                  Mic page + /capture WS bridge (vendored AudioHook signer)  (:9100)
  Dockerfile
Dockerfile                Adapter image   (:8080)

build_adaptr.py           Deploy the WHOLE platform to App Service (idempotent, digest-pinned)
cleanup_adaptr.py         Tear down the whole platform (delete the resource group)
redeploy_adaptr.sh        Quick rebuild + digest-pin redeploy of the adapter
infra/                    Terraform (alternative deploy — adapter + mock only)
Makefile                  Dev + Terraform deploy targets
tests/                    Stub AudioHook client + unit/e2e tests + WAV fixtures
.env                      Local config & secrets (gitignored)
```

**Design rule:** `adapter/audiohook/` never imports `adapter/stt/elevenlabs.py` — it
depends only on the `STTProvider` interface, so the STT backend stays swappable.

---

## Live deployment

Names are `<prefix>-<role>-<suffix>` (suffix = stable hash of subscription+RG).

| Purpose | URL |
|---|---|
| **WSS endpoint** (Genesys / stub) | `wss://audiohook-poc-adapter-13b663.azurewebsites.net/audiohook` |
| **Adapter health** (shows build marker) | `https://audiohook-poc-adapter-13b663.azurewebsites.net/health` |
| **Monitoring page** (transcripts + summaries) | `https://audiohook-poc-mock-13b663.azurewebsites.net/` |
| **Mic UI** (speak in browser) | `https://audiohook-poc-mic-13b663.azurewebsites.net/` |
| **Genesys widget** | `https://audiohook-poc-adapter-13b663.azurewebsites.net/widget?conversationId={{gcConversationId}}` |

```bash
curl -s https://audiohook-poc-adapter-13b663.azurewebsites.net/health
# {"status":"ok","service":"audiohook-adapter","build":"v11-edit-genesys"}
```

---

## Configuration (`.env`)

All config + secrets live in `.env` (gitignored); `build_adaptr.py` auto-loads it.

**Required**
```bash
AUDIOHOOK_API_KEY=<shared with Genesys/stub>
AUDIOHOOK_CLIENT_SECRET=<base64 HMAC key>   # python -c "import base64,os;print(base64.b64encode(os.urandom(32)).decode())"
ELEVENLABS_API_KEY=<from elevenlabs.io>
AZURE_SUBSCRIPTION_ID=<sub guid>            # blank = current az context
AZURE_RESOURCE_GROUP=rg-audiohook-poc
ACR_NAME=<globally-unique lowercase alphanumeric>
```

**Transcription**
```bash
AUDIOHOOK_CHANNEL=both          # both=per-channel labelled | external | internal | mix
ELEVENLABS_LANGUAGE_CODE=da     # blank = auto-detect
ELEVENLABS_MODEL_ID=scribe_v2_realtime
ELEVENLABS_COMMIT_STRATEGY=vad
SILENCE_FILTER=false            # leave off when transcribing the caller channel
```

**AI summaries — Azure OpenAI (GPT) on Azure AI Foundry** — blank disables (pipeline still runs)
```bash
AZURE_FOUNDRY_ENDPOINT=https://<resource>.services.ai.azure.com/openai/deployments/<deployment>/chat/completions
AZURE_FOUNDRY_API_KEY=<key>
AZURE_FOUNDRY_MODEL=gpt-4o
AZURE_FOUNDRY_API_VERSION=2024-12-01-preview
```

**Cognigy delivery** (in addition to the monitoring page) — blank disables
```bash
COGNIGY_ENDPOINT_URL=<your Cognigy REST/Webhook endpoint>
COGNIGY_API_KEY=<optional bearer token>
```

**Genesys write-back** (summary → conversation participant attributes) — blank disables
```bash
GENESYS_REGION=mypurecloud.de   # your org domain (mypurecloud.com / usw2.pure.cloud / …)
GENESYS_CLIENT_ID=<OAuth client (Client Credentials grant)>
GENESYS_CLIENT_SECRET=<secret>
# Scopes: conversations (read) + conversation:communication:edit
```

---

## Deploy / tear down

**One script stands up everything; one removes everything.** Images are built remotely
by **ACR Tasks** (`az acr build`) — **no local Docker**.

```bash
python build_adaptr.py            # idempotent: RG → ACR → Log Analytics → B1 plan →
                                  # build 3 images → create/update 3 Web Apps (digest-pinned)
                                  # → wire them together → poll /health → print URLs
python build_adaptr.py --no-build # re-apply config/settings only
python cleanup_adaptr.py          # delete the whole resource group (confirm) ; --yes / --dry-run
```

Resolved names/URLs are written to `.deploy.env` after each deploy.

**Quick adapter-only redeploy:** `bash redeploy_adaptr.sh` (rebuilds the adapter image
and **pins it by digest** so App Service actually pulls the new code — see gotchas).

---

## Adapter endpoints

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/health` | Liveness; returns the running `build` marker |
| `WS` | `/audiohook` | Genesys AudioHook Monitor endpoint (signed) |
| `GET` | `/widget` | Genesys Interaction Widget page (agent UI) |
| `GET` | `/summary/{conversationId}` | Pull a call's summaries (latest + list) |
| `PUT` | `/summary/{conversationId}` | Agent edit → updates store + re-delivers to page + Cognigy |
| `POST` | `/summarize/{conversationId}` | External trigger (e.g. Genesys transfer webhook) |
| `POST` | `/conversation/{conversationId}/note` | Write summary to Genesys (participant attributes) |
| `GET` | `/eltest` | Diagnostics: stream a bundled sample to ElevenLabs (egress self-test) |
| `GET` | `/captures` · `/captures/{name}` | Diagnostics: list/download captured audio (when `AUDIO_CAPTURE=true`) |

Monitoring app (`mock_cognigy`): `GET /` (page), `POST /transcript`, `POST /summary`,
`POST /event`, `POST /clear`, `GET /ws`, `GET /health`.

---

## Using it

### Mic UI — speak in the browser
The "talk and watch it transcribe" demo (Chrome/Edge). Click **● Record**, allow the
mic, and speak — the browser streams 8 kHz audio to the mic-ui server, which signs an
AudioHook session and bridges to the adapter → ElevenLabs. Transcript appears live.
The HMAC secret stays **server-side** in mic-ui, never in browser JS.

### Stub — stream an audio file
```bash
python -m tests.stub.client \
  --url wss://audiohook-poc-adapter-13b663.azurewebsites.net/audiohook \
  --audio your_speech.wav --language da \
  --api-key "$AUDIOHOOK_API_KEY" --client-secret "$AUDIOHOOK_CLIENT_SECRET"
# convert any clip:  ffmpeg -i clip.mp3 -ar 8000 -ac 1 -c:a pcm_s16le speech8k.wav
```

### Real Genesys
In **Genesys Cloud → Integrations → AudioHook Monitor**: set **Connection URI** to the
WSS endpoint, **API key** = `AUDIOHOOK_API_KEY`, **Client secret** = `AUDIOHOOK_CLIENT_SECRET`
(base64, as-is), keep `AUDIOHOOK_REQUIRE_SIGNATURE=true`, and enable it on the flow.
Genesys connects from its own cloud (not your proxy), so it reaches the endpoint directly.

> **Note:** Genesys *pauses* the AudioHook stream during pure hold music (no live
> conversation to monitor), so hold music isn't transcribed — by design. The caller,
> IVR speech and agent are.

---

## Call summaries (Azure OpenAI / GPT)

The adapter accumulates the finalised transcript per call and asks **GPT
(Azure OpenAI on Azure AI Foundry)** for a **structured** summary:

```json
{ "headline": "...", "sentiment": "Positive|Neutral|Negative",
  "disposition": "Resolved|Escalated|Callback required|No resolution|Abandoned|Transferred",
  "summary": "...", "customer_intent": "...", "key_points": ["..."], "next_steps": "..." }
```

**Triggers** (AudioHook has no dedicated "transfer" message — confirmed from Genesys docs):
- **Disconnect** → on the AudioHook `close` ("Call ended").
- **Transfer / context change** → on the AudioHook `update` message, *and* via the
  external `POST /summarize/{conversationId}` endpoint (wire a Genesys conversation
  transfer event/webhook to it for precise control).

Summaries render in the monitoring page's right-hand **AI summary sidebar** (headline,
colour-coded sentiment chip, disposition badge, intent, key points, next steps) and are
forwarded to Cognigy. The summarizer calls the **Azure OpenAI chat-completions** API
(`…/openai/deployments/<deployment>/chat/completions`). Blank Foundry config → graceful no-op.
To switch GPT models, change `AZURE_FOUNDRY_MODEL`/endpoint — no code change.

---

## Genesys agent UI — Interaction Widget

The summary appears inside the agent's interaction, correlated to the live call.

**Set up (one-time):** Genesys Admin → **Integrations → + Install → "Interaction Widget"** →
Configuration → **Application URL:**
```
https://audiohook-poc-adapter-13b663.azurewebsites.net/widget?conversationId={{gcConversationId}}
```
Set **Communication Type Filter: Call**, then **Save → Activate**. (Older orgs use
`{{pcConversationId}}` — the widget accepts both.)

**How it refreshes:**
- **Polling (primary):** the widget fetches `GET /summary/{conversationId}` every 4 s —
  works as soon as the widget is activated, no SDK needed.
- **Lifecycle focus event (bonus):** if the Genesys Client App SDK is reachable, it also
  re-polls instantly when the agent focuses the interaction. Defensive — if the CDN is
  blocked it silently no-ops and polling continues.

**Agent actions in the widget:** **✎ Edit** (correct the summary → `PUT /summary/{id}`,
which re-syncs the page + Cognigy), **↑ Save to Genesys** (`POST /conversation/{id}/note`),
**⚡ Summarize now** (`POST /summarize/{id}`).

**Save to Genesys** writes participant attributes `elSummaryHeadline`, `elSummary`,
`elSentiment`, `elDisposition`, `elNextSteps` on the conversation (needs `GENESYS_*`).
Surface them in a Genesys Script or analytics. Returns `501` until configured.

---

## Cognigy delivery

Final transcripts and summaries are POSTed to `COGNIGY_ENDPOINT_URL` (if set) as
Cognigy-shaped JSON — alongside the monitoring page (which keeps partials + finals):

```json
{ "userId": "<conversationId>", "sessionId": "<conversationId>",
  "text": "<line or headline>",
  "data": { "kind": "transcript" | "summary", "...": "full structured payload" } }
```

`data.kind` distinguishes transcript vs summary. Only **finals** go to Cognigy (interim
partials would be noise). Optional `COGNIGY_API_KEY` is sent as a Bearer token.

---

## Correlation across parallel calls

The join key everywhere is the Genesys **`conversationId`** (from the AudioHook `open`).
Each call is its own WebSocket → its own `AudioHookSession` → its own per-channel STT
sessions, transcript buffer and summary, registered as `_active_sessions[conversationId]`
with summaries stored under `_summary_store[conversationId]`. **Parallel calls never mix.**
The Interaction Widget is loaded with that same `conversationId` interpolated into its
URL, so it always shows the right call's summary.

---

## Local development & tests

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
make fixtures
make run     # adapter on ws://localhost:8080
make test    # unit tests
make e2e     # end-to-end (spawns a local adapter)
```
You can run the whole stack locally (adapter + mock_cognigy + mic_ui) on `localhost`,
where the browser mic works without TLS — handy for offline demos.

---

## Environment variable reference

**Secrets (required):** `AUDIOHOOK_API_KEY`, `AUDIOHOOK_CLIENT_SECRET`, `ELEVENLABS_API_KEY`.

**Transcription:** `AUDIOHOOK_CHANNEL` (`both`), `ELEVENLABS_MODEL_ID`
(`scribe_v2_realtime`), `ELEVENLABS_LANGUAGE_CODE`, `ELEVENLABS_COMMIT_STRATEGY` (`vad`),
`SILENCE_FILTER` (`false`), `SILENCE_RMS_THRESHOLD` (`250`), `SILENCE_WINDOW_S` (`2.0`).

**Summaries:** `AZURE_FOUNDRY_ENDPOINT`, `AZURE_FOUNDRY_API_KEY`, `AZURE_FOUNDRY_MODEL`
(`gpt-4o`), `AZURE_FOUNDRY_API_VERSION` (`2024-12-01-preview`).

**Cognigy:** `COGNIGY_ENDPOINT_URL`, `COGNIGY_API_KEY`.

**Genesys write-back:** `GENESYS_REGION`, `GENESYS_CLIENT_ID`, `GENESYS_CLIENT_SECRET`.

**Adapter runtime:** `TRANSCRIPT_WEBHOOK_URL` (blank → mock app URL, set automatically),
`AUDIOHOOK_REQUIRE_SIGNATURE` (`true`), `LOG_LEVEL` (`INFO`), `PORT` (`8080`),
`AUDIO_CAPTURE` (`false`), `CAPTURE_DIR` (`/tmp/captures`).

**mic-ui (set by `build_adaptr.py`):** `ADAPTER_WSS_URL`, `AUDIOHOOK_API_KEY`/`_CLIENT_SECRET`,
`MOCK_WS_URL`, `LANGUAGE`, `WEBSITES_PORT` (`9100`).

**Azure / deploy:** `AZURE_SUBSCRIPTION_ID`, `AZURE_LOCATION` (`westeurope`),
`AZURE_RESOURCE_GROUP`/`RG_NAME`, `AZURE_PREFIX` (`audiohook-poc`), `ACR_NAME` (required),
`IMAGE_NAME`/`IMAGE_TAG`, `SERVICE_PLAN_SKU` (`B1`).

`build_adaptr.py` writes **all** of these onto the Web Apps, so a delete + recreate
reproduces the exact behaviour.

---

## Operations & diagnostics

```bash
# live logs
az webapp log tail -g rg-audiohook-poc -n audiohook-poc-adapter-13b663

# confirm the running image (build marker)
curl -s https://audiohook-poc-adapter-13b663.azurewebsites.net/health

# ElevenLabs egress self-test (no call needed)
curl -s https://audiohook-poc-adapter-13b663.azurewebsites.net/eltest

# pull a call's summary by conversationId
curl -s https://audiohook-poc-adapter-13b663.azurewebsites.net/summary/<conversationId>
```
`AUDIO_CAPTURE=true` dumps the exact bytes sent to ElevenLabs to `/captures` for offline
replay. Logs also flow to Log Analytics.

---

## App Service gotchas (read before deploying)

- **Mutable tags are NOT re-pulled on restart.** App Service caches the image for a tag
  (e.g. `adapter:poc`) and does **not** re-pull on restart — so a rebuilt image silently
  keeps running the old code. **Always deploy by digest** (`image@sha256:…`).
  `build_adaptr.py` and `redeploy_adaptr.sh` do this; `/health` returns a `build` marker
  to confirm what's actually live.
- **`WEBSITES_PORT` is mandatory** and must equal the container's port (adapter 8080,
  mock 9000, mic-ui 9100).
- **WebSockets** must be explicitly enabled and the plan must be **B1+**.
- **ElevenLabs idle-closes the realtime socket after ~18 s with no audio** (e.g. a Genesys
  pause). The STT provider runs a **reconnect supervisor** that reconnects when the caller
  speaks again, so mid-call pauses don't lose the rest of the call.
- **`az acr build` context:** keep it small. A `.dockerignore` `!negation` or the bundled
  `azure-cli-*/` tree can make the build hang on Windows; the build dirs are excluded.
- The bundled `az` log streaming may crash on cp1252 — cosmetic; the build still succeeds.

---

## Design decisions

1. **STT abstraction** — `adapter/audiohook/` talks only to the `STTProvider` interface.
2. **Per-channel transcription** — Genesys sends interleaved `external`+`internal`; the
   adapter de-interleaves and runs one ElevenLabs session per channel, labelling
   **Caller** / **Agent/IVR**. (`mix` and single-channel modes also supported.)
3. **Audio mapping** — PCMU 8 kHz → ElevenLabs `ulaw_8000` (no transcode); L16 8 kHz is
   byte-swapped → `pcm_8000`.
4. **Reconnect supervisor** — survives ElevenLabs idle-close during call pauses.
5. **HMAC HTTP Message Signatures** — RFC 9421: `@request-target` path-only, HMAC-SHA256,
   base64-decoded client secret, max age 10 s, nonce ≥ 22 chars. mic-ui vendors the signer.
6. **Summaries** — GPT via Azure OpenAI (Azure AI Foundry chat-completions),
   structured JSON, on transfer + disconnect; fail-soft when unconfigured.
7. **Correlation by `conversationId`** end-to-end — parallel-call safe.
8. **Three Web Apps**, one container each, communicating over public https/wss URLs.
9. **Whole-platform lifecycle in two scripts** — `build_adaptr.py` (create/update,
   digest-pinned) and `cleanup_adaptr.py` (delete the resource group).
```
