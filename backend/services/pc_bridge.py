"""Reverse WebSocket bridge connecting Cloud CRUCI to online Mac/Laptop agents."""

from __future__ import annotations

import asyncio
import os
import sys
import secrets
import socket
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fastapi import WebSocket, WebSocketDisconnect

from backend.tools import pc_tools

REMOTE_DESKTOP_ONLY_TOOLS = {
    "get_system_status",
    "capture_screenshot",
    "read_screen_text",
    "click_ui_element",
    "list_ui_elements",
    "mouse_action",
    "keyboard_action",
    "open_app_or_file",
    "manage_window",
    "clipboard_action",
    "run_powershell",
}

REMOTE_BRIDGE_TOOLS = REMOTE_DESKTOP_ONLY_TOOLS | {
    "workspace_safe",
    "list_directory",
    "read_text_file",
    "write_text_file",
    "search_files",
    "browser_automate",
}


@dataclass
class BridgeDevice:
    device_id: str
    device_name: str
    platform: str
    screen_resolution: str
    websocket: WebSocket
    connected_at: str
    last_seen: float = field(default_factory=time.monotonic)
    latest_frame: dict[str, Any] | None = None
    latest_status: dict[str, Any] | None = None
    pending_rpcs: dict[str, asyncio.Future[dict[str, Any]]] = field(default_factory=dict)
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    streaming: bool = False


_DEVICES: dict[str, BridgeDevice] = {}
_ACTIVE_DEVICE_ID: str = ""
_SCREEN_WATCHERS: set[str] = set()
_LOCAL_STREAM_TASK: asyncio.Task | None = None


def local_desktop_available() -> bool:
    """Return True when this server process itself runs directly on an interactive macOS desktop."""
    if os.environ.get("CRUCI_FORCE_CLOUD_ONLY", "").strip() == "1":
        return False
    return sys.platform == "darwin" and os.getenv("CRUCI_DESKTOP") == "1"


def _local_device_id() -> str:
    return "local"


def _local_device_info() -> dict[str, Any]:
    host = socket.gethostname() or "Mac"
    return {
        "device_id": "local",
        "device_name": f"{host} (This Mac)",
        "platform": "macOS",
        "screen_resolution": "",
        "online": True,
        "local": True,
        "connected_at": "",
        "has_frame": True,
    }


def list_devices() -> list[dict[str, Any]]:
    """Return all available desktop targets (local macOS host if applicable + connected remote devices)."""
    devices: list[dict[str, Any]] = []
    if local_desktop_available():
        devices.append(_local_device_info())
    for dev in _DEVICES.values():
        devices.append(
            {
                "device_id": dev.device_id,
                "device_name": dev.device_name,
                "platform": dev.platform,
                "screen_resolution": dev.screen_resolution,
                "online": True,
                "local": False,
                "connected_at": dev.connected_at,
                "has_frame": dev.latest_frame is not None,
            }
        )
    active_id = get_active_device_id()
    for d in devices:
        d["active"] = d["device_id"] == active_id
    return devices


def get_active_device_id() -> str:
    """Resolve the currently selected device ID (preferring active valid target)."""
    global _ACTIVE_DEVICE_ID
    if _ACTIVE_DEVICE_ID == "local" and local_desktop_available():
        return "local"
    if _ACTIVE_DEVICE_ID and _ACTIVE_DEVICE_ID in _DEVICES:
        return _ACTIVE_DEVICE_ID
    if _DEVICES:
        first_id = next(iter(_DEVICES))
        if not local_desktop_available():
            _ACTIVE_DEVICE_ID = first_id
            return first_id
    if local_desktop_available():
        _ACTIVE_DEVICE_ID = "local"
        return "local"
    _ACTIVE_DEVICE_ID = ""
    return ""


