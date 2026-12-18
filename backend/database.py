"""Cloud Firestore (primary when configured) + SQLite fallback persistence layer for CRUCI."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from backend.config import BASE_DIR, DATA_DIR, load_env_settings

_DEFAULT_DB_PATH = DATA_DIR / "cruci.db"
DB_PATH = _DEFAULT_DB_PATH

_FS_LOCK = threading.Lock()
_FS_CLIENT: Any = None
_FS_CACHE_KEY: tuple[str, str, str] | None = None
_FS_WRITE_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cruci-fs")
_FS_WARMED_UP = False
_SEQ_LOCK = threading.Lock()
_LAST_SEQ = 0


def _enqueue_fs(fn: Callable[[], Any]) -> None:
    """Execute a Firestore write asynchronously on a single ordered background thread."""
    def _runner() -> None:
        try:
            fn()
        except Exception:
            pass

    _FS_WRITE_POOL.submit(_runner)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _next_seq() -> int:
    """Return a strictly increasing microsecond sequence integer for chronological ordering."""
    global _LAST_SEQ
    with _SEQ_LOCK:
        now_us = int(time.time() * 1_000_000)
        if now_us <= _LAST_SEQ:
            now_us = _LAST_SEQ + 1
        _LAST_SEQ = now_us
        return now_us


def _is_isolated_test_db(db_path: Path | None) -> bool:
    return db_path is not None or DB_PATH != _DEFAULT_DB_PATH


def _get_firestore_client(db_path: Path | None = None) -> Any:
    """Return an active google.cloud.firestore.Client if Firebase credentials are available, else None."""
    global _FS_CLIENT, _FS_CACHE_KEY
    if _is_isolated_test_db(db_path):
        return None

    env = load_env_settings()
    project_id = (env.firebase_project_id or "").strip()
    database_id = (env.firebase_database_id or "(default)").strip() or "(default)"
    sa_inline = (env.firebase_service_account_json or "").strip()
    gac = (env.google_application_credentials or os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "")).strip()
    on_gcp = bool(os.environ.get("K_SERVICE") or os.environ.get("GOOGLE_CLOUD_PROJECT"))

    cred_sig = sa_inline or gac or ("adc" if on_gcp else "")
    if not project_id or not cred_sig:
        return None

    cache_key = (project_id, database_id, cred_sig)
    with _FS_LOCK:
        if _FS_CLIENT is not None and _FS_CACHE_KEY == cache_key:
            return _FS_CLIENT

        try:
            from google.cloud import firestore
            from google.oauth2 import service_account

            creds = None
            if sa_inline:
                if sa_inline.startswith("{"):
                    creds = service_account.Credentials.from_service_account_info(json.loads(sa_inline))
                else:
                    p = Path(sa_inline)
                    if not p.is_absolute():
                        p = (BASE_DIR / p).resolve()
                    if p.exists():
                        creds = service_account.Credentials.from_service_account_file(str(p))
            elif gac:
                p = Path(gac)
                if not p.is_absolute():
                    p = (BASE_DIR / p).resolve()
                if p.exists():
                    creds = service_account.Credentials.from_service_account_file(str(p))

            if creds is not None:
                client = firestore.Client(project=project_id, database=database_id, credentials=creds)
            elif on_gcp:
                client = firestore.Client(project=project_id, database=database_id)
            else:
                return None

            _FS_CLIENT = client
            _FS_CACHE_KEY = cache_key
            return _FS_CLIENT
        except Exception:
            return None


def is_firestore_active() -> bool:
    return _get_firestore_client() is not None


def _desc_direction() -> str:
    try:
        from google.cloud import firestore
        return firestore.Query.DESCENDING
    except Exception:
        return "DESCENDING"


def _field_filter(field: str, op: str, val: Any) -> Any:
    try:
        from google.cloud.firestore_v1.base_query import FieldFilter
        return FieldFilter(field, op, val)
    except Exception:
        return (field, op, val)


def _fs_set(fs: Any, collection: str, doc_id: str, payload: dict[str, Any]) -> None:
    try:
        fs.collection(collection).document(str(doc_id)).set(payload, timeout=8.0)
    except Exception:
        pass


def _fs_update(fs: Any, collection: str, doc_id: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    try:
        ref = fs.collection(collection).document(str(doc_id))
        ref.set(payload, merge=True, timeout=8.0)
        snap = ref.get(timeout=8.0)
        return snap.to_dict() if getattr(snap, "exists", False) else None
    except Exception:
        return None


def _fs_query_desc(fs: Any, collection: str, order_field: str, limit: int) -> list[dict[str, Any]] | None:
    try:
        docs = fs.collection(collection).order_by(order_field, direction=_desc_direction()).limit(limit).stream(timeout=8.0)
        return [d.to_dict() for d in docs if d.to_dict() is not None]
    except Exception:
        return None


@contextmanager
def get_conn(db_path: Path | None = None) -> Iterator[sqlite3.Connection]:
    target = db_path or DB_PATH
    conn = sqlite3.connect(str(target), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db(db_path: Path | None = None) -> None:
    """Create local SQLite tables (used locally and as fallback cache alongside Cloud Firestore)."""
    with get_conn(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                prompt TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued',
                result_summary TEXT DEFAULT '',
                call_on_complete INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS reminders (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                message_to_speak TEXT NOT NULL,
                remind_at_iso TEXT NOT NULL,
                phone_number TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'scheduled',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS college_items (
                id TEXT PRIMARY KEY,
                course TEXT DEFAULT '',
                title TEXT NOT NULL,
                due_date TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                notes TEXT DEFAULT '',
                file_path TEXT DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS activity_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel TEXT NOT NULL,
                action TEXT NOT NULL,
                details TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'ok',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS call_logs (
                id TEXT PRIMARY KEY,
                provider TEXT NOT NULL,
                to_number TEXT NOT NULL,
                reason TEXT NOT NULL,
                call_sid TEXT DEFAULT '',
                status TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                role TEXT NOT NULL,
                channel TEXT NOT NULL DEFAULT 'text',
                content TEXT NOT NULL,
                tool_events_json TEXT DEFAULT '[]',
                device_label TEXT DEFAULT '',
                created_at TEXT NOT NULL
            );
            """
        )


