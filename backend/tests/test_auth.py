from __future__ import annotations

from datetime import UTC, datetime, timedelta

import aiosqlite
import pytest
from argon2 import PasswordHasher

from app import db
from app.auth import (
    INVITE_TTL,
    InvalidAudienceLanguageError,
    InvalidCredentialsError,
    InviteExpiredError,
    InviteRevokedError,
    ResourceNotFoundError,
    SessionService,
    SetupRequiredError,
)
from app.events import repo


@pytest.fixture
async def conn():
    connection = await db.connect(":memory:")
    yield connection
    await connection.close()


def _password_hash(password: str) -> str:
    return PasswordHasher(time_cost=1, memory_cost=8, parallelism=1).hash(password)


def _iso_utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds")


@pytest.mark.asyncio
async def test_admin_bootstrap_login_and_logout_fail_closed(conn, monkeypatch):
    monkeypatch.delenv("PARRO_ADMIN_USERNAME", raising=False)
    monkeypatch.delenv("PARRO_ADMIN_PASSWORD_HASH", raising=False)
    service = SessionService(conn)

    with pytest.raises(SetupRequiredError):
        await service.login("admin", "password")

    password_hash = _password_hash("correct horse battery staple")
    monkeypatch.setenv("PARRO_ADMIN_USERNAME", "organizer")
    monkeypatch.setenv("PARRO_ADMIN_PASSWORD_HASH", password_hash)
    with pytest.raises(InvalidCredentialsError):
        await service.login("organizer", "wrong password")
    with pytest.raises(InvalidCredentialsError):
        await service.login("other", "correct horse battery staple")

    issuance = await service.login("organizer", "correct horse battery staple")
    assert issuance["role"] == "admin"
    assert issuance["cookie_name"] == "parro_admin_session"
    assert issuance["raw_session"]
    assert issuance["csrf_token"]
    current = await service.current(issuance["raw_session"])
    assert current is not None
    assert current["csrf_token"] == issuance["csrf_token"]
    assert "raw_session" not in current
    assert "token_hash" not in current

    cursor = await conn.execute("SELECT token_hash FROM access_sessions WHERE id=?", (issuance["id"],))
    token_hash = (await cursor.fetchone())["token_hash"]
    assert len(token_hash) == 64
    await service.logout(issuance["raw_session"])
    assert await service.current(issuance["raw_session"]) is None


@pytest.mark.asyncio
async def test_admin_session_expiry_and_password_hash_change(conn, monkeypatch):
    original_hash = _password_hash("password one")
    monkeypatch.setenv("PARRO_ADMIN_USERNAME", "organizer")
    monkeypatch.setenv("PARRO_ADMIN_PASSWORD_HASH", original_hash)
    service = SessionService(conn)

    expired_issuance = await service.login("organizer", "password one")
    await conn.execute(
        "UPDATE access_sessions SET expires_at=? WHERE id=?",
        (_iso_utc(datetime.now(UTC) - timedelta(seconds=1)), expired_issuance["id"]),
    )
    await conn.commit()
    assert await service.current(expired_issuance["raw_session"]) is None

    active_issuance = await service.login("organizer", "password one")
    assert await service.current(active_issuance["raw_session"]) is not None
    monkeypatch.setenv("PARRO_ADMIN_PASSWORD_HASH", _password_hash("password two"))
    assert await service.current(active_issuance["raw_session"]) is None
    monkeypatch.setenv("PARRO_ADMIN_PASSWORD_HASH", original_hash)
    assert await service.current(active_issuance["raw_session"]) is None