def get_active_remote_device(device_id: str = "") -> BridgeDevice | None:
    """Return the target BridgeDevice if a remote bridged Mac/laptop is selected/online."""
    if device_id:
        if device_id == "local":
            return None
        return _DEVICES.get(device_id)
    active_id = get_active_device_id()
    if not active_id or active_id == "local":
        return None
    return _DEVICES.get(active_id)


def is_pc_online() -> bool:
    """True if either the server itself is on macOS desktop or at least one remote Mac/laptop is connected."""
    return local_desktop_available() or bool(_DEVICES)


def has_remote_active_device(device_id: str = "") -> bool:
    return get_active_remote_device(device_id) is not None


def should_route_tool(tool_name: str, device_id: str = "") -> bool:
    """Decide whether a tool call should be dispatched over the reverse Mac bridge."""
    if tool_name not in REMOTE_BRIDGE_TOOLS:
        return False
    return has_remote_active_device(device_id)


def get_status_snapshot() -> dict[str, Any]:
    """Serializable summary of Mac/laptop connection state for /api/health and /ws/events."""
    devs = list_devices()
    active_id = get_active_device_id()
    active_dev = next((d for d in devs if d["device_id"] == active_id), None)
    return {
        "pc_online": bool(devs),
        "remote_connected": bool(_DEVICES),
        "active_device_id": active_id,
        "active_device_name": active_dev["device_name"] if active_dev else "",
        "devices": devs,
        "cloud_mode": not local_desktop_available(),
    }


async def _broadcast_pc_status() -> None:
    from backend.services.phone_caller import broadcast_ui_event

    await broadcast_ui_event({"type": "pc_status", **get_status_snapshot()})


async def _send_to_device(dev: BridgeDevice, payload: dict[str, Any]) -> bool:
    try:
        async with dev.send_lock:
            await dev.websocket.send_json(payload)
        return True
    except Exception:
        return False


async def sync_stream_control() -> None:
    """Enable live frame streaming only on the active device when at least one UI client watches."""
    want_watchers = bool(_SCREEN_WATCHERS)
    active_id = get_active_device_id()

    for dev in list(_DEVICES.values()):
        should_stream = want_watchers and (dev.device_id == active_id)
        if dev.streaming != should_stream:
            dev.streaming = should_stream
            await _send_to_device(
                dev,
                {"type": "stream_control", "enabled": should_stream, "fps": 1.2},
            )

    _ensure_local_stream_task(want_watchers and active_id == "local")


def _ensure_local_stream_task(should_run: bool) -> None:
    global _LOCAL_STREAM_TASK
    if should_run:
        if _LOCAL_STREAM_TASK is None or _LOCAL_STREAM_TASK.done():
            _LOCAL_STREAM_TASK = asyncio.create_task(_local_desktop_stream_loop())
    else:
        if _LOCAL_STREAM_TASK is not None and not _LOCAL_STREAM_TASK.done():
            _LOCAL_STREAM_TASK.cancel()
            _LOCAL_STREAM_TASK = None


async def _local_desktop_stream_loop() -> None:
    """Stream changed local macOS screen frames to connected UI tabs when server runs on Mac."""
    from backend.services.phone_caller import broadcast_ui_event

    last_thumb: bytes | None = None
    last_sent_at = 0.0
    try:
        while _SCREEN_WATCHERS and get_active_device_id() == "local":
            shot = await asyncio.to_thread(pc_tools.capture_preview_frame, 1280, 68)
            if shot:
                now = time.monotonic()
                new_thumb = shot.get("thumb")
                changed = (
                    not new_thumb
                    or not last_thumb
                    or len(new_thumb) != len(last_thumb)
                    or (sum(abs(a - b) for a, b in zip(new_thumb, last_thumb)) / len(new_thumb)) >= 1.6
                )
                if changed or (now - last_sent_at >= 12.0):
                    last_thumb = new_thumb
                    last_sent_at = now
                    await broadcast_ui_event(
                        {
                            "type": "pc_frame",
                            "device_id": "local",
                            "device_name": _local_device_info()["device_name"],
                            "jpeg_b64": shot["base64_jpeg"],
                            "resolution": shot.get("original_resolution", ""),
                        }
                    )
            await asyncio.sleep(1.0)
    except asyncio.CancelledError:
        pass


