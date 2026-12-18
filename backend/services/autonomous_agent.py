"""Autonomous multi-step background agent runner (ChatGPT CRUCI Persistent Mode)."""

from __future__ import annotations

import asyncio
from typing import Any

from backend.services.llm_router import run_agentic_turn

from backend.config import build_system_instruction, get_effective_runtime_config
from backend.database import add_chat_message, create_task, log_activity, update_task
from backend.services.phone_caller import broadcast_ui_event, place_owner_call
from backend.tools.registry import _emit_event

_RUNNING_TASKS: dict[str, asyncio.Task] = {}


async def _run_agent_loop(task_id: str, title: str, prompt: str, call_on_complete: bool) -> None:
    cfg = get_effective_runtime_config()
    update_task(task_id, "running", "Agent working on steps...")
    await _emit_event({"type": "task_update", "task_id": task_id, "title": title, "status": "running"})

    try:
        result = await run_agentic_turn(
            build_system_instruction(cfg["prefs"], mode="agent"),
            [{"role": "user", "content": prompt}], channel="agent",
            include_background_launcher=False, max_steps=18, cfg=cfg)
        if not result["ok"]:
            raise RuntimeError(result["reply"])
        final_summary = result["reply"]
        if any(t["result"].get("status")=="pending" for t in result.get("tool_events",[])):
            update_task(task_id, "waiting", final_summary)
            await _emit_event({"type":"task_update","task_id":task_id,"title":title,"status":"waiting","summary":final_summary})
            return
        update_task(task_id, "completed", final_summary)
        log_activity("agent", "task_completed", {"task_id": task_id, "title": title})
        saved = add_chat_message(
            role="cruci",
            content=f"[Background Task Done: {title}]\n{final_summary}",
            channel="agent",
        )
        await broadcast_ui_event({"type": "sync_message", "message": saved})
        await _emit_event(
            {
                "type": "task_update",
                "task_id": task_id,
                "title": title,
                "status": "completed",
                "summary": final_summary,
            }
        )

        if (
            call_on_complete
            and cfg["prefs"].proactive_call_on_task_done
            and (cfg["call_provider"] == "internet" or cfg["owner_phone_number"])
        ):
            spoken = f"Hi! Your background task '{title}' is completed. Summary: {final_summary[:280]}"
            await place_owner_call(reason=f"Task done: {title}", spoken_brief=spoken)

    except Exception as exc:
        err = f"Background task failed: {exc}"
        update_task(task_id, "failed", err)
        log_activity("agent", "task_failed", {"task_id": task_id, "error": str(exc)}, status="error")
        await _emit_event(
            {
                "type": "task_update",
                "task_id": task_id,
                "title": title,
                "status": "failed",
                "summary": err,
            }
        )
    finally:
        _RUNNING_TASKS.pop(task_id, None)


async def launch_background_task(
    title: str,
    prompt: str,
    call_on_complete: bool = False,
) -> dict[str, Any]:
    """Queue and start an autonomous multi-step background job."""
    task_row = create_task(title=title, prompt=prompt, call_on_complete=call_on_complete)
    task_id = task_row["id"]
    bg_task = asyncio.create_task(_run_agent_loop(task_id, title, prompt, call_on_complete))
    _RUNNING_TASKS[task_id] = bg_task
    return {"ok": True, "task": task_row}