@pytest.mark.asyncio
async def test_extra_admins_log_in_with_their_own_password_and_session(conn, monkeypatch):
    primary_hash = _password_hash("primary password")
    monkeypatch.setenv("PARRO_ADMIN_USERNAME", "admin")
    monkeypatch.setenv("PARRO_ADMIN_PASSWORD_HASH", primary_hash)
    krug_hash = _password_hash("krug password")
    monkeypatch.setenv("PARRO_EXTRA_ADMINS", f"airflowkrug:{krug_hash}; other:{_password_hash('other password')}")
    service = SessionService(conn)

    primary = await service.login("admin", "primary password")
    krug = await service.login("airflowkrug", "krug password")
    assert (await service.current(krug["raw_session"]))["role"] == "admin"
    for username, password in [("airflowkrug", "primary password"), ("admin", "krug password"), ("nobody", "krug password")]:
        with pytest.raises(InvalidCredentialsError):
            await service.login(username, password)

    # Removing one account ends only its sessions.
    monkeypatch.setenv("PARRO_EXTRA_ADMINS", f"other:{_password_hash('other password')}")
    assert await service.current(krug["raw_session"]) is None
    assert await service.current(primary["raw_session"]) is not None
    monkeypatch.setenv("PARRO_EXTRA_ADMINS", f"airflowkrug:{krug_hash}")
    assert await service.current(krug["raw_session"]) is None  # revoked sessions stay revoked

    monkeypatch.setenv("PARRO_EXTRA_ADMINS", "missing-separator")
    with pytest.raises(SetupRequiredError):
        await service.login("admin", "primary password")


@pytest.mark.asyncio
async def test_speaker_invite_scope_expiry_and_revocation(conn):
    service = SessionService(conn)
    event = await repo.create_event_with_rooms(conn, "Meetup", "en", "ko", ["North", "South"])
    north, south = event["rooms"]

    invite = await service.create_invite(north["id"])
    assert invite["room_id"] == north["id"]
    assert invite["event_id"] == event["id"]
    speaker = await service.exchange_invite(invite["secret"])
    current = await service.current(speaker["raw_session"])
    assert current is not None
    assert current["role"] == "speaker"
    assert current["room_id"] == north["id"]
    assert current["event_id"] == event["id"]
    assert current["cookie_name"] == "parro_speaker_session"

    other_invite = await service.create_invite(south["id"])
    other_speaker = await service.exchange_invite(other_invite["secret"])
    other_current = await service.current(other_speaker["raw_session"])
    assert other_current is not None
    assert other_current["room_id"] == south["id"]
    assert other_current["room_id"] != current["room_id"]

    await service.revoke_invite(invite["invite_id"])
    assert await service.current(speaker["raw_session"]) is None
    with pytest.raises(InviteRevokedError):
        await service.exchange_invite(invite["secret"])

    expired_invite = await service.create_invite(north["id"])
    past = datetime.now(UTC) - INVITE_TTL - timedelta(seconds=1)
    await conn.execute(
        "UPDATE speaker_invites SET expires_at=? WHERE id=?",
        (_iso_utc(past), expired_invite["invite_id"]),
    )
    await conn.commit()
    with pytest.raises(InviteExpiredError):
        await service.exchange_invite(expired_invite["secret"])

    with pytest.raises(ResourceNotFoundError):
        await service.create_invite("missing-room")


@pytest.mark.asyncio
async def test_audience_join_is_event_scoped_and_has_a_distinct_cookie(conn):
    service = SessionService(conn)
    first = await repo.create_event(conn, "First", "en", "ko")
    second = await repo.create_event(conn, "Second", "en", "ko")

    joined = await service.join_audience(first["id"], "ko")
    current = await service.current(joined["raw_session"])
    assert current is not None
    assert current["role"] == "audience"
    assert current["event_id"] == first["id"]
    assert current["participant_id"] == joined["participant_id"]
    assert current["cookie_name"] == "parro_audience_session"
    room = await repo.create_session(conn, first["id"], "Speaker room")
    invitation = await service.create_invite(room["id"])
    speaker = await service.exchange_invite(invitation["secret"])
    assert current["cookie_name"] != speaker["cookie_name"]
    assert joined["chosen_language"] == "ko"

    cursor = await conn.execute("SELECT event_id, role FROM participants WHERE id=?", (joined["participant_id"],))
    participant = await cursor.fetchone()
    assert participant["event_id"] == first["id"]
    assert participant["role"] == "audience"
    assert current["event_id"] != second["id"]

    with pytest.raises(ResourceNotFoundError):
        await service.join_audience("missing-event", "en")
    with pytest.raises(InvalidAudienceLanguageError):
        await service.join_audience(first["id"], "  ")


