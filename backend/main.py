"""CRUCI FastAPI server: Auth, Live Voice WebSocket, Remote Mac, College Suite, and Phone Calls."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import sys
import secrets
import secrets
import time
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Cookie, Depends, FastAPI, Header, HTTPException, Query, Request, Response, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from backend.config import (
    AVAILABLE_VOICES,
    BASE_DIR,
    DATA_DIR,
    SETTINGS_JSON_PATH,
    AssistantPreferences,
    get_effective_runtime_config,
    load_env_settings,
    load_preferences,
    save_preferences,
)
from backend.database import (
    add_college_item,
    delete_college_item,
    get_recent_activity,
    init_db,
    is_firestore_active,
    list_call_logs,
    list_chat_messages,
    list_college_items,
    list_reminders,
    list_tasks,
    load_cloud_preferences,
    save_cloud_preferences,
    sync_sqlite_from_firestore,
    clear_chat_messages,
)
from backend.services import pc_bridge
from backend.services.autonomous_agent import launch_background_task
from backend.services.gemini_live import handle_live_websocket, run_text_chat_turn
from backend.services.phone_caller import (
    broadcast_ui_event,
    build_twilio_stream_twiml,
    get_pending_internet_call,
    handle_events_websocket,
    handle_twilio_media_websocket,
    mark_internet_call_status,
    place_owner_call,
)
from backend.services.scheduler import (
    init_scheduler,
    schedule_reminder_call,
    shutdown_scheduler,
)
from backend.tools import pc_tools

FRONTEND_DIR = BASE_DIR / "frontend"
SECRET_FILE = DATA_DIR / ".session_secret"


def _get_signing_secret() -> str:
    env = load_env_settings()
    if env.cruci_session_secret.strip():
        return env.cruci_session_secret.strip()
    if SECRET_FILE.exists():
        val = SECRET_FILE.read_text(encoding="utf-8").strip()
        if val:
            return val
    on_stateless_cloud = (
        sys.platform not in ("darwin","win32")
        or os.environ.get("CRUCI_FORCE_CLOUD_ONLY", "").strip() == "1"
        or bool(os.environ.get("K_SERVICE") or os.environ.get("RENDER") or os.environ.get("FLY_APP_NAME"))
    )
    if on_stateless_cloud:
        seed = f"cruci-cloud-secret-v1:{env.cruci_access_pin}:{env.firebase_project_id}:{env.gemini_api_key}"
        return hashlib.sha256(seed.encode("utf-8")).hexdigest()
    val = secrets.token_hex(32)
    SECRET_FILE.write_text(val, encoding="utf-8")
    return val


def make_session_token(pin: str) -> str:
    key = _get_signing_secret().encode("utf-8")
    return hmac.new(key, f"cruci-pin:{pin}".encode("utf-8"), hashlib.sha256).hexdigest()


def verify_session_token(token: str | None) -> bool:
    if not token:
        return False
    expected = make_session_token(load_env_settings().cruci_access_pin)
    return hmac.compare_digest(token, expected)


def make_bridge_token(pin: str) -> str:
    """Deterministic bridge token derived from access PIN so Mac/laptop agents stay auth-compatible across cloud restarts."""
    return hashlib.sha256(f"cruci-pc-bridge-v1:{pin.strip()}".encode("utf-8")).hexdigest()


def verify_bridge_token(token: str | None) -> bool:
    if not token:
        return False
    clean = token.strip()
    expected_pin = load_env_settings().cruci_access_pin.strip()
    if hmac.compare_digest(clean, make_bridge_token(expected_pin)):
        return True
    if hmac.compare_digest(clean, expected_pin):
        return True
    return verify_session_token(clean)


def _extract_auth_token(
    cruci_session: str | None = None,
    authorization: str | None = None,
    token: str | None = None,
) -> str | None:
    if cruci_session:
        return cruci_session
    if authorization and authorization.lower().startswith("bearer "):
        bearer = authorization[7:].strip()
        if bearer:
            return bearer
    if token:
        return token.strip()
    return None


def require_auth(
    cruci_session: str | None = Cookie(default=None),
    authorization: str | None = Header(default=None),
    token: str | None = Query(default=None),
) -> None:
    if not verify_session_token(_extract_auth_token(cruci_session, authorization, token)):
        raise HTTPException(status_code=401, detail="Unauthorized")


_failed_logins = deque(maxlen=12)
_CLOUD_PREF_EXCLUDE = {
    "nvidia_api_key_override",
    "gemini_api_key_override",
    "twilio_auth_token_override",
    "sinch_app_secret_override",
}


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    if not SETTINGS_JSON_PATH.exists():
        cloud_prefs = load_cloud_preferences()
        if cloud_prefs:
            merged = AssistantPreferences().model_dump()
            for k, v in cloud_prefs.items():
                if k in merged and k not in _CLOUD_PREF_EXCLUDE:
                    merged[k] = v
            save_preferences(AssistantPreferences(**merged))
    init_scheduler()
    from backend.services.assistant_hub import monitor
    monitor_job = asyncio.create_task(monitor())
    bg_sync = asyncio.create_task(asyncio.to_thread(sync_sqlite_from_firestore))
    try:
        yield
    finally:
        monitor_job.cancel()
        bg_sync.cancel()
        shutdown_scheduler()


app = FastAPI(title="CRUCI — CRUCI Remote AI Assistant", lifespan=lifespan)
if os.getenv("CRUCI_LOCAL_ONLY") == "1":
    from starlette.middleware.trustedhost import TrustedHostMiddleware
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost","127.0.0.1"])
    class LocalOrigin:
        def __init__(self, app):
            self.app = app
        async def __call__(self, scope, receive, send):
            origin = dict(scope.get("headers", [])).get(b"origin")
            if origin and origin not in (b"http://localhost:8765", b"http://127.0.0.1:8765"):
                if scope["type"] == "websocket":
                    return await send({"type":"websocket.close","code":1008})
                from starlette.responses import Response
                return await Response(status_code=403)(scope, receive, send)
            await self.app(scope, receive, send)
    app.add_middleware(LocalOrigin)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:8765","http://127.0.0.1:8765"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR / "static")), name="static")


# --- Schemas ---
class LoginBody(BaseModel):
    pin: str


class ChatBody(BaseModel):
    message: str
    device_label: str = ""
    origin_client_id: str = ""


class MouseBody(BaseModel):
    action: str
    x: int | None = None
    y: int | None = None
    button: str = "left"
    scroll_amount: int = 0
    device_id: str = ""


class KeyboardBody(BaseModel):
    action: str
    text: str = ""
    keys: list[str] | None = None
    device_id: str = ""


class OpenBody(BaseModel):
    target: str
    device_id: str = ""


class SelectDeviceBody(BaseModel):
    device_id: str


class CallNowBody(BaseModel):
    reason: str = "Manual owner call"
    spoken_brief: str = "Hello, this is CRUCI calling from your Mac."
    to_number: str = ""
    caller_client_id: str = ""


class ReminderBody(BaseModel):
    title: str
    message_to_speak: str
    delay_minutes: float = 0
    remind_at_iso: str = ""
    phone_number: str = ""


class BgTaskBody(BaseModel):
    title: str
    prompt: str
    call_on_complete: bool = False


class CollegeBody(BaseModel):
    title: str
    course: str = ""
    due_date: str = ""
    notes: str = ""


# --- Public Frontend & Auth ---
@app.get("/", response_class=HTMLResponse)
async def serve_index() -> FileResponse:
    return FileResponse(str(FRONTEND_DIR / "index.html"))


@app.get("/call-worker.js")
async def call_worker():
    return FileResponse(FRONTEND_DIR / "call-worker.js", media_type="application/javascript", headers={"Cache-Control":"no-cache"})


@app.post("/api/phone/voip", dependencies=[Depends(require_auth)])
def register_apple_call(payload: dict[str, Any]):
    from backend.services.apple_calls import register
    return register(payload)


@app.delete("/api/phone/voip", dependencies=[Depends(require_auth)])
def unregister_apple_call(payload: dict[str, Any]):
    from backend.services.apple_calls import unregister
    return unregister(payload)


@app.get("/api/phone/push-key", dependencies=[Depends(require_auth)])
def get_push_key():
    from backend.services.call_push import public_key
    return {"key":public_key()}


@app.post("/api/phone/push", dependencies=[Depends(require_auth)])
def register_push(payload: dict[str, Any]):
    from backend.services.call_push import subscribe
    return subscribe(payload)


@app.delete("/api/phone/push", dependencies=[Depends(require_auth)])
def remove_push(payload: dict[str, Any]):
    from backend.services.call_push import destination
    doc = destination()
    if (doc.get().to_dict() or {}).get("endpoint") == payload.get("endpoint"):
        doc.delete()
    return {"ok":True}


@app.get("/manifest.json")
async def serve_manifest() -> FileResponse:
    return FileResponse(str(FRONTEND_DIR / "manifest.json"))


@app.get("/favicon.ico")
async def serve_favicon() -> FileResponse:
    return FileResponse(str(FRONTEND_DIR / "static" / "favicon.ico"), media_type="image/x-icon")


@app.get("/api/health")
async def health() -> JSONResponse:
    cfg = get_effective_runtime_config()
    bridge_snap = pc_bridge.get_status_snapshot()
    return JSONResponse(
        content={
            "ok": True,
            "gemini_configured": bool(cfg["gemini_api_key"]),
            "call_provider": cfg["call_provider"],
            "ntfy_configured": bool(cfg.get("ntfy_topic")),
            "owner_phone_configured": bool(cfg["owner_phone_number"]),
            "public_tunnel_configured": bool(cfg["public_base_url"]),
            "firestore_configured": is_firestore_active(),
            **bridge_snap,
        },
        headers={"Access-Control-Allow-Origin": "*"},
    )


@app.get("/api/auth/status")
async def auth_status(
    cruci_session: str | None = Cookie(default=None),
    authorization: str | None = Header(default=None),
    token: str | None = Query(default=None),
) -> dict[str, bool]:
    return {"authenticated": verify_session_token(_extract_auth_token(cruci_session, authorization, token))}


def check_owner_pin(pin: str):
    now = time.monotonic()
    if len(_failed_logins) == 12 and now - _failed_logins[0] < 60:
        raise HTTPException(status_code=429, detail="Please wait a minute before retrying.")
    expected_pin = load_env_settings().cruci_access_pin
    if not hmac.compare_digest(pin.strip().encode(), expected_pin.strip().encode()):
        _failed_logins.append(now)
        raise HTTPException(status_code=401, detail="Invalid PIN")
    return expected_pin


@app.post("/api/auth/login")
async def auth_login(body: LoginBody, response: Response, request: Request) -> dict[str, Any]:
    expected_pin = check_owner_pin(body.pin)
    token = make_session_token(expected_pin)
    is_https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    response.set_cookie(
        key="cruci_session",
        value=token,
        httponly=True,
        samesite="lax",
        secure=is_https,
        max_age=60 * 60 * 24 * 14,
    )
    return {"authenticated": True, "token": token}


@app.post("/api/auth/logout")
async def auth_logout(response: Response) -> dict[str, bool]:
    response.delete_cookie("cruci_session")
    return {"authenticated": False}


# --- Settings & Customization ---
@app.get("/api/settings", dependencies=[Depends(require_auth)])
async def get_settings() -> dict[str, Any]:
    prefs = load_preferences()
    cfg = get_effective_runtime_config()
    return {"prefs": prefs.model_dump(exclude=_CLOUD_PREF_EXCLUDE), "voices": AVAILABLE_VOICES,
            "configured": {name: bool(cfg.get(name)) for name in ("gemini_api_key", "nvidia_api_key")}}


@app.put("/api/settings", dependencies=[Depends(require_auth)])
async def update_settings(payload: dict[str, Any]) -> dict[str, Any]:
    current = load_preferences().model_dump()
    for k, v in payload.items():
        if k == "nvidia_base_url_override" or (k in _CLOUD_PREF_EXCLUDE and not str(v or "").strip()):
            continue
        if k in current:
            current[k] = v
    updated = save_preferences(AssistantPreferences(**current))
    save_cloud_preferences({k: v for k, v in updated.model_dump().items() if k not in _CLOUD_PREF_EXCLUDE})
    return {"ok": True, "prefs": updated.model_dump(exclude=_CLOUD_PREF_EXCLUDE)}


# --- Chat & Live Voice ---
@app.post("/api/chat", dependencies=[Depends(require_auth)])
async def chat_turn(body: ChatBody) -> dict[str, Any]:
    return await run_text_chat_turn(
        body.message,
        device_label=body.device_label,
        origin_client_id=body.origin_client_id,
    )


@app.get("/api/history", dependencies=[Depends(require_auth)])
async def api_history(limit: int = 100) -> dict[str, Any]:
    def _load() -> dict[str, Any]:
        return {
            "messages": list_chat_messages(limit=limit, local_first=True),
            "activity": get_recent_activity(limit=50, local_first=True),
            "tasks": list_tasks(limit=25, local_first=True),
        }

    return await asyncio.to_thread(_load)


@app.delete("/api/history", dependencies=[Depends(require_auth)])
async def api_clear_history() -> dict[str, Any]:
    deleted = clear_chat_messages()
    return {"ok": True, "deleted": deleted}


@app.websocket("/ws/live")
async def ws_live(
    websocket: WebSocket,
    call_id: str = "",
    device: str = "",
    client_id: str = "",
    token: str = "",
) -> None:
    auth_tok = _extract_auth_token(
        cruci_session=websocket.cookies.get("cruci_session"),
        authorization=websocket.headers.get("authorization"),
        token=token or websocket.query_params.get("token"),
    )
    if not verify_session_token(auth_tok):
        await websocket.close(code=4401, reason="Unauthorized")
        return
    await handle_live_websocket(
        websocket,
        call_id=call_id,
        device_label=device,
        client_id=client_id,
    )


@app.websocket("/ws/events")
async def ws_events(websocket: WebSocket, client_id: str = "", token: str = "") -> None:
    auth_tok = _extract_auth_token(
        cruci_session=websocket.cookies.get("cruci_session"),
        authorization=websocket.headers.get("authorization"),
        token=token or websocket.query_params.get("token"),
    )
    if not verify_session_token(auth_tok):
        await websocket.close(code=4401, reason="Unauthorized")
        return
    await handle_events_websocket(websocket, client_id=client_id)


# --- Remote Mac & Multi-Device Bridge Endpoints ---
@app.get("/api/pc/devices", dependencies=[Depends(require_auth)])
async def api_pc_devices() -> dict[str, Any]:
    return pc_bridge.get_status_snapshot()


@app.post("/api/pc/devices/select", dependencies=[Depends(require_auth)])
async def api_pc_select_device(body: SelectDeviceBody) -> dict[str, Any]:
    return await pc_bridge.select_active_device(body.device_id.strip())


@app.websocket("/ws/pc-bridge")
async def ws_pc_bridge(
    websocket: WebSocket,
    device_id: str = "",
    device_name: str = "",
    platform: str = "macOS",
    res: str = "",
    token: str = "",
) -> None:
    auth_tok = _extract_auth_token(
        cruci_session=websocket.cookies.get("cruci_session"),
        authorization=websocket.headers.get("authorization"),
        token=token or websocket.query_params.get("token"),
    )
    if not verify_bridge_token(auth_tok):
        await websocket.close(code=4401, reason="Unauthorized bridge token")
        return
    await pc_bridge.handle_bridge_websocket(
        websocket,
        device_id=device_id,
        device_name=device_name,
        platform=platform,
        screen_resolution=res,
    )


async def _run_pc_endpoint(
    tool_name: str,
    args: dict[str, Any],
    local_fn,
    device_id: str = "",
) -> dict[str, Any]:
    if pc_bridge.has_remote_active_device(device_id):
        return await pc_bridge.call_remote_tool(tool_name, args, device_id=device_id)
    if not pc_bridge.local_desktop_available():
        return pc_tools._desktop_unavailable(tool_name)
    return await asyncio.to_thread(local_fn)


@app.get("/api/pc/status", dependencies=[Depends(require_auth)])
async def api_pc_status(device_id: str = "") -> dict[str, Any]:
    snap = pc_bridge.get_status_snapshot()
    if pc_bridge.has_remote_active_device(device_id):
        res = await pc_bridge.call_remote_tool("get_system_status", {}, device_id=device_id, timeout_s=12.0)
        return {**snap, **res, "pc_online": True}
    if not pc_bridge.local_desktop_available():
        return {
            **snap,
            "ok": False,
            "pc_online": False,
            "cpu_percent": None,
            "ram_percent": None,
            "disk_c_free_gb": None,
            "battery_percent": None,
        }
    local_stat = await asyncio.to_thread(pc_tools.get_system_status)
    return {**snap, **local_stat, "pc_online": True}


@app.get("/api/pc/screenshot", dependencies=[Depends(require_auth)])
async def api_pc_screenshot(device_id: str = "") -> dict[str, Any]:
    return await _run_pc_endpoint(
        "capture_screenshot",
        {"max_width": 1280, "quality": 72, "include_ocr": False, "save_file": False},
        lambda: pc_tools.capture_screenshot(1280, 72, False, False),
        device_id=device_id,
    )


@app.get("/api/screenshots/{filename}", dependencies=[Depends(require_auth)])
async def api_get_screenshot(filename: str) -> FileResponse:
    safe_name = Path(filename).name
    target = pc_tools.SCREENSHOT_DIR / safe_name
    if not target.exists():
        raise HTTPException(status_code=404, detail="Screenshot not found")
    return FileResponse(str(target))


@app.post("/api/pc/mouse", dependencies=[Depends(require_auth)])
async def api_pc_mouse(body: MouseBody) -> dict[str, Any]:
    args = {
        "action": body.action,
        "x": body.x,
        "y": body.y,
        "button": body.button,
        "scroll_amount": body.scroll_amount,
        "verify_screen": False,
    }
    return await _run_pc_endpoint(
        "mouse_action",
        args,
        lambda: pc_tools.mouse_action(**args),
        device_id=body.device_id,
    )


@app.post("/api/pc/keyboard", dependencies=[Depends(require_auth)])
async def api_pc_keyboard(body: KeyboardBody) -> dict[str, Any]:
    args = {"action": body.action, "text": body.text, "keys": body.keys}
    return await _run_pc_endpoint(
        "keyboard_action",
        args,
        lambda: pc_tools.keyboard_action(**args),
        device_id=body.device_id,
    )


@app.post("/api/pc/open", dependencies=[Depends(require_auth)])
async def api_pc_open(body: OpenBody) -> dict[str, Any]:
    return await _run_pc_endpoint(
        "open_app_or_file",
        {"target": body.target, "verify_screen": False},
        lambda: pc_tools.open_app_or_file(body.target, verify_screen=False),
        device_id=body.device_id,
    )


# --- Ops: Background Tasks, College Items, Reminders & Files ---
@app.get("/api/ops", dependencies=[Depends(require_auth)])
async def api_ops() -> dict[str, Any]:
    def _load() -> dict[str, Any]:
        return {
            "tasks": list_tasks(limit=25, local_first=True),
            "college_items": list_college_items(local_first=True),
            "reminders": list_reminders(local_first=True),
            "call_logs": list_call_logs(limit=25, local_first=True),
            "activity": get_recent_activity(limit=30, local_first=True),
            "messages": list_chat_messages(limit=80, local_first=True),
        }

    return await asyncio.to_thread(_load)


@app.post("/api/tasks", dependencies=[Depends(require_auth)])
async def api_create_task(body: BgTaskBody) -> dict[str, Any]:
    return await launch_background_task(
        title=body.title,
        prompt=body.prompt,
        call_on_complete=body.call_on_complete,
    )


@app.post("/api/college", dependencies=[Depends(require_auth)])
async def api_add_college(body: CollegeBody) -> dict[str, Any]:
    item = add_college_item(
        title=body.title,
        course=body.course,
        due_date=body.due_date,
        notes=body.notes,
    )
    return {"ok": True, "item": item}


@app.delete("/api/college/{item_id}", dependencies=[Depends(require_auth)])
async def api_delete_college(item_id: str) -> dict[str, bool]:
    return {"ok": delete_college_item(item_id)}


@app.post("/api/reminders", dependencies=[Depends(require_auth)])
async def api_create_reminder(body: ReminderBody) -> dict[str, Any]:
    from backend.tools.call_tools import schedule_owner_call_reminder

    return await schedule_owner_call_reminder(
        title=body.title,
        message_to_speak=body.message_to_speak,
        delay_minutes=body.delay_minutes,
        remind_at_iso=body.remind_at_iso,
        phone_number=body.phone_number,
    )


@app.get("/api/files", dependencies=[Depends(require_auth)])
async def api_list_workspace_files() -> dict[str, Any]:
    ws = get_effective_runtime_config()["college_workspace"]
    files = []
    if ws.exists():
        for p in sorted(ws.rglob("*"), key=lambda x: x.stat().st_mtime, reverse=True):
            if p.is_file():
                files.append(
                    {
                        "name": p.name,
                        "rel_path": str(p.relative_to(ws)).replace("\\", "/"),
                        "size_bytes": p.stat().st_size,
                    }
                )
            if len(files) >= 60:
                break
    return {"workspace": str(ws), "files": files}


@app.get("/api/files/download", dependencies=[Depends(require_auth)])
async def api_download_workspace_file(rel: str) -> FileResponse:
    from backend.tools.workspace import resolve
    try:
        target = resolve(rel)
    except (ValueError, OSError):
        raise HTTPException(status_code=403, detail="Access denied outside workspace")
    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(str(target), filename=target.name)


# --- Owner Phone Call API & Twilio Webhooks ---
@app.post("/api/phone/call-now", dependencies=[Depends(require_auth)])
async def api_call_now(body: CallNowBody) -> dict[str, Any]:
    return await place_owner_call(
        reason=body.reason,
        spoken_brief=body.spoken_brief,
        to_number=body.to_number,
        exclude_client_id=body.caller_client_id,
    )


@app.get("/api/phone/internet/{ctx_id}", dependencies=[Depends(require_auth)])
async def api_get_internet_call(ctx_id: str) -> dict[str, Any]:
    call = get_pending_internet_call(ctx_id)
    if not call:
        raise HTTPException(status_code=404, detail="Call context not found")
    return call


@app.post("/api/phone/internet/{ctx_id}/decline", dependencies=[Depends(require_auth)])
async def api_decline_internet_call(ctx_id: str) -> dict[str, Any]:
    updated = mark_internet_call_status(ctx_id, "declined")
    await broadcast_ui_event({"type": "call_status", "call_id": ctx_id, "status": "declined"})
    return {"ok": True, "call": updated}


@app.api_route("/api/phone/twiml/{ctx_id}", methods=["GET", "POST"])
async def api_twilio_twiml(ctx_id: str, request: Request) -> PlainTextResponse:
    cfg = get_effective_runtime_config()
    base = cfg["public_base_url"] or f"https://{request.headers.get('host', 'localhost:8765')}"
    xml = build_twilio_stream_twiml(base, ctx_id)
    return PlainTextResponse(content=xml, media_type="application/xml")


@app.websocket("/ws/twilio-media/{ctx_id}")
async def ws_twilio_media(websocket: WebSocket, ctx_id: str) -> None:
    await handle_twilio_media_websocket(websocket, ctx_id)

from backend.services import assistant_api
assistant_api.install(app, require_auth, check_owner_pin)
