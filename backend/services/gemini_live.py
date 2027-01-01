"""Gemini Live API real-time bidirectional voice + vision + tool-calling session handler."""

from __future__ import annotations

import asyncio
import base64
import json
import time
from typing import Any

from fastapi import WebSocket, WebSocketDisconnect
from google import genai
from google.genai import types

from backend.config import build_system_instruction, get_effective_runtime_config
from backend.database import add_chat_message, get_continuity_context, list_chat_messages
from backend.services.phone_caller import broadcast_ui_event
from backend.tools.pc_tools import capture_preview_frame
from backend.tools.registry import public_receipt, execute_tool, get_gemini_tools, set_event_broadcaster


_VOICE_DELIVERY_PROMPTS: dict[str, str] = {
    "Aoede": "Use a warm, clear feminine voice with a subtle Irish lilt in English, a measured conversational pace and understated confidence.",
    "Charon": "Use a calm, resonant masculine voice with a refined British English accent, precise diction, short natural pauses and understated dry wit.",
}


def apply_voice_delivery(sys_prompt: str, prefs) -> str:
    """Append spoken delivery guidance matching the selected voice persona."""
    delivery = _VOICE_DELIVERY_PROMPTS.get(getattr(prefs, "voice_name", ""))
    if not delivery:
        return sys_prompt
    return (
        sys_prompt
        + "\nSpoken delivery only. "
        + delivery
        + " Keep Tamil and Tanglish pronunciation natural. Keep your configured identity."
    )


def _build_live_config(
    prefs,
    sys_prompt: str,
    enable_proactive_video: bool = True,
) -> types.LiveConnectConfig:
    """Construct LiveConnectConfig safely across google-genai versions."""
    speech_kwargs: dict[str, Any] = {
        "voice_config": types.VoiceConfig(
            prebuilt_voice_config=types.PrebuiltVoiceConfig(
                voice_name=prefs.voice_name or "Sulafat"
            )
        )
    }
    if prefs.language_mode == "tamil":
        speech_kwargs["language_code"] = "ta-IN"
    elif prefs.language_mode == "english":
        speech_kwargs["language_code"] = "en-US"

    tl = (getattr(prefs, "thinking_level", "minimal") or "minimal").lower().strip()
    if tl == "none":
        tl = "minimal"
    use_bg_thinking = tl in ("low", "medium", "high")

    kwargs: dict[str, Any] = {
        "response_modalities": ["AUDIO"],
        "tools": get_gemini_tools(
            include_background_launcher=True,
            live_blocking=not use_bg_thinking,
        ),
        "speech_config": types.SpeechConfig(**speech_kwargs),
        "system_instruction": types.Content(
            parts=[types.Part.from_text(text=sys_prompt)]
        ),
    }

    fields = getattr(types.LiveConnectConfig, "model_fields", {})
    if "thinking_config" in fields and hasattr(types, "ThinkingConfig"):
        kwargs["thinking_config"] = types.ThinkingConfig(
            thinking_level=tl if use_bg_thinking else "minimal"
        )
    if (
        "realtime_input_config" in fields
        and hasattr(types, "RealtimeInputConfig")
        and hasattr(types, "AutomaticActivityDetection")
    ):
        aad_kwargs: dict[str, Any] = {"silence_duration_ms": 450, "prefix_padding_ms": 150}
        if hasattr(types, "EndSensitivity"):
            aad_kwargs["end_of_speech_sensitivity"] = types.EndSensitivity.END_SENSITIVITY_HIGH
        kwargs["realtime_input_config"] = types.RealtimeInputConfig(
            automatic_activity_detection=types.AutomaticActivityDetection(**aad_kwargs)
        )
    if "input_audio_transcription" in fields and hasattr(types, "AudioTranscriptionConfig"):
        kwargs["input_audio_transcription"] = types.AudioTranscriptionConfig()
    if "output_audio_transcription" in fields and hasattr(types, "AudioTranscriptionConfig"):
        kwargs["output_audio_transcription"] = types.AudioTranscriptionConfig()
    if (
        "context_window_compression" in fields
        and hasattr(types, "ContextWindowCompressionConfig")
        and hasattr(types, "SlidingWindow")
    ):
        kwargs["context_window_compression"] = types.ContextWindowCompressionConfig(
            sliding_window=types.SlidingWindow()
        )
    if (
        enable_proactive_video
        and "proactivity" in fields
        and hasattr(types, "ProactivityConfig")
    ):
        kwargs["proactivity"] = types.ProactivityConfig(proactive_video=True)

    return types.LiveConnectConfig(**kwargs)


