"""Local macOS controls. No shell commands from model input."""
import base64, io, os, subprocess, sys, tempfile, time
from functools import wraps
from urllib.parse import urlsplit
import psutil
from backend.config import DATA_DIR
from backend.tools import workspace

SCREENSHOT_DIR = DATA_DIR / "screenshots"
SCREENSHOT_DIR.mkdir(exist_ok=True)


def _desktop_unavailable(tool):
    return dict(ok=False,pc_online=False,error=f"{tool} needs opt-in Mac control at startup.")


def desktop(fn):
    @wraps(fn)
    def invoke(*args, **kwargs):
        from backend.services.pc_bridge import local_desktop_available
        if not local_desktop_available():
            return _desktop_unavailable(fn.__name__)
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            return dict(ok=False,error=str(exc)[:220])
    return invoke


def gui():
    import pyautogui
    pyautogui.FAILSAFE = True
    return pyautogui


def input_gui():
    from ApplicationServices import AXIsProcessTrusted
    if not AXIsProcessTrusted():
        raise PermissionError("Enable Accessibility for the launcher in macOS Privacy & Security.")
    return gui()


def _pump_runloop(wait_s=0.05):
    try:
        import Foundation
        Foundation.NSRunLoop.currentRunLoop().runUntilDate_(
            Foundation.NSDate.dateWithTimeIntervalSinceNow_(wait_s)
        )
    except Exception:
        pass


@desktop
def get_system_status():
    import AppKit
    _pump_runloop(0.03)
    v = psutil.virtual_memory()
    d = psutil.disk_usage(str(DATA_DIR))
    b = psutil.sensors_battery()
    app = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
    gb = lambda n: round(n/1024**3,2)
    tasks = [p.info for p in psutil.process_iter(['name','pid','memory_percent'])]
    return dict(ok=True, cpu_percent=psutil.cpu_percent(interval=.1),
                ram_percent=v.percent,ram_used_gb=gb(v.used),ram_total_gb=gb(v.total),
                disk_c_free_gb=gb(d.free),disk_c_total_gb=gb(d.total),
                battery_percent=b.percent if b else None,power_plugged=b.power_plugged if b else None,
                screen_resolution="%dx%d"%tuple(gui().size()),
                active_window={"title":_clean_app_name(str(app.localizedName())) if app else ""},
                top_processes=sorted(tasks,key=lambda t:t["memory_percent"] or 0, reverse=True)[:6])


def _capture_screen_bytes(fmt="png"):
    import Quartz as q
    if not q.CGPreflightScreenCaptureAccess() and not q.CGRequestScreenCaptureAccess():
        raise PermissionError("Screen Recording permission required. Restart CRUCI after granting access.")
    if os.path.exists("/usr/sbin/screencapture"):
        with tempfile.NamedTemporaryFile(suffix=f".{fmt}", delete=False) as tmp:
            tmp_path = tmp.name
        try:
            subprocess.run(
                ["/usr/sbin/screencapture", "-x", "-D", "1", "-t", fmt, tmp_path],
                check=True,
                timeout=6,
            )
            with open(tmp_path, "rb") as f:
                data = f.read()
            if data:
                return data
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    from PIL import Image
    import mss
    with mss.mss() as screen:
        shot = screen.grab(screen.monitors[1])
        img = Image.frombytes("RGB", shot.size, shot.rgb)
        buf = io.BytesIO()
        img.save(buf, format="JPEG" if fmt == "jpg" else "PNG")
        return buf.getvalue()


def frame():
    from PIL import Image
    raw = _capture_screen_bytes("jpg")
    img = Image.open(io.BytesIO(raw))
    img.load()
    return img.convert("RGB")


def capture_preview_frame(max_width=1024,quality=65):
    from backend.services.pc_bridge import local_desktop_available
    if not local_desktop_available():
        return None
    try:
        image = frame()
        image.thumbnail((max_width,4096))
        buf = io.BytesIO()
        image.save(buf,format="JPEG",quality=quality)
        data = buf.getvalue()
        return dict(jpeg_bytes=data,base64_jpeg=base64.b64encode(data).decode(),
                    original_resolution="%dx%d"%tuple(gui().size()),
                    thumb=image.convert("L").resize((32,18)).tobytes())
    except Exception:
        return None


