"""Tests for the Mac-to-Cloud /ws/pc-bridge client."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient

import bridge_agent
from backend import config, database
from backend import main as main_mod


def test_bridge_token_and_ws_url():
    pin = "030627"
    assert bridge_agent.build_bridge_token(pin) == main_mod.make_bridge_token(pin)

    wss_url = bridge_agent.build_bridge_ws_url(
        "https://cruci-cloud.onrender.com/",
        pin,
        device_id="mac-1",
        device_name="My Mac",
        screen_resolution="1440x900",
    )
    parts = urlsplit(wss_url)
    assert parts.scheme == "wss"
    assert parts.netloc == "cruci-cloud.onrender.com"
    assert parts.path == "/ws/pc-bridge"
    qs = parse_qs(parts.query)
    assert qs["device_id"] == ["mac-1"]
    assert qs["device_name"] == ["My Mac"]
    assert qs["res"] == ["1440x900"]
    assert qs["token"] == [main_mod.make_bridge_token(pin)]

    ws_url = bridge_agent.build_bridge_ws_url("http://127.0.0.1:8765", pin, "mac-1", "Local Mac")
    assert urlsplit(ws_url).scheme == "ws"


def test_resolve_and_save_cloud_url(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("CRUCI_CLOUD_URL", raising=False)
    settings_file = tmp_path / "settings.json"

    assert bridge_agent.resolve_cloud_url(settings_path=settings_file, keychain_cfg={}) == ""
    bridge_agent.save_cloud_url_preference("https://cruci.onrender.com/", settings_path=settings_file)
    assert bridge_agent.resolve_cloud_url(settings_path=settings_file, keychain_cfg={}) == "https://cruci.onrender.com"
    assert (
        bridge_agent.resolve_cloud_url("https://override.run.app/", settings_path=settings_file, keychain_cfg={})
        == "https://override.run.app"
    )


def test_bridge_rpc_allowlist_and_workspace_dispatch(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("COLLEGE_WORKSPACE", str(tmp_path))
    (tmp_path / "hello.txt").write_text("cloud-ok", encoding="utf-8")

    blocked = asyncio.run(bridge_agent.dispatch_bridge_rpc("delete_everything", {}))
    assert blocked["ok"] is False

    read_res = asyncio.run(bridge_agent.dispatch_bridge_rpc("workspace_safe", {"action": "read", "path": "hello.txt"}))
    assert read_res["ok"] is True
    assert read_res["content"] == "cloud-ok"


def test_bridge_roundtrip_with_cloud_server(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "bridge_test.db"
    database.init_db(db_file)
    monkeypatch.setattr(database, "DB_PATH", db_file)
    monkeypatch.setenv("CRUCI_ACCESS_PIN", "030627")
    monkeypatch.setenv("CRUCI_FORCE_CLOUD_ONLY", "1")
    monkeypatch.setenv("COLLEGE_WORKSPACE", str(tmp_path))
    monkeypatch.setattr(config, "SETTINGS_JSON_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(main_mod, "SECRET_FILE", tmp_path / ".missing_secret")

    (tmp_path / "note.txt").write_text("from-mac", encoding="utf-8")
    bridge_tok = bridge_agent.build_bridge_token("030627")

    with TestClient(main_mod.app) as client:
        with client.websocket_connect(
            f"/ws/pc-bridge?device_id=mac-bridge&device_name=MacBridge&res=1440x900&token={bridge_tok}"
        ) as ws:
            ws.send_json({"type": "hello", "device_name": "MacBridge", "screen_resolution": "1440x900"})
            devs = client.get(
                "/api/pc/devices",
                headers={"Authorization": f"Bearer {main_mod.make_session_token('030627')}"},
            ).json()
            assert devs["pc_online"] is True
            assert devs["active_device_id"] == "mac-bridge"

            res = asyncio.run(bridge_agent.dispatch_bridge_rpc("workspace_safe", {"action": "read", "path": "note.txt"}))
            assert res["ok"] is True
            assert res["content"] == "from-mac"
