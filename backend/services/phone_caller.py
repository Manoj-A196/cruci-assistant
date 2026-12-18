"""Real outbound phone call service (Twilio bidirectional Live bridge + Sinch callouts)."""

from __future__ import annotations

import asyncio
import audioop
import base64
import json
import time
import uuid
from typing import Any
from urllib.parse import urlparse
from xml.sax.saxutils import escape as xml_escape

import httpx
import numpy as np
from fastapi import WebSocket, WebSocketDisconnect
from google import genai
from google.genai import types
from twilio.rest import Client as TwilioClient

from backend.config import build_system_instruction, get_effective_runtime_config
from backend.database import log_activity, record_call_log
from backend.tools.registry import execute_tool, get_gemini_tools

# Short-lived call briefing store keyed by context ID so Twilio TwiML/MediaStream & Internet Calls know why CRUCI called
_CALL_CONTEXTS: dict[str, dict[str, str]] = {}
_PENDING_INTERNET_CALLS: dict[str, dict[str, Any]] = {}
_EVENT_SUBSCRIBERS: set[WebSocket] = set()
_SUBSCRIBER_CLIENT_IDS: dict[WebSocket, str] = {}


def register_call_context(reason: str, spoken_brief: str) -> str:
    ctx_id = uuid.uuid4().hex[:12]
    _CALL_CONTEXTS[ctx_id] = {
        "reason": reason,
        "spoken_brief": spoken_brief or reason,
    }
    return ctx_id


def get_call_context(ctx_id: str) -> dict[str, str]:
    return _CALL_CONTEXTS.get(
        ctx_id,
        {"reason": "Proactive owner check-in", "spoken_brief": "Hello, this is CRUCI calling with an update from your PC."},
    )


def get_pending_internet_call(ctx_id: str) -> dict[str, Any] | None:
    call = _PENDING_INTERNET_CALLS.get(ctx_id)
    if call and call["status"] == "ringing" and time.time() - call["created_ts"] > 120:
        call["status"] = "expired"
    return call


def mark_internet_call_status(ctx_id: str, status: str) -> dict[str, Any] | None:
    item = get_pending_internet_call(ctx_id)
    if item and item["status"] == "ringing":
        item["status"] = status
    return item


async def broadcast_ui_event(payload: dict[str, Any], exclude_client_id: str = "") -> None:
    """Broadcast real-time UI notifications (e.g. incoming_call) to connected /ws/events clients."""
    stale: list[WebSocket] = []
    for ws in list(_EVENT_SUBSCRIBERS):
        if exclude_client_id and _SUBSCRIBER_CLIENT_IDS.get(ws) == exclude_client_id:
            continue
        try:
            await ws.send_json(payload)
        except Exception:
            stale.append(ws)
    for ws in stale:
        _EVENT_SUBSCRIBERS.discard(ws)
        _SUBSCRIBER_CLIENT_IDS.pop(ws, None)


async def handle_events_websocket(websocket: WebSocket, client_id: str = "") -> None:
    """Persistent lightweight WebSocket for incoming call alerts, live PC screen frames, and status updates."""
    from backend.services import pc_bridge

    await websocket.accept()
    _EVENT_SUBSCRIBERS.add(websocket)
    if client_id:
        _SUBSCRIBER_CLIENT_IDS[websocket] = client_id
    watcher_id = client_id or f"ws-{id(websocket)}"

    try:
        # Deliver recent active ringing calls upon reconnect (expire stale >120s calls)
        now_ts = time.time()
        for cid, call in list(_PENDING_INTERNET_CALLS.items()):
            if call.get("status") != "ringing":
                continue
            if now_ts - float(call.get("created_ts") or now_ts) > 120:
                call["status"] = "expired"
                continue
            if client_id and call.get("caller_client_id") == client_id and (call.get("ntfy_sent") or len(_EVENT_SUBSCRIBERS) > 1):
                continue
            await websocket.send_json({"type": "incoming_call", **call})

        while True:
            raw = await websocket.receive_text()
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            kind = str(msg.get("type", "")).strip()
            if kind == "ping":
                await websocket.send_json({"type": "pong"})
            elif kind == "subscribe_screen":
                enabled = bool(msg.get("enabled", True))
                await pc_bridge.set_screen_watcher(watcher_id, enabled)
                if enabled:
                    snap = pc_bridge.get_status_snapshot()
                    await websocket.send_json({"type": "pc_status", **snap})
                    active_dev = pc_bridge.get_active_remote_device()
                    if active_dev and active_dev.latest_frame:
                        await websocket.send_json(
                            {
                                "type": "pc_frame",
                                "device_id": active_dev.device_id,
                                "device_name": active_dev.device_name,
                                "jpeg_b64": active_dev.latest_frame["base64_jpeg"],
                                "resolution": active_dev.latest_frame.get("resolution", ""),
                            }
                        )
            elif kind == "select_device":
                dev_id = str(msg.get("device_id", "")).strip()
                if dev_id:
                    await pc_bridge.select_active_device(dev_id)
    except WebSocketDisconnect:
        pass
    finally:
        _EVENT_SUBSCRIBERS.discard(websocket)
        _SUBSCRIBER_CLIENT_IDS.pop(websocket, None)
        await pc_bridge.set_screen_watcher(watcher_id, False)