@desktop
def capture_screenshot(max_width=1280,quality=75,include_ocr=True):
    result = capture_preview_frame(max_width,quality)
    if not result:
        return dict(ok=False,error="Check Screen Recording permission and restart CRUCI.")
    result.pop("thumb")
    result.pop("jpeg_bytes")
    if include_ocr:
        result["ocr_text"] = read_screen_text().get("text","")
    return dict(ok=True,**result)


_INVISIBLE_CHARS = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u200e\u200f\u202a\u202b\u202c\u202d\u202e\ufeff"), None)
_APP_ALIASES = {
    "chrome": "Google Chrome",
    "google chrome": "Google Chrome",
    "brave": "Brave Browser",
    "brave browser": "Brave Browser",
    "safari": "Safari",
    "whatsapp": "WhatsApp",
    "youtube": "YouTube",
    "chatgpt": "ChatGPT",
    "vscode": "Visual Studio Code",
    "vs code": "Visual Studio Code",
    "code": "Visual Studio Code",
    "settings": "System Settings",
    "ms-settings:": "System Settings",
    "notepad": "TextEdit",
    "explorer": "Finder",
    "calc": "Calculator",
}
_DOC_EXTS = {".txt", ".pdf", ".docx", ".xlsx", ".pptx", ".png", ".jpg", ".jpeg", ".md", ".csv", ".py", ".json", ".log"}


def _clean_app_name(name: str) -> str:
    return (name or "").translate(_INVISIBLE_CHARS).strip()


def _looks_like_web_target(target: str) -> bool:
    if not target or target.startswith(("/", ".", "~")) or any(ch.isspace() for ch in target):
        return False
    host = target.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if "." not in host or ".." in target:
        return False
    ext = "." + host.rsplit(".", 1)[-1].casefold()
    if ext in _DOC_EXTS:
        return False
    labels = host.split(".")
    return len(labels) >= 2 and all(lbl and all(c.isalnum() or c == "-" for c in lbl) for lbl in labels) and labels[-1].isalpha() and len(labels[-1]) >= 2


def require_front(title):
    if title:
        import AppKit
        _pump_runloop(0.05)
        name = _clean_app_name(AppKit.NSWorkspace.sharedWorkspace().frontmostApplication().localizedName())
        clean = _clean_app_name(title)
        resolved = _APP_ALIASES.get(clean.casefold(), clean)
        if clean.casefold() not in name.casefold() and resolved.casefold() not in name.casefold():
            raise ValueError("Focus the requested app first.")


def labels(title):
    import Vision
    from Foundation import NSData
    require_front(title)
    raw = _capture_screen_bytes("png")
    data = NSData.dataWithBytes_length_(raw, len(raw))
    req = Vision.VNRecognizeTextRequest.alloc().init()
    handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(data,{})
    ok,err = handler.performRequests_error_([req],None)
    if not ok:
        raise RuntimeError(str(err))
    w,h = gui().size()
    for item in req.results() or []:
        candidates = item.topCandidates_(1)
        if candidates:
            (x,y),(dx,dy) = item.boundingBox()
            yield dict(text=str(candidates[0].string()),x=int(w*(x+dx/2)),y=int(h*(1-y-dy/2)))


@desktop
def list_ui_elements(window_title=""):
    return dict(ok=True,elements=list(labels(window_title))[:200])


@desktop
def read_screen_text(window_title="",full_screen=False):
    return dict(ok=True,text="\n".join(e["text"] for e in labels(window_title))[:16000])


