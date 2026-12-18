"""Tools allowing CRUCI to call the owner, schedule call reminders, and launch persistent tasks."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from backend.database import list_reminders, list_tasks


async def call_owner_now(
    reason: str,
    spoken_brief: str = "",
    to_number: str = "",
) -> dict[str, Any]:
    """Place an outbound phone call to the owner's mobile number right now."""
    from backend.services.phone_caller import place_owner_call

    return await place_owner_call(
        reason=reason,
        spoken_brief=spoken_brief or reason,
        to_number=to_number,
    )


async def schedule_owner_call_reminder(
    title: str,
    message_to_speak: str,
    delay_minutes: float = 0,
    remind_at_iso: str = "",
    phone_number: str = "",
) -> dict[str, Any]:
    """Schedule a future outbound phone call reminder to the owner."""
    from backend.services.scheduler import schedule_reminder_call

    if delay_minutes and delay_minutes > 0:
        target_dt = datetime.now().astimezone() + timedelta(minutes=float(delay_minutes))
        iso_time = target_dt.isoformat()
    elif remind_at_iso.strip():
        iso_time = remind_at_iso.strip()
    else:
        return {
            "ok": False,
            "error": "Provide either delay_minutes (> 0) or remind_at_iso (ISO datetime string).",
        }

    return await schedule_reminder_call(
        title=title,
        message_to_speak=message_to_speak,
        remind_at_iso=iso_time,
        phone_number=phone_number,
    )


async def list_scheduled_calls() -> dict[str, Any]:
    """List scheduled and completed reminder calls."""
    return {"ok": True, "reminders": list_reminders()}


async def start_background_task(
    title: str,
    prompt: str,
    call_on_complete: bool = False,
) -> dict[str, Any]:
    """
    Launch an autonomous multi-step background job (Persistent Mode) and optionally
    call the owner's phone as soon as the job finishes.
    """
    from backend.services.autonomous_agent import launch_background_task

    return await launch_background_task(
        title=title,
        prompt=prompt,
        call_on_complete=call_on_complete,
    )


async def get_background_tasks() -> dict[str, Any]:
    """Check status and results of background autonomous jobs."""
    return {"ok": True, "tasks": list_tasks(limit=20)}
