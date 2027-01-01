from unittest.mock import Mock
from pathlib import Path
import pytest
from backend.services import pc_bridge
from backend.tools import pc_tools as mac
from backend.config import AssistantPreferences, AVAILABLE_VOICES
import launch


@pytest.fixture
def control(monkeypatch):
    g = Mock()
    g.size.return_value = (1440,900)
    monkeypatch.setattr(pc_bridge,"local_desktop_available",lambda:True)
    monkeypatch.setattr(mac,"input_gui",lambda:g)
    return g


def test_opt_in(monkeypatch):
    monkeypatch.delenv("CRUCI_DESKTOP",raising=False)
    assert not pc_bridge.local_desktop_available()
    assert not mac.mouse_action("click")["ok"]
    assert not mac.clipboard_action()["ok"]
    assert not mac.run_powershell("anything")["ok"]
    assert mac.capture_preview_frame() is None


def test_mac_shortcuts(control):
    assert mac.keyboard_action("hotkey",keys=["cmd","c"])["ok"]
    control.hotkey.assert_called_once_with("command","c")
    assert mac.keyboard_action("press", text="return")["ok"]
    control.press.assert_called_once_with(["enter"], interval=0.01)


def test_click_ui_element_ax_fallback(control, monkeypatch):
    monkeypatch.setattr(mac, "labels", lambda title: [])
    monkeypatch.setattr(mac, "_ax_elements", lambda title: [dict(text="Send", x=410, y=760)])
    monkeypatch.setattr(mac, "input_gui", lambda: type("FakePyAutoGUI", (), {
        "__name__": "pyautogui",
        "size": staticmethod(lambda: (1440, 900)),
        "click": control.click,
    })())
    res = mac.click_ui_element("Send", window_title="")
    assert res["ok"] is True
    assert control.click.call_args.args == (410, 760)


def test_coordinates(control):
    assert mac.mouse_action("move",500,500,coordinate_space="normalized")["ok"]
    control.moveTo.assert_called_once_with(720,450,duration=.15)
    assert not mac.mouse_action("click",1440,900)["ok"]


def test_scroll_validation_and_real_verification(control, monkeypatch):
    zero_err = mac.mouse_action("scroll", scroll_amount=0)
    assert zero_err["ok"] is False

    ok_mock = mac.mouse_action("scroll", x=220, y=500, scroll_amount=-8, coordinate_space="normalized")
    assert ok_mock["ok"] is True
    control.scroll.assert_called_once_with(-8, x=317, y=450)

    monkeypatch.setattr(mac, "input_gui", lambda: type("FakePyAutoGUI", (), {
        "__name__": "pyautogui",
        "size": staticmethod(lambda: (1440, 900)),
    })())
    scroll_modes = []
    monkeypatch.setattr(mac, "_mac_quartz_scroll", lambda amt, x, y, use_pixel=True: scroll_modes.append(use_pixel))

    same = bytes([100] * (96 * 96))
    monkeypatch.setattr(mac, "_scroll_region_bytes", lambda x, y, w, h: same)
    stuck = mac.mouse_action("scroll", x=700, y=500, scroll_amount=-8, coordinate_space="normalized")
    assert stuck["ok"] is False and stuck["scrolled"] is False
    assert scroll_modes == [True, False]

    seq = iter([same, bytes([150] * (96 * 96))])
    monkeypatch.setattr(mac, "_scroll_region_bytes", lambda x, y, w, h: next(seq))
    moved = mac.mouse_action("scroll", x=700, y=500, scroll_amount=-8, coordinate_space="normalized")
    assert moved["ok"] is True and moved["scrolled"] is True


def test_label(control,monkeypatch):
    monkeypatch.setattr(mac,"labels",lambda title:[dict(text="Choose",x=220,y=54)])
    assert mac.read_screen_text()["text"]=="Choose"
    assert not mac.click_ui_element("Other")["ok"]
    assert mac.click_ui_element("Choose")["ok"]
    assert control.click.call_args.args==(220,54)


def test_click_ui_element_invisible_truncated_and_underscores(control, monkeypatch):
    monkeypatch.setattr(
        mac,
        "labels",
        lambda title: [
            dict(text="\u200eChaitanya\u200e Kutty", x=120, y=210),
            dict(text="CSA63_MCQ_Question...", x=340, y=420),
            dict(text="C03 MCQ.pdf", x=340, y=500),
        ],
    )
    assert mac.click_ui_element("Chaitanya Kutty")["ok"] is True
    assert control.click.call_args.args == (120, 210)
    assert mac.click_ui_element("CSA63_MCQ_Question_Bank.docx")["ok"] is True
    assert control.click.call_args.args == (340, 420)
    assert mac.click_ui_element("CO3 MCQ.pdf")["ok"] is True
    assert control.click.call_args.args == (340, 500)