def _ax_elements(window_title=""):
    try:
        import AppKit, ApplicationServices as ax
        if not ax.AXIsProcessTrusted():
            return []
        _pump_runloop(0.03)
        ws = AppKit.NSWorkspace.sharedWorkspace()
        target_app = None
        clean = _clean_app_name(window_title)
        wanted = _APP_ALIASES.get(clean.casefold(), clean).casefold() if clean else ""
        if wanted:
            for p in ws.runningApplications():
                if p.activationPolicy() == 0:
                    nm = _clean_app_name(str(p.localizedName())).casefold()
                    if nm == wanted or clean.casefold() in nm or wanted in nm:
                        target_app = p
                        break
        if target_app is None:
            target_app = ws.frontmostApplication()
        if target_app is None:
            return []
        app_el = ax.AXUIElementCreateApplication(target_app.processIdentifier())
        err_fw, fw = ax.AXUIElementCopyAttributeValue(app_el, ax.kAXFocusedWindowAttribute, None)
        win = fw if (err_fw == 0 and fw is not None) else None
        if win is None:
            err_w, wins = ax.AXUIElementCopyAttributeValue(app_el, ax.kAXWindowsAttribute, None)
            if err_w != 0 or not wins:
                return []
            win = wins[0]
        items = []
        visited = 0

        def walk(el, depth=0):
            nonlocal visited
            if depth > 14 or visited >= 500 or len(items) >= 120:
                return
            visited += 1
            _, role = ax.AXUIElementCopyAttributeValue(el, ax.kAXRoleAttribute, None)
            if str(role or "") in ("AXButton", "AXMenuItem", "AXLink", "AXCheckBox", "AXRadioButton", "AXPopUpButton"):
                found_labels = []
                for attr in (ax.kAXTitleAttribute, ax.kAXDescriptionAttribute, ax.kAXHelpAttribute, "AXIdentifier"):
                    ea, val = ax.AXUIElementCopyAttributeValue(el, attr, None)
                    if ea == 0 and isinstance(val, str) and val.strip():
                        found_labels.append(val.strip())
                if found_labels:
                    ep, pval = ax.AXUIElementCopyAttributeValue(el, ax.kAXPositionAttribute, None)
                    es, sval = ax.AXUIElementCopyAttributeValue(el, ax.kAXSizeAttribute, None)
                    if ep == 0 and es == 0 and pval is not None and sval is not None:
                        okp, pt = ax.AXValueGetValue(pval, ax.kAXValueCGPointType, None)
                        oks, sz = ax.AXValueGetValue(sval, ax.kAXValueCGSizeType, None)
                        if okp and oks and sz.width > 0 and sz.height > 0:
                            items.append(dict(
                                text=" | ".join(dict.fromkeys(found_labels)),
                                x=int(pt.x + sz.width / 2),
                                y=int(pt.y + sz.height / 2),
                            ))
            ec, children = ax.AXUIElementCopyAttributeValue(el, ax.kAXChildrenAttribute, None)
            if ec == 0 and children:
                for ch in children:
                    walk(ch, depth + 1)

        walk(win)
        return items
    except Exception:
        return []


@desktop
def click_ui_element(text,window_title="",double_click=False,occurrence=1,verify_screen=True):
    needle = text.strip().casefold()
    matches = [e for e in labels(window_title) if needle and needle in e["text"].casefold()]
    if len(matches) < occurrence and getattr(input_gui(), "__name__", "") == "pyautogui":
        matches = matches + [e for e in _ax_elements(window_title) if needle and needle in e["text"].casefold()]
    if not 1 <= occurrence <= len(matches):
        raise ValueError("No matching visible label.")
    point = matches[occurrence-1]
    require_front(window_title)
    return mouse_action("double_click" if double_click else "click",point["x"],point["y"])