async def set_screen_watcher(watcher_id: str, enabled: bool) -> None:
    """Track a browser tab watching the live Mac screen and push initial cached frame if available."""
    if not watcher_id:
        return
    if enabled:
        _SCREEN_WATCHERS.add(watcher_id)
    else:
        _SCREEN_WATCHERS.discard(watcher_id)
    await sync_stream_control()


async def select_active_device(device_id: str) -> dict[str, Any]:
    """Switch active desktop device ('local' or a connected remote device_id)."""
    global _ACTIVE_DEVICE_ID
    if device_id == "local":
        if not local_desktop_available():
            return {"ok": False, "error": "Local macOS desktop is not available on cloud server."}
        _ACTIVE_DEVICE_ID = "local"
    elif device_id in _DEVICES:
        _ACTIVE_DEVICE_ID = device_id
    else:
        return {"ok": False, "error": f"Device '{device_id}' is not currently online."}

    await sync_stream_control()
    await _broadcast_pc_status()
    dev = get_active_remote_device()
    if dev and dev.latest_frame:
        from backend.services.phone_caller import broadcast_ui_event

        await broadcast_ui_event(
            {
                "type": "pc_frame",
                "device_id": dev.device_id,
                "device_name": dev.device_name,
                "jpeg_b64": dev.latest_frame["base64_jpeg"],
                "resolution": dev.latest_frame.get("resolution", ""),
            }
        )
    return {"ok": True, **get_status_snapshot()}


async def call_remote_tool(
    tool_name: str,
    args: dict[str, Any] | None = None,
    device_id: str = "",
    timeout_s: float = 35.0,
) -> dict[str, Any]:
    """Invoke a desktop/file tool on the connected Mac/laptop over the reverse WebSocket bridge."""
    dev = get_active_remote_device(device_id)
    if dev is None:
        return {
            "ok": False,
            "pc_online": False,
            "error": (
                f"'{tool_name}' requires an online Mac/laptop connected to the cloud bridge. "
                "Turn on your Mac (CRUCI auto-connects on logon) and try again."
            ),
        }

    rpc_id = uuid.uuid4().hex[:12]
    loop = asyncio.get_running_loop()
    fut: asyncio.Future[dict[str, Any]] = loop.create_future()
    dev.pending_rpcs[rpc_id] = fut

    sent = await _send_to_device(
        dev,
        {
            "type": "rpc",
            "id": rpc_id,
            "tool": tool_name,
            "args": dict(args or {}),
        },
    )
    if not sent:
        dev.pending_rpcs.pop(rpc_id, None)
        return {
            "ok": False,
            "pc_online": False,
            "error": f"Lost connection to {dev.device_name} while sending '{tool_name}'.",
        }

    try:
        res = await asyncio.wait_for(fut, timeout=timeout_s)
    except asyncio.TimeoutError:
        return {
            "ok": False,
            "error": f"Timed out waiting for {dev.device_name} to run '{tool_name}' ({timeout_s:.0f}s).",
        }
    except Exception as exc:
        return {"ok": False, "pc_online": False, "error": str(exc)}
    finally:
        dev.pending_rpcs.pop(rpc_id, None)

    if isinstance(res, dict) and res.get("base64_jpeg"):
        dev.latest_frame = {
            "base64_jpeg": res["base64_jpeg"],
            "resolution": res.get("original_resolution", dev.screen_resolution),
            "updated_ts": time.monotonic(),
        }
        dev.last_seen = time.monotonic()
    return res if isinstance(res, dict) else {"ok": True, "result": res}


