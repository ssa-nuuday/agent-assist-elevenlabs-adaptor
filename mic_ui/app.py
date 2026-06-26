"""Mic UI — speak into the browser, stream to the adapter, see live transcripts.

A browser page captures the microphone (8 kHz mono), streams 16-bit PCM to this
service over a WebSocket; the service acts as a signed Genesys-AudioHook CLIENT to
the adapter (open -> stream G.711 mu-law audio -> close). The adapter transcribes
via ElevenLabs and POSTs to the mock app, whose /ws this page also subscribes to,
so the transcript shows up inline.

  [browser mic] --ws /capture--> [mic-ui]  --signed AudioHook wss--> [adapter] --> ElevenLabs
                                                                          |
   [browser] <--ws (mock /ws)-- [mock-cognigy] <--POST transcript--------+

The HMAC client secret stays server-side here (never in browser JS).

Env:
  ADAPTER_WSS_URL          wss://<adapter>.azurewebsites.net/audiohook
  AUDIOHOOK_API_KEY        same key the adapter requires
  AUDIOHOOK_CLIENT_SECRET  base64 HMAC secret
  MOCK_WS_URL              wss://<mock>.azurewebsites.net/ws   (for inline transcript)
  LANGUAGE                 e.g. "da" (default) or "en"
  PORT                     listen port (default 9100)
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import struct
import time
import uuid

import websockets
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse


# ---------------------------------------------------------------------------
# AudioHook HMAC HTTP Message Signatures (vendored from adapter/audiohook/auth.py
# so this image is self-contained — build context is just mic_ui/). Keep in sync.
# ---------------------------------------------------------------------------

_SIGNED_COMPONENTS = [
    "@request-target", "@authority", "x-api-key",
    "audiohook-organization-id", "audiohook-session-id", "audiohook-correlation-id",
]


def _build_sig_base(*, path: str, authority: str, headers: dict, components: list,
                    sig_params_value: str) -> bytes:
    lines = []
    for comp in components:
        if comp == "@request-target":
            lines.append(f'"@request-target": {path}')           # RFC 9421: path only
        elif comp == "@authority":
            lines.append(f'"@authority": {authority}')
        else:
            lines.append(f'"{comp}": {headers.get(comp, "")}')
    lines.append(f'"@signature-params": {sig_params_value}')
    return "\n".join(lines).encode("utf-8")


def build_auth_headers(*, method: str, path: str, authority: str, api_key: str,
                       client_secret_b64: str, org_id: str, session_id: str,
                       correlation_id: str) -> dict:
    nonce = secrets.token_urlsafe(22)
    created = int(time.time())
    comps = " ".join(f'"{c}"' for c in _SIGNED_COMPONENTS)
    sig_params = (f'({comps});created={created};nonce={nonce}'
                  f';keyid={api_key};alg="hmac-sha256"')
    plain = {
        "x-api-key": api_key,
        "audiohook-organization-id": org_id,
        "audiohook-session-id": session_id,
        "audiohook-correlation-id": correlation_id,
    }
    base = _build_sig_base(path=path, authority=authority, headers=plain,
                           components=_SIGNED_COMPONENTS, sig_params_value=sig_params)
    digest = hmac.new(base64.b64decode(client_secret_b64), base, hashlib.sha256).digest()
    return {
        "Signature-Input": f"sig1={sig_params}",
        "Signature": f"sig1=:{base64.b64encode(digest).decode()}:",
    }

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
logger = logging.getLogger("mic_ui")

ADAPTER_WSS_URL = os.environ.get("ADAPTER_WSS_URL", "")
API_KEY = os.environ.get("AUDIOHOOK_API_KEY", "")
CLIENT_SECRET = os.environ.get("AUDIOHOOK_CLIENT_SECRET", "")
MOCK_WS_URL = os.environ.get("MOCK_WS_URL", "")
LANGUAGE = os.environ.get("LANGUAGE", "da")

app = FastAPI(title="Mic UI — live AudioHook demo")


# ---------------------------------------------------------------------------
# G.711 mu-law encode (16-bit PCM -> PCMU). PCMU is what real Genesys sends and
# maps 1:1 to ElevenLabs ulaw_8000 in the adapter (no byte-swap).
# ---------------------------------------------------------------------------

def _lin2ulaw(sample: int) -> int:
    BIAS = 0x84
    CLIP = 32635
    sign = 0x80 if sample < 0 else 0
    if sample < 0:
        sample = -sample
    if sample > CLIP:
        sample = CLIP
    sample += BIAS
    exponent = 7
    mask = 0x4000
    while exponent > 0 and not (sample & mask):
        exponent -= 1
        mask >>= 1
    mantissa = (sample >> (exponent + 3)) & 0x0F
    return (~(sign | (exponent << 4) | mantissa)) & 0xFF


def _pcm16_to_ulaw(data: bytes) -> bytes:
    n = len(data) // 2
    if n == 0:
        return b""
    samples = struct.unpack(f"<{n}h", data[: n * 2])
    return bytes(_lin2ulaw(s) for s in samples)


@app.get("/health")
async def health() -> dict:
    return {"status": "ok", "adapter": bool(ADAPTER_WSS_URL)}


# ---------------------------------------------------------------------------
# Browser <-> adapter bridge
# ---------------------------------------------------------------------------

@app.websocket("/capture")
async def capture(browser: WebSocket) -> None:
    await browser.accept()
    if not (ADAPTER_WSS_URL and API_KEY and CLIENT_SECRET):
        await browser.send_json({"event": "error", "detail": "mic-ui not configured"})
        await browser.close()
        return

    conv = str(uuid.uuid4())
    session_id = str(uuid.uuid4())
    org_id = str(uuid.uuid4())
    corr = str(uuid.uuid4())
    authority = ADAPTER_WSS_URL.split("//", 1)[1].split("/", 1)[0]
    path = "/" + ADAPTER_WSS_URL.split("//", 1)[1].split("/", 1)[1]

    sig = build_auth_headers(
        method="GET", path=path, authority=authority,
        api_key=API_KEY, client_secret_b64=CLIENT_SECRET,
        org_id=org_id, session_id=session_id, correlation_id=corr,
    )
    headers = {
        "X-Api-Key": API_KEY,
        "Audiohook-Organization-Id": org_id,
        "Audiohook-Session-Id": session_id,
        "Audiohook-Correlation-Id": corr,
        **sig,
    }

    seq = 0
    up = None
    drain_task = None
    try:
        up = await websockets.connect(ADAPTER_WSS_URL, additional_headers=headers,
                                      max_size=10 * 1024 * 1024, open_timeout=20)
        seq += 1
        await up.send(json.dumps({
            "version": "2", "type": "open", "seq": seq, "id": conv,
            "serverseq": 0, "position": "PT0S",
            "parameters": {
                "conversationId": conv,
                "participant": {"id": str(uuid.uuid4()), "ani": "+45", "dnis": "+45"},
                "media": [{"type": "audio", "format": "PCMU", "rate": 8000,
                           "channels": ["external"]}],
                "language": LANGUAGE,
            },
        }))
        first = json.loads(await asyncio.wait_for(up.recv(), timeout=15))
        if first.get("type") != "opened":
            await browser.send_json({"event": "error", "detail": f"adapter: {first.get('type')}"})
            await browser.close()
            return
        await browser.send_json({"event": "open"})

        # Drain adapter -> us (pong/pause/disconnect); we don't need the content.
        async def _drain():
            try:
                async for _ in up:
                    pass
            except Exception:  # noqa: BLE001
                pass
        drain_task = asyncio.create_task(_drain())

        # Browser PCM16 -> mu-law -> adapter binary frames.
        while True:
            msg = await browser.receive()
            if msg.get("type") == "websocket.disconnect":
                break
            data = msg.get("bytes")
            if not data:
                continue
            ulaw = _pcm16_to_ulaw(data)
            if ulaw:
                await up.send(ulaw)

    except WebSocketDisconnect:
        pass
    except Exception as exc:  # noqa: BLE001
        logger.warning("capture bridge error: %s", exc)
        try:
            await browser.send_json({"event": "error", "detail": str(exc)})
        except Exception:  # noqa: BLE001
            pass
    finally:
        if up is not None:
            try:
                seq += 1
                await asyncio.wait_for(up.send(json.dumps({
                    "version": "2", "type": "close", "seq": seq, "id": conv,
                    "serverseq": 0, "position": "PT0S", "parameters": {"reason": "end"},
                })), timeout=3)
            except Exception:  # noqa: BLE001
                pass
            try:
                await asyncio.wait_for(up.close(), timeout=3)
            except Exception:  # noqa: BLE001
                pass
        if drain_task:
            drain_task.cancel()


# ---------------------------------------------------------------------------
# Page (plain string so JS ${...} / {braces} survive). __MOCK_WS__ is injected.
# ---------------------------------------------------------------------------

_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Live Mic Transcription — AudioHook → ElevenLabs</title>
<style>
  :root{
    --bg:#0a0d14; --bg2:#0e131d; --surface:#121826; --surface2:#161d2c;
    --border:#212a3b; --muted:#8a93a6; --text:#e9edf5; --text-dim:#b6becf;
    --accent:#34d399; --accent2:#60a5fa; --warn:#f59e0b; --rec:#ef4444;
    --shadow:0 10px 30px rgba(0,0,0,.35);
  }
  *{box-sizing:border-box}
  html,body{margin:0;height:100%}
  body{background:
      radial-gradient(1200px 600px at 80% -10%, rgba(96,165,250,.08), transparent 60%),
      radial-gradient(900px 500px at -10% 10%, rgba(52,211,153,.07), transparent 55%),
      var(--bg);
    color:var(--text); font-family:ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,Inter,sans-serif;
    -webkit-font-smoothing:antialiased;}
  .wrap{max-width:1080px;margin:0 auto;padding:22px 24px 48px;}
  .topbar{display:flex;align-items:center;gap:14px;padding:6px 2px 18px;}
  .logo{width:40px;height:40px;border-radius:11px;display:grid;place-items:center;
    background:linear-gradient(135deg,var(--accent),var(--accent2));color:#06231a;font-weight:800;
    box-shadow:0 6px 18px rgba(52,211,153,.35);}
  .brand h1{font-size:18px;margin:0;letter-spacing:.2px;font-weight:700;}
  .brand p{margin:2px 0 0;font-size:12.5px;color:var(--muted);}
  .status{margin-left:auto;display:flex;align-items:center;gap:8px;font-size:13px;
    background:var(--surface);border:1px solid var(--border);padding:7px 12px;border-radius:999px;color:var(--text-dim);}
  .status .dot{width:9px;height:9px;border-radius:50%;background:#5b647a;}
  .status.live .dot{background:var(--accent);animation:pulse 1.6s infinite;}
  .status.down .dot{background:var(--warn);}
  @keyframes pulse{0%{box-shadow:0 0 0 0 rgba(52,211,153,.5)}70%{box-shadow:0 0 0 8px rgba(52,211,153,0)}100%{box-shadow:0 0 0 0 rgba(52,211,153,0)}}

  .controls{display:flex;align-items:center;gap:12px;background:linear-gradient(180deg,var(--surface),var(--bg2));
    border:1px solid var(--border);border-radius:14px;padding:14px 16px;box-shadow:var(--shadow);margin-bottom:14px}
  .btn{font-size:14px;font-weight:650;padding:11px 22px;border-radius:11px;border:1px solid var(--border);
    background:var(--surface2);color:var(--text);cursor:pointer;transition:.2s}
  .btn:hover:not(:disabled){border-color:#3a445a}
  .btn:disabled{opacity:.45;cursor:default}
  .btn.rec{background:linear-gradient(135deg,#ef4444,#f97316);border:none;color:#fff}
  .btn.rec.live{background:linear-gradient(135deg,#34d399,#10b981);animation:recpulse 1.5s infinite}
  @keyframes recpulse{0%{box-shadow:0 0 0 0 rgba(52,211,153,.5)}70%{box-shadow:0 0 0 10px rgba(52,211,153,0)}100%{box-shadow:0 0 0 0 rgba(52,211,153,0)}}
  .controls .hint{font-size:12.5px;color:var(--muted)}

  .pipeline{display:flex;align-items:stretch;background:linear-gradient(180deg,var(--surface),var(--bg2));
    border:1px solid var(--border);border-radius:16px;padding:18px 16px;box-shadow:var(--shadow);}
  .stage{flex:1;min-width:0;display:flex;flex-direction:column;align-items:center;text-align:center;gap:8px;
    padding:8px 6px;border-radius:12px;transition:.25s;}
  .stage .ic{width:46px;height:46px;border-radius:12px;display:grid;place-items:center;
    background:var(--surface2);border:1px solid var(--border);color:var(--accent2);transition:.25s;}
  .stage .ic svg{width:24px;height:24px}
  .stage .nm{font-size:13px;font-weight:650}
  .stage .sb{font-size:11px;color:var(--muted);line-height:1.3}
  .stage.on .ic{transform:translateY(-2px);border-color:var(--accent);color:var(--accent);
    box-shadow:0 0 0 3px rgba(52,211,153,.12),0 8px 22px rgba(52,211,153,.18);}
  .stage.on .nm{color:#fff}
  .link{flex:0 0 56px;align-self:center;height:3px;border-radius:3px;position:relative;
    background:linear-gradient(90deg,var(--border),#2a3346,var(--border));overflow:hidden;}
  .link::after{content:"";position:absolute;top:0;left:-40%;width:40%;height:100%;
    background:linear-gradient(90deg,transparent,var(--accent),transparent);opacity:0;}
  .pipeline.flow .link::after{animation:flow 1.1s ease-in-out;}
  @keyframes flow{0%{left:-40%;opacity:0}15%{opacity:1}85%{opacity:1}100%{left:100%;opacity:0}}

  .meta{display:flex;gap:14px;margin:14px 0;flex-wrap:wrap}
  .activity{flex:1;min-width:240px;display:flex;align-items:center;gap:14px;background:var(--surface);
    border:1px solid var(--border);border-radius:14px;padding:14px 16px;box-shadow:var(--shadow)}
  .eq{display:flex;align-items:flex-end;gap:3px;height:34px}
  .eq i{width:4px;height:6px;border-radius:2px;background:#3a445a;transition:height .08s linear,background .2s}
  .activity.on .eq i{background:linear-gradient(180deg,var(--accent),var(--accent2))}
  .activity .lbl{font-size:13px;color:var(--text-dim)}
  .activity .lbl b{display:block;font-size:11px;color:var(--muted);font-weight:500;margin-top:2px}
  .stats{display:flex;gap:10px}
  .stat{background:var(--surface);border:1px solid var(--border);border-radius:14px;padding:12px 18px;text-align:center;min-width:96px;box-shadow:var(--shadow)}
  .stat .n{font-size:22px;font-weight:750;letter-spacing:.5px}
  .stat .l{font-size:11px;color:var(--muted);margin-top:2px;text-transform:uppercase;letter-spacing:.6px}

  .panel{background:var(--surface);border:1px solid var(--border);border-radius:16px;box-shadow:var(--shadow);overflow:hidden}
  .phead{display:flex;align-items:center;gap:10px;padding:14px 18px;border-bottom:1px solid var(--border)}
  .phead h2{margin:0;font-size:14px;font-weight:650}
  .chip{margin-left:auto;font-size:11.5px;padding:4px 10px;border-radius:999px;background:#222b3c;color:var(--muted)}
  .chip.live{background:rgba(52,211,153,.14);color:var(--accent)}
  .pbody{padding:12px 14px 18px;max-height:42vh;overflow:auto}
  .line{display:flex;gap:12px;align-items:flex-start;padding:11px 13px;margin:7px 0;border-radius:11px;line-height:1.5}
  .cid{flex:0 0 auto;font-size:10.5px;font-family:ui-monospace,Menlo,monospace;
    background:#1b2334;border:1px solid var(--border);padding:3px 7px;border-radius:7px;color:var(--muted)}
  .txt{white-space:pre-wrap}
  .final{background:linear-gradient(180deg,#172033,#141b2a);border:1px solid #20293b}
  .final .txt{color:#f1f4fa}
  .partial{background:transparent;border:1px dashed #28324a}
  .partial .txt{color:var(--text-dim);font-style:italic}
  .partial .txt::after{content:"|";color:var(--accent);margin-left:3px;animation:blink 1s steps(2) infinite}
  @keyframes blink{50%{opacity:0}}
  .empty{color:var(--muted);font-size:13px;text-align:center;padding:26px 10px}
  .foot{margin-top:16px;color:var(--muted);font-size:11.5px;text-align:center}
  @media(max-width:720px){.link{flex-basis:22px}.stage .sb{display:none}}
</style>
</head>
<body>
<div class="wrap">
  <div class="topbar">
    <div class="logo">&#9679;</div>
    <div class="brand">
      <h1>Live Mic Transcription</h1>
      <p>Your microphone &rarr; Adapter &rarr; ElevenLabs Scribe &rarr; Cognigy</p>
    </div>
    <div class="status down" id="status"><span class="dot"></span><span id="statusText">idle</span></div>
  </div>

  <div class="controls">
    <button id="rec" class="btn rec">&#9679; Record</button>
    <button id="stop" class="btn" disabled>Stop</button>
    <div class="hint" id="hint">Click Record, allow the microphone, and speak. Transcripts appear below in real time.</div>
  </div>

  <div class="pipeline" id="pipeline">
    <div class="stage" data-i="0" id="micStage">
      <div class="ic"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0014 0M12 18v3"/></svg></div>
      <div class="nm">Microphone</div><div class="sb">You speaking<br>8 kHz mono</div>
    </div>
    <div class="link"></div>
    <div class="stage" data-i="1">
      <div class="ic"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><rect x="3" y="4" width="18" height="6" rx="2"/><rect x="3" y="14" width="18" height="6" rx="2"/><path d="M7 7h.01M7 17h.01"/></svg></div>
      <div class="nm">Adapter</div><div class="sb">Azure App Service<br>WSS / HMAC</div>
    </div>
    <div class="link"></div>
    <div class="stage" data-i="2">
      <div class="ic"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M4 12h2l2-6 4 14 3-9 2 3h3"/></svg></div>
      <div class="nm">ElevenLabs</div><div class="sb">Scribe v2<br>realtime STT</div>
    </div>
    <div class="link"></div>
    <div class="stage" data-i="3">
      <div class="ic"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M21 15a2 2 0 01-2 2H8l-5 4V5a2 2 0 012-2h14a2 2 0 012 2z"/></svg></div>
      <div class="nm">Cognigy</div><div class="sb">Transcript<br>delivered</div>
    </div>
  </div>

  <div class="meta">
    <div class="activity" id="activity">
      <div class="eq"><i></i><i></i><i></i><i></i><i></i><i></i><i></i><i></i><i></i></div>
      <div class="lbl">Microphone level<b id="micState">not recording</b></div>
    </div>
    <div class="stats">
      <div class="stat"><div class="n" id="cFinal">0</div><div class="l">Segments</div></div>
      <div class="stat"><div class="n" id="cWord">0</div><div class="l">Words</div></div>
    </div>
  </div>

  <div class="panel">
    <div class="phead"><h2>Transcript</h2><span class="chip" id="liveChip">idle</span></div>
    <div class="pbody" id="pbody">
      <div class="empty" id="empty">Press Record and speak to see your words transcribed live.</div>
      <div id="finals"></div>
      <div id="partials"></div>
    </div>
  </div>

  <div class="foot">Audio never leaves your browser unsigned &mdash; the secret stays server-side. Partials update in place; finals lock in.</div>
</div>

<script>
const MOCK_WS = "__MOCK_WS__";
const recBtn=document.getElementById('rec'), stopBtn=document.getElementById('stop'),
      statusEl=document.getElementById('status'), statusText=document.getElementById('statusText'),
      pipeline=document.getElementById('pipeline'), micStage=document.getElementById('micStage'),
      activity=document.getElementById('activity'), micState=document.getElementById('micState'),
      finalsEl=document.getElementById('finals'), partialsEl=document.getElementById('partials'),
      emptyEl=document.getElementById('empty'), pbody=document.getElementById('pbody'),
      liveChip=document.getElementById('liveChip'), hint=document.getElementById('hint');
const bars=Array.from(activity.querySelectorAll('.eq i'));
const partialEls={}; let nFinal=0, nWord=0; let ctx, src, proc, stream, capWs, mockWs, flowTimer;

function esc(s){return String(s==null?'':s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}
function shortId(id){id=String(id||'');return id.length>8?id.slice(0,8):id;}
function down(){pbody.scrollTop=pbody.scrollHeight;}
function hideEmpty(){if(emptyEl)emptyEl.style.display='none';}

function flow(){ pipeline.classList.remove('flow'); void pipeline.offsetWidth; pipeline.classList.add('flow');
  const st=pipeline.querySelectorAll('.stage');
  st.forEach((s,i)=>setTimeout(()=>{s.classList.add('on');setTimeout(()=>s.classList.remove('on'),520);}, i*240));
  clearTimeout(flowTimer); flowTimer=setTimeout(()=>pipeline.classList.remove('flow'),1200); }
function setLive(on){ liveChip.textContent=on?'transcribing':'idle'; liveChip.classList.toggle('live',!!on); }

function addFinal(ev){ hideEmpty();
  const d=document.createElement('div'); d.className='line final';
  d.innerHTML='<span class="cid">'+esc(shortId(ev.conversation_id))+'</span><span class="txt">'+esc(ev.text)+'</span>';
  finalsEl.appendChild(d);
  const p=partialEls[ev.conversation_id]; if(p){p.remove();delete partialEls[ev.conversation_id];}
  nFinal++; document.getElementById('cFinal').textContent=nFinal;
  nWord += (ev.text||'').trim().split(' ').filter(Boolean).length;
  document.getElementById('cWord').textContent=nWord;
  down(); }
function setPartial(ev){ hideEmpty();
  let d=partialEls[ev.conversation_id];
  if(!d){d=document.createElement('div');d.className='line partial';partialsEl.appendChild(d);partialEls[ev.conversation_id]=d;}
  d.innerHTML='<span class="cid">'+esc(shortId(ev.conversation_id))+'</span><span class="txt">'+esc(ev.text)+'</span>';
  down(); }
function handle(ev){
  if(ev.type==='snapshot'){ return; }
  flow(); setLive(true); setTimeout(()=>setLive(false),1800);
  if(ev.is_final||ev.type==='final') addFinal(ev); else if(ev.text!==undefined) setPartial(ev); }

function connectMock(){ if(!MOCK_WS) return; mockWs=new WebSocket(MOCK_WS);
  mockWs.onmessage=m=>{try{handle(JSON.parse(m.data));}catch(e){}};
  mockWs.onclose=()=>setTimeout(connectMock,2500); }
connectMock();

function levelMeter(buf){
  let sum=0; for(let i=0;i<buf.length;i++){sum+=buf[i]*buf[i];}
  const rms=Math.sqrt(sum/buf.length); const lvl=Math.min(1,rms*3.2);
  for(let i=0;i<bars.length;i++){ const v=Math.abs(Math.sin((i+1)*1.3))*0.5+0.7;
    bars[i].style.height=(6+lvl*28*v).toFixed(1)+'px'; } }
function resetMeter(){ bars.forEach(b=>b.style.height='6px'); }

async function start(){
  recBtn.disabled=true; statusText.textContent='connecting...';
  const proto=location.protocol==='https:'?'wss':'ws';
  capWs=new WebSocket(proto+'://'+location.host+'/capture'); capWs.binaryType='arraybuffer';
  capWs.onmessage=m=>{try{const e=JSON.parse(m.data); if(e.event==='error'){statusText.textContent='error: '+e.detail;}}catch(x){}};
  await new Promise((res,rej)=>{capWs.onopen=res;capWs.onerror=rej;});
  stream=await navigator.mediaDevices.getUserMedia({audio:{channelCount:1,sampleRate:8000,echoCancellation:true,noiseSuppression:true}});
  ctx=new (window.AudioContext||window.webkitAudioContext)({sampleRate:8000});
  src=ctx.createMediaStreamSource(stream); proc=ctx.createScriptProcessor(2048,1,1);
  const mute=ctx.createGain(); mute.gain.value=0;
  proc.onaudioprocess=e=>{ const f=e.inputBuffer.getChannelData(0);
    if(capWs&&capWs.readyState===1){ const i16=new Int16Array(f.length);
      for(let i=0;i<f.length;i++){let s=Math.max(-1,Math.min(1,f[i])); i16[i]= s<0? s*0x8000 : s*0x7FFF;}
      capWs.send(i16.buffer); }
    levelMeter(f); };
  src.connect(proc); proc.connect(mute); mute.connect(ctx.destination);
  recBtn.classList.add('live'); recBtn.textContent='● Recording';
  statusEl.className='status live'; statusText.textContent='live'; micState.textContent='recording';
  activity.classList.add('on'); micStage.classList.add('on'); stopBtn.disabled=false;
}
function stop(){ try{proc&&proc.disconnect();src&&src.disconnect();}catch(e){}
  if(stream)stream.getTracks().forEach(t=>t.stop()); if(ctx)ctx.close(); if(capWs)capWs.close();
  recBtn.classList.remove('live'); recBtn.textContent='● Record'; recBtn.disabled=false; stopBtn.disabled=true;
  statusEl.className='status down'; statusText.textContent='stopped'; micState.textContent='not recording';
  activity.classList.remove('on'); micStage.classList.remove('on'); resetMeter(); }
recBtn.onclick=()=>start().catch(e=>{statusText.textContent='mic error: '+(e&&e.message||e); recBtn.disabled=false;});
stopBtn.onclick=stop;
</script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
async def index() -> str:
    return _PAGE.replace("__MOCK_WS__", MOCK_WS_URL)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="0.0.0.0", port=int(os.environ.get("PORT", "9100")))
