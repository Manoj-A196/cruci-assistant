"""Unit and integration tests for CRUCI core modules, tools, audio codec, and API."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import config, database
from backend.main import app
from backend.services.gemini_live import _build_live_config
from backend.services.phone_caller import (
    build_twilio_stream_twiml,
    mulaw_8k_to_pcm16_8k,
    mulaw_8k_to_pcm16_16k,
    pcm16_24k_to_mulaw_8k,
)
from backend.tools import college_tools, pc_tools
from backend.tools.registry import get_gemini_tools


def test_language_system_instructions():
    prefs_ta = config.AssistantPreferences(language_mode="tamil", assistant_name="CRUCITA")
    prompt_ta = config.build_system_instruction(prefs_ta, mode="live")
    assert "CRUCITA" in prompt_ta
    assert "ta-IN" in prompt_ta or "Tamil" in prompt_ta

    prefs_en = config.AssistantPreferences(language_mode="english")
    prompt_en = config.build_system_instruction(prefs_en, mode="phone")
    assert "English" in prompt_en
    assert "phone call" in prompt_en.lower()


def test_deprecated_agent_model_auto_upgrades(monkeypatch):
    monkeypatch.setenv("GEMINI_AGENT_MODEL", "gemini-2.5-flash")
    cfg = config.get_effective_runtime_config()
    assert cfg["agent_model"] == "gemini-3.5-flash-lite"


def test_gemini_tools_and_live_config():
    tools = get_gemini_tools(include_background_launcher=True)
    assert len(tools) == 1
    names = {d.name for d in tools[0].function_declarations}
    assert "capture_screenshot" in names
    assert "read_screen_text" in names
    assert "click_ui_element" in names
    assert "list_ui_elements" in names
    assert "manage_window" in names
    assert "create_powerpoint" in names
    assert "call_owner_now" in names
    assert "start_background_task" in names
    mouse_decl = next(d for d in tools[0].function_declarations if d.name == "mouse_action")
    assert "coordinate_space" in mouse_decl.parameters.properties
    assert mouse_decl.behavior is None

    live_tools = get_gemini_tools(include_background_launcher=True, live_blocking=True)
    assert all(str(d.behavior).endswith("BLOCKING") for d in live_tools[0].function_declarations)

    prefs = config.AssistantPreferences(language_mode="tamil")
    live_cfg = _build_live_config(prefs, config.build_system_instruction(prefs))
    assert live_cfg.response_modalities == ["AUDIO"]
    assert live_cfg.speech_config.language_code == "ta-IN"
    assert live_cfg.context_window_compression is not None
    assert live_cfg.proactivity.proactive_video is True
    assert live_cfg.thinking_config is not None
    assert str(live_cfg.thinking_config.thinking_level).endswith("MINIMAL")
    assert all(str(d.behavior).endswith("BLOCKING") for d in live_cfg.tools[0].function_declarations)
    low_cfg = _build_live_config(config.AssistantPreferences(thinking_level="low"), "x")
    assert str(low_cfg.thinking_config.thinking_level).endswith("LOW")
    assert all(d.behavior is None for d in low_cfg.tools[0].function_declarations)
    assert live_cfg.realtime_input_config is not None


def test_audio_transcoding_roundtrip():
    # 24kHz PCM16 tone -> 8kHz u-law -> 8kHz & 16kHz PCM16
    import numpy as np

    t = np.linspace(0, 0.02, 480, endpoint=False)
    pcm24 = (np.sin(2 * np.pi * 440 * t) * 12000).astype(np.int16).tobytes()
    mulaw = pcm16_24k_to_mulaw_8k(pcm24)
    assert len(mulaw) == 160  # 20ms at 8kHz = 160 bytes u-law
    pcm8 = mulaw_8k_to_pcm16_8k(mulaw)
    assert len(pcm8) == 320  # 20ms at 8kHz * 2 bytes = 320 bytes
    pcm16 = mulaw_8k_to_pcm16_16k(mulaw)
    assert len(pcm16) == 640  # 20ms at 16kHz * 2 bytes = 640 bytes


def test_twilio_twiml_generation():
    xml = build_twilio_stream_twiml("https://demo.trycloudflare.com", "abc123")
    assert "wss://demo.trycloudflare.com/ws/twilio-media/abc123" in xml
    assert "<Connect><Stream" in xml




def test_college_document_generators(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("COLLEGE_WORKSPACE", str(tmp_path))

    docx_res = college_tools.create_word_document(
        filename="unit1_notes.docx",
        title="AI Lab Assignment",
        subtitle="Semester 5",
        sections=[{"heading": "Overview", "body": "Neural networks overview.", "bullets": ["Perceptron", "Backprop"]}],
    )
    assert docx_res["ok"] is True
    assert Path(docx_res["path"]).exists()

    pptx_res = college_tools.create_powerpoint(
        filename="ai_seminar.pptx",
        title="Agentic AI Systems",
        slides=[{"title": "Introduction", "bullets": ["Voice agents", "Tool calling"], "notes": "Speak clearly"}],
    )
    assert pptx_res["ok"] is True
    assert pptx_res["slide_count"] == 2
    assert Path(pptx_res["path"]).exists()

    pdf_res = college_tools.create_pdf_document(
        filename="study_sheet.pdf",
        title="Exam Revision",
        sections=[{"heading": "Algorithms", "body": "BFS and DFS comparison.", "bullets": ["Queue vs Stack"]}],
    )
    assert pdf_res["ok"] is True
    assert Path(pdf_res["path"]).exists()

    extracted = college_tools.read_pdf_document(pdf_res["path"])
    assert extracted["ok"] is True
    assert "Exam Revision" in extracted["text"]

    code_res = college_tools.run_python_code("print(6 * 7)", filename="math_test.py")
    assert code_res["ok"] is True
    assert "42" in code_res["stdout"]


def test_database_and_fastapi_auth(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "test.db"
    database.init_db(db_file)
    monkeypatch.setattr(database, "DB_PATH", db_file)
    task = database.create_task("Test Job", "Do research", db_path=db_file)
    assert task["status"] == "queued"
    updated = database.update_task(task["id"], "completed", "Done!", db_path=db_file)
    assert updated["status"] == "completed"

    monkeypatch.setenv("CRUCI_ACCESS_PIN", "9876")
    monkeypatch.setenv("COLLEGE_WORKSPACE", str(tmp_path))
    monkeypatch.setattr(config, "SETTINGS_JSON_PATH", tmp_path / "settings.json")

    with TestClient(app) as client:
        # Public endpoints work
        assert client.get("/api/health").status_code == 200
        assert client.get("/").status_code == 200

        # Protected endpoint blocked before PIN
        assert client.get("/api/settings").status_code == 401

        # Wrong PIN rejected
        assert client.post("/api/auth/login", json={"pin": "0000"}).status_code == 401

        # Correct PIN sets session cookie and returns bearer token for cross-origin Firebase Hosting UI
        login = client.post("/api/auth/login", json={"pin": "9876"})
        assert login.status_code == 200
        assert login.json()["authenticated"] is True
        tok = login.json()["token"]
        assert tok

        # Protected endpoints now succeed
        s_resp = client.get("/api/settings")
        assert s_resp.status_code == 200
        assert "prefs" in s_resp.json()

        # Bearer token & CORS origin checks (for http://localhost:8765)
        client.cookies.clear()
        assert client.get("/api/settings").status_code == 401
        bearer_resp = client.get(
            "/api/settings",
            headers={"Authorization": f"Bearer {tok}", "Origin": "http://localhost:8765"},
        )
        assert bearer_resp.status_code == 200
        assert bearer_resp.headers.get("access-control-allow-origin") == "http://localhost:8765"

        ops_resp = client.get("/api/ops", headers={"Authorization": f"Bearer {tok}"})
        assert ops_resp.status_code == 200

        # Path traversal protection check
        trav = client.get("/api/files/download?rel=../../etc/passwd", headers={"Authorization": f"Bearer {tok}"})
        assert trav.status_code in (403, 404)


def test_free_internet_ring_call_flow(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "test_calls.db"
    database.init_db(db_file)
    monkeypatch.setattr(database, "DB_PATH", db_file)
    monkeypatch.setenv("CRUCI_ACCESS_PIN", "4321")
    monkeypatch.setenv("CALL_PROVIDER", "internet")
    monkeypatch.setenv("NTFY_TOPIC", "")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://demo-cruci.trycloudflare.com")
    monkeypatch.setenv("COLLEGE_WORKSPACE", str(tmp_path))
    monkeypatch.setattr(config, "SETTINGS_JSON_PATH", tmp_path / "settings.json")

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"pin": "4321"}).status_code == 200

        with client.websocket_connect("/ws/events") as ws:
            call_resp = client.post(
                "/api/phone/call-now",
                json={"reason": "Assignment Ready", "spoken_brief": "Your PPT is ready!", "to_number": "+919994671750"},
            )
            assert call_resp.status_code == 200
            data = call_resp.json()
            assert data["ok"] is True
            assert data["provider"] == "internet"
            assert data["mode"] == "2way_internet_ring"
            assert data["answer_url"] == f"https://demo-cruci.trycloudflare.com/?answer_call={data['call_id']}"

            event = ws.receive_json()
            assert event["type"] == "incoming_call"
            assert event["call_id"] == data["call_id"]
            assert event["reason"] == "Assignment Ready"

            fetch_call = client.get(f"/api/phone/internet/{data['call_id']}")
            assert fetch_call.status_code == 200
            assert fetch_call.json()["status"] == "ringing"

            dec = client.post(f"/api/phone/internet/{data['call_id']}/decline")
            assert dec.status_code == 200
            assert dec.json()["call"]["status"] == "declined"

        # Multi-client suppression: initiating tab should not ring itself when another tab is connected
        with client.websocket_connect("/ws/events?client_id=pc-tab") as _ws_caller, \
             client.websocket_connect("/ws/events?client_id=phone-tab") as ws_phone:
            resp2 = client.post(
                "/api/phone/call-now",
                json={"reason": "Second Call", "spoken_brief": "Hello phone", "caller_client_id": "pc-tab"},
            )
            assert resp2.status_code == 200
            d2 = resp2.json()
            phone_ev = ws_phone.receive_json()
            assert phone_ev["type"] == "incoming_call"
            assert phone_ev["call_id"] == d2["call_id"]
            assert client.post(f"/api/phone/internet/{d2['call_id']}/decline").status_code == 200










def test_cross_device_history_and_continuity(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "shared_cloud.db"
    database.init_db(db_file)
    monkeypatch.setattr(database, "DB_PATH", db_file)
    monkeypatch.setenv("CRUCI_ACCESS_PIN", "681942")
    monkeypatch.setenv("COLLEGE_WORKSPACE", str(tmp_path))
    monkeypatch.setattr(config, "SETTINGS_JSON_PATH", tmp_path / "settings.json")

    # Simulate laptop work saved to persistent DB
    m1 = database.add_chat_message(
        role="user",
        content="Draft unit 2 cloud computing notes",
        channel="text",
        device_label="Mac",
    )
    m2 = database.add_chat_message(
        role="cruci",
        content="Created unit2_cloud.docx in your workspace.",
        channel="text",
        tool_events=[{"tool": "create_word_document", "status": "ok", "result": {"ok": True}}],
        device_label="Mac",
    )
    database.log_activity("text", "create_word_document", {"filename": "unit2_cloud.docx"}, "ok")
    assert m1["id"] < m2["id"]

    ctx = database.get_continuity_context()
    assert "Mac" in ctx
    assert "Draft unit 2 cloud computing notes" in ctx
    assert "create_word_document" in ctx

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"pin": "681942"}).status_code == 200
        ops = client.get("/api/ops").json()
        assert len(ops["messages"]) == 2
        assert ops["messages"][0]["device_label"] == "Mac"
        assert ops["messages"][1]["tool_events"][0]["tool"] == "create_word_document"

        hist = client.get("/api/history").json()
        assert len(hist["messages"]) == 2
        assert len(hist["activity"]) >= 1


def test_firestore_cloud_persistence_and_continuity(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "local_mirror.db"
    database.init_db(db_file)
    monkeypatch.setattr(database, "DB_PATH", db_file)

    store: dict[str, dict[str, dict]] = {}

    class _Snap:
        def __init__(self, doc_id: str, data: dict | None):
            self.id = doc_id
            self._data = data
            self.exists = data is not None
            self.reference = _DocRef(None, doc_id, self._col if hasattr(self, "_col") else "")

        def to_dict(self):
            return dict(self._data) if self._data is not None else None

    class _DocRef:
        def __init__(self, col_name: str | None, doc_id: str, raw_col: str = ""):
            self._col = col_name or raw_col
            self.id = doc_id

        def set(self, data: dict, merge: bool = False, **_kw):
            col_map = store.setdefault(self._col, {})
            if merge and self.id in col_map:
                col_map[self.id] = {**col_map[self.id], **dict(data)}
            else:
                col_map[self.id] = dict(data)

        def get(self, **_kw):
            col_map = store.get(self._col, {})
            snap = _Snap(self.id, col_map.get(self.id))
            snap.reference = self
            return snap

        def delete(self, **_kw):
            store.get(self._col, {}).pop(self.id, None)

    class _Query:
        def __init__(self, col_name: str, field: str | None = None, val=None, order_field: str | None = None, desc: bool = False, lim: int | None = None):
            self._col = col_name
            self._field = field
            self._val = val
            self._order_field = order_field
            self._desc = desc
            self._lim = lim

        def where(self, filter=None):
            f = getattr(filter, "field_path", None) or filter[0]
            v = getattr(filter, "value", None) if hasattr(filter, "value") else filter[2]
            return _Query(self._col, f, v, self._order_field, self._desc, self._lim)

        def order_by(self, field: str, direction: str = "ASCENDING"):
            return _Query(self._col, self._field, self._val, field, "DESC" in str(direction), self._lim)

        def limit(self, n: int):
            return _Query(self._col, self._field, self._val, self._order_field, self._desc, n)

        def stream(self, **_kw):
            items = list(store.get(self._col, {}).items())
            if self._field is not None:
                items = [(k, v) for k, v in items if v.get(self._field) == self._val]
            if self._order_field:
                items.sort(key=lambda kv: kv[1].get(self._order_field, ""), reverse=self._desc)
            if self._lim is not None:
                items = items[: self._lim]
            out = []
            for k, v in items:
                s = _Snap(k, v)
                s.reference = _DocRef(self._col, k)
                out.append(s)
            return out

    class _Collection(_Query):
        def __init__(self, name: str):
            super().__init__(name)

        def document(self, doc_id: str):
            return _DocRef(self._col, doc_id)

    class _FakeFirestore:
        def collection(self, name: str):
            return _Collection(name)

    fake_fs = _FakeFirestore()
    monkeypatch.setattr(database, "_get_firestore_client", lambda db_path=None: fake_fs)

    # Write work from laptop
    database.add_chat_message("user", "Build DBMS seminar slides", channel="text", device_label="Mac")
    database.add_chat_message("cruci", "Created dbms_seminar.pptx", channel="text", device_label="Mac")
    database.log_activity("text", "create_powerpoint", {"file": "dbms_seminar.pptx"}, "ok")
    t = database.create_task("Research B-Trees", "Compare B+ trees")
    database.update_task(t["id"], "completed", "Done")
    r = database.create_reminder("Submit DBMS", "Time to submit", "2026-12-20T10:00:00+05:30")
    c = database.add_college_item("DBMS Lab", course="CS301", due_date="2026-12-22")
    database.update_college_item(c["id"], status="completed")
    database.record_call_log("internet", "ntfy:cruci-681942", "Done", call_sid="c1", status="ringing")
    database.save_cloud_preferences({"voice_name": "Aoede", "language_mode": "tamil"})

    # Verify fresh instance / iOS reads everything from Firestore even if SQLite has different data
    msgs = database.list_chat_messages()
    assert [m["content"] for m in msgs] == ["Build DBMS seminar slides", "Created dbms_seminar.pptx"]
    assert database.get_recent_activity()[0]["action"] == "create_powerpoint"
    assert database.list_tasks()[0]["status"] == "completed"
    assert database.list_reminders(status="scheduled")[0]["id"] == r["id"]
    assert database.list_college_items()[0]["status"] == "completed"
    assert database.list_call_logs()[0]["call_sid"] == "c1"
    assert database.load_cloud_preferences()["voice_name"] == "Aoede"

    ctx = database.get_continuity_context()
    assert "Build DBMS seminar slides" in ctx
    assert "create_powerpoint" in ctx
    assert database.delete_college_item(c["id"]) is True


def test_cloud_bridge_multi_device_rpc_and_auto_stream(tmp_path: Path, monkeypatch):
    import threading
    from backend import main as main_mod
    from backend.services import pc_bridge

    db_file = tmp_path / "cloud_bridge.db"
    database.init_db(db_file)
    monkeypatch.setattr(database, "DB_PATH", db_file)
    monkeypatch.setenv("CRUCI_ACCESS_PIN", "2468")
    monkeypatch.setenv("CRUCI_FORCE_CLOUD_ONLY", "1")
    monkeypatch.setenv("COLLEGE_WORKSPACE", str(tmp_path))
    monkeypatch.setattr(config, "SETTINGS_JSON_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(main_mod, "SECRET_FILE", tmp_path / ".missing_secret")

    # Stateless cloud signing secret does not require writing .session_secret
    s1 = main_mod._get_signing_secret()
    s2 = main_mod._get_signing_secret()
    assert s1 == s2 and len(s1) == 64
    assert not (tmp_path / ".missing_secret").exists()

    bridge_tok = main_mod.make_bridge_token("2468")
    assert main_mod.verify_bridge_token(bridge_tok) is True
    assert main_mod.verify_bridge_token("wrong-tok") is False

    import asyncio

    with TestClient(app) as client:
        # Cloud server is online even with 0 PCs connected
        h = client.get("/api/health").json()
        assert h["ok"] is True
        assert h["cloud_mode"] is True
        assert h["pc_online"] is False

        assert client.post("/api/auth/login", json={"pin": "2468"}).status_code == 200
        off_stat = client.get("/api/pc/status").json()
        assert off_stat["pc_online"] is False
        off_shot = client.get("/api/pc/screenshot").json()
        assert off_shot["ok"] is False and off_shot["pc_online"] is False

        # Connect HomePC and MyLaptop via /ws/pc-bridge
        with client.websocket_connect(
            f"/ws/pc-bridge?device_id=home-pc&device_name=HomePC&res=1920x1080&token={bridge_tok}"
        ) as ws_pc, client.websocket_connect(
            f"/ws/pc-bridge?device_id=my-laptop&device_name=MyLaptop&res=1366x768&token={bridge_tok}"
        ) as ws_lap:
            ws_pc.send_json({"type": "hello", "device_name": "HomePC", "screen_resolution": "1920x1080"})
            ws_lap.send_json({"type": "hello", "device_name": "MyLaptop", "screen_resolution": "1366x768"})

            devs = client.get("/api/pc/devices").json()
            assert devs["pc_online"] is True
            assert [d["device_id"] for d in devs["devices"]] == ["home-pc", "my-laptop"]
            assert devs["active_device_id"] == "home-pc"

            # Browser subscribes to live screen -> HomePC receives stream_control(enabled=True) and pushes frame
            with client.websocket_connect("/ws/events?client_id=web-tab") as ws_ui:
                ws_ui.send_json({"type": "subscribe_screen", "enabled": True})
                ev_status = ws_ui.receive_json()
                assert ev_status["type"] == "pc_status"
                assert ev_status["pc_online"] is True

                ctrl_msg = ws_pc.receive_json()
                assert ctrl_msg["type"] == "stream_control"
                assert ctrl_msg["enabled"] is True

                ws_pc.send_json({"type": "frame", "jpeg_b64": "ZmFrZS1qcGVn", "resolution": "1920x1080"})
                ev_frame = ws_ui.receive_json()
                assert ev_frame["type"] == "pc_frame"
                assert ev_frame["device_id"] == "home-pc"
                assert ev_frame["jpeg_b64"] == "ZmFrZS1qcGVn"

                # Switch active device to MyLaptop
                sel = client.post("/api/pc/devices/select", json={"device_id": "my-laptop"}).json()
                assert sel["ok"] is True
                assert sel["active_device_id"] == "my-laptop"

                # HomePC stops streaming, MyLaptop starts streaming
                assert ws_pc.receive_json()["enabled"] is False
                assert ws_lap.receive_json()["enabled"] is True

                # Remote RPC mouse click dispatches to MyLaptop while TestClient runs in background thread
                rpc_holder: dict = {}

                def _call_mouse():
                    rpc_holder["resp"] = client.post(
                        "/api/pc/mouse", json={"action": "click", "x": 100, "y": 200}
                    ).json()

                t = threading.Thread(target=_call_mouse)
                t.start()
                rpc_req = ws_lap.receive_json()
                assert rpc_req["type"] == "rpc"
                assert rpc_req["tool"] == "mouse_action"
                ws_lap.send_json(
                    {"type": "rpc_result", "id": rpc_req["id"], "result": {"ok": True, "cursor": {"x": 100, "y": 200}}}
                )
                t.join(timeout=5)
                assert rpc_holder["resp"]["ok"] is True
                assert rpc_holder["resp"]["cursor"] == {"x": 100, "y": 200}

        # After devices disconnect, server gracefully returns to cloud-only offline PC state
        after = client.get("/api/pc/devices").json()
        assert after["pc_online"] is False
        assert pc_bridge._DEVICES == {}


def test_capture_screenshot_ui_event_keeps_telemetry_clean(tmp_path: Path, monkeypatch):
    import asyncio
    from backend.services import pc_bridge
    from backend.tools import registry

    db_file = tmp_path / "shot_events.db"
    database.init_db(db_file)
    monkeypatch.setattr(database, "DB_PATH", db_file)
    monkeypatch.setattr(pc_bridge, "local_desktop_available", lambda: True)
    monkeypatch.setattr(pc_bridge, "has_remote_active_device", lambda device_id="": False)
    monkeypatch.setitem(
        registry.TOOL_MAP,
        "capture_screenshot",
        lambda **kw: {
            "ok": True,
            "base64_jpeg": "ZmFrZS1qcGVn",
            "original_resolution": "1440x900",
            "saved_path": str(tmp_path / "CRUCI Screenshot 2027-01-01.png"),
            "saved_name": "CRUCI Screenshot 2027-01-01.png",
        },
    )

    events: list[dict] = []
    registry.set_event_broadcaster(lambda ev: events.append(ev))
    try:
        res = asyncio.run(registry.execute_tool("capture_screenshot", {"save_file": True}, channel="live"))
    finally:
        registry.set_event_broadcaster(None)

    assert res["ok"] is True
    assert res["_attach_jpeg_b64"] == "ZmFrZS1qcGVn"
    tool_res_ev = [e for e in events if e.get("type") == "tool_result"][-1]
    assert tool_res_ev["screenshot_b64"] == "ZmFrZS1qcGVn"
    assert tool_res_ev["saved_name"] == "CRUCI Screenshot 2027-01-01.png"
    assert tool_res_ev["result"] == {"ok": True}
    acts = database.get_recent_activity(limit=5, db_path=db_file, local_first=True)
    assert "ZmFrZS1qcGVn" not in str(acts)