@desktop
def mouse_action(action,x=None,y=None,button="left",scroll_amount=0,coordinate_space="screen",verify_screen=True):
    g = input_gui()
    if x is not None or y is not None:
        w,h = g.size()
        if coordinate_space=="normalized":
            x,y = round(x*(w-1)/1000),round(y*(h-1)/1000)
        if not (0<=x<w and 0<=y<h):
            raise ValueError("Outside primary display")
    if action=="move":
        g.moveTo(x,y,duration=.15)
    elif action=="scroll":
        g.scroll(int(scroll_amount),x=x,y=y)
    elif action in ("click","double_click","right_click"):
        g.click(x,y,clicks=2 if action=="double_click" else 1,interval=.08,
                button="right" if action=="right_click" else button)
    else:
        raise ValueError("Unknown mouse action")
    return dict(ok=True,x=x,y=y)


def _post_quartz_key(code, mask=0, hold_s=0.04):
    import Quartz as q
    src = q.CGEventSourceCreate(q.kCGEventSourceStateHIDSystemState)
    down = q.CGEventCreateKeyboardEvent(src, code, True)
    up = q.CGEventCreateKeyboardEvent(src, code, False)
    q.CGEventSetFlags(down, mask)
    q.CGEventSetFlags(up, mask)
    q.CGEventPost(q.kCGHIDEventTap, down)
    time.sleep(hold_s)
    q.CGEventPost(q.kCGHIDEventTap, up)
    time.sleep(0.04)


def _mac_quartz_hotkey(names, fallback_fn):
    import Quartz as q
    from pyautogui import _pyautogui_osx as osx
    mod_flags = {
        "command": q.kCGEventFlagMaskCommand,
        "ctrl": q.kCGEventFlagMaskControl,
        "control": q.kCGEventFlagMaskControl,
        "alt": q.kCGEventFlagMaskAlternate,
        "shift": q.kCGEventFlagMaskShift,
    }
    mask = 0
    keys_only = []
    for n in names:
        if n in mod_flags:
            mask |= mod_flags[n]
        else:
            keys_only.append(n)
    if len(keys_only) != 1 or not mask:
        return fallback_fn(*names)
    code = osx.keyboardMapping.get(keys_only[0])
    if code is None:
        return fallback_fn(*names)
    _post_quartz_key(code, mask=mask, hold_s=0.03)


def _mac_quartz_press(names, fallback_fn, interval=0.01):
    from pyautogui import _pyautogui_osx as osx
    for k in names:
        code = osx.keyboardMapping.get(k)
        if code is None:
            fallback_fn([k], interval=interval)
        else:
            _post_quartz_key(code, mask=0, hold_s=0.04)


@desktop
def keyboard_action(action,text="",keys=None,interval=.01):
    g = input_gui()
    is_real_mac = getattr(g, "__name__", "") == "pyautogui"
    if action in ("type","paste_text"):
        if is_real_mac:
            subprocess.run(["/usr/bin/pbcopy"], input=(text or "").encode("utf-8"), check=True, timeout=5)
            time.sleep(0.05)
            _mac_quartz_hotkey(["command", "v"], g.hotkey)
            time.sleep(0.05)
        else:
            import pyperclip
            pyperclip.copy(text)
            g.hotkey("command","v")
    elif action in ("press","hotkey"):
        names = [k.strip().lower() for k in keys or text.split("+")]
        aliases = {"cmd":"command","win":"command","option":"alt","return":"enter","esc":"escape","del":"backspace"}
        names = [aliases.get(k,k) for k in names]
        if not names or not all(g.isValidKey(k) for k in names):
            raise ValueError("Unsupported key")
        has_mod = len(names) > 1 and any(k in {"command", "ctrl", "control", "alt", "shift"} for k in names)
        if action=="press" and not has_mod:
            if is_real_mac:
                _mac_quartz_press(names, g.press, interval=interval)
            else:
                g.press(names,interval=interval)
        elif is_real_mac:
            _mac_quartz_hotkey(names, g.hotkey)
        else:
            g.hotkey(*names)
    else:
        raise ValueError("Unknown keyboard action")
    return dict(ok=True)


@desktop
def clipboard_action(action="get",text=""):
    import pyperclip
    if action=="get":
        return dict(ok=True,text=pyperclip.paste())
    if action!="set":
        raise ValueError("Unknown clipboard action")
    pyperclip.copy(text)
    return dict(ok=True)