def test_open(control,monkeypatch):
    run = Mock()
    monkeypatch.setattr(mac.subprocess,"run",run)
    assert mac.open_app_or_file("settings")["ok"]
    assert run.call_args.args[0]==["/usr/bin/open","-a","System Settings"]
    assert mac.open_app_or_file("zomato.com")["ok"]
    assert run.call_args.args[0]==["/usr/bin/open","https://zomato.com"]
    assert mac.open_app_or_file("youtube.com/results?search_query=tamil")["ok"]
    assert run.call_args.args[0]==["/usr/bin/open","https://youtube.com/results?search_query=tamil"]
    assert mac.open_app_or_file("WhatsApp.app")["ok"]
    assert run.call_args.args[0]==["/usr/bin/open","-a","WhatsApp"]
    assert mac.open_app_or_file("brave")["ok"]
    assert run.call_args.args[0]==["/usr/bin/open","-a","Brave Browser"]
    assert not mac.open_app_or_file("/etc/passwd")["ok"]
    assert run.call_count==5


def test_open_folder_aliases_and_fallback(control, monkeypatch, tmp_path):
    monkeypatch.setattr(mac.workspace, "root", lambda: tmp_path)
    monkeypatch.setattr(mac, "_is_real_mac_runtime", lambda: False)

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[:2] == ["/usr/bin/open", "-a"] and cmd[2] == "zoom.us":
            raise mac.subprocess.CalledProcessError(1, cmd)
        if cmd[:2] == ["/usr/bin/open", "-a"] and cmd[2] == "MissingAppXYZ":
            raise mac.subprocess.CalledProcessError(1, cmd)
        return Mock(returncode=0)

    monkeypatch.setattr(mac.subprocess, "run", fake_run)
    zoom_app = tmp_path / "zoom.us.app"
    zoom_app.mkdir()
    monkeypatch.setattr(mac, "_discover_installed_apps", lambda: [("zoom.us", zoom_app), ("WhatsApp", tmp_path / "WhatsApp.app")])

    dl_dir = tmp_path / "Downloads"
    dl_dir.mkdir()
    assert mac.open_app_or_file("workspace")["opened"] == str(tmp_path)
    assert calls[-1] == ["/usr/bin/open", str(tmp_path)]
    assert mac.open_app_or_file("Downloads")["opened"] == str(dl_dir)
    assert mac.open_app_or_file("/data/college_workspace")["opened"] == str(tmp_path)
    assert mac.open_app_or_file("Wi-Fi")["opened"].startswith("x-apple.systempreferences:")
    assert mac.open_app_or_file("Zoom")["opened"] == "zoom.us"
    assert calls[-1] == ["/usr/bin/open", str(zoom_app)]
    missing = mac.open_app_or_file("MissingAppXYZ")
    assert missing["ok"] is False
    assert "not installed on this Mac" in missing["error"]


def test_require_front_composite_and_mismatch(control, monkeypatch):
    import sys, types

    fake_fm = types.SimpleNamespace(localizedName=lambda: "\u200eWhatsApp", processIdentifier=lambda: 3279)
    fake_ws = types.SimpleNamespace(frontmostApplication=lambda: fake_fm)
    fake_appkit = types.SimpleNamespace(NSWorkspace=types.SimpleNamespace(sharedWorkspace=lambda: fake_ws))
    monkeypatch.setitem(sys.modules, "AppKit", fake_appkit)

    mac.require_front("WhatsApp")
    mac.require_front("WhatsApp Desktop")
    mac.require_front("WhatsApp - Chats")

    with pytest.raises(ValueError, match="Focus the requested app first"):
        mac.require_front("Search")


def test_manage_window_invisible_marks_and_aliases(control, monkeypatch):
    import sys, types

    class FakeApp:
        def __init__(self, name):
            self._name = name
            self.activated = False

        def activationPolicy(self):
            return 0

        def localizedName(self):
            return self._name

        def activateWithOptions_(self, _opts):
            self.activated = True
            return True

    wa = FakeApp("\u200eWhatsApp")
    br = FakeApp("Brave Browser")
    fake_ws = types.SimpleNamespace(runningApplications=lambda: [wa, br])
    fake_appkit = types.SimpleNamespace(
        NSWorkspace=types.SimpleNamespace(sharedWorkspace=lambda: fake_ws),
        NSApplicationActivateIgnoringOtherApps=1,
    )
    monkeypatch.setitem(sys.modules, "AppKit", fake_appkit)

    listed = mac.manage_window("list")
    assert listed["ok"] and listed["windows"] == ["WhatsApp", "Brave Browser"]
    assert mac.manage_window("focus", "WhatsApp")["ok"] and wa.activated
    assert mac.manage_window("focus", "Brave")["ok"] and br.activated


