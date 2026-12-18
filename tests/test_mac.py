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


def test_label(control,monkeypatch):
    monkeypatch.setattr(mac,"labels",lambda title:[dict(text="Choose",x=220,y=54)])
    assert mac.read_screen_text()["text"]=="Choose"
    assert not mac.click_ui_element("Other")["ok"]
    assert mac.click_ui_element("Choose")["ok"]
    assert control.click.call_args.args==(220,54)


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