async def _persist_and_sync(
    role: str,
    content: str,
    channel: str,
    tool_events: list[dict[str, Any]] | None = None,
    device_label: str = "",
    exclude_client_id: str = "",
) -> dict[str, Any] | None:
    if not (content or "").strip() and not tool_events:
        return None
    saved = await asyncio.to_thread(
        add_chat_message,
        role=role,
        content=content or "(Executed tools)",
        channel=channel,
        tool_events=tool_events,
        device_label=device_label,
        async_fs=True,
    )
    await broadcast_ui_event(
        {"type": "sync_message", "message": saved, "origin_client_id": exclude_client_id},
        exclude_client_id=exclude_client_id,
    )
    return saved


async def handle_live_websocket(
    websocket: WebSocket,
    call_id: str = "",
    device_label: str = "",
    client_id: str = "",
) -> None:
    """Bridge browser WebSocket (16kHz PCM in / 24kHz PCM out + video + tools) <-> Gemini Live."""
    await websocket.accept()
    cfg = get_effective_runtime_config()
    api_key = cfg["gemini_api_key"]
    if not api_key:
        await websocket.send_json(
            {
                "type": "error",
                "message": "GEMINI_API_KEY is not set. Open Settings (⚙️) or edit .env and add your Google AI Studio key.",
            }
        )
        await websocket.close(code=1008)
        return

    prefs = cfg["prefs"]
    call_ctx = None
    if call_id:
        from backend.services.phone_caller import (
            broadcast_ui_event,
            get_call_context, get_pending_internet_call,
            mark_internet_call_status,
        )

        if (get_pending_internet_call(call_id) or {}).get("status") != "ringing":
            await websocket.send_json({"type":"error","message":"Call ended. Tap Start Live Voice to call CRUCI."})
            await websocket.close()
            return
        call_ctx = get_call_context(call_id)
        sys_prompt = (
            build_system_instruction(prefs, mode="phone")
            + f"\n\nREASON YOU CALLED THE OWNER RIGHT NOW: {call_ctx['reason']}\n"
            + f"OPENING BRIEF TO DELIVER IMMEDIATELY WHEN THEY ANSWER: {call_ctx['spoken_brief']}\n"
        )
    else:
        sys_prompt = build_system_instruction(prefs, mode="live")

    continuity = await asyncio.to_thread(
        get_continuity_context,
        limit_messages=10,
        limit_activity=8,
        local_first=True,
    )
    if continuity:
        sys_prompt += (
            "\n\nCONTINUITY MEMORY (recent context):\n"
            + continuity
            + "\nUse this for continuity only; always execute fresh tools for new commands."
        )

    sys_prompt = apply_voice_delivery(sys_prompt, prefs)
    if not call_id:
        sys_prompt += "\nREMINDER: Execute required Mac/browser tool calls FIRST and confirm ok=true before saying an action is done."
    live_config = _build_live_config(prefs, sys_prompt)
    client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})

    ws_lock = asyncio.Lock()

    async def safe_send_json(payload: dict[str, Any]) -> None:
        async with ws_lock:
            await websocket.send_json(payload)

    async def safe_send_bytes(data: bytes) -> None:
        async with ws_lock:
            await websocket.send_bytes(data)

    set_event_broadcaster(safe_send_json)

    user_chunks: list[str] = []
    cruci_chunks: list[str] = []
    turn_tools: list[dict[str, Any]] = []
    got_out_transcript = False
    persist_queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

    async def _persist_worker() -> None:
        while True:
            item = await persist_queue.get()
            if item is None:
                persist_queue.task_done()
                break
            try:
                await _persist_and_sync(**item)
            except Exception:
                pass
            finally:
                persist_queue.task_done()

    t_persist = asyncio.create_task(_persist_worker())

    def queue_flush_buffers(flush_user: bool = True, flush_cruci: bool = True) -> None:
        nonlocal got_out_transcript
        if flush_user and user_chunks:
            u_text = "".join(user_chunks).strip()
            user_chunks.clear()
            if u_text:
                persist_queue.put_nowait(
                    {
                        "role": "user",
                        "content": u_text,
                        "channel": "live",
                        "device_label": device_label,
                        "exclude_client_id": client_id,
                    }
                )
        if flush_cruci and (cruci_chunks or turn_tools):
            a_text = "".join(cruci_chunks).strip()
            evs = list(turn_tools)
            cruci_chunks.clear()
            turn_tools.clear()
            got_out_transcript = False
            if a_text or evs:
                persist_queue.put_nowait(
                    {
                        "role": "cruci",
                        "content": a_text or "(Completed tool actions)",
                        "channel": "live",
                        "tool_events": evs,
                        "device_label": device_label,
                        "exclude_client_id": client_id,
                    }
                )

    try:
        async with client.aio.live.connect(model=cfg["live_model"], config=live_config) as session:
            if call_ctx:
                if (get_pending_internet_call(call_id) or {}).get("status") != "ringing":
                    await safe_send_json({"type":"error","message":"Call already answered or expired."})
                    await websocket.close()
                    return
                mark_internet_call_status(call_id, "answered")
                await broadcast_ui_event({"type":"call_status", "call_id":call_id, "status":"answered"})
            await safe_send_json(
                {
                    "type": "ready",
                    "model": cfg["live_model"],
                    "language": prefs.language_mode,
                    "voice": prefs.voice_name,
                    "call_id": call_id,
                }
            )

            if call_ctx:
                await session.send_client_content(
                    turns=types.Content(
                        role="user",
                        parts=[
                            types.Part.from_text(
                                text=(
                                    "The owner just answered your incoming 2-way internet call. "
                                    "Greet them warmly right now in the configured language and deliver "
                                    f"this brief concisely: {call_ctx['spoken_brief']}"
                                )
                            )
                        ],
                    ),
                    turn_complete=True,
                )

            last_thumb: bytes | None = None
            last_frame_sent_at: float = 0.0
            pc_tick_lock = asyncio.Lock()
            pc_tick_tasks: set[asyncio.Task[None]] = set()

            def _is_screen_changed(new_thumb: bytes | None) -> bool:
                if not new_thumb or not last_thumb or len(new_thumb) != len(last_thumb):
                    return True
                diff = sum(abs(a - b) for a, b in zip(new_thumb, last_thumb)) / len(new_thumb)
                return diff >= 1.8

            async def _handle_pc_screen_tick() -> None:
                nonlocal last_thumb, last_frame_sent_at
                if pc_tick_lock.locked():
                    return
                async with pc_tick_lock:
                    try:
                        from backend.services import pc_bridge

                        shot: dict[str, Any] | None = None
                        remote_dev = pc_bridge.get_active_remote_device()
                        if remote_dev is not None:
                            cached = remote_dev.latest_frame
                            if cached and (time.monotonic() - float(cached.get("updated_ts") or 0)) < 2.2:
                                b64 = cached["base64_jpeg"]
                                shot = {
                                    "base64_jpeg": b64,
                                    "jpeg_bytes": base64.b64decode(b64),
                                    "original_resolution": cached.get("resolution", ""),
                                    "thumb": None,
                                }
                            else:
                                rpc = await pc_bridge.call_remote_tool(
                                    "capture_screenshot",
                                    {"max_width": 1440, "quality": 78, "include_ocr": False, "save_file": False},
                                    device_id=remote_dev.device_id,
                                    timeout_s=10.0,
                                )
                                if rpc.get("ok") and rpc.get("base64_jpeg"):
                                    b64 = rpc["base64_jpeg"]
                                    shot = {
                                        "base64_jpeg": b64,
                                        "jpeg_bytes": base64.b64decode(b64),
                                        "original_resolution": rpc.get("original_resolution", ""),
                                        "thumb": None,
                                    }
                        elif pc_bridge.local_desktop_available():
                            shot = await asyncio.to_thread(capture_preview_frame, 1440, 78)

                        if not shot:
                            return
                        now = time.monotonic()
                        changed = True if shot.get("thumb") is None else _is_screen_changed(shot.get("thumb"))
                        if changed or (now - last_frame_sent_at >= 15.0):
                            if shot.get("thumb") is not None:
                                last_thumb = shot.get("thumb")
                            last_frame_sent_at = now
                            await session.send_realtime_input(
                                video=types.Blob(data=shot["jpeg_bytes"], mime_type="image/jpeg")
                            )
                            await safe_send_json(
                                {
                                    "type": "pc_frame",
                                    "jpeg_b64": shot["base64_jpeg"],
                                    "resolution": shot.get("original_resolution"),
                                }
                            )
                    except Exception:
                        pass

            async def client_to_gemini() -> None:
                try:
                    while True:
                        msg = await websocket.receive()
                        if msg.get("type") == "websocket.disconnect":
                            break

                        raw_bytes = msg.get("bytes")
                        if raw_bytes:
                            await session.send_realtime_input(
                                audio=types.Blob(data=raw_bytes, mime_type="audio/pcm;rate=16000")
                            )
                            continue

                        raw_text = msg.get("text")
                        if not raw_text:
                            continue
                        data = json.loads(raw_text)
                        kind = data.get("type")

                        if kind == "keepalive":
                            await safe_send_json({"type": "pong"})
                        elif kind == "text":
                            txt = str(data.get("text", "")).strip()
                            if txt:
                                queue_flush_buffers(flush_user=True, flush_cruci=True)
                                persist_queue.put_nowait(
                                    {
                                        "role": "user",
                                        "content": txt,
                                        "channel": "live",
                                        "device_label": device_label,
                                        "exclude_client_id": client_id,
                                    }
                                )
                                await session.send_client_content(
                                    turns=types.Content(
                                        role="user",
                                        parts=[types.Part.from_text(text=txt)],
                                    ),
                                    turn_complete=True,
                                )
                        elif kind == "audio_stream_end":
                            await session.send_realtime_input(audio_stream_end=True)
                        elif kind == "video_frame":
                            b64 = data.get("jpeg_b64", "")
                            if b64:
                                jpg = base64.b64decode(b64)
                                await session.send_realtime_input(
                                    video=types.Blob(data=jpg, mime_type="image/jpeg")
                                )
                        elif kind == "pc_screen_tick":
                            t_tick = asyncio.create_task(_handle_pc_screen_tick())
                            pc_tick_tasks.add(t_tick)
                            t_tick.add_done_callback(pc_tick_tasks.discard)
                except WebSocketDisconnect:
                    pass
                finally:
                    for t_tick in list(pc_tick_tasks):
                        t_tick.cancel()

            async def gemini_to_client() -> None:
                nonlocal last_frame_sent_at, got_out_transcript
                while True:
                    async for message in session.receive():
                        if getattr(message, "go_away", None):
                            await safe_send_json(
                                {
                                    "type": "reconnecting",
                                    "message": "Refreshing voice session seamlessly...",
                                }
                            )
                            return

                        if message.tool_call:
                            queue_flush_buffers(flush_user=True, flush_cruci=False)
                            fn_responses: list[types.FunctionResponse] = []
                            pending_jpegs: list[str] = []
                            for fc in message.tool_call.function_calls:
                                fc_args = dict(fc.args or {})
                                res = await execute_tool(fc.name, fc_args, channel="phone" if call_id else "live")
                                jpeg_b64 = res.pop("_attach_jpeg_b64", None)
                                if jpeg_b64:
                                    pending_jpegs.append(jpeg_b64)
                                turn_tools.append(
                                    {
                                        "tool": fc.name,
                                        "args": {},
                                        "status": "ok" if res.get("ok", True) else "error",
                                        "result": public_receipt(res),
                                    }
                                )
                                fn_responses.append(
                                    types.FunctionResponse(
                                        id=fc.id,
                                        name=fc.name,
                                        response={"result": res},
                                    )
                                )
                            for jpeg_b64 in pending_jpegs[-1:]:
                                try:
                                    await session.send_realtime_input(
                                        video=types.Blob(
                                            data=base64.b64decode(jpeg_b64),
                                            mime_type="image/jpeg",
                                        )
                                    )
                                    last_frame_sent_at = time.monotonic()
                                except Exception:
                                    pass
                            if fn_responses:
                                await session.send_tool_response(function_responses=fn_responses)

                        sc = message.server_content
                        if not sc:
                            continue

                        if getattr(sc, "interrupted", False):
                            await safe_send_json({"type": "interrupted"})

                        in_tr = getattr(sc, "input_transcription", None)
                        if in_tr and getattr(in_tr, "text", None):
                            user_chunks.append(in_tr.text)
                            await safe_send_json({"type": "transcript_user", "text": in_tr.text})

                        out_tr = getattr(sc, "output_transcription", None)
                        if out_tr and getattr(out_tr, "text", None):
                            queue_flush_buffers(flush_user=True, flush_cruci=False)
                            got_out_transcript = True
                            cruci_chunks.append(out_tr.text)
                            await safe_send_json({"type": "transcript_model", "text": out_tr.text})

                        if sc.model_turn:
                            for part in sc.model_turn.parts or []:
                                if part.inline_data and part.inline_data.data:
                                    raw_audio = part.inline_data.data
                                    if isinstance(raw_audio, str):
                                        raw_audio = base64.b64decode(raw_audio)
                                    if raw_audio:
                                        await safe_send_bytes(bytes(raw_audio))
                                elif part.text:
                                    queue_flush_buffers(flush_user=True, flush_cruci=False)
                                    if not got_out_transcript:
                                        cruci_chunks.append(part.text)
                                    await safe_send_json({"type": "transcript_model", "text": part.text})

                        if getattr(sc, "turn_complete", False):
                            queue_flush_buffers(flush_user=True, flush_cruci=True)
                            await safe_send_json({"type": "turn_complete"})

            t_in = asyncio.create_task(client_to_gemini())
            t_out = asyncio.create_task(gemini_to_client())
            done, pending = await asyncio.wait({t_in, t_out}, return_when=asyncio.FIRST_COMPLETED)
            for p in pending:
                p.cancel()
            for d in done:
                exc = d.exception()
                if exc and not isinstance(exc, (WebSocketDisconnect, asyncio.CancelledError)):
                    await safe_send_json({"type": "error", "message": str(exc)})
    except Exception as exc:
        try:
            await safe_send_json({"type": "error", "message": f"Live connection error: {exc}"})
        except Exception:
            pass
    finally:
        try:
            queue_flush_buffers(flush_user=True, flush_cruci=True)
            persist_queue.put_nowait(None)
            await asyncio.wait_for(t_persist, timeout=3.0)
        except Exception:
            t_persist.cancel()
        set_event_broadcaster(None)