def test_manage_window_auto_focus_before_minimize(control, monkeypatch):
    import sys, types

    class StatefulApp:
        def __init__(self, name):
            self._name = name
            self._active = False

        def activationPolicy(self):
            return 0

        def localizedName(self):
            return self._name

        def isActive(self):
            return self._active

        def activateWithOptions_(self, _opts):
            self._active = True
            return True

    wa = StatefulApp("\u200eWhatsApp")
    fake_ws = types.SimpleNamespace(runningApplications=lambda: [wa])
    fake_appkit = types.SimpleNamespace(
        NSWorkspace=types.SimpleNamespace(sharedWorkspace=lambda: fake_ws),
        NSApplicationActivateIgnoringOtherApps=1,
    )
    monkeypatch.setitem(sys.modules, "AppKit", fake_appkit)

    res = mac.manage_window("minimize", "WhatsApp")
    assert res["ok"] is True
    assert wa.isActive() is True
    control.hotkey.assert_called_once_with("command", "m")

    wa._active = False
    assert mac.manage_window("focus", "WhatsApp - Chats")["ok"] is True
    assert wa.isActive() is True

    fake_ws.frontmostApplication = lambda: wa
    assert mac.manage_window("close", "")["ok"] is True
    assert control.hotkey.call_args.args == ("command", "w")


def test_voice():
    assert AssistantPreferences().assistant_name=="CRUCI"
    assert AssistantPreferences().voice_name=="Sulafat"
    assert [v["id"] for v in AVAILABLE_VOICES]==["Sulafat"]
    assert 'value="Sulafat"' in Path("frontend/index.html").read_text("utf8")


def test_onboarding(monkeypatch):
    v = Mock()
    v.get_password.return_value = None
    monkeypatch.setattr(launch,"providers",lambda:("one","two"))
    monkeypatch.setattr(launch.getpass,"getpass",Mock(side_effect=["654321","654321"]))
    initial = launch.credentials(v)
    v.get_password.return_value = v.set_password.call_args.args[2]
    assert initial==launch.credentials(v)
    assert initial["NVIDIA_API_KEY"]=="two"


def test_capture_screenshot_saves_and_opens(control, monkeypatch, tmp_path):
    shots_dir = tmp_path / "screenshots"
    monkeypatch.setattr(mac, "SCREENSHOT_DIR", shots_dir)
    monkeypatch.setattr(mac, "_is_real_mac_runtime", lambda: False)
    fake_shot = {
        "jpeg_bytes": b"fake-jpeg-data",
        "base64_jpeg": "ZmFrZS1qcGVn",
        "original_resolution": "1440x900",
        "thumb": b"x" * 576,
    }
    monkeypatch.setattr(mac, "capture_preview_frame", lambda w, q: dict(fake_shot))

    saved = mac.capture_screenshot(include_ocr=False, save_file=True)
    assert saved["ok"] is True
    assert Path(saved["saved_path"]).exists()
    assert Path(saved["saved_path"]).parent == shots_dir
    assert Path(saved["saved_path"]).read_bytes() == b"fake-jpeg-data"

    # Silent inspection skips saving extra files
    before = list(shots_dir.iterdir())
    inspected = mac.capture_screenshot(include_ocr=False, save_file=False)
    assert inspected["ok"] is True
    assert "saved_path" not in inspected
    assert list(shots_dir.iterdir()) == before

    # open_app_or_file supports 'screenshots', 'latest screenshot', and saved paths safely
    run = Mock()
    monkeypatch.setattr(mac.subprocess, "run", run)
    assert mac.open_app_or_file("screenshots")["ok"] is True
    assert run.call_args.args[0] == ["/usr/bin/open", str(shots_dir)]
    assert mac.open_app_or_file("latest screenshot")["ok"] is True
    assert run.call_args.args[0] == ["/usr/bin/open", saved["saved_path"]]
    assert mac.open_app_or_file(saved["saved_path"])["ok"] is True
    assert run.call_args.args[0] == ["/usr/bin/open", saved["saved_path"]]
    assert not mac.open_app_or_file("/etc/passwd")["ok"]
