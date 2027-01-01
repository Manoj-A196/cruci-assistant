import time
from unittest.mock import Mock
import pytest
from fastapi import HTTPException
from backend.services import call_push as push, phone_caller as calls
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives import serialization
import base64


def test_push(monkeypatch):
    monkeypatch.setattr(push,"PORTAL","https://cruci.example.org")
    monkeypatch.setenv("CRUCI_SESSION_SECRET","x"*64)
    assert len(push.public_key()) == 87
    doc = Mock()
    monkeypatch.setattr(push,"destination",lambda:doc)
    endpoint = "https://web.push.apple.com/Q123456789"
    key = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(serialization.Encoding.X962,serialization.PublicFormat.UncompressedPoint)
    enc = lambda b: base64.urlsafe_b64encode(b).decode().rstrip("=")
    sub = {"endpoint":endpoint, "keys":{"auth":enc(b"a"*16),"p256dh":enc(key)}}
    assert push.subscribe(sub)["ok"]
    doc.get.return_value.to_dict.return_value = sub
    with pytest.raises(HTTPException):
        push.subscribe({**sub,"endpoint":"https://unrelated.example/abc123456"})
    import requests
    from requests import Response
    def send(self, request, **kwargs):
        assert request.url == endpoint
        assert request.headers["Authorization"].startswith("vapid ")
        assert request.headers["Content-Encoding"] == "aes128gcm"
        assert b"012345abcdef" not in request.body
        response = Response()
        response.status_code = 201
        return response
    monkeypatch.setattr(requests.Session,"send",send)
    assert push.notify("012345abcdef")


def test_call_lifetime(monkeypatch):
    monkeypatch.setattr(calls,"_PENDING_INTERNET_CALLS",{"old":{"status":"ringing","created_ts":time.time()-130},
        "answered":{"status":"answered","created_ts":time.time()}})
    assert calls.get_pending_internet_call("old")["status"] == "expired"
    assert calls.mark_internet_call_status("answered","declined")["status"] == "answered"


def test_ws_live_handshake(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager
    from fastapi.testclient import TestClient
    from backend import config, database, main as main_mod
    from backend.services import gemini_live

    db_file = tmp_path / "live_ws.db"
    database.init_db(db_file)
    monkeypatch.setattr(database, "DB_PATH", db_file)
    monkeypatch.setenv("CRUCI_ACCESS_PIN", "030627")
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.setattr(config, "SETTINGS_JSON_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(main_mod, "SECRET_FILE", tmp_path / ".secret")

    class FakeSession:
        async def receive(self):
            import asyncio
            await asyncio.Event().wait()
            if False:
                yield None

    class FakeClient:
        def __init__(self, *args, **kwargs):
            self.aio = self
            self.live = self

        @asynccontextmanager
        async def connect(self, **kwargs):
            assert "REMINDER: Execute required Mac/browser tool calls FIRST" in kwargs["config"].system_instruction.parts[0].text
            yield FakeSession()

    monkeypatch.setattr(gemini_live.genai, "Client", FakeClient)

    tok = main_mod.make_session_token("030627")
    with TestClient(main_mod.app) as client:
        with client.websocket_connect(f"/ws/live?device=Mac&client_id=test&token={tok}") as ws:
            ready = ws.receive_json()
            assert ready["type"] == "ready"
            assert ready["model"] == "gemini-4-live"
            ws.send_json({"type": "keepalive"})
            pong = ws.receive_json()
            assert pong["type"] == "pong"


def test_live_thinking_upgrade_and_blocking():
    from backend.config import AssistantPreferences
    from backend.services.gemini_live import _build_live_config

    assert AssistantPreferences().thinking_level == "minimal"
    prefs = AssistantPreferences(thinking_level="none")
    cfg = _build_live_config(prefs, "test")
    assert str(cfg.thinking_config.thinking_level).lower().endswith("minimal")
    assert all(str(d.behavior).endswith("BLOCKING") for d in cfg.tools[0].function_declarations)
