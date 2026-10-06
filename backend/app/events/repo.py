"""Event/session repository (ADR-3): event > multiple sessions + participants.

Lightweight async persistence over aiosqlite. Event IDs and join tokens are
random/non-enumerable (security constraint: event IDs must not be trivially
guessable).
"""

from __future__ import annotations

import json

import secrets
import uuid
from collections.abc import Sequence

import aiosqlite


class InvalidRoomNamesError(ValueError):
    """The event must have a non-empty, unique set of room names."""


def _event_dict(row: aiosqlite.Row) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "source_language": row["source_language"],
        "target_language": row["target_language"],
        "status": row["status"],
        "join_token": row["join_token"],
    }


async def create_event(conn: aiosqlite.Connection, name: str, source_language: str, target_language: str) -> dict:
    event_id = uuid.uuid4().hex          # non-enumerable
    join_token = secrets.token_urlsafe(9)  # non-enumerable join token
    await conn.execute(
        "INSERT INTO events (id, name, source_language, target_language, status, join_token) VALUES (?,?,?,?,?,?)",
        (event_id, name, source_language, target_language, "created", join_token),
    )
    await conn.commit()
    return {"id": event_id, "name": name, "join_token": join_token, "status": "created"}


async def create_event_with_rooms(
    conn: aiosqlite.Connection,
    name: str,
    source_language: str,
    target_language: str,
    room_names: Sequence[str],
) -> dict:
    """Create exactly the supplied rooms with the event, in one transaction."""
    if isinstance(room_names, (str, bytes)) or not room_names:
        raise InvalidRoomNamesError("Provide at least one room name.")
    normalized_names = []
    seen_names = set()
    for room_name in room_names:
        if not isinstance(room_name, str) or not room_name.strip():
            raise InvalidRoomNamesError("Room names must be non-empty strings.")
        normalized_name = room_name.strip()
        folded_name = normalized_name.casefold()
        if folded_name in seen_names:
            raise InvalidRoomNamesError("Room names must be unique.")
        seen_names.add(folded_name)
        normalized_names.append(normalized_name)

    event_id = uuid.uuid4().hex
    join_token = secrets.token_urlsafe(9)
    rooms = [
        {"id": uuid.uuid4().hex, "event_id": event_id, "title": title, "is_live": False}
        for title in normalized_names
    ]

    await conn.execute("BEGIN IMMEDIATE")
    try:
        await conn.execute(
            "INSERT INTO events (id, name, source_language, target_language, status, join_token) "
            "VALUES (?,?,?,?,?,?)",
            (event_id, name, source_language, target_language, "created", join_token),
        )
        await conn.executemany(
            "INSERT INTO sessions (id, event_id, title, is_live) VALUES (?,?,?,0)",
            [(room["id"], event_id, room["title"]) for room in rooms],
        )
        await conn.commit()
    except BaseException:
        await conn.rollback()
        raise

    return {
        "id": event_id,
        "name": name,
        "source_language": source_language,
        "target_language": target_language,
        "join_token": join_token,
        "status": "created",
        "rooms": rooms,
    }


async def list_events(conn: aiosqlite.Connection) -> list[dict]:
    cur = await conn.execute(
        "SELECT id, name, source_language, target_language, status, join_token "
        "FROM events ORDER BY rowid"
    )
    return [_event_dict(row) for row in await cur.fetchall()]


async def get_event(conn: aiosqlite.Connection, event_id: str) -> dict | None:
    cur = await conn.execute(
        "SELECT id, name, source_language, target_language, status, join_token "
        "FROM events WHERE id=?",
        (event_id,),
    )
    row = await cur.fetchone()
    return _event_dict(row) if row is not None else None


async def get_event_by_join_token(conn: aiosqlite.Connection, join_token: str) -> dict | None:
    """Resolve a public join token without including the token in the result."""
    cur = await conn.execute(
        "SELECT id, name, source_language, target_language, status "
        "FROM events WHERE join_token=?",
        (join_token,),
    )
    row = await cur.fetchone()
    return dict(row) if row is not None else None


async def get_room(conn: aiosqlite.Connection, room_id: str) -> dict | None:
    cur = await conn.execute(
        "SELECT id, event_id, title, is_live FROM sessions WHERE id=?",
        (room_id,),
    )
    row = await cur.fetchone()
    if row is None:
        return None
    return {
        "id": row["id"],
        "event_id": row["event_id"],
        "title": row["title"],
        "is_live": bool(row["is_live"]),
    }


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


async def get_glossary(conn: aiosqlite.Connection, event_id: str) -> list[dict]:
    cur = await conn.execute("SELECT entries FROM event_glossaries WHERE event_id=?", (event_id,))
    row = await cur.fetchone()
    return json.loads(row["entries"]) if row else []


async def set_glossary(conn: aiosqlite.Connection, event_id: str, entries: list[dict]) -> list[dict]:
    await conn.execute(
        "INSERT INTO event_glossaries (event_id, entries) VALUES (?, ?) "
        "ON CONFLICT(event_id) DO UPDATE SET entries=excluded.entries",
        (event_id, json.dumps(entries, ensure_ascii=False)),
    )
    await conn.commit()
    return entries


# Audience features an organizer can switch off per event: listening to the
# interpreted audio, and sending questions. Captions are always on.
DEFAULT_EVENT_SETTINGS = {"audio_enabled": True, "questions_enabled": True}


def _settings_dict(row: aiosqlite.Row | None) -> dict:
    if row is None:
        return dict(DEFAULT_EVENT_SETTINGS)
    return {"audio_enabled": bool(row["audio_enabled"]), "questions_enabled": bool(row["questions_enabled"])}


async def get_settings(conn: aiosqlite.Connection, event_id: str) -> dict:
    cur = await conn.execute("SELECT audio_enabled, questions_enabled FROM event_settings WHERE event_id=?", (event_id,))
    return _settings_dict(await cur.fetchone())


async def set_settings(conn: aiosqlite.Connection, event_id: str, *, audio_enabled: bool, questions_enabled: bool) -> dict:
    await conn.execute(
        "INSERT INTO event_settings (event_id, audio_enabled, questions_enabled) VALUES (?, ?, ?) "
        "ON CONFLICT(event_id) DO UPDATE SET audio_enabled=excluded.audio_enabled, "
        "questions_enabled=excluded.questions_enabled",
        (event_id, int(audio_enabled), int(questions_enabled)),
    )
    await conn.commit()
    return {"audio_enabled": audio_enabled, "questions_enabled": questions_enabled}


async def get_room_settings(conn: aiosqlite.Connection, room_id: str) -> dict:
    cur = await conn.execute(
        "SELECT st.audio_enabled, st.questions_enabled FROM sessions s "
        "JOIN event_settings st ON st.event_id = s.event_id WHERE s.id=?",
        (room_id,),
    )
    return _settings_dict(await cur.fetchone())


async def get_room_glossary(conn: aiosqlite.Connection, room_id: str) -> list[dict]:
    cur = await conn.execute(
        "SELECT g.entries FROM sessions s JOIN event_glossaries g ON g.event_id = s.event_id WHERE s.id=?",
        (room_id,),
    )
    row = await cur.fetchone()
    return json.loads(row["entries"]) if row else []