@pytest.mark.asyncio
async def test_schema_preserves_existing_ids_and_creates_exact_user_rooms(tmp_path):
    database = tmp_path / "existing.sqlite"
    old_conn = await aiosqlite.connect(str(database))
    await old_conn.executescript(
        """
        CREATE TABLE events (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, source_language TEXT NOT NULL,
            target_language TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'created', join_token TEXT NOT NULL
        );
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY, event_id TEXT NOT NULL REFERENCES events(id),
            title TEXT NOT NULL, is_live INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE participants (
            id TEXT PRIMARY KEY, event_id TEXT NOT NULL REFERENCES events(id),
            chosen_language TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'audience'
        );
        CREATE TABLE questions (
            id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(id),
            participant_id TEXT NOT NULL, mode TEXT NOT NULL, status TEXT NOT NULL,
            source_text TEXT, translated_text TEXT, created_at REAL NOT NULL
        );
        """
    )
    old_event = {"id": "preserved-event-id", "join_token": "old-public-token"}
    old_room = {"id": "preserved-room-id"}
    await old_conn.execute(
        "INSERT INTO events (id, name, source_language, target_language, status, join_token) "
        "VALUES (?,?,?,?,?,?)",
        (old_event["id"], "Existing", "en", "ko", "created", old_event["join_token"]),
    )
    await old_conn.execute(
        "INSERT INTO sessions (id, event_id, title, is_live) VALUES (?,?,?,0)",
        (old_room["id"], old_event["id"], "Existing room"),
    )
    question_id = "existing-question-id"
    await old_conn.execute(
        "INSERT INTO questions "
        "(id, session_id, participant_id, mode, status, source_text, translated_text, created_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (question_id, old_room["id"], "legacy-participant", "text", "posted", "hello", "안녕", 12.5),
    )
    await old_conn.commit()
    await old_conn.close()

    conn = await db.connect(str(database))
    try:
        preserved = await repo.get_event(conn, old_event["id"])
        assert preserved is not None
        assert preserved["join_token"] == old_event["join_token"]
        assert await repo.get_room(conn, old_room["id"]) == {
            "id": old_room["id"],
            "event_id": old_event["id"],
            "title": "Existing room",
            "is_live": False,
        }
        cursor = await conn.execute("SELECT id, source_text, translated_text FROM questions WHERE id=?", (question_id,))
        assert tuple(await cursor.fetchone()) == (question_id, "hello", "안녕")

        event = await repo.create_event_with_rooms(conn, "Configured", "en", "ko", ["Talk", "Workshop"])
        rooms = await repo.list_sessions(conn, event["id"])
        assert [room["title"] for room in rooms] == ["Talk", "Workshop"]
        assert len(rooms) == 2
        assert {room["id"] for room in rooms} == {room["id"] for room in event["rooms"]}
        public_event = await repo.get_event_by_join_token(conn, event["join_token"])
        assert public_event["id"] == event["id"]
        assert "join_token" not in public_event

        cursor = await conn.execute("PRAGMA table_info(question_details)")
        detail_columns = {row["name"] for row in await cursor.fetchall()}
        assert {"nickname", "actor_id", "client_request_id", "created_at", "translation_status"} <= detail_columns
        cursor = await conn.execute("PRAGMA index_list(question_details)")
        indexes = [row["name"] for row in await cursor.fetchall() if row["unique"]]
        unique_pairs = []
        for index_name in indexes:
            cursor = await conn.execute(f'PRAGMA index_info("{index_name}")')
            unique_pairs.append(tuple(row["name"] for row in await cursor.fetchall()))
        assert ("actor_id", "client_request_id") in unique_pairs
    finally:
        await conn.close()