def log_activity(
    channel: str,
    action: str,
    details: Any = "",
    status: str = "ok",
    db_path: Path | None = None,
    async_fs: bool = False,
) -> None:
    if not isinstance(details, str):
        details = json.dumps(details, ensure_ascii=False, default=str)[:4000]
    else:
        details = details[:4000]
    now = utc_now_iso()
    seq = _next_seq()
    with get_conn(db_path) as conn:
        cur = conn.execute(
            "INSERT INTO activity_logs (channel, action, details, status, created_at) VALUES (?, ?, ?, ?, ?)",
            (channel, action, details, status, now),
        )
        local_id = cur.lastrowid

    fs = _get_firestore_client(db_path)
    if fs is not None:
        doc_id = f"{seq:016d}_{uuid.uuid4().hex[:6]}"
        payload = {
            "id": local_id or seq,
            "seq": seq,
            "channel": channel,
            "action": action,
            "details": details,
            "status": status,
            "created_at": now,
        }
        if async_fs:
            _enqueue_fs(lambda: _fs_set(fs, "activity_logs", doc_id, payload))
        else:
            _fs_set(fs, "activity_logs", doc_id, payload)


def get_recent_activity(
    limit: int = 50,
    db_path: Path | None = None,
    local_first: bool = False,
) -> list[dict]:
    if local_first:
        with get_conn(db_path) as conn:
            rows = conn.execute(
                "SELECT * FROM activity_logs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        if rows or _FS_WARMED_UP:
            return [dict(r) for r in rows]

    fs = _get_firestore_client(db_path)
    if fs is not None:
        fs_rows = _fs_query_desc(fs, "activity_logs", "seq", limit)
        if fs_rows is not None:
            return fs_rows

    with get_conn(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM activity_logs ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(r) for r in rows]


def create_task(
    title: str,
    prompt: str,
    call_on_complete: bool = True,
    db_path: Path | None = None,
) -> dict:
    task_id = uuid.uuid4().hex[:10]
    now = utc_now_iso()
    call_flag = 1 if call_on_complete else 0
    with get_conn(db_path) as conn:
        conn.execute(
            """
            INSERT INTO tasks (id, title, prompt, status, result_summary, call_on_complete, created_at, updated_at)
            VALUES (?, ?, ?, 'queued', '', ?, ?, ?)
            """,
            (task_id, title, prompt, call_flag, now, now),
        )
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    item = dict(row)

    fs = _get_firestore_client(db_path)
    if fs is not None:
        _fs_set(fs, "tasks", task_id, item)
    return item


def update_task(
    task_id: str,
    status: str,
    result_summary: str = "",
    db_path: Path | None = None,
) -> dict | None:
    now = utc_now_iso()
    with get_conn(db_path) as conn:
        conn.execute(
            "UPDATE tasks SET status = ?, result_summary = ?, updated_at = ? WHERE id = ?",
            (status, result_summary, now, task_id),
        )
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    item = dict(row) if row else None

    fs = _get_firestore_client(db_path)
    if fs is not None:
        fs_item = _fs_update(
            fs,
            "tasks",
            task_id,
            {"id": task_id, "status": status, "result_summary": result_summary, "updated_at": now},
        )
        if item is None:
            item = fs_item
    return item


def list_tasks(
    limit: int = 30,
    db_path: Path | None = None,
    local_first: bool = False,
) -> list[dict]:
    if local_first:
        with get_conn(db_path) as conn:
            rows = conn.execute(
                "SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        if rows or _FS_WARMED_UP:
            return [dict(r) for r in rows]

    fs = _get_firestore_client(db_path)
    if fs is not None:
        fs_rows = _fs_query_desc(fs, "tasks", "created_at", limit)
        if fs_rows is not None:
            return fs_rows

    with get_conn(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(r) for r in rows]


def create_reminder(
    title: str,
    message_to_speak: str,
    remind_at_iso: str,
    phone_number: str = "",
    db_path: Path | None = None,
) -> dict:
    rem_id = uuid.uuid4().hex[:10]
    now = utc_now_iso()
    with get_conn(db_path) as conn:
        conn.execute(
            """
            INSERT INTO reminders (id, title, message_to_speak, remind_at_iso, phone_number, status, created_at)
            VALUES (?, ?, ?, ?, ?, 'scheduled', ?)
            """,
            (rem_id, title, message_to_speak, remind_at_iso, phone_number, now),
        )
        row = conn.execute("SELECT * FROM reminders WHERE id = ?", (rem_id,)).fetchone()
    item = dict(row)

    fs = _get_firestore_client(db_path)
    if fs is not None:
        _fs_set(fs, "reminders", rem_id, item)
    return item


def update_reminder_status(
    rem_id: str, status: str, db_path: Path | None = None
) -> dict | None:
    with get_conn(db_path) as conn:
        conn.execute("UPDATE reminders SET status = ? WHERE id = ?", (status, rem_id))
        row = conn.execute("SELECT * FROM reminders WHERE id = ?", (rem_id,)).fetchone()
    item = dict(row) if row else None

    fs = _get_firestore_client(db_path)
    if fs is not None:
        fs_item = _fs_update(fs, "reminders", rem_id, {"id": rem_id, "status": status})
        if item is None:
            item = fs_item
    return item


def list_reminders(
    status: str | None = None,
    db_path: Path | None = None,
    local_first: bool = False,
) -> list[dict]:
    if local_first:
        with get_conn(db_path) as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM reminders WHERE status = ? ORDER BY remind_at_iso ASC",
                    (status,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM reminders ORDER BY remind_at_iso DESC LIMIT 50"
                ).fetchall()
        if rows or _FS_WARMED_UP:
            return [dict(r) for r in rows]

    fs = _get_firestore_client(db_path)
    if fs is not None:
        try:
            col = fs.collection("reminders")
            if status:
                docs = col.where(filter=_field_filter("status", "==", status)).stream(timeout=8.0)
                rows = [d.to_dict() for d in docs if d.to_dict() is not None]
                return sorted(rows, key=lambda r: r.get("remind_at_iso", ""))
            docs = col.order_by("remind_at_iso", direction=_desc_direction()).limit(50).stream(timeout=8.0)
            return [d.to_dict() for d in docs if d.to_dict() is not None]
        except Exception:
            pass

    with get_conn(db_path) as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM reminders WHERE status = ? ORDER BY remind_at_iso ASC",
                (status,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM reminders ORDER BY remind_at_iso DESC LIMIT 50"
            ).fetchall()
    return [dict(r) for r in rows]


def add_college_item(
    title: str,
    course: str = "",
    due_date: str = "",
    notes: str = "",
    file_path: str = "",
    db_path: Path | None = None,
) -> dict:
    item_id = uuid.uuid4().hex[:10]
    now = utc_now_iso()
    with get_conn(db_path) as conn:
        conn.execute(
            """
            INSERT INTO college_items (id, course, title, due_date, status, notes, file_path, created_at)
            VALUES (?, ?, ?, ?, 'pending', ?, ?, ?)
            """,
            (item_id, course, title, due_date, notes, file_path, now),
        )
        row = conn.execute(
            "SELECT * FROM college_items WHERE id = ?", (item_id,)
        ).fetchone()
    item = dict(row)

    fs = _get_firestore_client(db_path)
    if fs is not None:
        _fs_set(fs, "college_items", item_id, item)
    return item


def update_college_item(
    item_id: str,
    status: str | None = None,
    notes: str | None = None,
    file_path: str | None = None,
    db_path: Path | None = None,
) -> dict | None:
    updated_item: dict | None = None
    with get_conn(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM college_items WHERE id = ?", (item_id,)
        ).fetchone()
        if row:
            new_status = status if status is not None else row["status"]
            new_notes = notes if notes is not None else row["notes"]
            new_file = file_path if file_path is not None else row["file_path"]
            conn.execute(
                "UPDATE college_items SET status = ?, notes = ?, file_path = ? WHERE id = ?",
                (new_status, new_notes, new_file, item_id),
            )
            updated = conn.execute(
                "SELECT * FROM college_items WHERE id = ?", (item_id,)
            ).fetchone()
            updated_item = dict(updated)

    fs = _get_firestore_client(db_path)
    if fs is not None:
        patch: dict[str, Any] = {}
        if status is not None:
            patch["status"] = status
        if notes is not None:
            patch["notes"] = notes
        if file_path is not None:
            patch["file_path"] = file_path
        if patch:
            try:
                ref = fs.collection("college_items").document(item_id)
                snap = ref.get()
                if getattr(snap, "exists", False):
                    ref.set(patch, merge=True)
                    updated_item = ref.get().to_dict()
            except Exception:
                pass
    return updated_item


def delete_college_item(item_id: str, db_path: Path | None = None) -> bool:
    deleted = False
    with get_conn(db_path) as conn:
        cur = conn.execute("DELETE FROM college_items WHERE id = ?", (item_id,))
        deleted = cur.rowcount > 0

    fs = _get_firestore_client(db_path)
    if fs is not None:
        try:
            ref = fs.collection("college_items").document(item_id)
            if getattr(ref.get(), "exists", False):
                ref.delete()
                deleted = True
        except Exception:
            pass
    return deleted


def list_college_items(db_path: Path | None = None, local_first: bool = False) -> list[dict]:
    if local_first:
        with get_conn(db_path) as conn:
            rows = conn.execute(
                "SELECT * FROM college_items ORDER BY created_at DESC LIMIT 100"
            ).fetchall()
        if rows or _FS_WARMED_UP:
            return [dict(r) for r in rows]

    fs = _get_firestore_client(db_path)
    if fs is not None:
        fs_rows = _fs_query_desc(fs, "college_items", "created_at", 100)
        if fs_rows is not None:
            return fs_rows

    with get_conn(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM college_items ORDER BY created_at DESC LIMIT 100"
        ).fetchall()
    return [dict(r) for r in rows]


def record_call_log(
    provider: str,
    to_number: str,
    reason: str,
    call_sid: str = "",
    status: str = "initiated",
    db_path: Path | None = None,
) -> dict:
    call_id = uuid.uuid4().hex[:10]
    now = utc_now_iso()
    with get_conn(db_path) as conn:
        conn.execute(
            """
            INSERT INTO call_logs (id, provider, to_number, reason, call_sid, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (call_id, provider, to_number, reason, call_sid, status, now),
        )
        row = conn.execute("SELECT * FROM call_logs WHERE id = ?", (call_id,)).fetchone()
    item = dict(row)

    fs = _get_firestore_client(db_path)
    if fs is not None:
        _fs_set(fs, "call_logs", call_id, item)
    return item


def list_call_logs(
    limit: int = 30,
    db_path: Path | None = None,
    local_first: bool = False,
) -> list[dict]:
    if local_first:
        with get_conn(db_path) as conn:
            rows = conn.execute(
                "SELECT * FROM call_logs ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        if rows or _FS_WARMED_UP:
            return [dict(r) for r in rows]

    fs = _get_firestore_client(db_path)
    if fs is not None:
        fs_rows = _fs_query_desc(fs, "call_logs", "created_at", limit)
        if fs_rows is not None:
            return fs_rows

    with get_conn(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM call_logs ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(r) for r in rows]


def add_chat_message(
    role: str,
    content: str,
    channel: str = "text",
    tool_events: list[dict[str, Any]] | None = None,
    device_label: str = "",
    db_path: Path | None = None,
    async_fs: bool = False,
) -> dict[str, Any]:
    """Persist a user/assistant message (with optional tool summary) to Cloud Firestore & SQLite."""
    compact_events: list[dict[str, Any]] = []
    for ev in (tool_events or [])[:12]:
        compact_events.append(
            {
                "tool": str(ev.get("tool", "")),
                "args": ev.get("args", {}),
                "status": str(ev.get("status", "ok")),
                "summary": json.dumps(ev.get("result", ev.get("summary", {})), ensure_ascii=False, default=str)[:400],
            }
        )
    ev_json = json.dumps(compact_events, ensure_ascii=False, default=str)[:8000]
    clean_content = (content or "").strip()[:12000]
    now = utc_now_iso()
    seq = _next_seq()

    with get_conn(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO chat_messages (role, channel, content, tool_events_json, device_label, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (role, channel, clean_content, ev_json, (device_label or "")[:64], now),
        )
        row = conn.execute("SELECT * FROM chat_messages WHERE id = ?", (cur.lastrowid,)).fetchone()
    item = dict(row)
    item["tool_events"] = compact_events

    fs = _get_firestore_client(db_path)
    if fs is not None:
        doc_id = f"{seq:016d}_{uuid.uuid4().hex[:6]}"
        fs_payload = {
            "id": seq,
            "seq": seq,
            "role": role,
            "channel": channel,
            "content": clean_content,
            "tool_events_json": ev_json,
            "device_label": (device_label or "")[:64],
            "created_at": now,
        }
        if async_fs:
            _enqueue_fs(lambda: _fs_set(fs, "chat_messages", doc_id, fs_payload))
        else:
            _fs_set(fs, "chat_messages", doc_id, fs_payload)
        item["id"] = seq
        item["seq"] = seq
    return item


def list_chat_messages(
    limit: int = 80,
    db_path: Path | None = None,
    local_first: bool = False,
) -> list[dict[str, Any]]:
    """Return recent chat & voice conversation messages in chronological order."""
    if local_first:
        with get_conn(db_path) as conn:
            rows = conn.execute(
                "SELECT * FROM chat_messages ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        if rows or _FS_WARMED_UP:
            out_local: list[dict[str, Any]] = []
            for r in reversed(rows):
                item = dict(r)
                try:
                    item["tool_events"] = json.loads(item.get("tool_events_json") or "[]")
                except Exception:
                    item["tool_events"] = []
                out_local.append(item)
            return out_local

    fs = _get_firestore_client(db_path)
    if fs is not None:
        fs_rows = _fs_query_desc(fs, "chat_messages", "seq", limit)
        if fs_rows is not None:
            out_fs: list[dict[str, Any]] = []
            for item in reversed(fs_rows):
                try:
                    item["tool_events"] = json.loads(item.get("tool_events_json") or "[]")
                except Exception:
                    item["tool_events"] = []
                out_fs.append(item)
            return out_fs

    with get_conn(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM chat_messages ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    out: list[dict[str, Any]] = []
    for r in reversed(rows):
        item = dict(r)
        try:
            item["tool_events"] = json.loads(item.get("tool_events_json") or "[]")
        except Exception:
            item["tool_events"] = []
        out.append(item)
    return out


def clear_chat_messages(db_path: Path | None = None) -> int:
    count = 0
    with get_conn(db_path) as conn:
        cur = conn.execute("DELETE FROM chat_messages")
        count = cur.rowcount

    fs = _get_firestore_client(db_path)
    if fs is not None:
        try:
            docs = list(fs.collection("chat_messages").stream())
            for d in docs:
                d.reference.delete()
            count = max(count, len(docs))
        except Exception:
            pass
    return count


def get_continuity_context(
    limit_messages: int = 8,
    limit_activity: int = 5,
    db_path: Path | None = None,
    local_first: bool = False,
) -> str:
    """Build a token-efficient summary of recent cross-device conversation, tasks, and tool activity."""
    messages = (
        list_chat_messages(limit=limit_messages, db_path=db_path, local_first=local_first)
        if limit_messages > 0
        else []
    )
    activities = (
        get_recent_activity(limit=limit_activity, db_path=db_path, local_first=local_first)
        if limit_activity > 0
        else []
    )
    tasks = list_tasks(limit=3, db_path=db_path, local_first=local_first)

    sections: list[str] = []
    if messages:
        lines = []
        for m in messages:
            dev = f"[{m['device_label']}]" if m.get("device_label") else ""
            who = f"User{dev}" if m.get("role") == "user" else "CRUCI"
            txt = (m.get("content") or "").replace("\n", " ")[:180]
            evs = m.get("tool_events") or []
            ev_str = f" ({','.join(e.get('tool', '') for e in evs if e.get('tool'))})" if evs else ""
            lines.append(f"- {who}: {txt}{ev_str}")
        sections.append("Recent chat:\n" + "\n".join(lines))

    if tasks:
        t_lines = [
            f"- [{t.get('status')}] {t.get('title')}: {(t.get('result_summary') or '')[:110]}"
            for t in tasks
        ]
        sections.append("Tasks:\n" + "\n".join(t_lines))

    if activities:
        a_lines = [
            f"- {a.get('action')}({a.get('status')}): {(a.get('details') or '')[:110]}"
            for a in activities
        ]
        sections.append("Recent tools:\n" + "\n".join(a_lines))

    return "\n".join(sections)


def save_cloud_preferences(prefs_dict: dict[str, Any], db_path: Path | None = None) -> None:
    fs = _get_firestore_client(db_path)
    if fs is not None:
        _fs_set(fs, "runtime_config", "preferences", {**prefs_dict, "updated_at": utc_now_iso()})


def load_cloud_preferences(db_path: Path | None = None) -> dict[str, Any] | None:
    fs = _get_firestore_client(db_path)
    if fs is None:
        return None
    try:
        snap = fs.collection("runtime_config").document("preferences").get(timeout=8.0)
        if getattr(snap, "exists", False):
            return snap.to_dict()
    except Exception:
        pass
    return None


def sync_sqlite_from_firestore(db_path: Path | None = None) -> None:
    """Warm up local SQLite cache from Cloud Firestore on fresh instances without blocking runtime."""
    global _FS_WARMED_UP
    fs = _get_firestore_client(db_path)
    if fs is None:
        _FS_WARMED_UP = True
        return
    try:
        with get_conn(db_path) as conn:
            has_msgs = conn.execute("SELECT 1 FROM chat_messages LIMIT 1").fetchone() is not None
            if not has_msgs:
                fs_msgs = _fs_query_desc(fs, "chat_messages", "seq", 80) or []
                for m in reversed(fs_msgs):
                    conn.execute(
                        "INSERT INTO chat_messages (role, channel, content, tool_events_json, device_label, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            m.get("role", "cruci"),
                            m.get("channel", "live"),
                            m.get("content", ""),
                            m.get("tool_events_json", "[]"),
                            m.get("device_label", ""),
                            m.get("created_at", utc_now_iso()),
                        ),
                    )
            has_tasks = conn.execute("SELECT 1 FROM tasks LIMIT 1").fetchone() is not None
            if not has_tasks:
                for t in (_fs_query_desc(fs, "tasks", "created_at", 30) or []):
                    conn.execute(
                        "INSERT OR IGNORE INTO tasks (id, title, prompt, status, result_summary, call_on_complete, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            t.get("id", uuid.uuid4().hex[:10]),
                            t.get("title", ""),
                            t.get("prompt", ""),
                            t.get("status", "queued"),
                            t.get("result_summary", ""),
                            int(bool(t.get("call_on_complete", 1))),
                            t.get("created_at", utc_now_iso()),
                            t.get("updated_at", utc_now_iso()),
                        ),
                    )
            if conn.execute("SELECT 1 FROM activity_logs LIMIT 1").fetchone() is None:
                for a in reversed(_fs_query_desc(fs, "activity_logs", "seq", 50) or []):
                    conn.execute(
                        "INSERT INTO activity_logs (channel, action, details, status, created_at) VALUES (?, ?, ?, ?, ?)",
                        (
                            a.get("channel", "system"),
                            a.get("action", ""),
                            a.get("details", ""),
                            a.get("status", "ok"),
                            a.get("created_at", utc_now_iso()),
                        ),
                    )
            if conn.execute("SELECT 1 FROM reminders LIMIT 1").fetchone() is None:
                for r in (_fs_query_desc(fs, "reminders", "remind_at_iso", 50) or []):
                    conn.execute(
                        "INSERT OR IGNORE INTO reminders (id, title, message_to_speak, remind_at_iso, phone_number, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            r.get("id", uuid.uuid4().hex[:10]),
                            r.get("title", ""),
                            r.get("message_to_speak", ""),
                            r.get("remind_at_iso", utc_now_iso()),
                            r.get("phone_number", ""),
                            r.get("status", "scheduled"),
                            r.get("created_at", utc_now_iso()),
                        ),
                    )
            if conn.execute("SELECT 1 FROM college_items LIMIT 1").fetchone() is None:
                for c in (_fs_query_desc(fs, "college_items", "created_at", 100) or []):
                    conn.execute(
                        "INSERT OR IGNORE INTO college_items (id, course, title, due_date, status, notes, file_path, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            c.get("id", uuid.uuid4().hex[:10]),
                            c.get("course", ""),
                            c.get("title", ""),
                            c.get("due_date", ""),
                            c.get("status", "pending"),
                            c.get("notes", ""),
                            c.get("file_path", ""),
                            c.get("created_at", utc_now_iso()),
                        ),
                    )
            if conn.execute("SELECT 1 FROM call_logs LIMIT 1").fetchone() is None:
                for cl in (_fs_query_desc(fs, "call_logs", "created_at", 30) or []):
                    conn.execute(
                        "INSERT OR IGNORE INTO call_logs (id, provider, to_number, reason, call_sid, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            cl.get("id", uuid.uuid4().hex[:10]),
                            cl.get("provider", "internet"),
                            cl.get("to_number", ""),
                            cl.get("reason", ""),
                            cl.get("call_sid", ""),
                            cl.get("status", "initiated"),
                            cl.get("created_at", utc_now_iso()),
                        ),
                    )
    except Exception:
        pass
    finally:
        _FS_WARMED_UP = True
