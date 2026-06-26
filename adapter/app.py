"""Adapter entrypoint.

FastAPI application exposing:
  GET  /health           — liveness probe
  WS   /audiohook        — Genesys AudioHook Monitor endpoint

All configuration is loaded from environment variables (see config.py).
"""

import json
import logging
import os
import sys
import time
from contextlib import asynccontextmanager

import aiohttp
import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect

from adapter.audiohook.auth import verify_auth
from adapter.audiohook.handler import AudioHookSession
from adapter.audiohook.models import make_disconnect
from adapter.config import load_config
from adapter.stt.elevenlabs import ElevenLabsSTT
from adapter.summarizer import Summarizer
from adapter.genesys import GenesysClient

# Load .env before anything else (no-op when the file doesn't exist)
load_dotenv()

_config = load_config()

# ---------------------------------------------------------------------------
# Structured JSON logging
# ---------------------------------------------------------------------------

class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        base = {
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        # Merge any extra fields the caller passed
        for key, val in record.__dict__.items():
            if key not in logging.LogRecord.__dict__ and not key.startswith("_"):
                base[key] = val
        if record.exc_info:
            base["exc"] = self.formatException(record.exc_info)
        return json.dumps(base, default=str)


def _setup_logging(level: str) -> None:
    root = logging.getLogger()
    root.setLevel(level.upper())
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(_JsonFormatter())
    root.handlers.clear()
    root.addHandler(handler)


_setup_logging(_config.log_level)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Application lifecycle
# ---------------------------------------------------------------------------

_stt_provider: ElevenLabsSTT | None = None
_http_session: aiohttp.ClientSession | None = None
_summarizer: Summarizer | None = None
_genesys: GenesysClient | None = None
# Live AudioHook sessions by conversation id, so an external transfer event can
# request a summary via POST /summarize/{conversation_id}.
_active_sessions: dict[str, AudioHookSession] = {}
# Generated summaries by conversation id (latest call wins; bounded), so the
# Genesys agent UI can pull the right call's summary via GET /summary/{id}.
_summary_store: dict[str, list] = {}
_SUMMARY_STORE_MAX = 500


def _remember_summary_cap() -> None:
    if len(_summary_store) > _SUMMARY_STORE_MAX:
        for k in list(_summary_store)[: len(_summary_store) - _SUMMARY_STORE_MAX]:
            _summary_store.pop(k, None)


@asynccontextmanager
async def _lifespan(app: FastAPI):
    global _stt_provider, _http_session, _summarizer, _genesys
    _stt_provider = ElevenLabsSTT(_config)
    _http_session = aiohttp.ClientSession()
    _summarizer = Summarizer(_config)
    _genesys = GenesysClient(_config)
    logger.info("Adapter starting", extra={
        "port": _config.port, "summaries": _summarizer.configured,
        "genesys_writeback": _genesys.configured})
    yield
    if _stt_provider:
        await _stt_provider.close()
    if _http_session:
        await _http_session.close()
    logger.info("Adapter stopped")


app = FastAPI(title="AudioHook-ElevenLabs Adapter", lifespan=_lifespan)

# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

_BUILD_MARKER = "v16-scrub"


@app.get("/health")
async def health():
    return {"status": "ok", "service": "audiohook-adapter", "build": _BUILD_MARKER}


@app.get("/widget")
async def widget():
    """Genesys Interaction Widget: an embedded panel for the agent UI.

    Register in Genesys as an Interaction Widget with URL interpolation, e.g.
      https://<adapter-host>/widget?conversationId={{gcConversationId}}
    Genesys substitutes the active interaction's conversationId, so the panel
    always shows the summary for the call the agent is on. Same-origin fetch to
    GET /summary/{id} (no CORS). Polls live and offers a "Summarize now" button.
    """
    from fastapi.responses import HTMLResponse
    model = _config.azure_foundry_model or "Azure AI Foundry"
    return HTMLResponse(_WIDGET_PAGE.replace("__MODEL__", model))


@app.get("/eltest")
async def eltest():
    """Self-test: stream a bundled real-speech sample to ElevenLabs from inside
    this container and report what comes back. Isolates whether outbound WS audio
    egress works in the deployed environment (vs the protocol/audio, proven good).
    """
    import asyncio
    import base64
    import urllib.parse
    from collections import Counter

