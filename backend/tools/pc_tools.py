"""Local macOS controls. No shell commands from model input."""
import base64, io, os, subprocess, sys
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


@desktop
def get_system_status():
    import AppKit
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
                active_window={"title":str(app.localizedName()) if app else ""},
                top_processes=sorted(tasks,key=lambda t:t["memory_percent"] or 0, reverse=True)[:6])


def frame():
    import Quartz as q
    from PIL import Image
    if not q.CGPreflightScreenCaptureAccess() and not q.CGRequestScreenCaptureAccess():
        raise PermissionError("Screen Recording permission required. Restart CRUCI after granting access.")
    import mss
    with mss.mss() as screen:
        shot = screen.grab(screen.monitors[1])
        return Image.frombytes("RGB",shot.size,shot.rgb)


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
        name = _clean_app_name(AppKit.NSWorkspace.sharedWorkspace().frontmostApplication().localizedName())
        clean = _clean_app_name(title)
        resolved = _APP_ALIASES.get(clean.casefold(), clean)
        if clean.casefold() not in name.casefold() and resolved.casefold() not in name.casefold():
            raise ValueError("Focus the requested app first.")


def labels(title):
    import Vision
    from Foundation import NSData
    require_front(title)
    buf = io.BytesIO()
    frame().save(buf,format="PNG")
    data = NSData.dataWithBytes_length_(buf.getvalue(),buf.tell())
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


@desktop
def click_ui_element(text,window_title="",double_click=False,occurrence=1,verify_screen=True):
    matches = [e for e in labels(window_title) if text.strip() and text.casefold() in e["text"].casefold()]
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


@desktop
def keyboard_action(action,text="",keys=None,interval=.01):
    g = input_gui()
    if action in ("type","paste_text"):
        import pyperclip
        pyperclip.copy(text)
        g.hotkey("command","v")
    elif action in ("press","hotkey"):
        names = [k.strip().lower() for k in keys or text.split("+")]
        aliases = {"cmd":"command","win":"command","option":"alt","return":"enter"}
        names = [aliases.get(k,k) for k in names]
        if not names or not all(g.isValidKey(k) for k in names):
            raise ValueError("Unsupported key")
        if action=="press":
            g.press(names,interval=interval)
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
    return dict(ok=True,target=target,opened=args[-1])


@desktop
def manage_window(action,window_title="",verify_screen=True):
    import AppKit as a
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
        return dict(ok=bool(app.activateWithOptions_(a.NSApplicationActivateIgnoringOtherApps)))
    if not app.isActive():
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
