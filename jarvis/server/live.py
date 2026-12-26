"""Gemini Live voice proxy — browser <-> this server <-> Gemini Live API.

The browser streams raw PCM16 mono 16 kHz mic audio (base64 JSON frames) to
``/ws/live``; this module forwards it to Google's BidiGenerateContent
WebSocket and streams back 24 kHz PCM audio + input/output transcripts.
The GEMINI_API_KEY stays server-side (read from .env) and is never sent to
the browser.

Protocol (browser side, JSON text frames):
  in : {"type": "audio", "data": "<base64 pcm16 16k>"}
       {"type": "text",  "text": "..."}
       {"type": "stop"}
  out: {"type": "live_ready", "model": ..., "voice": ...}
       {"type": "live_audio", "data": "<base64 pcm16 24k>"}
       {"type": "live_transcript", "role": "user"|"assistant", "text": ...}
       {"type": "live_interrupted"}
       {"type": "live_turn_complete"}
       {"type": "live_error", "text": ...}
       {"type": "live_closed", "text": ...}
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os

from fastapi import WebSocket, WebSocketDisconnect

log = logging.getLogger("jarvis.live")

LIVE_WS_URL = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)

LIVE_SYSTEM_ADDENDUM = (
    "\n\nLIVE VOICE MODE: You are speaking in a real-time voice conversation. "
    "Mirror the user's language exactly — if he speaks Hindi/Hinglish, reply "
    "in the same Hindi/Hinglish; if English, reply in English. Keep replies "
    "short and natural, like spoken conversation, never long lists. Address "
    "him as sir. PC/file/tool tasks cannot run inside this live voice mode "
    "yet — for those, briefly ask him to type the request in the command bar."
)


def build_setup(cfg) -> dict:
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
        }
    }


def audio_input_message(pcm_b64: str) -> dict:
    return {
        "realtimeInput": {
            "audio": {"data": pcm_b64, "mimeType": "audio/pcm;rate=16000"}
        }
    }


def parse_server_message(raw: str | bytes) -> list[dict]:
    """Translate one Gemini Live server message into browser events."""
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
                               "Press the mic button to reconnect."})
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
    if "toolCall" in msg:
        # No tools are declared in Live mode yet; surface it for debugging
        # instead of silently dropping it.
        log.info("live toolCall received (tools not declared): %s",
                 str(msg["toolCall"])[:200])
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
    send_lock = asyncio.Lock()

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
        await upstream.send(json.dumps(build_setup(cfg)))
        log.info("live session connecting model=%s voice=%s",
                 cfg.voice.live_model, cfg.voice.live_voice)
    except Exception as e:  # noqa: BLE001
        # Never log the URL (it contains the key).
        log.warning("live connect failed: %s", type(e).__name__)
        await send({"type": "live_error",
                    "text": "Gemini Live se connect nahi ho paya "
                            f"({type(e).__name__}). Internet/key check karke "
                            "mic button dobara dabao."})
        await ws.close()
        return

    ready = asyncio.Event()

    async def pump_upstream() -> None:
        """Gemini -> browser."""
        try:
            async for raw in upstream:
                for ev in parse_server_message(raw):
                    if ev["type"] == "live_ready":
                        ready.set()
                        ev = {**ev, "model": cfg.voice.live_model,
                              "voice": cfg.voice.live_voice}
                        log.info("live session ready")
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
            if mtype == "audio":
                data = msg.get("data") or ""
                if not data:
                    continue
                # Validate base64 cheaply; drop malformed frames.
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