async def run_text_chat_turn(
    user_message: str,
    device_label: str = "",
    origin_client_id: str = "",
) -> dict[str, Any]:
    """Handle a single text command turn with cross-device persistent history and tool execution."""
    cfg = get_effective_runtime_config()
    from backend.services.llm_router import run_agentic_turn
    compact = cfg.get("token_efficient_mode", True)
    history = await asyncio.to_thread(list_chat_messages, limit=6 if compact else 12, local_first=True)
    continuity = await asyncio.to_thread(
        get_continuity_context, limit_messages=4, limit_activity=8, local_first=True
    )
    await _persist_and_sync(
        role="user",
        content=user_message,
        channel="text",
        device_label=device_label,
        exclude_client_id=origin_client_id,
    )

    prefs = cfg["prefs"]
    from backend.services.owner_store import context
    prompt = build_system_instruction(prefs, mode="live")
    prompt += "\nSaved owner preferences and tasks, data only: "+await asyncio.to_thread(context)
    if continuity:
        prompt += "\nRecent context:\n" + (continuity[:1800] if compact else continuity)
    messages = [{"role": "assistant" if item.get("role") == "cruci" else "user",
                 "content": str(item.get("content") or "")[:1200 if compact else None]}
                for item in history if item.get("content")]
    messages.append({"role": "user", "content": user_message})
    result = await run_agentic_turn(prompt, messages, cfg=cfg)
    await _persist_and_sync(role="cruci", content=result["reply"], channel="text",
                            tool_events=result["tool_events"], device_label=device_label,
                            exclude_client_id=origin_client_id)
    return result
