"""Mock Cognigy — live transcript demo UI.

A tiny FastAPI service that stands in for Cognigy: the adapter POSTs transcripts
to it, and a browser page shows them live over a WebSocket, with an end-to-end
visual of the audio pipeline.

Endpoints
---------
  POST /transcript   Adapter posts each transcript here.
  GET  /             Live demo page (HTML + JS, connects back to /ws).
  GET  /ws           WebSocket the page subscribes to for live updates.
  GET  /health       Liveness probe -> {"status": "ok"}.

Transcript schema (canonical — matches the adapter's emit payload)
------------------------------------------------------------------
  { "conversation_id": "<id>", "type": "partial" | "final", "text": "<text>" }
Common aliases are also accepted (text/transcript, conversation_id/conversationId,
type or is_final/isFinal/final).
"""

from __future__ import annotations

import asyncio
import logging
import os

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
logger = logging.getLogger("mock_cognigy")

app = FastAPI(title="Mock Cognigy — live transcript demo")

# Connected browser WebSockets.
_clients: set[WebSocket] = set()
_clients_lock = asyncio.Lock()

# Lightweight state so a page that connects mid-call sees existing transcripts.
_finals: list[dict] = []              # locked-in final lines (bounded)
_partials: dict[str, dict] = {}       # conversation_id -> latest partial
_events: list[dict] = []              # diagnostics events (bounded)
_summaries: list[dict] = []           # AI call summaries (bounded)
_MAX_FINALS = 500
_MAX_EVENTS = 120
_MAX_SUMMARIES = 50


def _normalize(body: dict) -> dict:
    """Map an incoming POST body to the canonical event shape."""
    text = body.get("text")
    if text is None:
        text = body.get("transcript", "")
    conv = body.get("conversation_id") or body.get("conversationId") or "unknown"

    t = body.get("type")
    if t in ("partial", "final"):
        is_final = t == "final"
    else:
        is_final = bool(
            body.get("is_final", body.get("isFinal", body.get("final", False)))
        )

    return {
        "conversation_id": str(conv),
        "text": text or "",
        "is_final": is_final,
        "type": "final" if is_final else "partial",
        "speaker": body.get("speaker") or "",
    }


async def _broadcast(event: dict) -> None:
    async with _clients_lock:
        targets = list(_clients)
    dead: list[WebSocket] = []
    for ws in targets:
        try:
            await ws.send_json(event)
        except Exception:  # noqa: BLE001
            dead.append(ws)
    if dead:
        async with _clients_lock:
            for ws in dead:
                _clients.discard(ws)


@app.post("/transcript")
async def transcript(request: Request) -> dict:
    body = await request.json()
    event = _normalize(body)

    # Partials are tracked per speaker so the caller and agent/IVR don't overwrite
    # each other's interim line.
    pkey = f"{event['conversation_id']}:{event['speaker']}"
    if event["is_final"]:
        _partials.pop(pkey, None)
        _finals.append(event)
        if len(_finals) > _MAX_FINALS:
            del _finals[: len(_finals) - _MAX_FINALS]
    else:
        _partials[pkey] = event

    await _broadcast(event)
    logger.info(
        "transcript conv=%s final=%s text=%r",
        event["conversation_id"], event["is_final"], event["text"][:80],
    )
    return {"ok": True}


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@app.post("/clear")
async def clear() -> dict:
    """Wipe stored transcripts and tell every connected page to clear."""
    _finals.clear()
    _partials.clear()
    _events.clear()
    _summaries.clear()
    await _broadcast({"type": "clear"})
    return {"ok": True}


@app.post("/summary")
async def summary(request: Request) -> dict:
    """AI call summaries from the adapter (on transfer + after disconnect)."""
    body = await request.json()
    sm = {
        "type": "summary",
        "conversation_id": str(body.get("conversation_id", "")),
        "reason": body.get("reason", ""),
        "headline": body.get("headline", ""),
        "sentiment": body.get("sentiment", ""),
        "disposition": body.get("disposition", ""),
        "summary": body.get("summary", ""),
        "customer_intent": body.get("customer_intent", ""),
        "key_points": body.get("key_points", []) or [],
        "next_steps": body.get("next_steps", ""),
        "model": body.get("model", ""),
    }
    _summaries.append(sm)
    if len(_summaries) > _MAX_SUMMARIES:
        del _summaries[: len(_summaries) - _MAX_SUMMARIES]
    await _broadcast(sm)
    logger.info("summary conv=%s reason=%r chars=%d",
                sm["conversation_id"], sm["reason"], len(sm["summary"]))
    return {"ok": True}