def mulaw_8k_to_pcm16_8k(mulaw_bytes: bytes) -> bytes:
    """Decode Twilio 8kHz G.711 u-law bytes into 8kHz signed 16-bit PCM (for Gemini 4 Live telephony VAD)."""
    if not mulaw_bytes:
        return b""
    return audioop.ulaw2lin(mulaw_bytes, 2)


def mulaw_8k_to_pcm16_16k(mulaw_bytes: bytes) -> bytes:
    """Transcode Twilio 8kHz G.711 u-law bytes into 16kHz signed 16-bit PCM bytes."""
    if not mulaw_bytes:
        return b""
    pcm_8k = audioop.ulaw2lin(mulaw_bytes, 2)
    samples = np.frombuffer(pcm_8k, dtype=np.int16).astype(np.float32)
    if samples.size == 0:
        return b""
    # Linear 2x upsample (8kHz -> 16kHz)
    idx = np.arange(samples.size * 2, dtype=np.float32) * 0.5
    idx_clamped = np.clip(idx, 0, samples.size - 1)
    up = np.interp(idx_clamped, np.arange(samples.size), samples)
    return np.clip(up, -32768, 32767).astype(np.int16).tobytes()


def pcm16_24k_to_mulaw_8k(pcm24k_bytes: bytes) -> bytes:
    """Transcode Gemini Live 24kHz signed 16-bit PCM bytes into 8kHz G.711 u-law bytes."""
    if not pcm24k_bytes:
        return b""
    samples = np.frombuffer(pcm24k_bytes, dtype=np.int16)
    if samples.size < 3:
        return b""
    # Anti-alias 3-tap box average + 3:1 downsample (24kHz -> 8kHz)
    trimmed_len = (samples.size // 3) * 3
    down = samples[:trimmed_len].reshape(-1, 3).mean(axis=1).astype(np.int16)
    return audioop.lin2ulaw(down.tobytes(), 2)


async def place_owner_call(
    reason: str,
    spoken_brief: str = "",
    to_number: str = "",
    exclude_client_id: str = "",
) -> dict[str, Any]:
    """Place a call to the owner via free 2-way Internet Ring Call, Twilio, or Sinch."""
    cfg = get_effective_runtime_config()
    provider = cfg["call_provider"]
    ctx_id = register_call_context(reason, spoken_brief or reason)

    if provider == "internet":
        return await _place_internet_call(
            cfg,
            reason,
            spoken_brief or reason,
            ctx_id,
            exclude_client_id=exclude_client_id,
        )

    target_phone = (to_number or cfg["owner_phone_number"]).strip()
    if not target_phone:
        return {
            "ok": False,
            "error": "OWNER_PHONE_NUMBER is not configured. Switch Call Provider to 'Free 2-Way Internet Call' or add your phone number in Settings.",
        }

    if provider == "sinch":
        return await _place_sinch_call(cfg, target_phone, reason, spoken_brief or reason, ctx_id)
    return await _place_twilio_call(cfg, target_phone, reason, spoken_brief or reason, ctx_id)


async def _place_internet_call(
    cfg: dict[str, Any],
    reason: str,
    spoken_brief: str,
    ctx_id: str,
    exclude_client_id: str = "",
) -> dict[str, Any]:
    """Ring connected CRUCI web/mobile apps and send an optional ntfy push notification ($0 forever)."""
    assistant_name = cfg["prefs"].assistant_name or "CRUCI"
    ntfy_topic = cfg.get("ntfy_topic", "")
    ntfy_server = cfg.get("ntfy_server", "https://ntfy.sh")
    public_url = cfg.get("public_base_url") or "http://localhost:8765"

    ntfy_sent = False
    ntfy_error = ""
    if ntfy_topic:
        answer_url = f"{public_url}/?answer_call={ctx_id}" if public_url else ""
        headers: dict[str, str] = {
            "Title": f"{assistant_name} is calling you",
            "Priority": "urgent",
            "Tags": "telephone_receiver,loudspeaker",
        }
        if answer_url:
            headers["Click"] = answer_url
            headers["Actions"] = f"view, Answer 2-Way Call, {answer_url}, clear=true"
        body = f"{reason}\n\n{spoken_brief}"
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(
                    f"{ntfy_server}/{ntfy_topic}",
                    content=body.encode("utf-8"),
                    headers=headers,
                )
                resp.raise_for_status()
            ntfy_sent = True
        except Exception as exc:
            ntfy_error = str(exc)

    other_clients = any(
        _SUBSCRIBER_CLIENT_IDS.get(ws) != exclude_client_id
        for ws in list(_EVENT_SUBSCRIBERS)
    )
    skip_caller_tab = bool(exclude_client_id and (ntfy_sent or other_clients))

    call_payload = {
        "call_id": ctx_id,
        "assistant_name": assistant_name,
        "reason": reason,
        "spoken_brief": spoken_brief,
        "status": "ringing",
        "created_ts": time.time(),
        "caller_client_id": exclude_client_id,
        "ntfy_sent": ntfy_sent,
    }
    for old_id, old in list(_PENDING_INTERNET_CALLS.items()):
        if time.time() - old["created_ts"] > 180:
            _PENDING_INTERNET_CALLS.pop(old_id, None)
            _CALL_CONTEXTS.pop(old_id, None)
    _PENDING_INTERNET_CALLS[ctx_id] = call_payload

    await broadcast_ui_event(
        {"type": "incoming_call", **call_payload},
        exclude_client_id=exclude_client_id if skip_caller_tab else "",
    )

    push_sent = False
    voip_sent = False
    if cfg.get("cloud_mode"):
        from backend.services import apple_calls
        if call_payload["status"] == "ringing":
            voip_sent = await apple_calls.notify(ctx_id)
    if cfg.get("cloud_mode") and not voip_sent and call_payload["status"] == "ringing":
        from backend.services.call_push import notify
        push_sent = await asyncio.to_thread(notify, ctx_id)
    push_sent = push_sent or voip_sent
    target_label = "Phone alert" if push_sent or ntfy_sent else f"web_ring({len(_EVENT_SUBSCRIBERS)} connected)"
    record_call_log(
        provider="internet",
        to_number=target_label,
        reason=reason,
        call_sid=ctx_id,
        status="ringing",
    )
    log_activity(
        "phone",
        "call_owner_internet",
        {"call_id": ctx_id, "ntfy_sent": ntfy_sent, "connected_clients": len(_EVENT_SUBSCRIBERS)},
    )
    return {
        "ok": True,
        "provider": "internet",
        "mode": "2way_internet_ring",
        "call_id": ctx_id,
        "to": target_label,
        "answer_url": f"{public_url}/?answer_call={ctx_id}" if public_url else "",
        "ntfy_sent": ntfy_sent,
        "push_sent": push_sent,
        "voip_sent": voip_sent,
        "ntfy_error": ntfy_error,
        "connected_clients": len(_EVENT_SUBSCRIBERS),
        "note": ("Incoming call sent to the registered iPhone." if voip_sent else "Call alert sent. Tap the notification and answer in CRUCI." if push_sent or ntfy_sent
                 else "Ringing open CRUCI sessions." if _EVENT_SUBSCRIBERS else "No device available. Enable call alerts on your iPhone."),
    }


async def _place_twilio_call(
    cfg: dict[str, Any],
    target_phone: str,
    reason: str,
    spoken_brief: str,
    ctx_id: str,
) -> dict[str, Any]:
    sid = cfg["twilio_account_sid"]
    token = cfg["twilio_auth_token"]
    from_phone = cfg["twilio_phone_number"]
    if not (sid and token and from_phone):
        return {
            "ok": False,
            "error": (
                "Twilio credentials missing. Configure TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, "
                "and TWILIO_PHONE_NUMBER in Settings or .env."
            ),
        }

    public_url = cfg["public_base_url"]

    def _create_call():
        client = TwilioClient(sid, token)
        if public_url:
            # Full bidirectional Gemini Live phone conversation via Media Streams
            twiml_url = f"{public_url}/api/phone/twiml/{ctx_id}"
            return client.calls.create(to=target_phone, from_=from_phone, url=twiml_url), "bidirectional_live"
        # Instant fallback without public tunnel: one-way Twilio <Say> alert call
        safe_msg = xml_escape(spoken_brief)
        inline_twiml = f"<Response><Say>{safe_msg}</Say></Response>"
        return client.calls.create(to=target_phone, from_=from_phone, twiml=inline_twiml), "tts_alert_only"

    try:
        call, call_mode = await asyncio.to_thread(_create_call)
        record_call_log(
            provider="twilio",
            to_number=target_phone,
            reason=reason,
            call_sid=getattr(call, "sid", ""),
            status=getattr(call, "status", "queued"),
        )
        log_activity("phone", "call_owner", {"provider": "twilio", "mode": call_mode, "to": target_phone, "reason": reason})
        return {
            "ok": True,
            "provider": "twilio",
            "mode": call_mode,
            "call_sid": getattr(call, "sid", ""),
            "to": target_phone,
            "note": (
                "Connected bidirectional Gemini Live voice stream."
                if call_mode == "bidirectional_live"
                else "Placed alert call using inline TwiML (set PUBLIC_BASE_URL via tunnel for 2-way voice conversation)."
            ),
        }
    except Exception as exc:
        record_call_log("twilio", target_phone, reason, status=f"failed: {exc}")
        return {"ok": False, "provider": "twilio", "error": str(exc)}


async def _place_sinch_call(
    cfg: dict[str, Any],
    target_phone: str,
    reason: str,
    spoken_brief: str,
    ctx_id: str,
) -> dict[str, Any]:
    app_key = cfg["sinch_app_key"]
    app_secret = cfg["sinch_app_secret"]
    from_phone = cfg["sinch_phone_number"]
    if not (app_key and app_secret):
        return {
            "ok": False,
            "error": "Sinch credentials missing. Set SINCH_APP_KEY and SINCH_APP_SECRET in Settings or .env.",
        }

    payload: dict[str, Any] = {
        "method": "ttsCallout",
        "ttsCallout": {
            "cli": from_phone or target_phone,
            "destination": {"type": "number", "endpoint": target_phone},
            "locale": "ta-IN" if cfg["prefs"].language_mode == "tamil" else "en-US",
            "text": spoken_brief,
            "custom": ctx_id,
        },
    }
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                "https://calling.api.sinch.com/calling/v1/callouts",
                auth=(app_key, app_secret),
                json=payload,
            )
            resp.raise_for_status()
            data = resp.json()
        call_id = data.get("callId", "")
        record_call_log("sinch", target_phone, reason, call_sid=call_id, status="initiated")
        log_activity("phone", "call_owner", {"provider": "sinch", "to": target_phone, "reason": reason})
        return {"ok": True, "provider": "sinch", "call_id": call_id, "to": target_phone}
    except Exception as exc:
        record_call_log("sinch", target_phone, reason, status=f"failed: {exc}")
        return {"ok": False, "provider": "sinch", "error": str(exc)}