    import websockets as _ws

    sample_path = os.path.join(os.path.dirname(__file__), "eltest_sample.ulaw")
    try:
        ulaw = open(sample_path, "rb").read()
    except OSError as exc:
        return {"error": f"sample missing: {exc}"}

    params = {
        "model_id": _config.elevenlabs_model_id,
        "audio_format": "ulaw_8000",
        "commit_strategy": _config.elevenlabs_commit_strategy,
    }
    if _config.elevenlabs_language_code:
        params["language_code"] = _config.elevenlabs_language_code.split("-")[0]
    url = "wss://api.elevenlabs.io/v1/speech-to-text/realtime?" + urllib.parse.urlencode(params)

    events: list[str] = []
    text: list[str] = []
    try:
        async with _ws.connect(
            url, additional_headers={"xi-api-key": _config.elevenlabs_api_key},
            open_timeout=10, max_size=10 * 1024 * 1024,
        ) as ws:
            async def snd():
                for i in range(0, len(ulaw), 800):
                    await ws.send(json.dumps({
                        "message_type": "input_audio_chunk",
                        "audio_base_64": base64.b64encode(ulaw[i:i + 800]).decode(),
                    }))
                    await asyncio.sleep(0.1)
                await ws.send(json.dumps({
                    "message_type": "input_audio_chunk", "audio_base_64": "", "commit": True,
                }))
            t = asyncio.create_task(snd())
            try:
                while True:
                    d = json.loads(await asyncio.wait_for(ws.recv(), timeout=8))
                    mt = d.get("message_type", "")
                    events.append(mt)
                    if mt == "committed_transcript" and d.get("text"):
                        text.append(d["text"])
            except asyncio.TimeoutError:
                pass
            t.cancel()
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}", "events": dict(Counter(events))}

    return {
        "sample_bytes": len(ulaw),
        "events": dict(Counter(events)),
        "transcript": " | ".join(text) or "(EMPTY)",
        "params": params,
    }


@app.get("/captures")
async def list_captures():
    """Diagnostics: list captured audio files (AUDIO_CAPTURE)."""
    import glob
    out = []
    for p in glob.glob(os.path.join(_config.capture_dir, "capture_*")):
        try:
            out.append({"name": os.path.basename(p), "size": os.path.getsize(p)})
        except OSError:
            pass
    return {"dir": _config.capture_dir, "captures": sorted(out, key=lambda x: x["name"])}


@app.get("/captures/{name}")
async def get_capture(name: str):
    """Diagnostics: stream one captured audio file's raw bytes."""
    from fastapi.responses import FileResponse, JSONResponse
    if not name.startswith("capture_") or "/" in name or "\\" in name or ".." in name:
        return JSONResponse({"error": "bad name"}, status_code=400)
    path = os.path.join(_config.capture_dir, name)
    if not os.path.isfile(path):
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(path, media_type="application/octet-stream", filename=name)


@app.websocket("/audiohook")
async def audiohook_ws(websocket: WebSocket) -> None:
    headers = dict(websocket.headers)

    # @request-target must reflect what Genesys actually signed: the real
    # origin-form path plus any query string — not a hardcoded constant.
    request_target = websocket.url.path
    if websocket.url.query:
        request_target = f"{request_target}?{websocket.url.query}"

    ok, reason = verify_auth(
        method="GET",
        path=request_target,
        authority=headers.get("host", ""),
        headers=headers,
        api_key=_config.audiohook_api_key,
        client_secret_b64=_config.audiohook_client_secret,
        require_signature=_config.require_signature,
    )

    if not ok:
        logger.warning("Auth rejected: %s", reason, extra={
            "remote": headers.get("x-forwarded-for", ""),
        })
        # Accept then immediately send disconnect + close (AudioHook protocol error path)
        await websocket.accept()
        await websocket.send_text(
            json.dumps(make_disconnect("", 1, "unauthorized"))
        )
        await websocket.close(code=4401)
        return

    await websocket.accept()

    session = AudioHookSession(
        websocket=websocket,
        config=_config,
        stt_provider=_stt_provider,   # type: ignore[arg-type]
        http_session=_http_session,    # type: ignore[arg-type]
        summarizer=_summarizer,
        registry=_active_sessions,
        summary_store=_summary_store,
    )
    _remember_summary_cap()
    try:
        await session.run()
    except WebSocketDisconnect:
        pass


