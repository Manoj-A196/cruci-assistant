"""Unified tool schema declarations and async execution dispatcher for CRUCI."""

from __future__ import annotations

import asyncio
import inspect
from typing import Any, Callable

from google.genai import types

from backend.database import log_activity
from backend.tools import browser_tools, call_tools, college_tools, pc_tools

# Callback hook set by UI/WebSocket hub to broadcast live tool events & screenshots
_EVENT_BROADCAST_CB: Callable[[dict[str, Any]], Any] | None = None


def set_event_broadcaster(cb: Callable[[dict[str, Any]], Any] | None) -> None:
    global _EVENT_BROADCAST_CB
    _EVENT_BROADCAST_CB = cb


async def _emit_event(event: dict[str, Any]) -> None:
    if _EVENT_BROADCAST_CB is None:
        return
    try:
        res = _EVENT_BROADCAST_CB(event)
        if inspect.isawaitable(res):
            await res
    except Exception:
        pass


TOOL_MAP: dict[str, Callable[..., Any]] = {
    # Mac Control
    "get_system_status": pc_tools.get_system_status,
    "capture_screenshot": pc_tools.capture_screenshot,
    "read_screen_text": pc_tools.read_screen_text,
    "mouse_action": pc_tools.mouse_action,
    "click_ui_element": pc_tools.click_ui_element,
    "list_ui_elements": pc_tools.list_ui_elements,
    "keyboard_action": pc_tools.keyboard_action,
    "list_directory": pc_tools.list_directory,
    "read_text_file": pc_tools.read_text_file,
    "write_text_file": pc_tools.write_text_file,
    "search_files": pc_tools.search_files,
    "open_app_or_file": pc_tools.open_app_or_file,
    "manage_window": pc_tools.manage_window,
    "clipboard_action": pc_tools.clipboard_action,
    "run_powershell": pc_tools.run_powershell,
    # Browser & Research
    "web_search": browser_tools.web_search,
    "fetch_webpage": browser_tools.fetch_webpage,
    "browser_automate": browser_tools.browser_automate,
    # College Suite
    "create_word_document": college_tools.create_word_document,
    "create_powerpoint": college_tools.create_powerpoint,
    "create_pdf_document": college_tools.create_pdf_document,
    "read_pdf_document": college_tools.read_pdf_document,
    "run_python_code": college_tools.run_python_code,
    "manage_college_tracker": college_tools.manage_college_tracker,
    # Calling & Persistent Autonomous Tasks
    "call_owner_now": call_tools.call_owner_now,
    "schedule_owner_call_reminder": call_tools.schedule_owner_call_reminder,
    "list_scheduled_calls": call_tools.list_scheduled_calls,
    "start_background_task": call_tools.start_background_task,
    "get_background_tasks": call_tools.get_background_tasks,
}