@desktop
def open_app_or_file(target,verify_screen=True):
    target = _clean_app_name(target)
    parsed = urlsplit(target)
    if parsed.scheme in ("http", "https") and parsed.hostname:
        args = [target]
    elif target.casefold().endswith(".app") and "/" not in target and ".." not in target:
        app_name = target[:-4].strip()
        args = ["-a", _APP_ALIASES.get(app_name.casefold(), app_name)]
    elif _looks_like_web_target(target):
        args = [f"https://{target}"]
    elif "/" in target or "." in target:
        path = workspace.resolve(target)
        if not path.is_file() or path.suffix.lower() not in ".txt .pdf .docx .xlsx .pptx .png .jpg .jpeg .md .csv".split():
            raise ValueError("Choose a workspace document.")
        args = [str(path)]
    elif target and not target.startswith("-"):
        args = ["-a", _APP_ALIASES.get(target.casefold(), target)]
    else:
        raise ValueError("Invalid app name")
    subprocess.run(["/usr/bin/open",*args],check=True,timeout=10)
    _pump_runloop(0.25)
    return dict(ok=True,target=target,opened=args[-1])


def _activate_app(app, app_module):
    ok = bool(app.activateWithOptions_(app_module.NSApplicationActivateIgnoringOtherApps))
    if not hasattr(app, "isActive"):
        return ok
    for _ in range(10):
        _pump_runloop(0.05)
        if app.isActive():
            return True
    name = _clean_app_name(str(app.localizedName()))
    if name:
        subprocess.run(["/usr/bin/open", "-a", name], check=False, timeout=5)
        for _ in range(14):
            _pump_runloop(0.05)
            if app.isActive():
                return True
    return bool(app.isActive())


@desktop
def manage_window(action,window_title="",verify_screen=True):
    import AppKit as a
    _pump_runloop(0.03)
    ws = a.NSWorkspace.sharedWorkspace()
    apps = [p for p in ws.runningApplications() if p.activationPolicy()==0]
    if action=="list":
        return dict(ok=True,windows=[_clean_app_name(str(p.localizedName())) for p in apps])
    if action=="minimize_all":
        for app in apps:
            if _clean_app_name(str(app.localizedName()))!="Finder":
                app.hide()
        return dict(ok=True)
    clean = _clean_app_name(window_title)
    wanted = _APP_ALIASES.get(clean.casefold(), clean).casefold()
    matches = [p for p in apps if wanted and wanted==_clean_app_name(str(p.localizedName())).casefold()]
    if not matches and clean:
        sub_matches = [
            p for p in apps
            if clean.casefold() in _clean_app_name(str(p.localizedName())).casefold()
            or wanted in _clean_app_name(str(p.localizedName())).casefold()
        ]
        if len(sub_matches)==1:
            matches = sub_matches
    if len(matches)!=1:
        raise ValueError("Specify one exact app name from list.")
    app = matches[0]
    if action=="focus":
        if not _activate_app(app, a):
            raise ValueError("Could not focus app.")
        return dict(ok=True)
    if hasattr(app, "isActive") and not app.isActive():
        if not _activate_app(app, a):
            raise ValueError("Focus this app first.")
    if action in ("close","minimize"):
        return keyboard_action("hotkey",keys=["command","w" if action=="close" else "m"])
    if action=="maximize":
        return keyboard_action("hotkey",keys=["ctrl","command","f"])
    raise ValueError("Unknown window action")


def list_directory(path="",**kwargs):
    return workspace.handle("list",path)


def read_text_file(file_path="",max_chars=8000,**kwargs):
    return workspace.handle("read",file_path,max_chars=max_chars)


def search_files(path="",pattern="*",**kwargs):
    return workspace.handle("search",path,pattern)


def write_text_file(*args,**kwargs):
    return dict(ok=False,error="Use workspace_files with preview and PIN approval.")


def run_powershell(*args,**kwargs):
    return dict(ok=False,error="Shell execution is disabled.")
