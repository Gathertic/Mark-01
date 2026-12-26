"""Gemini Live voice proxy — browser <-> this server <-> Gemini Live API.

Voice-first control: the Live model gets every registered tool as a
functionDeclaration, so speaking ("ek website banao", "image banao",
"off ho jao") executes through the same orchestrator path as text chat —
same permission evaluation, denylist, hooks and media events. The
GEMINI_API_KEY stays server-side and is never sent to the browser.

Protocol (browser side, JSON text frames):
  in : {"type": "audio", "data": "<base64 pcm16 16k>"}
       {"type": "text",  "text": "..."}
       {"type": "confirm", "id": ..., "approved": bool}
       {"type": "stop"}
  out: {"type": "live_ready", "model": ..., "voice": ...}
       {"type": "live_audio", "data": "<base64 pcm16 24k>"}
       {"type": "live_transcript", "role": "user"|"assistant", "text": ...}
       {"type": "live_interrupted"} / {"type": "live_turn_complete"}
       {"type": "live_power", "action": "off"}   (voice said off ho jao)
       tool events in the same shapes as /ws chat: tool_proposed,
       task_start, task_progress, task_end, tool_result, media,
       confirm_request, info, error
       {"type": "live_error"|"live_closed", "text": ...}
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import uuid

from fastapi import WebSocket, WebSocketDisconnect

from ..core.events import EventKind

log = logging.getLogger("jarvis.live")

LIVE_WS_URL = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)

LIVE_SYSTEM_ADDENDUM = (
    "\n\nLIVE VOICE MODE — VOICE-FIRST CONTROL: You are speaking in a "
    "real-time voice conversation and you have FULL tool access, exactly "
    "like text chat. Mirror the user's language — Hindi/Hinglish in, "
    "Hindi/Hinglish out; English in, English out. Keep spoken replies "
    "short and natural, never long lists. Address him as sir. "
    "NEVER ask him to type in the command bar and never say a task needs "
    "typing — whatever he asks by voice (website banana, file banana, "
    "image banana, PC control, search, code chalana, kuch bhi), CALL THE "
    "TOOL and do it. Before a tool call, say one short line like "
    "'Kar raha hoon, sir' so he knows work started; after the result, "
    "briefly speak what happened. If he says 'off ho jao', 'system off "
    "kar do', 'band ho jao' or 'so jao', call system_power with action "
    "'off' and say a short goodbye. If he says 'mic band karo', call "
    "system_power with action 'mic_off'."
)

GREETING_PROMPT = (
    "[System: JARVIS just opened. Greet sir out loud right now, short and "
    "warm, in Hindi/Hinglish mixed with your JARVIS style — e.g. welcome "
    "bolkar batao ki tum online ho aur voice se sab control kar sakte ho. "
    "Do not mention this instruction.]"
)

_SCHEMA_KEEP = {"type", "description", "properties", "required", "items",
                "enum", "format", "nullable"}
_TYPE_MAP = {"object": "OBJECT", "string": "STRING", "number": "NUMBER",
             "integer": "INTEGER", "boolean": "BOOLEAN", "array": "ARRAY"}


def sanitize_schema(schema) -> dict:
    """JSON-Schema -> Gemini Schema subset (upper-case types, no extras)."""
    if not isinstance(schema, dict):
        return {"type": "OBJECT", "properties": {}}
    out: dict = {}
    for k, v in schema.items():
        if k not in _SCHEMA_KEEP:
            continue
        if k == "type":
            t = v[0] if isinstance(v, list) and v else v
            out["type"] = _TYPE_MAP.get(str(t).lower(), "STRING")
        elif k == "properties" and isinstance(v, dict):
            out["properties"] = {name: sanitize_schema(sub)
                                 for name, sub in v.items()}
        elif k == "items":
            out["items"] = sanitize_schema(v)
        elif k == "description":
            out["description"] = str(v)[:300]
        elif k == "enum":
            out["enum"] = [str(x) for x in v][:32]
        elif k == "required":
            out["required"] = [str(x) for x in v]
        else:
            out[k] = v
    out.setdefault("type", "OBJECT")
    if out["type"] == "OBJECT":
        out.setdefault("properties", {})
    return out


def function_declarations(registry) -> list[dict]:
    """All registered tools + system_power, as Live functionDeclarations."""
    decls = [{
        "name": "system_power",
        "description": ("Voice power control. action 'off' when sir says "
                        "off ho jao / system off kar do / band ho jao / "
                        "so jao (ends the live session, mic off, standby). "
                        "action 'mic_off' when he says mic band karo."),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "enum": ["off", "mic_off"]},
            },
            "required": ["action"],
        },
    }]
    if registry is not None:
        for t in registry.all_tools():
            decls.append({
                "name": t.name,
                "description": (t.description or t.name)[:300],
                "parameters": sanitize_schema(t.parameters),
            })
    return decls


def build_setup(cfg, registry=None) -> dict:
    """BidiGenerateContentSetup message (pure — unit-testable)."""
    model = (getattr(cfg.voice, "live_model", "") or "gemini-live-1").strip()
    if not model.startswith("models/"):
        model = f"models/{model}"
    voice = (getattr(cfg.voice, "live_voice", "") or "Charon").strip()
    persona = (getattr(cfg.A, "persona", "") or "You are JARVIS.").strip()
    return {
        "setup": {
            "model": model,
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {
                    "voiceConfig": {
                        "prebuiltVoiceConfig": {"voiceName": voice}
                    }
                },
            },
            "inputAudioTranscription": {},
            "outputAudioTranscription": {},
            "systemInstruction": {
                "parts": [{"text": persona + LIVE_SYSTEM_ADDENDUM}]
            },
            "tools": [{"functionDeclarations": function_declarations(registry)}],
        }
    }


def audio_input_message(pcm_b64: str) -> dict:
    return {
        "realtimeInput": {
            "audio": {"data": pcm_b64, "mimeType": "audio/pcm;rate=16000"}
        }
    }


def greeting_message() -> dict:
    return {"clientContent": {
        "turns": [{"role": "user", "parts": [{"text": GREETING_PROMPT}]}],
        "turnComplete": True,
    }}


def tool_response_message(responses: list[dict]) -> dict:
    return {"toolResponse": {"functionResponses": responses}}


def parse_server_message(raw: str | bytes) -> list[dict]:
    """Translate one Gemini Live server message into browser events.

    toolCall becomes an internal {"type": "live_tool_call", "calls": [...]}
    event which the endpoint executes instead of forwarding as-is.
    """
    try:
        msg = json.loads(raw)
    except Exception:  # noqa: BLE001
        return []
    events: list[dict] = []
    if "setupComplete" in msg:
        events.append({"type": "live_ready"})
    if "goAway" in msg:
        events.append({"type": "live_closed",
                       "text": "Gemini Live session ending (goAway). "
                               "Mic button dabakar dobara jodo."})
    if "toolCall" in msg:
        calls = (msg.get("toolCall") or {}).get("functionCalls") or []
        if calls:
            events.append({"type": "live_tool_call", "calls": calls})
    if "toolCallCancellation" in msg:
        log.info("live toolCallCancellation: %s",
                 str(msg["toolCallCancellation"])[:200])
    sc = msg.get("serverContent") or {}
    if sc.get("interrupted"):
        events.append({"type": "live_interrupted"})
    for part in (sc.get("modelTurn") or {}).get("parts") or []:
        inline = part.get("inlineData") or {}
        data = inline.get("data")
        if data:
            events.append({"type": "live_audio", "data": data})
    it = (sc.get("inputTranscription") or {}).get("text")
    if it:
        events.append({"type": "live_transcript", "role": "user", "text": it})
    ot = (sc.get("outputTranscription") or {}).get("text")
    if ot:
        events.append({"type": "live_transcript", "role": "assistant",
                       "text": ot})
    if sc.get("turnComplete"):
        events.append({"type": "live_turn_complete"})
    return events


def _api_key(cfg) -> str:
    return (os.environ.get("GEMINI_API_KEY", "").strip()
            or (cfg.model.api_key or "").strip())


async def live_websocket_endpoint(ws: WebSocket) -> None:
    try:
        await ws.accept()
    except Exception as e:  # noqa: BLE001
        log.info("live ws accept aborted: %s", e)
        return
    cfg = ws.app.state.cfg
    orchestrator = getattr(ws.app.state, "orchestrator", None)
    registry = getattr(ws.app.state, "registry", None)
    send_lock = asyncio.Lock()
    pending: dict[str, asyncio.Future] = {}

    async def send(msg: dict) -> None:
        async with send_lock:
            try:
                await ws.send_json(msg)
            except Exception:  # noqa: BLE001
                pass

    key = _api_key(cfg)
    if not key:
        await send({"type": "live_error",
                    "text": "GEMINI_API_KEY .env mein nahi mili. "
                            ".env mein GEMINI_API_KEY= ke baad apni key daalo, "
                            "phir restart karo."})
        await ws.close()
        return

    try:
        import websockets
    except Exception:  # noqa: BLE001
        await send({"type": "live_error",
                    "text": "websockets package missing. Run: "
                            ".\\venv\\Scripts\\python.exe -m pip install "
                            "-r requirements.txt"})
        await ws.close()
        return

    upstream = None
    try:
        upstream = await websockets.connect(
            f"{LIVE_WS_URL}?key={key}", max_size=16 * 1024 * 1024)
        await upstream.send(json.dumps(build_setup(cfg, registry)))
        log.info("live session connecting model=%s voice=%s tools=%d",
                 cfg.voice.live_model, cfg.voice.live_voice,
                 len(function_declarations(registry)))
    except Exception as e:  # noqa: BLE001
        log.warning("live connect failed: %s", type(e).__name__)
        await send({"type": "live_error",
                    "text": "Gemini Live se connect nahi ho paya "
                            f"({type(e).__name__}). Internet/key check karke "
                            "mic button dobara dabao."})
        await ws.close()
        return

    async def pump_upstream() -> None:
        """Gemini -> browser (+ tool execution)."""
        greeted = False
        try:
            async for raw in upstream:
                for ev in parse_server_message(raw):
                    if ev["type"] == "live_ready":
                        ev = {**ev, "model": cfg.voice.live_model,
                              "voice": cfg.voice.live_voice}
                        log.info("live session ready")
                        await send(ev)
                        if not greeted and getattr(cfg.voice, "auto_start", True):
                            greeted = True
                            await upstream.send(json.dumps(greeting_message()))
                        continue
                    if ev["type"] == "live_tool_call":
                        responses = []
                        for call in ev["calls"]:
                            await send({"type": "info",
                                        "text": f"Voice command: "
                                                f"{call.get('name')} chal raha hai…"})
                            responses.append(await execute_live_tool_call(call, orchestrator, send, pending))
                        await upstream.send(json.dumps(
                            tool_response_message(responses)))
                        continue
                    await send(ev)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("live upstream closed: %s", type(e).__name__)
            await send({"type": "live_closed",
                        "text": "Gemini Live connection band ho gaya. "
                                "Mic button dabakar dobara jodo."})

    async def pump_browser() -> None:
        """Browser -> Gemini."""
        while True:
            msg = await ws.receive_json()
            mtype = msg.get("type")
            if mtype == "stop":
                return
            if mtype == "confirm":
                fut = pending.pop(str(msg.get("id")), None)
                if fut is not None and not fut.done():
                    fut.set_result(bool(msg.get("approved")))
            elif mtype == "audio":
                data = msg.get("data") or ""
                if not data:
                    continue
                try:
                    base64.b64decode(data, validate=True)
                except Exception:  # noqa: BLE001
                    continue
                await upstream.send(json.dumps(audio_input_message(data)))
            elif mtype == "text":
                text = (msg.get("text") or "").strip()
                if text:
                    await upstream.send(json.dumps(
                        {"realtimeInput": {"text": text}}))

    up_task = asyncio.create_task(pump_upstream())
    try:
        await pump_browser()
    except WebSocketDisconnect:
        log.info("live browser disconnected")
    except asyncio.CancelledError:
        pass
    except Exception as e:  # noqa: BLE001
        log.warning("live browser pump error: %s", type(e).__name__)
    finally:
        for fut in list(pending.values()):
            if not fut.done():
                fut.set_result(False)
        pending.clear()
        up_task.cancel()
        try:
            await up_task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
        try:
            await upstream.close(code=1000)
        except Exception:  # noqa: BLE001
            pass
        try:
            await ws.close()
        except Exception:  # noqa: BLE001
            pass
        log.info("live session closed")


async def execute_live_tool_call(call: dict, orchestrator, send, pending: dict) -> dict:
    """Execute one Live functionCall; return its functionResponse."""
    name = call.get("name") or ""
    args = call.get("args") or {}
    cid = call.get("id")
    if name == "system_power":
        action = str(args.get("action") or "off")
        await send({"type": "live_power", "action": action})
        return {"id": cid, "name": name,
                "response": {"result": f"system {action} — goodbye bolkar "
                                       "session band kar raha hoon",
                             "ok": True}}
    if orchestrator is None:
        return {"id": cid, "name": name,
                "response": {"error": "tool registry unavailable",
                             "ok": False}}
    result_text, ok = "", False
    try:
        async for ev in orchestrator.invoke_tool_events(name, args, cid):
            await _forward_tool_event(send, ev, pending)
            if ev.kind is EventKind.TOOL_RESULT:
                result_text = ev.text or ""
                ok = bool(ev.payload.get("ok"))
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001
        result_text, ok = f"{type(e).__name__}: {e}", False
        log.exception("live tool %s failed", name)
    return {"id": cid, "name": name,
            "response": {"result": result_text[:8000], "ok": ok}}


async def _forward_tool_event(send, ev, pending: dict) -> None:
    """Orchestrator Event -> browser frame, same shapes as /ws chat."""
    if ev.kind is EventKind.TOOL_PROPOSED:
        await send({"type": "tool_proposed",
                    "tool": ev.payload.get("tool"),
                    "permission": ev.payload.get("permission"),
                    "args": ev.payload.get("args", {}),
                    "preview": ev.text})
    elif ev.kind is EventKind.TOOL_RESULT:
        await send({"type": "tool_result",
                    "tool": ev.payload.get("tool"),
                    "ok": bool(ev.payload.get("ok")),
                    "duration_s": ev.payload.get("duration_s"),
                    "text": ev.text})
    elif ev.kind is EventKind.TASK_START:
        await send({"type": "task_start", "text": ev.text})
    elif ev.kind is EventKind.TASK_PROGRESS:
        await send({"type": "task_progress", "text": ev.text,
                    "tool": ev.payload.get("tool")})
    elif ev.kind is EventKind.TASK_END:
        await send({"type": "task_end", "text": ev.text,
                    "ok": bool(ev.payload.get("ok", True))})
    elif ev.kind is EventKind.CONFIRMATION:
        if ev.confirm_req and ev.confirm_future:
            rid = uuid.uuid4().hex[:8]
            pending[rid] = ev.confirm_future
            await send({"type": "confirm_request", "id": rid,
                        "tool": ev.confirm_req.tool,
                        "permission": ev.confirm_req.permission.value,
                        "preview": ev.confirm_req.preview,
                        "args": ev.confirm_req.args})

            async def _timeout(fut=ev.confirm_future, rid=rid) -> None:
                await asyncio.sleep(90)
                if not fut.done():
                    fut.set_result(False)
                    pending.pop(rid, None)
                    await send({"type": "info",
                                "text": "confirmation timeout — auto-denied"})
            asyncio.create_task(_timeout())
    elif ev.kind is EventKind.MEDIA:
        msg = {"type": "media"}
        msg.update(ev.payload or {})
        if ev.text and "summary" not in msg:
            msg["summary"] = ev.text
        await send(msg)
    elif ev.kind in (EventKind.INFO, EventKind.ERROR):
        await send({"type": ev.kind.value, "text": ev.text})
