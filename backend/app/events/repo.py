"""Event/session repository (ADR-3): event > multiple sessions + participants.

Lightweight async persistence over aiosqlite. Event IDs and join tokens are
random/non-enumerable (security constraint: event IDs must not be trivially
guessable).
"""

from __future__ import annotations

import secrets
import uuid

import aiosqlite


async def create_event(conn: aiosqlite.Connection, name: str, source_language: str, target_language: str) -> dict:
    event_id = uuid.uuid4().hex          # non-enumerable
    join_token = secrets.token_urlsafe(9)  # non-enumerable join token
    await conn.execute(
        "INSERT INTO events (id, name, source_language, target_language, status, join_token) VALUES (?,?,?,?,?,?)",
        (event_id, name, source_language, target_language, "created", join_token),
    )
    await conn.commit()
    return {"id": event_id, "name": name, "join_token": join_token, "status": "created"}


async def create_session(conn: aiosqlite.Connection, event_id: str, title: str) -> dict:
    session_id = uuid.uuid4().hex
    await conn.execute(
        "INSERT INTO sessions (id, event_id, title, is_live) VALUES (?,?,?,0)",
        (session_id, event_id, title),
    )
    await conn.commit()
    return {"id": session_id, "event_id": event_id, "title": title, "is_live": False}


async def set_session_live(conn: aiosqlite.Connection, session_id: str, live: bool) -> None:
    await conn.execute("UPDATE sessions SET is_live=? WHERE id=?", (1 if live else 0, session_id))
    await conn.commit()


async def add_participant(conn: aiosqlite.Connection, event_id: str, chosen_language: str, role: str = "audience") -> dict:
    pid = uuid.uuid4().hex
    await conn.execute(
        "INSERT INTO participants (id, event_id, chosen_language, role) VALUES (?,?,?,?)",
        (pid, event_id, chosen_language, role),
    )
    await conn.commit()
    return {"id": pid, "event_id": event_id, "chosen_language": chosen_language, "role": role}


async def list_sessions(conn: aiosqlite.Connection, event_id: str) -> list[dict]:
    cur = await conn.execute("SELECT id, title, is_live FROM sessions WHERE event_id=? ORDER BY title", (event_id,))
    return [{"id": r["id"], "title": r["title"], "is_live": bool(r["is_live"])} for r in await cur.fetchall()]
