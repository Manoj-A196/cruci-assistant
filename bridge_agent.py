"""Outbound WebSocket bridge connecting this Mac to a Cloud CRUCI server."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import socket
import sys
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit

import websockets

HOME = Path.home() / "Library" / "Application Support" / "CRUCI"
DATA_DIR = HOME / "data"
WORKSPACE_DIR = HOME / "Workspace"
BRIDGE_ID_FILE = DATA_DIR / ".bridge_device_id"


def build_bridge_token(pin: str) -> str:
    """Compute the deterministic /ws/pc-bridge token matching backend.main.make_bridge_token."""
    return hashlib.sha256(f"cruci-pc-bridge-v1:{pin.strip()}".encode("utf-8")).hexdigest()


def build_bridge_ws_url(
    cloud_url: str,
    pin: str,
    device_id: str,
    device_name: str,
    screen_resolution: str = "",
) -> str:
    """Convert an HTTP(S) CRUCI cloud base URL into a signed /ws/pc-bridge WebSocket URL."""
    raw = (cloud_url or "").strip().rstrip("/")
    if not raw:
        raise ValueError("Cloud CRUCI URL is required.")
    if "://" not in raw:
        raw = "https://" + raw
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https", "ws", "wss") or not parts.netloc:
        raise ValueError(f"Invalid Cloud CRUCI URL: {cloud_url}")
    ws_scheme = {"http": "ws", "https": "wss", "ws": "ws", "wss": "wss"}[parts.scheme]
    base_path = parts.path.rstrip("/")
    if not base_path.endswith("/ws/pc-bridge"):
        base_path = f"{base_path}/ws/pc-bridge"
    query = urlencode(
        {
            "device_id": device_id,
            "device_name": device_name,
            "platform": "macOS" if sys.platform == "darwin" else sys.platform,
            "res": screen_resolution,
            "token": build_bridge_token(pin),
        }
    )
    return urlunsplit((ws_scheme, parts.netloc, base_path, query, ""))


def load_keychain_config() -> dict[str, str]:
    """Read saved CRUCI credentials from macOS Login Keychain if available."""
    if sys.platform != "darwin":
        return {}
    try:
        from keyring.backends.macOS import Keyring

        raw = Keyring().get_password("CRUCI", "local-assistant")
        return json.loads(raw) if raw else {}
    except Exception:
        return {}


def load_or_create_device_id(path: Path = BRIDGE_ID_FILE) -> str:
    """Persist a stable device identifier for this Mac across reconnects."""
    if path.exists():
        val = path.read_text(encoding="utf-8").strip()
        if re.fullmatch(r"[A-Za-z0-9._-]{4,64}", val):
            return val
    host = re.sub(r"[^A-Za-z0-9_-]+", "-", socket.gethostname().split(".")[0]).strip("-") or "mac"
    device_id = f"{host.lower()[:24]}-{uuid.uuid4().hex[:8]}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(device_id, encoding="utf-8")
    return device_id


def resolve_cloud_url(cli_url: str = "", settings_path: Path | None = None, keychain_cfg: dict[str, str] | None = None) -> str:
    """Resolve the Cloud CRUCI URL from CLI arg, env, settings.json, or Keychain."""
    if cli_url.strip():
        return cli_url.strip().rstrip("/")
    env_url = os.environ.get("CRUCI_CLOUD_URL", "").strip()
    if env_url:
        return env_url.rstrip("/")
    target = settings_path or (DATA_DIR / "settings.json")
    if target.exists():
        try:
            saved = json.loads(target.read_text(encoding="utf-8")).get("cloud_backend_url", "").strip()
            if saved:
                return saved.rstrip("/")
        except Exception:
            pass
    cfg = keychain_cfg if keychain_cfg is not None else load_keychain_config()
    return (cfg.get("CRUCI_CLOUD_URL") or "").strip().rstrip("/")


def save_cloud_url_preference(cloud_url: str, settings_path: Path | None = None) -> None:
    """Persist cloud_backend_url in CRUCI settings.json for future launches."""
    target = settings_path or (DATA_DIR / "settings.json")
    target.parent.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] = {}
    if target.exists():
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    data["cloud_backend_url"] = cloud_url.strip().rstrip("/")
    target.write_text(json.dumps(data, indent=2), encoding="utf-8")


async def dispatch_bridge_rpc(tool_name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    """Execute an allowlisted remote bridge tool locally on this Mac."""
    from backend.services.pc_bridge import REMOTE_BRIDGE_TOOLS
    from backend.tools import browser_tools, pc_tools, workspace

    if tool_name not in REMOTE_BRIDGE_TOOLS:
        return {"ok": False, "error": f"Tool '{tool_name}' is not allowed on the Mac bridge."}

    clean_args = dict(args or {})
    try:
        if tool_name == "workspace_safe":
            return await asyncio.to_thread(workspace.handle, **clean_args)
        if tool_name == "browser_automate":
            return await browser_tools.browser_automate(**clean_args)
        fn = getattr(pc_tools, tool_name, None)
        if fn is None:
            return {"ok": False, "error": f"Unsupported bridge tool: {tool_name}"}
        return await asyncio.to_thread(fn, **clean_args)
    except TypeError as exc:
        return {"ok": False, "error": f"Invalid arguments for '{tool_name}': {exc}"}
    except Exception as exc:
        return {"ok": False, "error": f"Bridge tool '{tool_name}' failed: {exc}"}


def _screen_resolution() -> str:
    try:
        import pyautogui

        w, h = pyautogui.size()
        return f"{w}x{h}"
    except Exception:
        return ""


async def _run_session(ws_url: str, device_name: str) -> None:
    from backend.tools import pc_tools

    stream_state = {"enabled": False, "fps": 1.0}
    send_lock = asyncio.Lock()

    async with websockets.connect(
        ws_url,
        max_size=8 * 1024 * 1024,
        ping_interval=20,
        ping_timeout=15,
    ) as ws:
        async def send_json(payload: dict[str, Any]) -> None:
            async with send_lock:
                await ws.send(json.dumps(payload))

        status = await asyncio.to_thread(pc_tools.get_system_status)
        await send_json(
            {
                "type": "hello",
                "device_name": device_name,
                "screen_resolution": _screen_resolution(),
                "status": status if status.get("ok") else {},
            }
        )
        print(f"Connected to Cloud CRUCI as '{device_name}'.")

        async def heartbeat_loop() -> None:
            while True:
                await asyncio.sleep(20)
                await send_json({"type": "ping"})

        async def stream_loop() -> None:
            last_thumb: bytes | None = None
            while True:
                if stream_state["enabled"]:
                    shot = await asyncio.to_thread(pc_tools.capture_preview_frame, 1440, 76)
                    if shot:
                        thumb = shot.get("thumb")
                        changed = (
                            not thumb
                            or not last_thumb
                            or len(thumb) != len(last_thumb)
                            or (sum(abs(a - b) for a, b in zip(thumb, last_thumb)) / len(thumb)) >= 1.6
                        )
                        if changed:
                            last_thumb = thumb
                            await send_json(
                                {
                                    "type": "frame",
                                    "jpeg_b64": shot["base64_jpeg"],
                                    "resolution": shot.get("original_resolution", ""),
                                }
                            )
                else:
                    last_thumb = None
                delay = max(0.5, min(5.0, 1.0 / max(0.2, float(stream_state["fps"]))))
                await asyncio.sleep(delay)

        async def handle_rpc(msg: dict[str, Any]) -> None:
            rpc_id = str(msg.get("id", "")).strip()
            tool_name = str(msg.get("tool", "")).strip()
            args = msg.get("args") or {}
            result = await dispatch_bridge_rpc(tool_name, args)
            ok = result.get("ok") if isinstance(result, dict) else True
            meta = ""
            if tool_name == "keyboard_action" and isinstance(args, dict):
                meta = f"({args.get('action')}, keys={args.get('keys')}, text_len={len(str(args.get('text') or ''))})"
            elif tool_name == "mouse_action" and isinstance(args, dict):
                scr = result.get("scrolled") if isinstance(result, dict) and "scrolled" in result else None
                meta = f"({args.get('action')}, x={args.get('x')}, y={args.get('y')}, amt={args.get('scroll_amount')}, win={args.get('window_title')!r}{f', scrolled={scr}' if scr is not None else ''})"
            elif tool_name in ("open_app_or_file", "manage_window", "click_ui_element", "list_ui_elements", "read_screen_text") and isinstance(args, dict):
                primary = args.get("action") or args.get("target") or args.get("text") or ""
                wt = args.get("window_title")
                meta = f"({primary}{f', win={wt!r}' if wt else ''})"
            elif tool_name == "browser_automate" and isinstance(args, dict):
                steps = [s.get("type") for s in (args.get("actions") or []) if isinstance(s, dict)]
                meta = f"(steps={steps})"
            err = "" if ok else f" ({result.get('error', '')})" if isinstance(result, dict) else ""
            print(f"[RPC] {tool_name}{meta} -> ok={ok}{err}")
            await send_json({"type": "rpc_result", "id": rpc_id, "result": result})

        hb_task = asyncio.create_task(heartbeat_loop())
        st_task = asyncio.create_task(stream_loop())
        rpc_tasks: set[asyncio.Task[None]] = set()
        try:
            async for raw in ws:
                msg = json.loads(raw)
                kind = str(msg.get("type", "")).strip()
                if kind == "stream_control":
                    stream_state["enabled"] = bool(msg.get("enabled"))
                    stream_state["fps"] = float(msg.get("fps") or 1.0)
                elif kind == "rpc":
                    task = asyncio.create_task(handle_rpc(msg))
                    rpc_tasks.add(task)
                    task.add_done_callback(rpc_tasks.discard)
        finally:
            hb_task.cancel()
            st_task.cancel()
            for task in list(rpc_tasks):
                task.cancel()


async def run_forever(ws_url: str, device_name: str) -> None:
    """Keep the Mac bridge connected with bounded exponential backoff on disconnects."""
    backoff = 1.0
    while True:
        started = time.monotonic()
        try:
            await _run_session(ws_url, device_name)
            backoff = 1.0
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if time.monotonic() - started >= 10.0:
                backoff = 1.0
            print(f"Bridge disconnected ({exc}). Retrying in {backoff:.0f}s...")
        await asyncio.sleep(backoff)
        backoff = min(20.0, backoff * 1.5)


def main() -> None:
    if sys.platform != "darwin":
        raise SystemExit("CRUCI Mac Bridge requires macOS.")
    os.umask(0o077)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)

    parser = argparse.ArgumentParser(description="Connect this Mac to Cloud CRUCI via /ws/pc-bridge.")
    parser.add_argument("--url", default="", help="Cloud CRUCI base URL (e.g. https://cruci.onrender.com)")
    parser.add_argument("--device-name", default="", help="Display name for this Mac")
    parser.add_argument("--desktop", action="store_true", help="Enable macOS desktop control without prompting")
    args = parser.parse_args()

    cfg = load_keychain_config()
    pin = (os.environ.get("CRUCI_ACCESS_PIN") or cfg.get("CRUCI_ACCESS_PIN") or "").strip()
    if not pin:
        import getpass

        pin = getpass.getpass("CRUCI PIN > ").strip()
    if not pin:
        raise SystemExit("CRUCI PIN is required to authenticate the Mac bridge.")

    cloud_url = resolve_cloud_url(args.url, keychain_cfg=cfg)
    if not cloud_url:
        cloud_url = input("Cloud CRUCI URL (e.g. https://cruci.onrender.com) > ").strip().rstrip("/")
        if not cloud_url:
            raise SystemExit("Cloud CRUCI URL is required.")
        save_cloud_url_preference(cloud_url)
    elif args.url.strip():
        save_cloud_url_preference(cloud_url)

    desktop_ok = args.desktop or os.environ.get("CRUCI_DESKTOP") == "1"
    if not desktop_ok:
        consent = input("Allow Cloud CRUCI to control this Mac's desktop? [y/N] ").strip().lower()
        desktop_ok = consent in ("y", "yes")

    os.environ.update(
        CRUCI_DATA_DIR=str(DATA_DIR),
        COLLEGE_WORKSPACE=str(WORKSPACE_DIR),
        CRUCI_DESKTOP="1" if desktop_ok else "0",
    )

    device_id = load_or_create_device_id()
    device_name = args.device_name.strip() or f"{socket.gethostname().split('.')[0]} (Mac)"
    ws_url = build_bridge_ws_url(cloud_url, pin, device_id, device_name, _screen_resolution())
    print(f"Connecting to {cloud_url} as {device_name} (desktop={'ON' if desktop_ok else 'OFF'})...")
    try:
        asyncio.run(run_forever(ws_url, device_name))
    except KeyboardInterrupt:
        print("\nMac bridge stopped.")


if __name__ == "__main__":
    main()