def get_gemini_tools(
    include_background_launcher: bool = True,
    live_blocking: bool = False,
) -> list[types.Tool]:
    """Build Gemini FunctionDeclarations for Live API and Autonomous Agent."""
    decls: list[types.FunctionDeclaration] = [
        types.FunctionDeclaration(
            name="get_system_status",
            description="Get Mac CPU, RAM, disk, battery, resolution, and top processes.",
            parameters={"type": "OBJECT", "properties": {}},
        ),
        types.FunctionDeclaration(
            name="capture_screenshot",
            description="Capture a Mac screenshot, save a PNG file to the Mac's Screenshots folder when save_file=true (default), and return saved_path plus OCR text.",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "max_width": {"type": "INTEGER", "description": "Max width px (default 1280)"},
                    "save_file": {"type": "BOOLEAN", "description": "Save PNG file to the Mac's Screenshots folder (default true). Pass false when inspecting silently."},
                },
            },
        ),
        types.FunctionDeclaration(
            name="read_screen_text",
            description="Read visible text and coordinates via macOS OCR.",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "window_title": {"type": "STRING", "description": "Optional Mac app or window title (e.g. 'WhatsApp', 'Brave Browser', or omit for active window). Never pass a button/contact name."},
                    "full_screen": {"type": "BOOLEAN", "description": "Scan full desktop"},
                },
            },
        ),
        types.FunctionDeclaration(
            name="click_ui_element",
            description="Click visible UI button/contact/tab/link by text (UIA + OCR); prefer over mouse_action.",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "text": {"type": "STRING", "description": "Visible label text to click"},
                    "window_title": {"type": "STRING", "description": "Optional Mac app or window title (e.g. 'WhatsApp', 'Brave Browser', or omit for active window). Never pass a button/contact name."},
                    "double_click": {"type": "BOOLEAN", "description": "Double-click"},
                    "occurrence": {"type": "INTEGER", "description": "1-based match index"},
                },
                "required": ["text"],
            },
        ),
        types.FunctionDeclaration(
            name="list_ui_elements",
            description="List visible UI controls and labels in active or named window.",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "window_title": {"type": "STRING", "description": "Optional Mac app or window title (e.g. 'WhatsApp', 'Brave Browser', or omit for active window)."},
                },
            },
        ),
        types.FunctionDeclaration(
            name="mouse_action",
            description=(
                "Control mouse: move, click, double_click, right_click, scroll. Prefer click_ui_element for clicking. "
                "For scroll: always pass non-zero scroll_amount (negative down like -8, positive up like 8) and point x,y over the scrollable pane "
                "(WhatsApp chat list: x=220,y=500; WhatsApp chat messages: x=700,y=500 with coordinate_space='normalized'). Check scrolled=true."
            ),
            parameters={
                "type": "OBJECT",
                "properties": {
                    "action": {
                        "type": "STRING",
                        "description": "move, click, double_click, right_click, scroll",
                    },
                    "x": {"type": "INTEGER", "description": "X (0-1000 normalized or screen px)"},
                    "y": {"type": "INTEGER", "description": "Y (0-1000 normalized or screen px)"},
                    "coordinate_space": {
                        "type": "STRING",
                        "description": "'normalized' (0-1000) or 'screen'",
                    },
                    "button": {"type": "STRING", "description": "left or right"},
                    "scroll_amount": {"type": "INTEGER", "description": "Non-zero integer: positive=up (e.g. 8), negative=down (e.g. -8)"},
                    "window_title": {"type": "STRING", "description": "Optional Mac app name (e.g. 'WhatsApp', 'Brave Browser') to focus before scrolling/clicking"},
                },
                "required": ["action"],
            },
        ),
        types.FunctionDeclaration(
            name="keyboard_action",
            description="Type text, paste Unicode/Tamil text via clipboard, press a key, or trigger a hotkey like command+c.",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "action": {
                        "type": "STRING",
                        "description": "One of: type, paste_text, press, hotkey",
                    },
                    "text": {"type": "STRING", "description": "Text to type/paste or key/hotkey string like 'command+s'"},
                    "keys": {
                        "type": "ARRAY",
                        "items": {"type": "STRING"},
                        "description": "List of keys for hotkey, e.g. ['ctrl', 'shift', 'esc']",
                    },
                },
                "required": ["action"],
            },
        ),
        types.FunctionDeclaration(
            name="list_directory",
            description="List files and subdirectories in a macOS path (defaults to CollegeWorkspace).",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "path": {"type": "STRING", "description": "Directory path (relative or absolute)"},
                },
            },
        ),
        types.FunctionDeclaration(
            name="read_text_file",
            description="Read contents of a text/code/markdown file on the Mac.",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "path": {"type": "STRING", "description": "File path to read"},
                    "max_chars": {"type": "INTEGER", "description": "Max characters (default 16000)"},
                },
                "required": ["path"],
            },
        ),
        types.FunctionDeclaration(
            name="write_text_file",
            description="Write or append text/code to a file on the Mac.",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "path": {"type": "STRING", "description": "File path to write"},
                    "content": {"type": "STRING", "description": "Full text content"},
                    "append": {"type": "BOOLEAN", "description": "Append instead of overwrite"},
                },
                "required": ["path", "content"],
            },
        ),
        types.FunctionDeclaration(
            name="search_files",
            description="Search files matching a glob pattern inside a macOS folder.",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "root_path": {"type": "STRING", "description": "Folder to search in"},
                    "pattern": {"type": "STRING", "description": "Glob pattern like '*.pdf' or '*notes*'"},
                },
            },
        ),
        types.FunctionDeclaration(
            name="open_app_or_file",
            description="Open a Mac/Dock app by name (e.g. 'WhatsApp', 'YouTube', 'Brave Browser', 'System Settings', 'screenshots', 'latest screenshot'), a workspace document, or a website URL/domain (e.g. 'https://youtube.com', 'zomato.com') in the default browser.",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "target": {"type": "STRING", "description": "App name, workspace file path, or website URL/domain"},
                },
                "required": ["target"],
            },
        ),
        types.FunctionDeclaration(
            name="manage_window",
            description="List, focus, close, minimize, or maximize an open macOS desktop window safely by title/app name (e.g. close 'Settings', focus 'WhatsApp', list open windows). Always prefer this over Alt+F4 when closing or switching apps.",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "action": {
                        "type": "STRING",
                        "description": "One of: list, focus, close, minimize, minimize_all, maximize",
                    },
                    "window_title": {
                        "type": "STRING",
                        "description": "Optional window title or app/process name (e.g. 'Settings', 'Spotify', 'WhatsApp', 'Chrome')",
                    },
                },
                "required": ["action"],
            },
        ),
        types.FunctionDeclaration(
            name="clipboard_action",
            description="Read ('get') or copy ('set') text on the macOS clipboard.",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "action": {"type": "STRING", "description": "get or set"},
                    "text": {"type": "STRING", "description": "Text to copy when action is set"},
                },
                "required": ["action"],
            },
        ),
        types.FunctionDeclaration(
            name="run_powershell",
            description="Run a macOS PowerShell command in the workspace and capture output.",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "command": {"type": "STRING", "description": "PowerShell command"},
                    "timeout_seconds": {"type": "INTEGER", "description": "Timeout (default 30)"},
                    "working_dir": {"type": "STRING", "description": "Optional working directory"},
                },
                "required": ["command"],
            },
        ),
        types.FunctionDeclaration(
            name="web_search",
            description="Search the web for college research, documentation, news, or facts.",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "query": {"type": "STRING", "description": "Search query"},
                    "max_results": {"type": "INTEGER", "description": "Max results (default 6)"},
                },
                "required": ["query"],
            },
        ),
        types.FunctionDeclaration(
            name="fetch_webpage",
            description="Fetch a webpage URL and extract its readable text and links.",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "url": {"type": "STRING", "description": "HTTP/HTTPS URL"},
                },
                "required": ["url"],
            },
        ),
        types.FunctionDeclaration(
            name="browser_automate",
            description="Automate Chrome/Edge browser to open portals, click buttons, fill forms, extract text, and capture screenshots.",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "actions": {
                        "type": "ARRAY",
                        "description": "List of steps: goto(url), click(selector), fill(selector,value), press(selector,key), wait(ms), extract_text(selector), screenshot(name)",
                        "items": {
                            "type": "OBJECT",
                            "properties": {
                                "type": {"type": "STRING"},
                                "url": {"type": "STRING"},
                                "selector": {"type": "STRING"},
                                "value": {"type": "STRING"},
                                "key": {"type": "STRING"},
                                "ms": {"type": "INTEGER"},
                                "name": {"type": "STRING"},
                            },
                            "required": ["type"],
                        },
                    },
                    "headless": {"type": "BOOLEAN", "description": "Run invisibly (false shows window on Mac)"},
                },
                "required": ["actions"],
            },
        ),
        types.FunctionDeclaration(
            name="create_word_document",
            description="Create a formatted Word (.docx) college assignment, lab report, or essay in CollegeWorkspace/Documents.",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "filename": {"type": "STRING", "description": "Output filename e.g. ai_assignment.docx"},
                    "title": {"type": "STRING", "description": "Document title"},
                    "subtitle": {"type": "STRING", "description": "Optional subtitle or student/course info"},
                    "author": {"type": "STRING", "description": "Author name"},
                    "sections": {
                        "type": "ARRAY",
                        "description": "Sections with heading, body, and bullets",
                        "items": {
                            "type": "OBJECT",
                            "properties": {
                                "heading": {"type": "STRING"},
                                "body": {"type": "STRING"},
                                "bullets": {"type": "ARRAY", "items": {"type": "STRING"}},
                            },
                        },
                    },
                },
                "required": ["filename", "title", "sections"],
            },
        ),
        types.FunctionDeclaration(
            name="create_powerpoint",
            description="Create a styled 16:9 PowerPoint (.pptx) seminar/project presentation in CollegeWorkspace/Presentations.",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "filename": {"type": "STRING", "description": "Output filename e.g. seminar.pptx"},
                    "title": {"type": "STRING", "description": "Title slide heading"},
                    "subtitle": {"type": "STRING", "description": "Title slide subtitle"},
                    "slides": {
                        "type": "ARRAY",
                        "items": {
                            "type": "OBJECT",
                            "properties": {
                                "title": {"type": "STRING"},
                                "bullets": {"type": "ARRAY", "items": {"type": "STRING"}},
                                "notes": {"type": "STRING"},
                            },
                            "required": ["title", "bullets"],
                        },
                    },
                },
                "required": ["filename", "title", "slides"],
            },
        ),
        types.FunctionDeclaration(
            name="create_pdf_document",
            description="Create a clean formatted PDF (.pdf) study notes or submission file in CollegeWorkspace/PDFs.",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "filename": {"type": "STRING", "description": "Output filename e.g. unit1_notes.pdf"},
                    "title": {"type": "STRING", "description": "Document title"},
                    "subtitle": {"type": "STRING", "description": "Optional subtitle"},
                    "sections": {
                        "type": "ARRAY",
                        "items": {
                            "type": "OBJECT",
                            "properties": {
                                "heading": {"type": "STRING"},
                                "body": {"type": "STRING"},
                                "bullets": {"type": "ARRAY", "items": {"type": "STRING"}},
                            },
                        },
                    },
                },
                "required": ["filename", "title", "sections"],
            },
        ),
        types.FunctionDeclaration(
            name="read_pdf_document",
            description="Extract text from a PDF file (textbooks, question papers, notes).",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "file_path": {"type": "STRING", "description": "Path to PDF"},
                    "max_pages": {"type": "INTEGER", "description": "Max pages to extract (default 15)"},
                },
                "required": ["file_path"],
            },
        ),
        types.FunctionDeclaration(
            name="run_python_code",
            description="Write and run a Python script for college coding labs, math, or data analysis.",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "code": {"type": "STRING", "description": "Python source code"},
                    "filename": {"type": "STRING", "description": "Script filename (default lab_script.py)"},
                },
                "required": ["code"],
            },
        ),
        types.FunctionDeclaration(
            name="manage_college_tracker",
            description="Add, list, update, or delete college assignments, exams, and deadlines.",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "action": {"type": "STRING", "description": "add, list, update, or delete"},
                    "course": {"type": "STRING", "description": "Course/subject name"},
                    "title": {"type": "STRING", "description": "Assignment/exam title"},
                    "due_date": {"type": "STRING", "description": "Due date/time string"},
                    "status": {"type": "STRING", "description": "pending, in_progress, or completed"},
                    "notes": {"type": "STRING", "description": "Notes"},
                    "file_path": {"type": "STRING", "description": "Related file path"},
                    "item_id": {"type": "STRING", "description": "ID when updating/deleting"},
                },
                "required": ["action"],
            },
        ),
        types.FunctionDeclaration(
            name="call_owner_now",
            description="Immediately place a real outbound phone call to the owner's mobile number.",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "reason": {"type": "STRING", "description": "Short reason for calling"},
                    "spoken_brief": {"type": "STRING", "description": "What CRUCI should say when the owner picks up"},
                    "to_number": {"type": "STRING", "description": "Optional phone override in E.164 format e.g. +91..."},
                },
                "required": ["reason"],
            },
        ),
        types.FunctionDeclaration(
            name="schedule_owner_call_reminder",
            description="Schedule a future outbound phone call reminder to the owner (using delay_minutes or remind_at_iso).",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "title": {"type": "STRING", "description": "Short reminder label"},
                    "message_to_speak": {"type": "STRING", "description": "Message CRUCI should speak on the call"},
                    "delay_minutes": {"type": "NUMBER", "description": "Minutes from now to call"},
                    "remind_at_iso": {"type": "STRING", "description": "Exact ISO timestamp e.g. 2026-12-16T21:00:00+05:30"},
                    "phone_number": {"type": "STRING", "description": "Optional phone override"},
                },
                "required": ["title", "message_to_speak"],
            },
        ),
        types.FunctionDeclaration(
            name="list_scheduled_calls",
            description="List upcoming and past scheduled owner phone calls.",
            parameters={"type": "OBJECT", "properties": {}},
        ),
        types.FunctionDeclaration(
            name="get_background_tasks",
            description="List persistent background autonomous tasks and their status/results.",
            parameters={"type": "OBJECT", "properties": {}},
        ),
    ]

    if include_background_launcher:
        decls.append(
            types.FunctionDeclaration(
                name="start_background_task",
                description="Dispatch a complex multi-step assignment, research, or Mac automation task to run autonomously in the background and optionally call the owner when finished.",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "title": {"type": "STRING", "description": "Short task title"},
                        "prompt": {"type": "STRING", "description": "Full detailed instructions for the autonomous worker"},
                        "call_on_complete": {"type": "BOOLEAN", "description": "Call owner phone upon completion (default false, only on explicit request)"},
                    },
                    "required": ["title", "prompt"],
                },
            )
        )

    from backend.services.assistant_hub import declarations
    decls = [d for d in decls if d.name not in {"run_powershell","run_python_code"}]
    decls.extend(declarations())
    if live_blocking and hasattr(types, "Behavior"):
        for d in decls:
            d.behavior = types.Behavior.BLOCKING

    return [types.Tool(function_declarations=decls)]