def build_twilio_stream_twiml(public_base_url: str, ctx_id: str) -> str:
    """Return TwiML instructing Twilio to open a bidirectional Media Stream WebSocket."""
    parsed = urlparse(public_base_url)
    host = parsed.netloc or parsed.path
    ws_url = f"wss://{host}/ws/twilio-media/{ctx_id}"
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<Response>"
        "<Connect>"
        f'<Stream url="{xml_escape(ws_url)}" />'
        "</Connect>"
        "</Response>"
    )


async def handle_twilio_media_websocket(websocket: WebSocket, ctx_id: str) -> None:
    """Bridge Twilio Media Stream (8kHz u-law) <-> Gemini Live API (16k/24k PCM) with PC tools."""
    await websocket.accept()
    cfg = get_effective_runtime_config()
    api_key = cfg["gemini_api_key"]
    if not api_key:
        await websocket.close(code=1011, reason="GEMINI_API_KEY not configured")
        return

    prefs = cfg["prefs"]
    ctx = get_call_context(ctx_id)
    sys_prompt = (
        build_system_instruction(prefs, mode="phone")
        + f"\n\nREASON YOU CALLED THE OWNER RIGHT NOW: {ctx['reason']}\n"
        + f"OPENING BRIEF TO DELIVER IMMEDIATELY WHEN THEY SAY HELLO: {ctx['spoken_brief']}\n"
    )

    from backend.services.gemini_live import _build_live_config, apply_voice_delivery

    sys_prompt = apply_voice_delivery(sys_prompt, prefs)
    client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})
    config = _build_live_config(prefs, sys_prompt, enable_proactive_video=False)

    stream_sid: str | None = None

    async with client.aio.live.connect(model=cfg["live_model"], config=config) as session:
        # Trigger CRUCI's opening spoken greeting immediately when call connects
        await session.send_client_content(
            turns=types.Content(
                role="user",
                parts=[
                    types.Part.from_text(
                        text=(
                            "The owner just picked up the phone call. Greet them warmly right now "
                            f"in the configured language and deliver this brief concisely: {ctx['spoken_brief']}"
                        )
                    )
                ],
            ),
            turn_complete=True,
        )

        async def twilio_to_gemini() -> None:
            nonlocal stream_sid
            try:
                while True:
                    raw = await websocket.receive_text()
                    data = json.loads(raw)
                    ev = data.get("event")
                    if ev == "start":
                        stream_sid = data.get("start", {}).get("streamSid")
                    elif ev == "media":
                        payload_b64 = data.get("media", {}).get("payload", "")
                        if payload_b64:
                            mulaw = base64.b64decode(payload_b64)
                            pcm8k = mulaw_8k_to_pcm16_8k(mulaw)
                            if pcm8k:
                                await session.send_realtime_input(
                                    audio=types.Blob(data=pcm8k, mime_type="audio/pcm;rate=8000")
                                )
                    elif ev == "stop":
                        break
            except WebSocketDisconnect:
                pass

        async def gemini_to_twilio() -> None:
            while True:
                async for message in session.receive():
                    if message.tool_call:
                        responses = []
                        for fc in message.tool_call.function_calls:
                            res = await execute_tool(fc.name, dict(fc.args or {}), channel="phone")
                            res.pop("_attach_jpeg_b64", None)
                            responses.append(
                                {
                                    "name": fc.name,
                                    "id": fc.id,
                                    "response": {"result": res},
                                }
                            )
                        if responses:
                            await session.send_tool_response(function_responses=responses)

                    sc = message.server_content
                    if not sc:
                        continue
                    if getattr(sc, "interrupted", False) and stream_sid:
                        await websocket.send_json({"event": "clear", "streamSid": stream_sid})
                    if sc.model_turn:
                        for part in sc.model_turn.parts or []:
                            if part.inline_data and part.inline_data.data and stream_sid:
                                mulaw_out = pcm16_24k_to_mulaw_8k(part.inline_data.data)
                                if mulaw_out:
                                    await websocket.send_json(
                                        {
                                            "event": "media",
                                            "streamSid": stream_sid,
                                            "media": {
                                                "payload": base64.b64encode(mulaw_out).decode("ascii")
                                            },
                                        }
                                    )

        t1 = asyncio.create_task(twilio_to_gemini())
        t2 = asyncio.create_task(gemini_to_twilio())
        done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
        for p in pending:
            p.cancel()