@app.post("/event")
async def event(request: Request) -> dict:
    """Diagnostics events from the adapter (opened/paused/resumed/audio/etc.)."""
    body = await request.json()
    ev = {
        "type": "event",
        "kind": body.get("kind", "info"),
        "message": body.get("message", ""),
        "conversation_id": str(body.get("conversation_id", "")),
        "rms": body.get("rms"),
        "voice": body.get("voice"),
    }
    _events.append(ev)
    if len(_events) > _MAX_EVENTS:
        del _events[: len(_events) - _MAX_EVENTS]
    await _broadcast(ev)
    return {"ok": True}


@app.websocket("/ws")
async def ws(websocket: WebSocket) -> None:
    await websocket.accept()
    await websocket.send_json({
        "type": "snapshot",
        "finals": _finals[-200:],
        "partials": list(_partials.values()),
        "events": _events[-60:],
        "summaries": _summaries[-50:],
    })
    async with _clients_lock:
        _clients.add(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001
        pass
    finally:
        async with _clients_lock:
            _clients.discard(websocket)


# ---------------------------------------------------------------------------
# Demo page. Plain string (NOT an f-string) so JS ${...} and {braces} survive.
# Self-contained (no external assets) so it works behind a corporate proxy.
# ---------------------------------------------------------------------------

_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Live Call Transcription — AudioHook → ElevenLabs</title>
<style>
  :root{
    --bg:#0a0d14; --bg2:#0e131d; --surface:#121826; --surface2:#161d2c;
    --border:#212a3b; --muted:#8a93a6; --text:#e9edf5; --text-dim:#b6bECF;
    --accent:#34d399; --accent2:#60a5fa; --accent3:#a78bfa; --warn:#f59e0b;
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

  /* Right-docked AI call-summary rail */
  .rail{position:fixed;top:0;right:0;width:380px;height:100vh;z-index:60;
    background:linear-gradient(180deg,#0e131d,#0b0f17);border-left:1px solid var(--border);
    display:flex;flex-direction:column;box-shadow:-12px 0 40px rgba(0,0,0,.35)}
  .rail-head{display:flex;align-items:center;gap:10px;padding:18px 18px 14px;border-bottom:1px solid var(--border)}
  .rail-head .ai{width:30px;height:30px;border-radius:9px;display:grid;place-items:center;
    background:linear-gradient(135deg,var(--accent3),var(--accent2));color:#0a0d14;font-weight:800;font-size:14px}
  .rail-head h2{font-size:15px;margin:0;font-weight:700}
  .rail-head p{font-size:11px;margin:1px 0 0;color:var(--muted)}
  .rail-head .cnt{margin-left:auto;font-size:11px;color:var(--muted);background:var(--surface);
    border:1px solid var(--border);border-radius:999px;padding:3px 10px}
  .rail-body{flex:1;overflow:auto;padding:14px 14px 28px}
  .rail-empty{color:var(--muted);font-size:13px;line-height:1.6;text-align:center;margin-top:40px;padding:0 14px}
  .sum-card{background:var(--surface);border:1px solid var(--border);border-radius:13px;
    padding:14px 15px;margin-bottom:13px;box-shadow:var(--shadow);animation:sumIn .35s ease}
  @keyframes sumIn{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:none}}
  .sum-top{display:flex;align-items:center;gap:8px;margin-bottom:10px}
  .sum-badge{font-size:10px;font-weight:700;padding:3px 9px;border-radius:6px;text-transform:uppercase;letter-spacing:.5px}
  .sum-badge.transfer{background:rgba(245,158,11,.16);color:#fbbf24;border:1px solid rgba(245,158,11,.4)}
  .sum-badge.ended{background:rgba(96,165,250,.16);color:#93c5fd;border:1px solid rgba(96,165,250,.4)}
  .sum-cid{margin-left:auto;font-family:ui-monospace,Menlo,monospace;font-size:10px;color:var(--muted)}
  .sent{font-size:10px;font-weight:700;padding:3px 8px;border-radius:6px;text-transform:uppercase;letter-spacing:.4px}
  .sent-pos{background:rgba(52,211,153,.16);color:#34d399;border:1px solid rgba(52,211,153,.4)}
  .sent-neu{background:rgba(148,163,184,.16);color:#cbd5e1;border:1px solid rgba(148,163,184,.35)}
  .sent-neg{background:rgba(248,113,113,.16);color:#fca5a5;border:1px solid rgba(248,113,113,.4)}
  .sum-headline{font-size:13.5px;font-weight:700;color:#fff;line-height:1.4;margin-bottom:7px}
  .sum-text{font-size:12.5px;line-height:1.6;color:var(--text);white-space:pre-wrap;word-wrap:break-word}
  .sum-meta{font-size:12px;color:var(--text-dim);margin-top:8px;line-height:1.5}
  .sum-meta .ml{font-size:9.5px;font-weight:700;text-transform:uppercase;letter-spacing:.4px;color:var(--muted);margin-right:6px}
  .sum-kp{margin:8px 0 0;padding-left:18px;font-size:12px;color:var(--text-dim);line-height:1.55}
  .sum-kp li{margin:2px 0}
  .sum-foot{display:flex;align-items:center;gap:8px;margin-top:11px}
  .disp{font-size:10px;font-weight:700;padding:3px 8px;border-radius:6px;background:var(--surface2);
    border:1px solid var(--border);color:var(--text-dim)}
  .sum-time{margin-left:auto;font-size:10px;color:var(--muted)}
  .sum-link{display:inline-flex;align-items:center;gap:6px;margin-top:11px;font-size:11.5px;font-weight:600;
    text-decoration:none;color:#a78bfa;background:rgba(167,139,250,.10);border:1px solid rgba(167,139,250,.35);
    padding:6px 11px;border-radius:8px}
  .sum-link:hover{background:rgba(167,139,250,.20);color:#c4b5fd}
  @media(max-width:1180px){.rail{display:none}}
  @media(min-width:1181px){body{padding-right:380px}}

  /* Header */
  .topbar{display:flex;align-items:center;gap:14px;padding:6px 2px 18px;}
  .logo{width:40px;height:40px;border-radius:11px;display:grid;place-items:center;
    background:linear-gradient(135deg,var(--accent),var(--accent2));color:#06231a;font-weight:800;
    box-shadow:0 6px 18px rgba(52,211,153,.35);}
  .brand h1{font-size:18px;margin:0;letter-spacing:.2px;font-weight:700;}
  .brand p{margin:2px 0 0;font-size:12.5px;color:var(--muted);}
  .status{margin-left:auto;display:flex;align-items:center;gap:8px;font-size:13px;
    background:var(--surface);border:1px solid var(--border);padding:7px 12px;border-radius:999px;color:var(--text-dim);}
  .status .dot{width:9px;height:9px;border-radius:50%;background:#5b647a;box-shadow:0 0 0 0 rgba(0,0,0,0);}
  .status.live .dot{background:var(--accent);animation:pulse 1.6s infinite;}
  .status.down .dot{background:var(--warn);}
  @keyframes pulse{0%{box-shadow:0 0 0 0 rgba(52,211,153,.5)}70%{box-shadow:0 0 0 8px rgba(52,211,153,0)}100%{box-shadow:0 0 0 0 rgba(52,211,153,0)}}

  /* Pipeline */
  .pipeline{display:flex;align-items:stretch;gap:0;background:linear-gradient(180deg,var(--surface),var(--bg2));
    border:1px solid var(--border);border-radius:16px;padding:18px 16px;box-shadow:var(--shadow);}
  .stage{flex:1;min-width:0;display:flex;flex-direction:column;align-items:center;text-align:center;gap:8px;
    padding:8px 6px;border-radius:12px;transition:.25s;position:relative;}
  .stage .ic{width:46px;height:46px;border-radius:12px;display:grid;place-items:center;
    background:var(--surface2);border:1px solid var(--border);color:var(--accent2);transition:.25s;}
  .stage .ic svg{width:24px;height:24px}
  .stage .nm{font-size:13px;font-weight:650}
  .stage .sb{font-size:11px;color:var(--muted);line-height:1.3}
  .stage.on .ic{transform:translateY(-2px);border-color:var(--accent);color:var(--accent);
    box-shadow:0 0 0 3px rgba(52,211,153,.12),0 8px 22px rgba(52,211,153,.18);}
  .stage.on .nm{color:#fff}
  /* connector */
  .link{flex:0 0 56px;align-self:center;height:3px;border-radius:3px;position:relative;
    background:linear-gradient(90deg,var(--border),#2a3346,var(--border));overflow:hidden;}
  .link::after{content:"";position:absolute;top:0;left:-40%;width:40%;height:100%;
    background:linear-gradient(90deg,transparent,var(--accent),transparent);opacity:0;}
  .pipeline.flow .link::after{animation:flow 1.1s ease-in-out;}
  @keyframes flow{0%{left:-40%;opacity:0}15%{opacity:1}85%{opacity:1}100%{left:100%;opacity:0}}

  /* Activity + stats */
  .meta{display:flex;gap:14px;margin:14px 0;flex-wrap:wrap}
  .card{background:var(--surface);border:1px solid var(--border);border-radius:14px;padding:14px 16px;box-shadow:var(--shadow);}
  .activity{flex:1;min-width:240px;display:flex;align-items:center;gap:14px}
  .eq{display:flex;align-items:flex-end;gap:3px;height:34px}
  .eq i{width:4px;height:8px;border-radius:2px;background:#3a445a;transition:background .2s}
  .activity.on .eq i{background:linear-gradient(180deg,var(--accent),var(--accent2));animation:eq 900ms ease-in-out infinite}
  .activity.on .eq i:nth-child(2){animation-delay:.1s}.activity.on .eq i:nth-child(3){animation-delay:.2s}
  .activity.on .eq i:nth-child(4){animation-delay:.3s}.activity.on .eq i:nth-child(5){animation-delay:.15s}
  .activity.on .eq i:nth-child(6){animation-delay:.25s}.activity.on .eq i:nth-child(7){animation-delay:.05s}
  @keyframes eq{0%,100%{height:8px}50%{height:30px}}
  .activity .lbl{font-size:13px;color:var(--text-dim)}
  .activity .lbl b{display:block;font-size:11px;color:var(--muted);font-weight:500;margin-top:2px}
  .stats{display:flex;gap:10px}
  .stat{background:var(--surface);border:1px solid var(--border);border-radius:14px;padding:12px 18px;text-align:center;min-width:96px;box-shadow:var(--shadow)}
  .stat .n{font-size:22px;font-weight:750;letter-spacing:.5px}
  .stat .l{font-size:11px;color:var(--muted);margin-top:2px;text-transform:uppercase;letter-spacing:.6px}

  /* Transcript */
  .panel{background:var(--surface);border:1px solid var(--border);border-radius:16px;box-shadow:var(--shadow);overflow:hidden}
  .phead{display:flex;align-items:center;gap:10px;padding:14px 18px;border-bottom:1px solid var(--border)}
  .phead h2{margin:0;font-size:14px;font-weight:650}
  .chip{margin-left:auto;font-size:11.5px;padding:4px 10px;border-radius:999px;background:#222b3c;color:var(--muted)}
  .chip.live{background:rgba(52,211,153,.14);color:var(--accent)}
  .clearbtn{font-size:12px;padding:5px 12px;border-radius:8px;border:1px solid var(--border);
    background:var(--surface2);color:var(--text-dim);cursor:pointer;transition:.2s}
  .clearbtn:hover{border-color:#3a445a;color:#fff}
  .body{padding:12px 14px 18px;max-height:46vh;overflow:auto}
  /* Per-call separator: makes it explicit that the bubbles below belong to ONE call */
  .callsep{display:flex;align-items:center;gap:10px;margin:18px 2px 10px;color:var(--muted);
    font-size:11px;text-transform:uppercase;letter-spacing:.7px;font-family:ui-monospace,Menlo,monospace}
  .callsep::before,.callsep::after{content:"";flex:1;height:1px;background:var(--border)}
  .sep-link{text-decoration:none;color:#a78bfa;background:rgba(167,139,250,.10);
    border:1px solid rgba(167,139,250,.30);padding:2px 8px;border-radius:6px;text-transform:none;letter-spacing:0;font-size:10.5px}
  .sep-link:hover{background:rgba(167,139,250,.20);color:#c4b5fd}
  /* Chat layout: caller left, agent/IVR right — instantly readable as a 2-party call */
  .line{display:flex;margin:6px 0}
  .line.caller{justify-content:flex-start}
  .line.agent{justify-content:flex-end}
  .bubble{max-width:74%;padding:9px 13px;border-radius:14px;line-height:1.5;border:1px solid}
  .line.caller .bubble{background:rgba(56,139,253,.10);border-color:rgba(56,139,253,.38);border-bottom-left-radius:4px}
  .line.agent  .bubble{background:rgba(63,185,80,.10);border-color:rgba(63,185,80,.38);border-bottom-right-radius:4px}
  .bubble .who{font-size:10.5px;font-weight:700;margin-bottom:3px;letter-spacing:.3px}
  .line.caller .who{color:#79b8ff}
  .line.agent  .who{color:#7ee787}
  .txt{white-space:pre-wrap}
  .final .bubble .txt{color:#f1f4fa}
  .bubble.partial{border-style:dashed;opacity:.8}
  .bubble.partial .txt{color:var(--text-dim);font-style:italic}
  .bubble.partial .txt::after{content:"▍";color:var(--accent);margin-left:2px;animation:blink 1s steps(2) infinite}
  @keyframes blink{50%{opacity:0}}
  .sectlabel{font-size:11px;color:var(--muted);text-transform:uppercase;letter-spacing:.7px;margin:8px 4px 2px}
  .empty{color:var(--muted);font-size:13px;text-align:center;padding:26px 10px}
  .diag{margin-bottom:14px}
  .diag-body{max-height:30vh;resize:vertical;min-height:120px}
  .diag-body.expanded{max-height:78vh}
  .ev{display:flex;gap:10px;align-items:baseline;padding:6px 12px;margin:3px 0;border-radius:8px;
    font-size:12.5px;background:#11182640;border-left:3px solid #3a445a}
  .ev .k{flex:0 0 auto;font-size:9.5px;text-transform:uppercase;letter-spacing:.5px;font-weight:700;
    padding:2px 7px;border-radius:6px;background:#232c3e;color:#9aa3b6}
  .ev .m{color:var(--text-dim)}
  .ev .c{margin-left:auto;font-size:10px;font-family:ui-monospace,monospace;color:#6b7488}
  .ev.opened{border-left-color:#60a5fa} .ev.opened .k{background:rgba(96,165,250,.16);color:#9cc5ff}
  .ev.resumed{border-left-color:#34d399} .ev.resumed .k{background:rgba(52,211,153,.16);color:#6ee7a0}
  .ev.audio{border-left-color:#3a445a} .ev.audio.voice{border-left-color:#34d399}
  .ev.paused,.ev.suppressed{border-left-color:#f59e0b}
  .ev.paused .k,.ev.suppressed .k{background:rgba(245,158,11,.16);color:#fbbf24}
  .ev.closed{border-left-color:#5b647a} .ev.error{border-left-color:#ef4444}
  .ev.error .k{background:rgba(239,68,68,.16);color:#fca5a5}
  .foot{margin-top:16px;color:var(--muted);font-size:11.5px;text-align:center}
  @media(max-width:720px){.link{flex-basis:22px}.stage .sb{display:none}.stats{flex:1}}
</style>
</head>
<body>
<div class="wrap">
  <div class="topbar">
    <div class="logo">◉</div>
    <div class="brand">
      <h1>Live Call Transcription</h1>
      <p>Genesys AudioHook → Adapter → ElevenLabs Scribe → Cognigy</p>
    </div>
    <div class="status down" id="status"><span class="dot"></span><span id="statusText">connecting…</span></div>
  </div>

  <div class="pipeline" id="pipeline">
    <div class="stage" data-i="0">
      <div class="ic"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M6.6 10.8a13 13 0 006.6 6.6l2.2-2.2a1 1 0 011-.24 11 11 0 003.4.55 1 1 0 011 1V20a1 1 0 01-1 1A17 17 0 013 4a1 1 0 011-1h3.3a1 1 0 011 1 11 11 0 00.55 3.4 1 1 0 01-.24 1z"/></svg></div>
      <div class="nm">Caller</div><div class="sb">Genesys AudioHook<br>µ-law 8 kHz</div>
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
    <div class="activity card" id="activity">
      <div class="eq"><i></i><i></i><i></i><i></i><i></i><i></i><i></i></div>
      <div class="lbl">Audio stream<b id="audioState">idle</b></div>
    </div>
    <div class="stats">
      <div class="stat"><div class="n" id="cConv">0</div><div class="l">Calls</div></div>
      <div class="stat"><div class="n" id="cFinal">0</div><div class="l">Segments</div></div>
      <div class="stat"><div class="n" id="cWord">0</div><div class="l">Words</div></div>
    </div>
  </div>

  <div class="panel diag">
    <div class="phead"><h2>Diagnostics — call activity</h2><span class="chip" id="diagChip">waiting</span><button class="clearbtn" id="diagExpand">⤢ Expand</button></div>
    <div class="pbody diag-body" id="diagBody">
      <div class="empty" id="diagEmpty">No call activity yet — connect Genesys (or run the stub). You'll see opened / paused / resumed / audio-level / closed here.</div>
    </div>
  </div>

  <div class="panel">
    <div class="phead"><h2>Transcript</h2><span class="chip" id="liveChip">idle</span>
      <a class="sum-link" id="curWidget" target="_blank" rel="noopener" style="display:none;margin-top:0">Open in Genesys widget &#8599;</a>
      <button class="clearbtn" id="clearBtn">Clear</button></div>
    <div class="body" id="body">
      <div class="empty" id="empty">Please call <b>63109422</b> to test transcription — or speak in the Mic UI.</div>
      <div id="finals"></div>
      <div id="partials"></div>
    </div>
  </div>

  <div class="foot">Live over WebSocket · partials update in place · finals lock in</div>
</div>

<aside class="rail" id="rail">
  <div class="rail-head">
    <div class="ai">✨</div>
    <div><h2>Call summaries</h2><p id="railSub">AI-generated · Azure AI Foundry</p></div>
    <span class="cnt" id="sumCount">0</span>
  </div>
  <div class="rail-body" id="railBody">
    <div class="rail-empty" id="railEmpty">No summaries yet.<br>A summary is generated on <b>agent transfer</b> and when a <b>call ends</b>.</div>
  </div>
</aside>

<script>
const pipeline=document.getElementById('pipeline'), statusEl=document.getElementById('status'),
      statusText=document.getElementById('statusText'), finalsEl=document.getElementById('finals'),
      partialsEl=document.getElementById('partials'), emptyEl=document.getElementById('empty'),
      bodyEl=document.getElementById('body'), activity=document.getElementById('activity'),
      audioState=document.getElementById('audioState'), liveChip=document.getElementById('liveChip'),
      diagBody=document.getElementById('diagBody'), diagEmpty=document.getElementById('diagEmpty'),
      diagChip=document.getElementById('diagChip'),
      railBody=document.getElementById('railBody'), railEmpty=document.getElementById('railEmpty'),
      sumCount=document.getElementById('sumCount'), railSub=document.getElementById('railSub');
let nSummary=0;

function addEvent(ev){
  if(diagEmpty)diagEmpty.style.display='none';
  let cls='ev '+(ev.kind||'info'); if(ev.kind==='audio'&&ev.voice)cls+=' voice';
  const d=document.createElement('div'); d.className=cls;
  d.innerHTML='<span class="k">'+esc(ev.kind||'info')+'</span><span class="m">'+esc(ev.message||'')+'</span>'+
    (ev.conversation_id?'<span class="c">'+esc(shortId(ev.conversation_id))+'</span>':'');
  diagBody.appendChild(d);
  while(diagBody.children.length>160) diagBody.removeChild(diagBody.firstChild);
  diagBody.scrollTop=diagBody.scrollHeight;
  diagChip.textContent='● live'; diagChip.className='chip live';
  // As soon as a real call connects, surface its widget link (no need to wait
  // for a transcript or summary).
  if(ev.kind==='opened') setCurrentCall(ev.conversation_id);
}
const partialEls={}; const convs=new Set(); let nFinal=0, nWord=0;
let flowTimer=null, audioTimer=null;

function esc(s){return String(s==null?'':s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}
function shortId(id){id=String(id||'');return id.length>8?id.slice(0,8):id;}
// Adapter host = this host with -mock- swapped for -adapter-; build the per-call widget URL.
function widgetUrl(conv){
  return location.protocol+'//'+location.host.replace('-mock-','-adapter-')+
    '/widget?conversationId='+encodeURIComponent(conv||'');
}
var curWidget=document.getElementById('curWidget');
function setCurrentCall(conv){
  if(!conv||conv.indexOf('00000000-0000')===0) return;   // skip connection probe
  curWidget.href=widgetUrl(conv);
  curWidget.textContent='Open widget · '+shortId(conv)+' ↗';
  curWidget.style.display='inline-flex';
}
function down(){bodyEl.scrollTop=bodyEl.scrollHeight;}
function hideEmpty(){if(emptyEl)emptyEl.style.display='none';}

function flow(){ pipeline.classList.remove('flow'); void pipeline.offsetWidth; pipeline.classList.add('flow');
  const st=pipeline.querySelectorAll('.stage');
  st.forEach((s,i)=>setTimeout(()=>{s.classList.add('on');setTimeout(()=>s.classList.remove('on'),520);}, i*260));
  clearTimeout(flowTimer); flowTimer=setTimeout(()=>pipeline.classList.remove('flow'),1200);
}
function audioOn(){ activity.classList.add('on'); audioState.textContent='streaming';
  clearTimeout(audioTimer); audioTimer=setTimeout(()=>{activity.classList.remove('on');audioState.textContent='idle';},1600); }
function setLive(on){ liveChip.textContent=on?'● transcribing':'idle'; liveChip.classList.toggle('live',!!on); }

function bumpStats(ev,isFinal){
  if(ev.conversation_id){convs.add(ev.conversation_id);document.getElementById('cConv').textContent=convs.size;}
  if(isFinal){ nFinal++; document.getElementById('cFinal').textContent=nFinal;
    nWord += (ev.text||'').trim().split(/\\s+/).filter(Boolean).length;
    document.getElementById('cWord').textContent=nWord; }
}
let curCall=null;
function side(ev){ return ev.speaker==='Agent/IVR' ? 'agent' : 'caller'; }
function who(ev){ return ev.speaker ? '<div class="who">'+esc(ev.speaker)+'</div>' : ''; }
function pkey(ev){ return ev.conversation_id+':'+(ev.speaker||''); }
function callSep(ev){
  // New call → insert a divider (with the widget link) so it's explicit which
  // bubbles belong together and you can jump to the agent widget per call.
  if(ev.conversation_id && ev.conversation_id!==curCall){
    curCall=ev.conversation_id;
    setCurrentCall(ev.conversation_id);
    const s=document.createElement('div'); s.className='callsep';
    s.innerHTML='<span>Call '+esc(shortId(ev.conversation_id))+'</span>'+
      '<a class="sep-link" href="'+widgetUrl(ev.conversation_id)+'" target="_blank" rel="noopener">widget &#8599;</a>';
    finalsEl.appendChild(s);
  }
}
function addFinal(ev){ hideEmpty(); callSep(ev);
  const d=document.createElement('div'); d.className='line final '+side(ev);
  d.innerHTML='<div class="bubble">'+who(ev)+'<span class="txt">'+esc(ev.text)+'</span></div>';
  finalsEl.appendChild(d);
  const k=pkey(ev); const p=partialEls[k]; if(p){p.remove();delete partialEls[k];}
  down();
}
function setPartial(ev){ hideEmpty();
  const k=pkey(ev); let d=partialEls[k];
  if(!d){d=document.createElement('div');d.className='line '+side(ev);partialsEl.appendChild(d);partialEls[k]=d;}
  d.innerHTML='<div class="bubble partial">'+who(ev)+'<span class="txt">'+esc(ev.text)+'</span></div>';
  down();
}
function sentClass(s){ s=(s||'').toLowerCase();
  return s.startsWith('pos')?'sent-pos':s.startsWith('neg')?'sent-neg':'sent-neu'; }
function addSummary(sm){
  if(railEmpty) railEmpty.style.display='none';
  if(sm.model && railSub) railSub.textContent='AI-generated · '+sm.model+' (Azure Foundry)';
  const transfer=/transfer/i.test(sm.reason||'');
  const badge=transfer?'<span class="sum-badge transfer">Transfer</span>'
                      :'<span class="sum-badge ended">Call ended</span>';
  const sent=sm.sentiment?'<span class="sent '+sentClass(sm.sentiment)+'">'+esc(sm.sentiment)+'</span>':'';
  const d=new Date();
  const ts=('0'+d.getHours()).slice(-2)+':'+('0'+d.getMinutes()).slice(-2)+':'+('0'+d.getSeconds()).slice(-2);
  const kp=(sm.key_points&&sm.key_points.length)
    ? '<ul class="sum-kp">'+sm.key_points.map(p=>'<li>'+esc(p)+'</li>').join('')+'</ul>' : '';
  const intent=sm.customer_intent?'<div class="sum-meta"><span class="ml">Intent</span>'+esc(sm.customer_intent)+'</div>':'';
  const next=sm.next_steps?'<div class="sum-meta"><span class="ml">Next</span>'+esc(sm.next_steps)+'</div>':'';
  const disp=sm.disposition?'<span class="disp">'+esc(sm.disposition)+'</span>':'';
  // Link to the Genesys agent widget for THIS call. The adapter host is this
  // host with -mock- swapped for -adapter-, so the link works without logs.
  let link='';
  if(sm.conversation_id){
    link='<a class="sum-link" href="'+widgetUrl(sm.conversation_id)+'" target="_blank" rel="noopener">Open in Genesys widget &#8599;</a>';
  }
  const card=document.createElement('div'); card.className='sum-card';
  card.innerHTML=
    '<div class="sum-top">'+badge+sent+'<span class="sum-cid">'+esc(shortId(sm.conversation_id||''))+'</span></div>'+
    (sm.headline?'<div class="sum-headline">'+esc(sm.headline)+'</div>':'')+
    '<div class="sum-text">'+esc(sm.summary||'')+'</div>'+
    intent+kp+next+
    '<div class="sum-foot">'+disp+'<span class="sum-time">'+ts+'</span></div>'+
    link;
  railBody.insertBefore(card, railBody.firstChild);   // newest on top
  nSummary++; sumCount.textContent=nSummary;
}
function clearAll(){
  finalsEl.innerHTML='';partialsEl.innerHTML='';for(const k in partialEls)delete partialEls[k];
  curCall=null; convs.clear(); nFinal=0; nWord=0;
  document.getElementById('cConv').textContent='0';
  document.getElementById('cFinal').textContent='0';
  document.getElementById('cWord').textContent='0';
  if(emptyEl)emptyEl.style.display='';
  diagBody.innerHTML=''; diagBody.appendChild(diagEmpty); diagEmpty.style.display='';
  diagChip.textContent='waiting'; diagChip.className='chip';
  railBody.innerHTML=''; railBody.appendChild(railEmpty); railEmpty.style.display='';
  nSummary=0; sumCount.textContent='0';
  if(curWidget) curWidget.style.display='none';
}
function handle(ev){
  if(ev.type==='clear'){ clearAll(); return; }
  if(ev.type==='event'){ addEvent(ev); return; }
  if(ev.type==='summary'){ addSummary(ev); return; }
  if(ev.type==='snapshot'){
    finalsEl.innerHTML='';partialsEl.innerHTML='';for(const k in partialEls)delete partialEls[k];
    (ev.finals||[]).forEach(f=>{bumpStats(f,true);addFinal(f);});
    (ev.partials||[]).forEach(setPartial);
    (ev.events||[]).forEach(addEvent);
    (ev.summaries||[]).forEach(addSummary);
    return;
  }
  const isFinal = ev.is_final || ev.type==='final';
  flow(); audioOn(); setLive(true);
  setTimeout(()=>setLive(false),1800);
  bumpStats(ev,isFinal);
  if(isFinal) addFinal(ev); else if(ev.text!==undefined) setPartial(ev);
}

function connect(){
  const proto=location.protocol==='https:'?'wss':'ws';
  const ws=new WebSocket(proto+'://'+location.host+'/ws');
  ws.onopen=()=>{statusEl.className='status live';statusText.textContent='● live';};
  ws.onmessage=m=>{try{handle(JSON.parse(m.data));}catch(e){}};
  ws.onclose=()=>{statusEl.className='status down';statusText.textContent='○ reconnecting…';setTimeout(connect,2000);};
  ws.onerror=()=>ws.close();
}
connect();
document.getElementById('clearBtn').onclick=function(){
  this.textContent='Clearing…';
  fetch('/clear',{method:'POST'}).catch(function(){}).finally(()=>{document.getElementById('clearBtn').textContent='Clear';});
};
document.getElementById('diagExpand').onclick=function(){
  diagBody.classList.toggle('expanded');
  this.textContent = diagBody.classList.contains('expanded') ? '⤡ Collapse' : '⤢ Expand';
};
</script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
async def index() -> str:
    return _PAGE


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", "9000"))
    uvicorn.run("app:app", host="0.0.0.0", port=port)