async def handle_bridge_websocket(
    websocket: WebSocket,
    device_id: str = "",
    device_name: str = "",
    platform: str = "macOS",
    screen_resolution: str = "",
) -> None:
    """Handle persistent outbound WebSocket connection from a Mac or laptop agent."""
    global _ACTIVE_DEVICE_ID
    from backend.services.phone_caller import broadcast_ui_event

    await websocket.accept()
    clean_id = (device_id or "").strip() or f"pc-{uuid.uuid4().hex[:8]}"
    clean_name = (device_name or "").strip() or clean_id

    prev = _DEVICES.get(clean_id)
    if prev is not None and prev.websocket is not websocket:
        for rpc_id, fut in list(prev.pending_rpcs.items()):
            if not fut.done():
                fut.set_result({"ok": False, "pc_online": False, "error": "Device reconnected."})
        try:
            await prev.websocket.close(code=1000, reason="Replaced by new session")
        except Exception:
            pass

    dev = BridgeDevice(
        device_id=clean_id,
        device_name=clean_name,
        platform=(platform or "macOS").strip(),
        screen_resolution=(screen_resolution or "").strip(),
        websocket=websocket,
        connected_at=datetime.now(timezone.utc).isoformat(),
    )
    _DEVICES[clean_id] = dev
    if not _ACTIVE_DEVICE_ID or (not local_desktop_available() and _ACTIVE_DEVICE_ID not in _DEVICES):
        _ACTIVE_DEVICE_ID = clean_id

    await _broadcast_pc_status()
    if _SCREEN_WATCHERS and get_active_device_id() == clean_id:
        dev.streaming = True
        await _send_to_device(dev, {"type": "stream_control", "enabled": True, "fps": 1.2})

    try:
        while True:
            raw = await websocket.receive_json()
            dev.last_seen = time.monotonic()
            kind = str(raw.get("type", "")).strip()

            if kind == "ping":
                await _send_to_device(dev, {"type": "pong"})
            elif kind == "hello":
                if raw.get("device_name"):
                    dev.device_name = str(raw["device_name"]).strip()
                if raw.get("screen_resolution"):
                    dev.screen_resolution = str(raw["screen_resolution"]).strip()
                if isinstance(raw.get("status"), dict):
                    dev.latest_status = raw["status"]
                await _broadcast_pc_status()
            elif kind == "status":
                if isinstance(raw.get("status"), dict):
                    dev.latest_status = raw["status"]
                    if raw["status"].get("screen_resolution"):
                        dev.screen_resolution = str(raw["status"]["screen_resolution"])
            elif kind == "frame":
                b64 = str(raw.get("jpeg_b64", "")).strip()
                res_str = str(raw.get("resolution", dev.screen_resolution or "")).strip()
                if res_str:
                    dev.screen_resolution = res_str
                if b64:
                    dev.latest_frame = {
                        "base64_jpeg": b64,
                        "resolution": res_str,
                        "updated_ts": time.monotonic(),
                    }
                    if get_active_device_id() == clean_id:
                        await broadcast_ui_event(
                            {
                                "type": "pc_frame",
                                "device_id": dev.device_id,
                                "device_name": dev.device_name,
                                "jpeg_b64": b64,
                                "resolution": res_str,
                            }
                        )
            elif kind == "rpc_result":
                rpc_id = str(raw.get("id", "")).strip()
                fut = dev.pending_rpcs.get(rpc_id)
                if fut is not None and not fut.done():
                    result = raw.get("result")
                    fut.set_result(result if isinstance(result, dict) else {"ok": True, "result": result})
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        cur = _DEVICES.get(clean_id)
        if cur is dev:
            _DEVICES.pop(clean_id, None)
            for fut in list(dev.pending_rpcs.values()):
                if not fut.done():
                    fut.set_result(
                        {
                            "ok": False,
                            "pc_online": False,
                            "error": f"{dev.device_name} disconnected.",
                        }
                    )
            if _ACTIVE_DEVICE_ID == clean_id:
                _ACTIVE_DEVICE_ID = next(iter(_DEVICES), "local" if local_desktop_available() else "")
            await sync_stream_control()
            await _broadcast_pc_status()