def compact_tool_result(res: dict[str, Any], max_str: int = 3500) -> dict[str, Any]:
    """Strip empty fields and cap huge strings/arrays to keep LLM tool-loop prompts token-efficient."""
    out: dict[str, Any] = {}
    for k, v in (res or {}).items():
        if k.startswith("_") or v is None or v == "" or v == []:
            continue
        if isinstance(v, str) and len(v) > max_str:
            out[k] = v[:max_str] + "...[truncated]"
        elif isinstance(v, list) and len(v) > 40:
            out[k] = v[:40]
        else:
            out[k] = v
    return out


async def execute_tool(
    name: str,
    args: dict[str, Any] | None = None,
    channel: str = "live",
) -> dict[str, Any]:
    """Execute a named tool safely, log activity, and broadcast UI telemetry."""
    from backend.services import pc_bridge

    args = dict(args or {})
    from backend.services import assistant_hub as hub
    if channel=="phone" and name not in ("system_health", "get_system_status"):
        return {"ok":False,"error":"Use the unlocked dashboard for private actions."}
    if channel=="google" and name not in hub.GOOGLE:
        return {"ok":False,"error":"Private Google session only."}
    if name in hub.SCHEMAS or name in hub.LEGACY:
        res=await hub.invoke(name,args,channel)
        if channel!="google":
            await _emit_event({"type":"tool_result","tool":name,"channel":channel,
                "status":res.get("status","ok" if res.get("ok") else "error"),"result":public_receipt(res)})
        return res
    if name in ("run_powershell","run_python_code"):
        return {"ok":False,"error":"Arbitrary code is disabled for assistant sessions."}
    if name=="read_pdf_document":
        from backend.tools.workspace import resolve
        try:resolve(args.get("path") or args.get("file_path") or "")
        except (ValueError,OSError):return {"ok":False,"error":"Use an approved workspace PDF."}
    fn = TOOL_MAP.get(name)
    if fn is None:
        return {"ok": False, "error": f"Unknown tool: {name}"}

    await _emit_event({"type": "tool_start", "channel": channel, "tool": name, "args": {}})

    try:
        if pc_bridge.should_route_tool(name):
            rpc_timeout = 130.0 if name in ("run_powershell", "browser_automate") else 35.0
            result = await pc_bridge.call_remote_tool(name, args, timeout_s=rpc_timeout)
        elif not pc_bridge.local_desktop_available() and name in pc_bridge.REMOTE_DESKTOP_ONLY_TOOLS:
            result = pc_tools._desktop_unavailable(name)
        elif inspect.iscoroutinefunction(fn):
            result = await fn(**args)
        else:
            result = await asyncio.to_thread(fn, **args)
    except TypeError as exc:
        result = {"ok": False, "error": f"Invalid arguments for {name}: {exc}"}
    except Exception as exc:
        result = {"ok": False, "error": f"Tool {name} failed: {exc}"}

    # Keep base64 screenshot payload out of tool JSON history, emit image URL to UI instead
    safe_result = dict(result) if isinstance(result, dict) else {"result": result}
    raw_b64 = safe_result.pop("base64_jpeg", None)

    status = "ok" if safe_result.get("ok", True) else "error"
    await asyncio.to_thread(
        log_activity,
        channel=channel,
        action=name,
        details={"result": public_receipt(safe_result)},
        status=status,
        async_fs=True,
    )

    event_payload: dict[str, Any] = {
        "type": "tool_result",
        "channel": channel,
        "tool": name,
        "status": status,
        "result": public_receipt(safe_result),
    }
    if status == "ok":
        if raw_b64:
            event_payload["screenshot_b64"] = raw_b64
            if safe_result.get("original_resolution"):
                event_payload["original_resolution"] = safe_result["original_resolution"]
        if safe_result.get("saved_path"):
            event_payload["saved_path"] = safe_result["saved_path"]
        if safe_result.get("saved_name"):
            event_payload["saved_name"] = safe_result["saved_name"]
    await _emit_event(event_payload)

    # Return small screenshot_b64 inside special key only if caller wants to attach image frame
    if raw_b64:
        safe_result["_attach_jpeg_b64"] = raw_b64
    return safe_result


def public_receipt(result):
    """Only explicitly allowed, non-content metadata crosses the telemetry boundary."""
    out={"ok":bool(result.get("ok",True))}
    if result.get("status") in ("queued","pending","running","verified","failed","cancelled","uncertain"):
        out["status"]=result["status"]
    return out
