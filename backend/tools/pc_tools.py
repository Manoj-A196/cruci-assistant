"""Local macOS controls. No shell commands from model input."""
import base64, difflib, io, os, re, subprocess, sys, tempfile, time
from functools import wraps
from pathlib import Path
from urllib.parse import urlsplit
import psutil
from backend.config import DATA_DIR
from backend.tools import workspace

SCREENSHOT_DIR = DATA_DIR / "screenshots"
SCREENSHOT_DIR.mkdir(exist_ok=True)
_ORIG_SUBPROCESS_RUN = subprocess.run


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
    front_name, _, front_wins = _frontmost_app_info(AppKit)
    gb = lambda n: round(n/1024**3,2)
    tasks = [p.info for p in psutil.process_iter(['name','pid','memory_percent'])]
    active_info = {"title": front_name}
    if front_wins:
        active_info["window_title"] = front_wins[0]
    return dict(ok=True, cpu_percent=psutil.cpu_percent(interval=.1),
                ram_percent=v.percent,ram_used_gb=gb(v.used),ram_total_gb=gb(v.total),
                disk_c_free_gb=gb(d.free),disk_c_total_gb=gb(d.total),
                battery_percent=b.percent if b else None,power_plugged=b.power_plugged if b else None,
                screen_resolution="%dx%d"%tuple(gui().size()),
                active_window=active_info,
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


_ORIG_CAPTURE_PREVIEW = None
_ORIG_FRAME = None


def _capture_dir_is_overridden() -> bool:
    return SCREENSHOT_DIR != DATA_DIR / "screenshots"


def _mac_screenshot_dir() -> Path:
    """Resolve the active macOS screenshot destination folder (or test SCREENSHOT_DIR)."""
    if _is_real_mac_runtime() and not _capture_dir_is_overridden():
        try:
            proc = _ORIG_SUBPROCESS_RUN(
                ["/usr/bin/defaults", "read", "com.apple.screencapture", "location"],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
            raw = (proc.stdout or "").strip()
            if raw:
                loc = Path(os.path.expanduser(raw))
                if loc.is_dir():
                    return loc
        except Exception:
            pass
        desktop_dir = Path.home() / "Desktop"
        if desktop_dir.is_dir():
            return desktop_dir
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    return SCREENSHOT_DIR


def _next_screenshot_path(folder: Path, ext: str = "png") -> Path:
    stamp = time.strftime("%Y-%m-%d at %H.%M.%S")
    stem = f"CRUCI Screenshot {stamp}"
    cand = folder / f"{stem}.{ext}"
    idx = 2
    while cand.exists():
        cand = folder / f"{stem} ({idx}).{ext}"
        idx += 1
    return cand


def _resolve_screenshot_target(target: str) -> Path | None:
    """Allow opening the macOS screenshots folder or a regular image inside it safely."""
    clean = _clean_app_name(target)
    if not clean:
        return None
    cf = clean.casefold()
    sc_dir = _mac_screenshot_dir()
    if cf in {"screenshots", "screenshot folder", "screenshots folder"}:
        return sc_dir
    if cf in {"last screenshot", "latest screenshot", "recent screenshot"}:
        imgs = [
            p for p in sc_dir.iterdir()
            if not p.is_symlink() and p.is_file() and p.suffix.lower() in {".png", ".jpg", ".jpeg"}
        ] if sc_dir.is_dir() else []
        if not imgs:
            raise ValueError(f"No screenshots found in {sc_dir}.")
        return max(imgs, key=lambda p: p.stat().st_mtime)

    expanded = Path(os.path.expanduser(clean))
    if not expanded.is_absolute():
        if "/" in clean or "\\" in clean or ".." in clean:
            return None
        cand = sc_dir / clean
        if cand.suffix.lower() not in {".png", ".jpg", ".jpeg"}:
            return None
    else:
        cand = expanded

    allowed_roots = [sc_dir.resolve(), SCREENSHOT_DIR.resolve()]
    if cand.is_symlink():
        return None
    try:
        resolved = cand.resolve(strict=False)
    except OSError:
        return None
    if not any(resolved == root_dir or resolved.is_relative_to(root_dir) for root_dir in allowed_roots):
        return None
    if resolved.is_dir():
        return resolved
    if resolved.is_file() and resolved.suffix.lower() in {".png", ".jpg", ".jpeg"}:
        return resolved
    raise ValueError("Screenshot file does not exist.")


@desktop
def capture_screenshot(max_width=1280, quality=75, include_ocr=True, save_file=True):
    saved_info: dict[str, str] = {}
    result = None
    unmocked_capture = (
        capture_preview_frame is _ORIG_CAPTURE_PREVIEW
        and frame is _ORIG_FRAME
    )
    if save_file and _is_real_mac_runtime() and unmocked_capture:
        try:
            from PIL import Image

            png_bytes = _capture_screen_bytes("png")
            img = Image.open(io.BytesIO(png_bytes))
            img.load()
            rgb = img.convert("RGB")
            rgb.thumbnail((max_width, 4096))
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=quality)
            jpg_bytes = buf.getvalue()
            out_dir = _mac_screenshot_dir()
            out_dir.mkdir(parents=True, exist_ok=True)
            out_path = _next_screenshot_path(out_dir, "png")
            out_path.write_bytes(png_bytes)
            saved_info = {
                "saved_path": str(out_path),
                "saved_folder": str(out_dir),
                "saved_name": out_path.name,
            }
            result = dict(
                base64_jpeg=base64.b64encode(jpg_bytes).decode(),
                original_resolution="%dx%d" % tuple(gui().size()),
            )
        except Exception:
            result = None
    if result is None:
        result = capture_preview_frame(max_width, quality)
        if not result:
            return dict(ok=False, error="Check Screen Recording permission and restart CRUCI.")
        result.pop("thumb", None)
        raw_bytes = result.pop("jpeg_bytes", None)
        if save_file and raw_bytes:
            out_dir = _mac_screenshot_dir()
            out_dir.mkdir(parents=True, exist_ok=True)
            out_path = _next_screenshot_path(out_dir, "jpg")
            out_path.write_bytes(raw_bytes)
            saved_info = {
                "saved_path": str(out_path),
                "saved_folder": str(out_dir),
                "saved_name": out_path.name,
            }
    if include_ocr:
        result["ocr_text"] = read_screen_text().get("text", "")
    return dict(ok=True, **saved_info, **result)


_ORIG_CAPTURE_PREVIEW = capture_preview_frame
_ORIG_FRAME = frame


_INVISIBLE_CHARS = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u200e\u200f\u202a\u202b\u202c\u202d\u202e\ufeff"), None)
_APP_ALIASES = {
    "chrome": "Google Chrome",
    "google chrome": "Google Chrome",
    "brave": "Brave Browser",
    "brave browser": "Brave Browser",
    "safari": "Safari",
    "whatsapp": "WhatsApp",
    "whatsapp desktop": "WhatsApp",
    "whats app": "WhatsApp",
    "youtube": "YouTube",
    "chatgpt": "ChatGPT",
    "chat gpt": "ChatGPT",
    "vscode": "Visual Studio Code",
    "vs code": "Visual Studio Code",
    "code": "Visual Studio Code",
    "visual studio": "Visual Studio Code",
    "settings": "System Settings",
    "system settings": "System Settings",
    "system preferences": "System Settings",
    "ms-settings:": "System Settings",
    "notepad": "TextEdit",
    "explorer": "Finder",
    "calc": "Calculator",
    "zoom": "zoom.us",
    "zoom workplace": "zoom.us",
    "ms word": "Microsoft Word",
    "microsoft word": "Microsoft Word",
    "activity monitor": "Activity Monitor",
    "task manager": "Activity Monitor",
    "terminal": "Terminal",
    "command prompt": "Terminal",
    "antigravity": "Antigravity IDE",
    "apple music": "Music",
    "good notes": "Goodnotes",
    "notebook lm": "NotebookLM",
}
_SETTINGS_PANES = {
    "wifi": "x-apple.systempreferences:com.apple.wifi-settings-extension",
    "wi-fi": "x-apple.systempreferences:com.apple.wifi-settings-extension",
    "bluetooth": "x-apple.systempreferences:com.apple.BluetoothSettings",
    "sound": "x-apple.systempreferences:com.apple.Sound-Settings.extension",
    "display": "x-apple.systempreferences:com.apple.Displays-Settings.extension",
    "displays": "x-apple.systempreferences:com.apple.Displays-Settings.extension",
    "accessibility": "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
    "screen recording": "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture",
}
_DOC_EXTS = {".txt", ".pdf", ".docx", ".xlsx", ".pptx", ".png", ".jpg", ".jpeg", ".md", ".csv", ".py", ".json", ".log"}
_OPEN_DOC_EXTS = {".txt", ".pdf", ".docx", ".xlsx", ".pptx", ".png", ".jpg", ".jpeg", ".md", ".csv", ".doc", ".ppt", ".xls", ".rtf", ".html"}
_WS_ALIASES = {"workspace", "college_workspace", "college workspace", "collegeworkspace"}
_WS_SUBFOLDER_ALIASES = {
    "downloads": "Downloads",
    "documents": "Documents",
    "pdfs": "PDFs",
    "presentations": "Presentations",
}


def _clean_app_name(name: str) -> str:
    return (name or "").translate(_INVISIBLE_CHARS).strip()


def _is_real_mac_runtime() -> bool:
    return sys.platform == "darwin" and subprocess.run is _ORIG_SUBPROCESS_RUN


def _is_fake_appkit(app_module) -> bool:
    return getattr(app_module, "__file__", None) is None or not hasattr(app_module, "NSRunningApplication")


def _norm_app_token(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", _clean_app_name(text).casefold())


def _discover_installed_apps() -> list[tuple[str, Path]]:
    roots = [
        Path("/Applications"),
        Path("/Applications/Utilities"),
        Path.home() / "Applications",
        Path("/System/Applications"),
        Path("/System/Applications/Utilities"),
    ]
    found: list[tuple[str, Path]] = []
    seen: set[str] = set()
    for root_dir in roots:
        if not root_dir.is_dir():
            continue
        try:
            items = sorted(root_dir.iterdir(), key=lambda p: p.name.casefold())
        except OSError:
            continue
        for item in items:
            if item.suffix.casefold() == ".app" and item.is_dir():
                key = str(item)
                if key not in seen:
                    seen.add(key)
                    found.append((_clean_app_name(item.stem), item))
            elif item.is_dir() and item.name.endswith((".localized", "Apps", "Utilities")):
                try:
                    subs = sorted(item.iterdir(), key=lambda p: p.name.casefold())
                except OSError:
                    continue
                for sub in subs:
                    if sub.suffix.casefold() == ".app" and sub.is_dir():
                        key = str(sub)
                        if key not in seen:
                            seen.add(key)
                            found.append((_clean_app_name(sub.stem), sub))
    return found


def _find_installed_app_bundle(name: str) -> tuple[str, Path | None, list[str]]:
    clean = _clean_app_name(name)
    apps = _discover_installed_apps()
    norm_q = _norm_app_token(clean)
    core = re.sub(r"\b(desktop|app|application|browser|client)\b", "", clean, flags=re.I).strip()
    norm_core = _norm_app_token(core)

    for stem, path in apps:
        if stem.casefold() == clean.casefold() or (core and stem.casefold() == core.casefold()):
            return stem, path, []
    for stem, path in apps:
        nst = _norm_app_token(stem)
        if nst and (nst == norm_q or (len(norm_core) >= 3 and nst == norm_core)):
            return stem, path, []
    for stem, path in apps:
        scf = stem.casefold()
        ccf = clean.casefold()
        if len(scf) >= 3 and (
            ccf.startswith(scf + " ")
            or scf.startswith(ccf + " ")
            or (len(core) >= 3 and (core.casefold() == scf or scf.startswith(core.casefold() + " ") or core.casefold().startswith(scf + " ")))
        ):
            return stem, path, []
    close = difflib.get_close_matches(clean, [s for s, _ in apps], n=5, cutoff=0.55)
    return clean, None, close


def _lsappinfo_frontmost() -> tuple[str, int | None]:
    try:
        asn = _ORIG_SUBPROCESS_RUN(["lsappinfo", "front"], capture_output=True, text=True, timeout=2, check=True).stdout.strip()
        if not asn:
            return "", None
        info = _ORIG_SUBPROCESS_RUN(
            ["lsappinfo", "info", "-only", "name", "-only", "pid", asn],
            capture_output=True,
            text=True,
            timeout=2,
            check=True,
        ).stdout
        m_name = re.search(r'"(?:LSDisplayName|CFBundleName)"="([^"]+)"', info)
        m_pid = re.search(r'"pid"=(\d+)', info)
        return _clean_app_name(m_name.group(1) if m_name else ""), (int(m_pid.group(1)) if m_pid else None)
    except Exception:
        return "", None


def _cg_onscreen_windows() -> list[dict]:
    try:
        import Quartz as q
        wins = q.CGWindowListCopyWindowInfo(
            q.kCGWindowListOptionOnScreenOnly | q.kCGWindowListExcludeDesktopElements,
            q.kCGNullWindowID,
        ) or []
        out = []
        for w in wins:
            if w.get("kCGWindowLayer") != 0:
                continue
            b = w.get("kCGWindowBounds") or {}
            out.append({
                "owner": _clean_app_name(str(w.get("kCGWindowOwnerName") or "")),
                "name": _clean_app_name(str(w.get("kCGWindowName") or "")),
                "pid": w.get("kCGWindowOwnerPID"),
                "bounds": (int(b.get("X", 0)), int(b.get("Y", 0)), int(b.get("Width", 0)), int(b.get("Height", 0))),
            })
        return out
    except Exception:
        return []


def _ax_focused_window_title(pid: int | None) -> str:
    if not pid:
        return ""
    try:
        import ApplicationServices as ax
        if not ax.AXIsProcessTrusted():
            return ""
        app_el = ax.AXUIElementCreateApplication(int(pid))
        err, fw = ax.AXUIElementCopyAttributeValue(app_el, ax.kAXFocusedWindowAttribute, None)
        if err != 0 or fw is None:
            return ""
        et, title = ax.AXUIElementCopyAttributeValue(fw, ax.kAXTitleAttribute, None)
        return _clean_app_name(str(title)) if (et == 0 and isinstance(title, str)) else ""
    except Exception:
        return ""


def _frontmost_app_info(app_module=None) -> tuple[str, int | None, list[str]]:
    if app_module is None:
        import AppKit as app_module
    _pump_runloop(0.05)
    if _is_fake_appkit(app_module):
        fm = app_module.NSWorkspace.sharedWorkspace().frontmostApplication()
        if not fm:
            return "", None, []
        pid = fm.processIdentifier() if hasattr(fm, "processIdentifier") else None
        return _clean_app_name(str(fm.localizedName())), pid, []

    name, pid = _lsappinfo_frontmost()
    if not name:
        fm = app_module.NSWorkspace.sharedWorkspace().frontmostApplication()
        if fm:
            name = _clean_app_name(str(fm.localizedName()))
            pid = fm.processIdentifier()
    titles: list[str] = []
    if pid is not None:
        titles = [w["name"] for w in _cg_onscreen_windows() if w.get("pid") == pid and w.get("name")]
        ax_title = _ax_focused_window_title(pid)
        if ax_title and ax_title not in titles:
            titles.append(ax_title)
    return name, pid, titles


def _title_candidates(title: str) -> list[str]:
    clean = _clean_app_name(title)
    if not clean:
        return []
    out: list[str] = []
    for base in [clean, _APP_ALIASES.get(clean.casefold(), "")]:
        if base and base not in out:
            out.append(base)
    for part in re.split(r"\s+(?:-|—|\||:)\s+", clean):
        p = _clean_app_name(part)
        if len(p) >= 2:
            if p not in out:
                out.append(p)
            aliased = _APP_ALIASES.get(p.casefold(), "")
            if aliased and aliased not in out:
                out.append(aliased)
    return out


def _matches_target(wanted: str, app_name: str, window_titles: list[str] | tuple[str, ...] = ()) -> bool:
    cands = _title_candidates(wanted)
    if not cands:
        return True
    app_clean = _clean_app_name(app_name)
    app_cf = app_clean.casefold()
    win_cfs = [_clean_app_name(t).casefold() for t in window_titles if _clean_app_name(t)]
    for cand in cands:
        cand_cf = cand.casefold()
        if app_cf and (cand_cf in app_cf or (len(app_cf) >= 3 and re.search(rf"(?<!\w){re.escape(app_cf)}(?!\w)", cand_cf))):
            return True
        if any(cand_cf in wt for wt in win_cfs):
            return True
    return False


def _looks_like_web_target(target: str) -> bool:
    if not target or target.startswith(("/", ".", "~")) or any(ch.isspace() for ch in target):
        return False
    host = target.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if "." not in host or ".." in target:
        return False
    if target.casefold() == "zoom.us":
        return False
    ext = "." + host.rsplit(".", 1)[-1].casefold()
    if ext in _DOC_EXTS:
        return False
    labels = host.split(".")
    return len(labels) >= 2 and all(lbl and all(c.isalnum() or c == "-" for c in lbl) for lbl in labels) and labels[-1].isalpha() and len(labels[-1]) >= 2


def require_front(title):
    if not title:
        return
    import AppKit
    front_name, _, front_wins = _frontmost_app_info(AppKit)
    if _matches_target(title, front_name, front_wins):
        return

    # Auto-focus matching open app/window if running in background on real macOS.
    if not _is_fake_appkit(AppKit):
        ws = AppKit.NSWorkspace.sharedWorkspace()
        apps = [p for p in ws.runningApplications() if p.activationPolicy() == 0]
        target_app = None
        for p in apps:
            if _matches_target(title, str(p.localizedName())):
                target_app = p
                break
        if target_app is None:
            for w in _cg_onscreen_windows():
                if _matches_target(title, w.get("owner", ""), [w.get("name", "")]):
                    pid = w.get("pid")
                    target_app = next((p for p in apps if p.processIdentifier() == pid), None)
                    if target_app is not None:
                        break
        if target_app is not None:
            if _activate_app(target_app, AppKit):
                front_name, _, front_wins = _frontmost_app_info(AppKit)
                if _matches_target(title, front_name, front_wins):
                    return
            raise ValueError(f"Focus the requested app first: could not activate '{_clean_app_name(title)}' (frontmost is '{front_name or 'none'}').")

    raise ValueError(
        f"Focus the requested app first: '{_clean_app_name(title)}' does not match an open app/window "
        f"(frontmost is '{front_name or 'none'}'). Pass the app name like '{front_name}' or omit window_title."
    )


def labels(title):
    import Vision
    from Foundation import NSData
    require_front(title)
    raw = _capture_screen_bytes("png")
    data = NSData.dataWithBytes_length_(raw, len(raw))
    req = Vision.VNRecognizeTextRequest.alloc().init()
    if hasattr(req, "setRecognitionLevel_"):
        req.setRecognitionLevel_(0)
    if hasattr(req, "setUsesLanguageCorrection_"):
        req.setUsesLanguageCorrection_(False)
    handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(data,{})
    ok,err = handler.performRequests_error_([req],None)
    if not ok:
        raise RuntimeError(str(err))
    w,h = gui().size()
    for item in req.results() or []:
        candidates = item.topCandidates_(1)
        if candidates:
            txt = _clean_app_name(str(candidates[0].string()))
            if not txt:
                continue
            (x,y),(dx,dy) = item.boundingBox()
            yield dict(text=txt,x=int(w*(x+dx/2)),y=int(h*(1-y-dy/2)))


@desktop
def list_ui_elements(window_title=""):
    ocr_items = list(labels(window_title))
    if getattr(input_gui(), "__name__", "") == "pyautogui":
        seen = {_clean_app_name(e["text"]).casefold() for e in ocr_items}
        for ax_item in _ax_elements(window_title):
            key = _clean_app_name(ax_item["text"]).casefold()
            if key and key not in seen:
                ocr_items.append({**ax_item, "text": _clean_app_name(ax_item["text"])})
                seen.add(key)
    return dict(ok=True, elements=ocr_items[:200])


@desktop
def read_screen_text(window_title="",full_screen=False):
    return dict(ok=True,text="\n".join(e["text"] for e in labels(window_title))[:16000])


_AX_ROLES = {
    "AXButton", "AXMenuItem", "AXLink", "AXCheckBox", "AXRadioButton",
    "AXPopUpButton", "AXTextField", "AXTextArea", "AXSearchField",
    "AXComboBox", "AXTab", "AXStaticText", "AXCell", "AXGroup",
}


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
                    nm = _clean_app_name(str(p.localizedName()))
                    if _matches_target(clean, nm):
                        target_app = p
                        break
        if target_app is None:
            _, front_pid, _ = _frontmost_app_info(AppKit)
            if front_pid is not None:
                target_app = next((p for p in ws.runningApplications() if p.processIdentifier() == front_pid), None)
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
            if depth > 24 or visited >= 2000 or len(items) >= 180:
                return
            visited += 1
            _, role = ax.AXUIElementCopyAttributeValue(el, ax.kAXRoleAttribute, None)
            role_str = str(role or "")
            if role_str in _AX_ROLES:
                found_labels = []
                for attr in (
                    ax.kAXTitleAttribute,
                    ax.kAXDescriptionAttribute,
                    "AXPlaceholderValue",
                    ax.kAXValueAttribute,
                    ax.kAXHelpAttribute,
                    "AXIdentifier",
                ):
                    ea, val = ax.AXUIElementCopyAttributeValue(el, attr, None)
                    if ea == 0 and isinstance(val, str):
                        cleaned = _clean_app_name(val)
                        if 1 <= len(cleaned) <= 180:
                            found_labels.append(cleaned)
                if found_labels:
                    ep, pval = ax.AXUIElementCopyAttributeValue(el, ax.kAXPositionAttribute, None)
                    es, sval = ax.AXUIElementCopyAttributeValue(el, ax.kAXSizeAttribute, None)
                    if ep == 0 and es == 0 and pval is not None and sval is not None:
                        okp, pt = ax.AXValueGetValue(pval, ax.kAXValueCGPointType, None)
                        oks, sz = ax.AXValueGetValue(sval, ax.kAXValueCGSizeType, None)
                        too_big_container = role_str in ("AXGroup", "AXCell") and (sz.width > 720 or sz.height > 420)
                        if okp and oks and sz.width > 0 and sz.height > 0 and not too_big_container:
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


def _norm_ui_words(text: str) -> str:
    return re.sub(r"[\W_]+", " ", _clean_app_name(text)).strip().casefold()


def _strip_doc_ext(text: str) -> str:
    return re.sub(r"\s+(pdf|docx|pptx|xlsx|txt|md|csv|png|jpg|jpeg)$", "", text).strip()


def _match_ui_candidates(needle_raw: str, candidates: list[dict], occurrence: int) -> list[dict]:
    needle_clean = _clean_app_name(needle_raw)
    needle = needle_clean.casefold()
    if not needle:
        return []
    exact = [e for e in candidates if needle in _clean_app_name(e["text"]).casefold()]
    if len(exact) >= occurrence:
        return exact

    n_norm = _norm_ui_words(needle_clean)
    n_base = _strip_doc_ext(n_norm)
    n_tokens = [t for t in n_base.split() if len(t) >= 2]
    matched_ids = {id(e) for e in exact}
    fuzzy = list(exact)

    for e in candidates:
        if id(e) in matched_ids:
            continue
        raw_c = _clean_app_name(e["text"])
        has_ellipsis = raw_c.endswith(("...", "…"))
        c_clean = raw_c.rstrip(".… ").strip()
        c_norm = _norm_ui_words(c_clean)
        if not c_norm:
            continue
        c_base = _strip_doc_ext(c_norm)
        c_words = c_norm.split()
        is_hit = (
            (len(n_norm) >= 3 and n_norm in c_norm)
            or (has_ellipsis and len(c_norm) >= 5 and (n_norm.startswith(c_norm) or n_base.startswith(c_norm)))
            or (len(n_tokens) >= 2 and all(tok in c_words for tok in n_tokens))
            or (max(len(n_norm), len(c_norm)) >= 4 and difflib.SequenceMatcher(None, n_norm, c_norm).ratio() >= 0.82)
            or (n_base != n_norm and max(len(n_base), len(c_base)) >= 4 and difflib.SequenceMatcher(None, n_base, c_base).ratio() >= 0.82)
        )
        if is_hit:
            fuzzy.append(e)
            matched_ids.add(id(e))
    return fuzzy


@desktop
def click_ui_element(text,window_title="",double_click=False,occurrence=1,verify_screen=True):
    ocr_list = list(labels(window_title))
    candidates = list(ocr_list)
    matches = _match_ui_candidates(text, candidates, occurrence)
    if len(matches) < occurrence and getattr(input_gui(), "__name__", "") == "pyautogui":
        candidates = candidates + list(_ax_elements(window_title))
        matches = _match_ui_candidates(text, candidates, occurrence)
    if not 1 <= occurrence <= len(matches):
        raise ValueError("No matching visible label.")
    point = matches[occurrence-1]
    require_front(window_title)
    return mouse_action("double_click" if double_click else "click",point["x"],point["y"])


def _default_window_point(window_title: str, w: int, h: int) -> tuple[int, int]:
    try:
        _, front_pid, _ = _frontmost_app_info()
        wins = _cg_onscreen_windows()
        candidates = []
        for win in wins:
            bx, by, bw, bh = win.get("bounds", (0, 0, 0, 0))
            if bw < 120 or bh < 120:
                continue
            if window_title and _matches_target(window_title, win.get("owner", ""), [win.get("name", "")]):
                candidates.append((bw * bh, bx, by, bw, bh))
            elif front_pid is not None and win.get("pid") == front_pid:
                candidates.append((bw * bh, bx, by, bw, bh))
        if candidates:
            _, bx, by, bw, bh = max(candidates, key=lambda r: r[0])
            cx = max(0, min(w - 1, bx + bw // 2))
            cy = max(0, min(h - 1, by + bh // 2))
            return cx, cy
    except Exception:
        pass
    return w // 2, h // 2


def _scroll_region_bytes(x: int, y: int, w: int, h: int) -> bytes | None:
    try:
        img = frame()
        left = max(0, min(img.width - 10, int((x - 260) * img.width / max(1, w))))
        top = max(0, min(img.height - 10, int((y - 260) * img.height / max(1, h))))
        right = max(left + 10, min(img.width, int((x + 260) * img.width / max(1, w))))
        bottom = max(top + 10, min(img.height, int((y + 260) * img.height / max(1, h))))
        crop = img.crop((left, top, right, bottom)).convert("L").resize((96, 96))
        return crop.tobytes()
    except Exception:
        return None


def _scroll_changed(before: bytes | None, after: bytes | None) -> bool:
    if before is None or after is None or len(before) != len(after):
        return True
    changed = sum(1 for a, b in zip(before, after) if abs(a - b) >= 6)
    return changed >= 20


def _mac_quartz_scroll(amount: int, x: int, y: int, use_pixel: bool = True) -> None:
    import Quartz as q

    src = q.CGEventSourceCreate(q.kCGEventSourceStateHIDSystemState)
    move = q.CGEventCreateMouseEvent(src, q.kCGEventMouseMoved, (float(x), float(y)), q.kCGMouseButtonLeft)
    q.CGEventPost(q.kCGHIDEventTap, move)
    time.sleep(0.04)

    sign = 1 if amount > 0 else -1
    if use_pixel:
        total_px = min(960, abs(amount) * 44) if abs(amount) <= 25 else min(1200, abs(amount))
        step_px = 32
        steps = max(2, (total_px + step_px - 1) // step_px)
        rem = total_px
        for idx in range(steps):
            chunk = min(step_px, rem)
            rem -= chunk
            ev = q.CGEventCreateScrollWheelEvent(src, q.kCGScrollEventUnitPixel, 1, sign * chunk)
            q.CGEventSetIntegerValueField(ev, q.kCGScrollWheelEventIsContinuous, 1)
            phase = q.kCGScrollPhaseBegan if idx == 0 else q.kCGScrollPhaseChanged
            q.CGEventSetIntegerValueField(ev, q.kCGScrollWheelEventScrollPhase, phase)
            q.CGEventPost(q.kCGHIDEventTap, ev)
            time.sleep(0.012)
        end_ev = q.CGEventCreateScrollWheelEvent(src, q.kCGScrollEventUnitPixel, 1, 0)
        q.CGEventSetIntegerValueField(end_ev, q.kCGScrollWheelEventIsContinuous, 1)
        q.CGEventSetIntegerValueField(end_ev, q.kCGScrollWheelEventScrollPhase, q.kCGScrollPhaseEnded)
        q.CGEventPost(q.kCGHIDEventTap, end_ev)
    else:
        ticks = max(4, min(14, abs(amount) if abs(amount) <= 25 else max(4, abs(amount) // 40)))
        for _ in range(ticks):
            ev = q.CGEventCreateScrollWheelEvent(src, q.kCGScrollEventUnitLine, 1, sign * 2)
            q.CGEventPost(q.kCGHIDEventTap, ev)
            time.sleep(0.016)
    time.sleep(0.08)


@desktop
def mouse_action(action,x=None,y=None,button="left",scroll_amount=0,coordinate_space="screen",verify_screen=True,window_title=""):
    if window_title:
        require_front(window_title)
    g = input_gui()
    w, h = g.size()
    is_real_mac = getattr(g, "__name__", "") == "pyautogui"
    if x is not None or y is not None:
        if x is not None and coordinate_space == "normalized":
            x = round(x * (w - 1) / 1000)
        if y is not None and coordinate_space == "normalized":
            y = round(y * (h - 1) / 1000)
        if x is None or y is None:
            dx, dy = _default_window_point(window_title, w, h)
            x = dx if x is None else x
            y = dy if y is None else y
        if not (0 <= x < w and 0 <= y < h):
            raise ValueError("Outside primary display")
    if action=="move":
        g.moveTo(x,y,duration=.15)
    elif action=="scroll":
        amt = int(scroll_amount or 0)
        if amt == 0:
            raise ValueError("Pass a non-zero scroll_amount (negative=down, positive=up, e.g. -8 down, 8 up).")
        if x is None or y is None:
            x, y = _default_window_point(window_title, w, h)
        if not is_real_mac:
            g.scroll(amt, x=x, y=y)
            return dict(ok=True, x=x, y=y, scroll_amount=amt)
        before = _scroll_region_bytes(x, y, w, h) if verify_screen else None
        _mac_quartz_scroll(amt, x, y, use_pixel=True)
        after = _scroll_region_bytes(x, y, w, h) if verify_screen else None
        moved = _scroll_changed(before, after)
        if not moved:
            _mac_quartz_scroll(amt, x, y, use_pixel=False)
            after2 = _scroll_region_bytes(x, y, w, h) if verify_screen else None
            moved = _scroll_changed(before, after2)
        if not moved:
            return dict(
                ok=False,
                x=x,
                y=y,
                scroll_amount=amt,
                scrolled=False,
                error=(
                    "Screen under (x, y) did not move after scrolling. Focus the target app, aim (x, y) inside "
                    "its scrollable pane (in WhatsApp: x=220,y=500 for chat list, x=700,y=500 for messages), or check if already at top/bottom."
                ),
            )
        return dict(ok=True, x=x, y=y, scroll_amount=amt, scrolled=True)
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


def _ensure_app_focused(app_name: str, matched_path: Path | None = None, timeout_s: float = 1.8) -> dict:
    import AppKit
    deadline = time.monotonic() + timeout_s
    target_path_str = str(matched_path) if matched_path else ""
    reopened = False
    while time.monotonic() < deadline:
        front_name, front_pid, front_wins = _frontmost_app_info(AppKit)
        if _matches_target(app_name, front_name, front_wins):
            if not reopened and front_pid is not None:
                has_win = any(w.get("pid") == front_pid for w in _cg_onscreen_windows())
                if not has_win:
                    reopened = True
                    open_cmd = ["/usr/bin/open", target_path_str] if target_path_str else ["/usr/bin/open", "-a", front_name or app_name]
                    _ORIG_SUBPROCESS_RUN(open_cmd, check=False, timeout=5)
                    _pump_runloop(0.35)
                    continue
            return {"frontmost": front_name, "focused": True}
        ws = AppKit.NSWorkspace.sharedWorkspace()
        apps = [p for p in ws.runningApplications() if p.activationPolicy() == 0]
        candidate = None
        for p in apps:
            if target_path_str and hasattr(p, "bundleURL") and p.bundleURL() and str(p.bundleURL().path()) == target_path_str:
                candidate = p
                break
            if _matches_target(app_name, str(p.localizedName())):
                candidate = p
                break
        if candidate is not None and _activate_app(candidate, AppKit):
            front_name, _, _ = _frontmost_app_info(AppKit)
            return {"frontmost": front_name, "focused": True}
        _pump_runloop(0.1)
    front_name, _, front_wins = _frontmost_app_info(AppKit)
    return {"frontmost": front_name, "focused": _matches_target(app_name, front_name, front_wins)}


@desktop
def open_app_or_file(target,verify_screen=True):
    target = _clean_app_name(target)
    parsed = urlsplit(target)
    pane_url = _SETTINGS_PANES.get(target.casefold())
    ws_prefix = "/data/college_workspace"
    is_app_launch = False
    requested_app = ""
    matched_path: Path | None = None

    if (parsed.scheme in ("http", "https") and parsed.hostname) or target.casefold().startswith("x-apple.systempreferences:"):
        args = [target]
    elif pane_url:
        args = [pane_url]
    elif target.casefold().endswith(".app") and "/" not in target and ".." not in target:
        app_name = target[:-4].strip()
        requested_app = _APP_ALIASES.get(app_name.casefold(), app_name)
        args = ["-a", requested_app]
        is_app_launch = True
    elif _looks_like_web_target(target):
        args = [f"https://{target}"]
    elif (shot_target := _resolve_screenshot_target(target)) is not None:
        args = [str(shot_target)]
    elif (
        target.casefold() in _WS_ALIASES
        or (target.casefold() in _WS_SUBFOLDER_ALIASES and (workspace.root() / _WS_SUBFOLDER_ALIASES[target.casefold()]).is_dir())
        or target == ws_prefix
        or target.startswith(ws_prefix + "/")
        or (("/" in target or "." in target) and target.casefold() != "zoom.us")
    ):
        if target.casefold() in _WS_ALIASES:
            ws_target = "."
        elif target.casefold() in _WS_SUBFOLDER_ALIASES:
            ws_target = _WS_SUBFOLDER_ALIASES[target.casefold()]
        elif target == ws_prefix or target.startswith(ws_prefix + "/"):
            ws_target = target[len(ws_prefix):].lstrip("/") or "."
        else:
            ws_target = target
        path = workspace.resolve(ws_target)
        if not (path.is_dir() or (path.is_file() and path.suffix.lower() in _OPEN_DOC_EXTS)):
            raise ValueError("Choose a workspace document or folder.")
        args = [str(path)]
    elif target and not target.startswith("-"):
        requested_app = _APP_ALIASES.get(target.casefold(), target)
        args = ["-a", requested_app]
        is_app_launch = True
    else:
        raise ValueError("Invalid app name")

    opened_label = args[-1]
    try:
        subprocess.run(["/usr/bin/open", *args], check=True, timeout=10)
    except subprocess.CalledProcessError as exc:
        if not is_app_launch:
            raise ValueError(f"Could not open '{target}': {exc}") from exc
        stem, bundle_path, close = _find_installed_app_bundle(requested_app)
        if bundle_path is None:
            hint = f" Similar installed apps: {', '.join(close)}." if close else ""
            raise ValueError(
                f"Application '{requested_app}' is not installed on this Mac.{hint} "
                "For web services, call open_app_or_file with an HTTPS URL (e.g. 'open.spotify.com')."
            ) from exc
        subprocess.run(["/usr/bin/open", str(bundle_path)], check=True, timeout=10)
        matched_path = bundle_path
        requested_app = stem
        opened_label = stem

    _pump_runloop(0.25)
    extra: dict = {}
    if _is_real_mac_runtime():
        if is_app_launch and requested_app:
            extra = _ensure_app_focused(requested_app, matched_path=matched_path)
        else:
            front_name, _, _ = _frontmost_app_info()
            if front_name:
                extra = {"frontmost": front_name}
    return dict(ok=True, target=target, opened=opened_label, **extra)


def _activate_app(app, app_module):
    if hasattr(app, "isHidden") and hasattr(app, "unhide") and app.isHidden():
        try:
            app.unhide()
        except Exception:
            pass
    ok = bool(app.activateWithOptions_(app_module.NSApplicationActivateIgnoringOtherApps))
    if not hasattr(app, "isActive"):
        return ok
    pid = app.processIdentifier() if hasattr(app, "processIdentifier") else None
    real_mac = _is_real_mac_runtime() and not _is_fake_appkit(app_module)

    def _is_now_front() -> bool:
        if real_mac and pid is not None:
            _, fpid = _lsappinfo_frontmost()
            if fpid is not None:
                return fpid == pid
        return bool(app.isActive())

    for _ in range(10):
        _pump_runloop(0.05)
        if _is_now_front():
            return True

    bundle_path = ""
    if hasattr(app, "bundleURL") and app.bundleURL():
        try:
            bundle_path = str(app.bundleURL().path() or "")
        except Exception:
            bundle_path = ""
    name = _clean_app_name(str(app.localizedName()))
    open_args = ["/usr/bin/open", bundle_path] if bundle_path else (["/usr/bin/open", "-a", name] if name else None)
    if open_args:
        subprocess.run(open_args, check=False, timeout=5)
        for _ in range(14):
            _pump_runloop(0.05)
            if _is_now_front():
                return True
    return _is_now_front()


def _find_running_app(window_title: str, apps: list, allow_front_if_empty: bool = False, app_module=None):
    clean = _clean_app_name(window_title)
    if not clean:
        if not allow_front_if_empty:
            return []
        front_name, front_pid, _ = _frontmost_app_info(app_module)
        if front_pid is not None:
            by_pid = [p for p in apps if hasattr(p, "processIdentifier") and p.processIdentifier() == front_pid]
            if by_pid:
                return by_pid
        if front_name:
            by_name = [p for p in apps if _clean_app_name(str(p.localizedName())).casefold() == front_name.casefold()]
            if by_name:
                return by_name
        non_finder = [p for p in apps if _clean_app_name(str(p.localizedName())) != "Finder"]
        return non_finder[:1] or apps[:1]

    wanted = _APP_ALIASES.get(clean.casefold(), clean).casefold()
    exact = [p for p in apps if wanted == _clean_app_name(str(p.localizedName())).casefold()]
    if exact:
        return exact
    sub_matches = [
        p for p in apps
        if clean.casefold() in _clean_app_name(str(p.localizedName())).casefold()
        or wanted in _clean_app_name(str(p.localizedName())).casefold()
    ]
    if len(sub_matches) == 1:
        return sub_matches
    composite = [p for p in apps if _matches_target(clean, str(p.localizedName()))]
    if composite:
        return composite
    for w in _cg_onscreen_windows():
        if _matches_target(clean, w.get("owner", ""), [w.get("name", "")]):
            pid = w.get("pid")
            by_pid = [p for p in apps if hasattr(p, "processIdentifier") and p.processIdentifier() == pid]
            if by_pid:
                return by_pid
    return sub_matches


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
    matches = _find_running_app(
        window_title,
        apps,
        allow_front_if_empty=action in ("focus", "close", "minimize", "maximize"),
        app_module=a,
    )
    if len(matches) < 1:
        raise ValueError("Specify one exact app name from list.")
    app = matches[0]
    if action=="focus":
        if not _activate_app(app, a):
            raise ValueError("Could not focus app.")
        return dict(ok=True)
    if hasattr(app, "isActive"):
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
