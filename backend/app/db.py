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

-- Additive Stage 1 tables: keep the existing event/session/question rows and
-- their identifiers in place.
CREATE TABLE IF NOT EXISTS speaker_invites (
    id TEXT PRIMARY KEY,
    room_id TEXT NOT NULL REFERENCES sessions(id),
    secret_hash TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    revoked_at TEXT
);
CREATE TABLE IF NOT EXISTS access_sessions (
    id TEXT PRIMARY KEY,
    token_hash TEXT NOT NULL UNIQUE,
    role TEXT NOT NULL CHECK (role IN ('admin', 'speaker', 'audience')),
    event_id TEXT REFERENCES events(id),
    room_id TEXT REFERENCES sessions(id),
    participant_id TEXT REFERENCES participants(id),
    invite_id TEXT REFERENCES speaker_invites(id),
    csrf_token TEXT NOT NULL,
    admin_fingerprint TEXT,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    revoked_at TEXT
);
CREATE TABLE IF NOT EXISTS question_details (
    question_id TEXT PRIMARY KEY REFERENCES questions(id),
    nickname TEXT,
    actor_id TEXT NOT NULL,
    client_request_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    detected_language TEXT,
    translation_status TEXT NOT NULL DEFAULT 'pending'
        CHECK (translation_status IN ('pending', 'completed', 'failed', 'unavailable')),
    UNIQUE (actor_id, client_request_id)
);
CREATE TABLE IF NOT EXISTS question_translations (
    question_id TEXT NOT NULL REFERENCES questions(id),
    language TEXT NOT NULL,
    translated_text TEXT,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'completed', 'failed', 'unavailable')),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (question_id, language)
);

-- Stage 2 room control is additive; existing event, room, and session rows
-- remain untouched. A NULL holder is the administrator default.
CREATE TABLE IF NOT EXISTS room_control (
    room_id TEXT PRIMARY KEY REFERENCES sessions(id),
    control_epoch INTEGER NOT NULL DEFAULT 0 CHECK (control_epoch >= 0),
    holder_id TEXT,
    control_lease_expires_at TEXT,
    running INTEGER NOT NULL DEFAULT 0 CHECK (running IN (0, 1)),
    last_command_id TEXT,
    last_command_epoch INTEGER,
    last_command_action TEXT CHECK (last_command_action IN ('start', 'stop'))
);
CREATE TABLE IF NOT EXISTS room_sources (
    room_id TEXT PRIMARY KEY REFERENCES sessions(id),
    owner_id TEXT,
    generation INTEGER NOT NULL DEFAULT 0 CHECK (generation >= 0),
    heartbeat_at TEXT,
    lease_expires_at TEXT
);
-- Live caption terminology per event (additive): JSON [{"term", "translation"}].
CREATE TABLE IF NOT EXISTS event_glossaries (
    event_id TEXT PRIMARY KEY REFERENCES events(id),
    entries TEXT NOT NULL DEFAULT '[]'
);
-- Per-event audience features (additive); a missing row means both are on.
CREATE TABLE IF NOT EXISTS event_settings (
    event_id TEXT PRIMARY KEY REFERENCES events(id),
    audio_enabled INTEGER NOT NULL DEFAULT 1 CHECK (audio_enabled IN (0, 1)),
    questions_enabled INTEGER NOT NULL DEFAULT 1 CHECK (questions_enabled IN (0, 1))
);
CREATE TABLE IF NOT EXISTS room_command_history (
    room_id TEXT NOT NULL REFERENCES sessions(id),
    control_epoch INTEGER NOT NULL CHECK (control_epoch >= 0),
    command_id TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('start', 'stop')),
    PRIMARY KEY (room_id, control_epoch, command_id)
);
"""


async def connect(database: str = ":memory:") -> aiosqlite.Connection:
    conn = await aiosqlite.connect(database)
    conn.row_factory = aiosqlite.Row
    await conn.executescript(_SCHEMA)
    await conn.execute("PRAGMA foreign_keys = ON;")
    await conn.commit()
    return conn