@app.post("/summarize/{conversation_id}")
async def summarize(conversation_id: str):
    """External trigger for a call summary (e.g. a Genesys conversation-event
    webhook on transfer). Generates a summary for a live call by conversation id.
    """
    from fastapi.responses import JSONResponse
    sess = _active_sessions.get(conversation_id)
    if not sess:
        return JSONResponse({"error": "no active session for that conversation_id",
                             "active": list(_active_sessions.keys())}, status_code=404)
    sess.trigger_summary("Agent transfer (external trigger)")
    return {"ok": True, "conversation_id": conversation_id}


@app.get("/summary/{conversation_id}")
async def get_summary(conversation_id: str):
    """Retrieve generated summaries for a call by Genesys conversationId.

    This is the correlation-safe pull endpoint for a Genesys agent-UI surface
    (Interaction Widget or Script data action): the widget knows the active
    interaction's conversationId and asks for exactly that call's summary.
    Returns the most recent summary plus the full list (transfer + call-ended).
    """
    from fastapi.responses import JSONResponse
    items = _summary_store.get(conversation_id)
    if not items:
        return JSONResponse(
            {"conversation_id": conversation_id, "found": False, "summaries": []},
            status_code=404)
    return {
        "conversation_id": conversation_id,
        "found": True,
        "latest": items[-1],
        "summaries": items,
    }


async def _deliver_summary(conversation_id: str, payload: dict) -> None:
    """Re-deliver a (possibly edited) summary to the monitoring page + Cognigy."""
    wh = _config.transcript_webhook_url
    if wh.endswith("/transcript") and _http_session:
        try:
            async with _http_session.post(wh.rsplit("/transcript", 1)[0] + "/summary",
                                          json=payload, timeout=aiohttp.ClientTimeout(total=5)):
                pass
        except Exception:  # noqa: BLE001
            pass
    if _config.cognigy_url and _http_session:
        body = {"userId": conversation_id, "sessionId": conversation_id,
                "text": payload.get("headline") or "Call summary",
                "data": {**payload, "kind": "summary"}}
        headers = {"Authorization": f"Bearer {_config.cognigy_api_key}"} if _config.cognigy_api_key else {}
        try:
            async with _http_session.post(_config.cognigy_url, json=body, headers=headers,
                                          timeout=aiohttp.ClientTimeout(total=5)):
                pass
        except Exception:  # noqa: BLE001
            pass


_EDITABLE = ("headline", "sentiment", "disposition", "summary",
             "customer_intent", "key_points", "next_steps")


@app.put("/summary/{conversation_id}")
async def edit_summary(conversation_id: str, request: Request):
    """Agent edit: update the latest summary's fields for a call, then re-deliver
    it to the monitoring page and Cognigy so every surface reflects the edit.
    """
    from fastapi.responses import JSONResponse
    items = _summary_store.get(conversation_id)
    if not items:
        return JSONResponse({"error": "no summary for that conversation_id"}, status_code=404)
    body = await request.json()
    latest = dict(items[-1])
    for k in _EDITABLE:
        if k in body and body[k] is not None:
            latest[k] = body[k]
    latest["reason"] = "Agent edited"
    items[-1] = latest
    payload = {"conversation_id": conversation_id, **latest}
    await _deliver_summary(conversation_id, payload)
    logger.info("Summary edited by agent", extra={"conversation_id": conversation_id})
    return {"ok": True, "summary": latest}


@app.post("/conversation/{conversation_id}/note")
async def push_to_genesys(conversation_id: str):
    """Write the latest summary onto the Genesys conversation (participant
    attributes) via the Platform API. No-op (501) when Genesys isn't configured.
    """
    from fastapi.responses import JSONResponse
    if _genesys is None or not _genesys.configured:
        return JSONResponse(
            {"ok": False, "error": "Genesys write-back not configured (set GENESYS_* env)"},
            status_code=501)
    items = _summary_store.get(conversation_id)
    if not items:
        return JSONResponse({"ok": False, "error": "no summary for that conversation_id"},
                            status_code=404)
    ok, detail = await _genesys.write_summary(_http_session, conversation_id, items[-1], time.time())
    return JSONResponse({"ok": ok, "detail": detail}, status_code=200 if ok else 502)


