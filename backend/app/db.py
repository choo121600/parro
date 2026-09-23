"""SQLite persistence (ADR-3): event > multiple sessions, participants, and the
Q&A thread. Uses aiosqlite (single writer) so one node survives restart and can
recover on reconnect. In-memory (":memory:") is used for unit tests.
"""

from __future__ import annotations

import aiosqlite

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    source_language TEXT NOT NULL,
    target_language TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'created',
    join_token TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL REFERENCES events(id),
    title TEXT NOT NULL,
    is_live INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS participants (
    id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL REFERENCES events(id),
    chosen_language TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'audience'
);
CREATE TABLE IF NOT EXISTS questions (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    participant_id TEXT NOT NULL,
    mode TEXT NOT NULL,            -- 'text' | 'voice'
    status TEXT NOT NULL,          -- posted|approved|rejected|hidden|answered
    source_text TEXT,
    translated_text TEXT,
    created_at REAL NOT NULL
);
"""


async def connect(database: str = ":memory:") -> aiosqlite.Connection:
    conn = await aiosqlite.connect(database)
    conn.row_factory = aiosqlite.Row
    await conn.executescript(_SCHEMA)
    await conn.execute("PRAGMA foreign_keys = ON;")
    await conn.commit()
    return conn
