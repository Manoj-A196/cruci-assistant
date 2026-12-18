"""APScheduler proactive owner call reminder & deadline watcher service."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.date import DateTrigger

from backend.database import (
    create_reminder,
    list_reminders,
    log_activity,
    update_reminder_status,
)
from backend.services.phone_caller import place_owner_call

_scheduler: AsyncIOScheduler | None = None


async def _fire_reminder(rem_id: str, title: str, message_to_speak: str, phone_number: str) -> None:
    log_activity("scheduler", "reminder_triggered", {"id": rem_id, "title": title})
    res = await place_owner_call(
        reason=f"Reminder: {title}",
        spoken_brief=message_to_speak,
        to_number=phone_number,
    )
    update_reminder_status(rem_id, "called" if res.get("ok") else "call_failed")


def init_scheduler() -> AsyncIOScheduler:
    """Start AsyncIOScheduler and reload any still-future persisted reminders."""
    global _scheduler
    if _scheduler is None:
        _scheduler = AsyncIOScheduler()
        _scheduler.start()
        now = datetime.now().astimezone()
        for rem in list_reminders(status="scheduled"):
            try:
                run_dt = datetime.fromisoformat(rem["remind_at_iso"])
                if run_dt.tzinfo is None:
                    run_dt = run_dt.astimezone()
                if run_dt > now:
                    _scheduler.add_job(
                        _fire_reminder,
                        trigger=DateTrigger(run_date=run_dt),
                        args=[
                            rem["id"],
                            rem["title"],
                            rem["message_to_speak"],
                            rem.get("phone_number", ""),
                        ],
                        id=f"rem_{rem['id']}",
                        replace_existing=True,
                    )
            except Exception:
                continue
    return _scheduler


def shutdown_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None


async def schedule_reminder_call(
    title: str,
    message_to_speak: str,
    remind_at_iso: str,
    phone_number: str = "",
) -> dict[str, Any]:
    """Persist a reminder and schedule APScheduler to call the owner at that time."""
    try:
        run_dt = datetime.fromisoformat(remind_at_iso)
        if run_dt.tzinfo is None:
            run_dt = run_dt.astimezone()
    except ValueError as exc:
        return {"ok": False, "error": f"Invalid ISO datetime '{remind_at_iso}': {exc}"}

    rem = create_reminder(
        title=title,
        message_to_speak=message_to_speak,
        remind_at_iso=run_dt.isoformat(),
        phone_number=phone_number,
    )
    sched = init_scheduler()
    sched.add_job(
        _fire_reminder,
        trigger=DateTrigger(run_date=run_dt),
        args=[rem["id"], title, message_to_speak, phone_number],
        id=f"rem_{rem['id']}",
        replace_existing=True,
    )
    log_activity("scheduler", "reminder_scheduled", rem)
    return {"ok": True, "reminder": rem}