# ---------------------------------------------------------------------------
# Genesys Interaction Widget page (served at GET /widget)
# ---------------------------------------------------------------------------

_WIDGET_PAGE = r"""<!doctype html><html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Call Summary</title>
<style>
  :root{--bg:#0e131d;--surface:#121826;--surface2:#161d2c;--border:#212a3b;
    --muted:#8a93a6;--text:#e9edf5;--text-dim:#b6becf;--accent:#a78bfa;--accent2:#60a5fa}
  *{box-sizing:border-box}
  html,body{margin:0;height:100%}
  body{background:var(--bg);color:var(--text);
    font-family:ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,Inter,sans-serif;
    -webkit-font-smoothing:antialiased;padding:12px}
  .head{display:flex;align-items:center;gap:9px;margin-bottom:12px}
  .ai{width:28px;height:28px;border-radius:8px;display:grid;place-items:center;
    background:linear-gradient(135deg,var(--accent),var(--accent2));color:#0a0d14;font-weight:800}
  .head h1{font-size:14px;margin:0;font-weight:700}
  .head p{font-size:10.5px;margin:1px 0 0;color:var(--muted)}
  .dot{margin-left:auto;width:8px;height:8px;border-radius:50%;background:#3fb950;box-shadow:0 0 0 3px rgba(63,185,80,.18)}
  .dot.off{background:#6b7280;box-shadow:none}
  .card{background:var(--surface);border:1px solid var(--border);border-radius:13px;padding:14px 15px;margin-bottom:11px}
  .top{display:flex;align-items:center;gap:8px;margin-bottom:10px;flex-wrap:wrap}
  .badge{font-size:10px;font-weight:700;padding:3px 9px;border-radius:6px;text-transform:uppercase;letter-spacing:.5px}
  .b-transfer{background:rgba(245,158,11,.16);color:#fbbf24;border:1px solid rgba(245,158,11,.4)}
  .b-ended{background:rgba(96,165,250,.16);color:#93c5fd;border:1px solid rgba(96,165,250,.4)}
  .sent{font-size:10px;font-weight:700;padding:3px 8px;border-radius:6px;text-transform:uppercase;letter-spacing:.4px}
  .s-pos{background:rgba(52,211,153,.16);color:#34d399;border:1px solid rgba(52,211,153,.4)}
  .s-neu{background:rgba(148,163,184,.16);color:#cbd5e1;border:1px solid rgba(148,163,184,.35)}
  .s-neg{background:rgba(248,113,113,.16);color:#fca5a5;border:1px solid rgba(248,113,113,.4)}
  .headline{font-size:14px;font-weight:700;color:#fff;line-height:1.4;margin-bottom:8px}
  .txt{font-size:12.5px;line-height:1.6;color:var(--text)}
  .meta{font-size:12px;color:var(--text-dim);margin-top:8px;line-height:1.5}
  .meta .ml{font-size:9.5px;font-weight:700;text-transform:uppercase;letter-spacing:.4px;color:var(--muted);margin-right:6px}
  ul.kp{margin:8px 0 0;padding-left:18px;font-size:12px;color:var(--text-dim);line-height:1.55}
  ul.kp li{margin:2px 0}
  .foot{display:flex;align-items:center;gap:8px;margin-top:11px}
  .disp{font-size:10px;font-weight:700;padding:3px 8px;border-radius:6px;background:var(--surface2);border:1px solid var(--border);color:var(--text-dim)}
  .when{margin-left:auto;font-size:10px;color:var(--muted)}
  .empty{color:var(--muted);font-size:12.5px;line-height:1.6;text-align:center;padding:26px 12px}
  .btn{display:block;width:100%;margin-top:6px;padding:9px;border-radius:9px;cursor:pointer;
    border:1px solid var(--border);background:var(--surface2);color:var(--text-dim);font-size:12px;font-weight:600}
  .btn:hover{border-color:#3a445a;color:#fff}
  .btn.primary{background:linear-gradient(135deg,var(--accent),var(--accent2));color:#0a0d14;border:0}
  .cid{font-family:ui-monospace,Menlo,monospace;font-size:9.5px;color:var(--muted)}
  .actions{display:flex;gap:7px;margin-top:8px}
  .actions .btn{margin-top:0;flex:1;padding:8px;font-size:11.5px}
  .status{font-size:11px;color:var(--muted);text-align:center;min-height:15px;margin-top:7px}
  .status.ok{color:#34d399}.status.err{color:#fca5a5}
  .edit{background:var(--surface);border:1px solid var(--border);border-radius:13px;padding:13px 14px;margin-bottom:11px}
  .edit label{display:block;font-size:9.5px;font-weight:700;text-transform:uppercase;letter-spacing:.4px;color:var(--muted);margin:9px 0 4px}
  .edit input,.edit textarea{width:100%;background:#0b0f17;border:1px solid var(--border);border-radius:8px;
    color:var(--text);font:inherit;font-size:12.5px;padding:8px 10px;resize:vertical}
  .edit textarea{min-height:60px}
</style></head><body>
  <div class="head"><div class="ai">&#10024;</div>
    <div><h1>Call summary</h1><p id="sub">__MODEL__ &middot; Azure Foundry</p></div>
    <span class="dot off" id="dot"></span></div>
  <div id="editHost"></div>
  <div id="root"><div class="empty" id="empty">Waiting for a summary&hellip;<br>One is generated on <b>transfer</b> and when the <b>call ends</b>.</div></div>
  <div class="actions" id="actions" style="display:none">
    <button class="btn" id="editBtn">&#9998; Edit</button>
    <button class="btn" id="genBtn">&#8593; Save to Genesys</button>
  </div>
  <button class="btn" id="now" style="display:none">&#9889; Summarize now</button>
  <div class="status" id="status"></div>
<script src="https://sdk-cdn.mypurecloud.com/client-apps/2.6.6/purecloud-client-app.min.js" onerror="window.__noSdk=1"></script>
<script>
  function qp(n){return new URLSearchParams(location.search).get(n);}
  var CONV = qp('conversationId')||qp('gcConversationId')||qp('pcConversationId')||'';
  var root=document.getElementById('root'), empty=document.getElementById('empty'),
      dot=document.getElementById('dot'), sub=document.getElementById('sub'), nowBtn=document.getElementById('now'),
      actions=document.getElementById('actions'), editBtn=document.getElementById('editBtn'),
      genBtn=document.getElementById('genBtn'), editHost=document.getElementById('editHost'),
      statusEl=document.getElementById('status');
  var latest=null, editing=false;
  function esc(s){return (s==null?'':String(s)).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));}
  function sentCls(s){s=(s||'').toLowerCase();return s.indexOf('pos')==0?'s-pos':s.indexOf('neg')==0?'s-neg':'s-neu';}
  function setStatus(t,cls){statusEl.textContent=t||'';statusEl.className='status'+(cls?' '+cls:'');}
  function card(sm){
    var transfer=/transfer/i.test(sm.reason||'');
    var badge='<span class="badge '+(transfer?'b-transfer">Transfer':'b-ended">Call ended')+'</span>';
    var edited=/edit/i.test(sm.reason||'')?'<span class="disp">Edited</span>':'';
    var sent=sm.sentiment?'<span class="sent '+sentCls(sm.sentiment)+'">'+esc(sm.sentiment)+'</span>':'';
    var kp=(sm.key_points&&sm.key_points.length)?'<ul class="kp">'+sm.key_points.map(p=>'<li>'+esc(p)+'</li>').join('')+'</ul>':'';
    var intent=sm.customer_intent?'<div class="meta"><span class="ml">Intent</span>'+esc(sm.customer_intent)+'</div>':'';
    var next=sm.next_steps?'<div class="meta"><span class="ml">Next</span>'+esc(sm.next_steps)+'</div>':'';
    var disp=sm.disposition?'<span class="disp">'+esc(sm.disposition)+'</span>':'';
    var t=new Date(),ts=('0'+t.getHours()).slice(-2)+':'+('0'+t.getMinutes()).slice(-2);
    return '<div class="card"><div class="top">'+badge+sent+edited+'</div>'+
      (sm.headline?'<div class="headline">'+esc(sm.headline)+'</div>':'')+
      '<div class="txt">'+esc(sm.summary||'')+'</div>'+intent+kp+next+
      '<div class="foot">'+disp+'<span class="when">updated '+ts+'</span></div></div>';
  }
  function render(items){
    latest=items[items.length-1];
    root.innerHTML = items.slice().reverse().map(card).join('');  // newest first
    actions.style.display='flex'; nowBtn.style.display='block';
  }
  function showEdit(){
    if(!latest) return; editing=true; actions.style.display='none';
    editHost.innerHTML='<div class="edit">'+
      '<label>Headline</label><input id="eHead" value="'+esc(latest.headline||'')+'">'+
      '<label>Summary</label><textarea id="eSum">'+esc(latest.summary||'')+'</textarea>'+
      '<label>Disposition</label><input id="eDisp" value="'+esc(latest.disposition||'')+'">'+
      '<label>Next steps</label><input id="eNext" value="'+esc(latest.next_steps||'')+'">'+
      '<div class="actions"><button class="btn" id="cancelE">Cancel</button>'+
      '<button class="btn primary" id="saveE">Save</button></div></div>';
    document.getElementById('cancelE').onclick=function(){editing=false;editHost.innerHTML='';actions.style.display='flex';};
    document.getElementById('saveE').onclick=saveEdit;
  }
  async function saveEdit(){
    setStatus('Saving…');
    var body={headline:document.getElementById('eHead').value,summary:document.getElementById('eSum').value,
      disposition:document.getElementById('eDisp').value,next_steps:document.getElementById('eNext').value};
    try{
      var r=await fetch('/summary/'+encodeURIComponent(CONV),{method:'PUT',headers:{'content-type':'application/json'},body:JSON.stringify(body)});
      if(r.ok){ editing=false; editHost.innerHTML=''; actions.style.display='flex'; setStatus('Saved — synced to monitoring & Cognigy','ok'); poll(); }
      else setStatus('Save failed ('+r.status+')','err');
    }catch(e){ setStatus('Save failed','err'); }
  }
  async function poll(){
    if(editing) return;
    if(!CONV){ empty.innerHTML='No active interaction.<br><span class="cid">(no conversationId in URL)</span>'; return; }
    sub.innerHTML='__MODEL__ &middot; <span class="cid">'+esc(CONV.slice(0,8))+'</span>';
    try{
      var r=await fetch('/summary/'+encodeURIComponent(CONV),{cache:'no-store'});
      dot.className='dot';
      if(r.ok){ var d=await r.json(); if(d.summaries&&d.summaries.length){ render(d.summaries); } }
      else { actions.style.display='none'; nowBtn.style.display='block'; }
    }catch(e){ dot.className='dot off'; }
  }
  editBtn.onclick=showEdit;
  genBtn.onclick=async function(){
    if(!CONV) return; setStatus('Writing to Genesys conversation…');
    try{
      var r=await fetch('/conversation/'+encodeURIComponent(CONV)+'/note',{method:'POST'});
      var d=await r.json().catch(()=>({}));
      if(r.ok&&d.ok) setStatus('Saved to Genesys conversation','ok');
      else if(r.status==501) setStatus('Genesys write-back not configured','err');
      else setStatus('Genesys save failed: '+(d.detail||r.status),'err');
    }catch(e){ setStatus('Genesys save failed','err'); }
  };
  nowBtn.onclick=async function(){
    if(!CONV) return; nowBtn.textContent='Summarizing…';
    try{ await fetch('/summarize/'+encodeURIComponent(CONV),{method:'POST'}); }catch(e){}
    setTimeout(()=>{nowBtn.innerHTML='&#9889; Summarize now';poll();},2500);
  };
  // Genesys Client App SDK (optional): re-poll when the agent focuses this
  // interaction's widget, so a transfer summary appears immediately. Defensive:
  // the 4 s polling below works regardless / for standalone preview.
  (function(){ try{
    var CA=window.purecloud&&window.purecloud.apps&&window.purecloud.apps.ClientApp;
    if(!CA) return;
    var app=new CA({gcHostOriginQueryParam:'gcHostOrigin',pcEnvironmentQueryParam:'pcEnvironment'});
    if(app.lifecycle&&app.lifecycle.addFocusListener) app.lifecycle.addFocusListener(poll);
    if(app.lifecycle&&app.lifecycle.bootstrapped) app.lifecycle.bootstrapped();
  }catch(e){} })();
  poll(); setInterval(poll,4000);
</script>
</body></html>"""


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    uvicorn.run(
        "adapter.app:app",
        host=_config.host,
        port=_config.port,
        log_config=None,   # we manage our own logging
    )
