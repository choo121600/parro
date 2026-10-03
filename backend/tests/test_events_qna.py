"""Event persistence and durable text-question queue tests."""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from app.db import connect
from app.events import repo
from app.qna.service import (
    ActorScopeError,
    InvalidQuestionError,
    QnAService,
    QuestionNotFoundError,
    RateLimitError,
    RequestConflictError,
    RoomNotFoundError,
)


@pytest.fixture
async def conn():
    connection = await connect(":memory:")
    yield connection
    await connection.close()


async def _audience_actor(conn, event_id: str, language: str = "en") -> tuple[str, str]:
    participant_id = uuid.uuid4().hex
    await conn.execute(
        "INSERT INTO participants (id, event_id, chosen_language, role) VALUES (?,?,?,'audience')",
        (participant_id, event_id, language),
    )
    actor_id = uuid.uuid4().hex
    now = datetime.now(UTC)
    await conn.execute(
        "INSERT INTO access_sessions "
        "(id, token_hash, role, event_id, participant_id, csrf_token, created_at, expires_at) "
        "VALUES (?,?, 'audience', ?,?,?,?,?)",
        (
            actor_id,
            hashlib.sha256(uuid.uuid4().bytes).hexdigest(),
            event_id,
            participant_id,
            uuid.uuid4().hex,
            now.isoformat(),
            (now + timedelta(hours=12)).isoformat(),
        ),
    )
    await conn.commit()
    return actor_id, participant_id


async def _wait_until(predicate) -> None:
    for _ in range(200):
        if await predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition did not become true")


@pytest.mark.asyncio
async def test_event_session_participant_lifecycle(conn):
    event = await repo.create_event(conn, "Apache Community Meetup", "en", "ko")
    assert len(event["id"]) >= 16 and event["join_token"]
    room = await repo.create_session(conn, event["id"], "Keynote")
    await repo.create_session(conn, event["id"], "Airflow Deep Dive")
    await repo.set_session_live(conn, room["id"], True)
    rooms = await repo.list_sessions(conn, event["id"])
    assert len(rooms) == 2
    assert any(item["is_live"] for item in rooms)
    participant = await repo.add_participant(conn, event["id"], "ko")
    assert participant["role"] == "audience"


@pytest.mark.asyncio
async def test_submit_commits_before_translation_and_publishes_language_rows(conn):
    event = await repo.create_event(conn, "Meetup", "en", "ko")
    room = await repo.create_session(conn, event["id"], "Talk")
    actor_id, participant_id = await _audience_actor(conn, event["id"], "ko")
    lock = asyncio.Lock()
    translation_started = asyncio.Event()
    release_translation = asyncio.Event()
    calls: list[tuple[str, str]] = []

    async def translate(text: str, target_language: str) -> str:
        assert not lock.locked()
        calls.append((text, target_language))
        translation_started.set()
        await release_translation.wait()
        return f"{target_language}:{text}"

    service = QnAService(conn, translate, lock)
    await service.start()
    try:
        question = await service.submit(
            room["id"], actor_id, participant_id, "how to retry", "Ada", "request-1"
        )
        assert set(question) == {
            "id", "mode", "status", "source_text", "translated_text", "nickname",
            "translation_status", "created_at",
        }
        assert question["mode"] == "text"
        assert question["status"] == "posted"
        assert question["source_text"] == "how to retry"
        assert question["translated_text"] is None
        assert question["nickname"] == "Ada"
        assert question["translation_status"] == "pending"
        assert isinstance(question["created_at"], float)
        await asyncio.wait_for(translation_started.wait(), timeout=1)

        cursor = await conn.execute(
            "SELECT d.created_at, d.translation_status, COUNT(t.language) AS translations "
            "FROM question_details AS d JOIN question_translations AS t ON t.question_id=d.question_id "
            "WHERE d.question_id=? GROUP BY d.question_id",
            (question["id"],),
        )
        persisted = await cursor.fetchone()
        assert persisted["translation_status"] == "pending"
        assert persisted["translations"] == 2
        assert datetime.fromisoformat(persisted["created_at"]).tzinfo is not None

        public_pending = await service.public_thread(room["id"], language="ko")
        assert public_pending[0]["translation_status"] == "pending"
        assert public_pending[0]["translated_text"] is None
        release_translation.set()

        async def translations_finished() -> bool:
            cursor = await conn.execute(
                "SELECT COUNT(*) AS pending FROM question_translations "
                "WHERE question_id=? AND status='pending'",
                (question["id"],),
            )
            return (await cursor.fetchone())["pending"] == 0

        await _wait_until(translations_finished)
        public_ko = await service.public_thread(room["id"], language="ko")
        public_en = await service.public_thread(room["id"], language="en")
        assert public_ko[0]["translated_text"] == "ko:how to retry"
        assert public_en[0]["translated_text"] == "en:how to retry"
        assert public_ko[0]["translation_status"] == "complete"
        assert sorted(language for _, language in calls) == ["en", "ko"]
    finally:
        release_translation.set()
        await service.close()


@pytest.mark.asyncio
async def test_idempotency_validation_rate_limit_and_unavailable_provider(conn):
    event = await repo.create_event(conn, "Meetup", "en", "ko")
    room = await repo.create_session(conn, event["id"], "Talk")
    other_room = await repo.create_session(conn, event["id"], "Other")
    actor_id, participant_id = await _audience_actor(conn, event["id"])
    service = QnAService(conn, None, asyncio.Lock())

    with pytest.raises(InvalidQuestionError):
        await service.submit(room["id"], actor_id, participant_id, "  ", "Ada", "empty")
    with pytest.raises(InvalidQuestionError):
        await service.submit(room["id"], actor_id, participant_id, "question", "  ", "no-nickname")
    with pytest.raises(InvalidQuestionError):
        await service.submit(room["id"], actor_id, participant_id, "q" * 4001, "Ada", "large")
    with pytest.raises(InvalidQuestionError):
        await service.submit(room["id"], actor_id, participant_id, "question", "n" * 81, "large-name")

    first = await service.submit(room["id"], actor_id, participant_id, "question 0", "Ada", "request-0")
    assert first["translation_status"] == "unavailable"
    duplicate = await service.submit(room["id"], actor_id, participant_id, "question 0", "Ada", "request-0")
    assert duplicate["id"] == first["id"]
    with pytest.raises(RequestConflictError):
        await service.submit(room["id"], actor_id, participant_id, "different", "Ada", "request-0")
    with pytest.raises(RequestConflictError):
        await service.submit(other_room["id"], actor_id, participant_id, "question 0", "Ada", "request-0")
    for index in range(1, 5):
        await service.submit(room["id"], actor_id, participant_id, f"question {index}", "Ada", f"request-{index}")
    with pytest.raises(RateLimitError):
        await service.submit(room["id"], actor_id, participant_id, "over cap", "Ada", "request-over")

    await service.start()
    try:
        async def unavailable() -> bool:
            cursor = await conn.execute(
                "SELECT COUNT(*) AS pending FROM question_translations WHERE status='pending'"
            )
            return (await cursor.fetchone())["pending"] == 0

        await _wait_until(unavailable)
        questions = await service.public_thread(room["id"])
        assert len(questions) == 5
        assert all(question["translation_status"] == "unavailable" for question in questions)
        assert all(question["translated_text"] is None for question in questions)
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_actor_room_scope_and_question_hide_are_enforced(conn):
    event_one = await repo.create_event(conn, "First", "en", "ko")
    event_two = await repo.create_event(conn, "Second", "en", "ko")
    room_one = await repo.create_session(conn, event_one["id"], "One")
    room_two = await repo.create_session(conn, event_two["id"], "Two")
    actor_id, participant_id = await _audience_actor(conn, event_one["id"])
    service = QnAService(conn, None, asyncio.Lock())

    with pytest.raises(ActorScopeError):
        await service.submit(room_two["id"], actor_id, participant_id, "wrong room", "Ada", "scope")
    with pytest.raises(RoomNotFoundError):
        await service.submit("missing-room", actor_id, participant_id, "question", "Ada", "missing")

    question = await service.submit(room_one["id"], actor_id, participant_id, "question", "Ada", "hide-me")
    with pytest.raises(RequestConflictError):
        await service.submit(room_two["id"], actor_id, participant_id, "question", "Ada", "hide-me")
    with pytest.raises(QuestionNotFoundError):
        await service.hide(room_two["id"], question["id"])
    hidden = await service.hide(room_one["id"], question["id"])
    assert hidden["id"] == question["id"]
    assert hidden["status"] == "hidden"
    assert hidden["source_text"] == "question"
    assert await service.public_thread(room_one["id"]) == []


@pytest.mark.asyncio
async def test_worker_recovers_pending_rows_and_provider_failure_is_sanitized(conn):
    event = await repo.create_event(conn, "Meetup", "en", "ko")
    room = await repo.create_session(conn, event["id"], "Talk")
    actor_id, participant_id = await _audience_actor(conn, event["id"])

    async def pending_translation(_text: str, _target_language: str) -> str:
        raise AssertionError("the unstarted consumer must not invoke its provider")

    first_service = QnAService(conn, pending_translation, asyncio.Lock())
    question = await first_service.submit(room["id"], actor_id, participant_id, "durable", "Ada", "restart")

    async def broken_translation(_text: str, _target_language: str) -> str:
        raise RuntimeError("provider-secret-must-not-escape")

    restarted = QnAService(conn, broken_translation, asyncio.Lock())
    await restarted.start()
    try:
        async def finished() -> bool:
            cursor = await conn.execute(
                "SELECT COUNT(*) AS pending FROM question_translations "
                "WHERE question_id=? AND status='pending'",
                (question["id"],),
            )
            return (await cursor.fetchone())["pending"] == 0

        await _wait_until(finished)
        questions = await restarted.public_thread(room["id"])
        assert questions[0]["translation_status"] == "failed"
        assert questions[0]["translated_text"] is None
        assert questions[0]["source_text"] == "durable"
    finally:
        await restarted.close()


@pytest.mark.asyncio
async def test_late_translation_does_not_unhide_moderated_question(conn):
    event = await repo.create_event(conn, "Meetup", "en", "ko")
    room = await repo.create_session(conn, event["id"], "Talk")
    actor_id, participant_id = await _audience_actor(conn, event["id"])
    started = asyncio.Event()
    release = asyncio.Event()

    async def translate(text: str, target_language: str) -> str:
        started.set()
        await release.wait()
        return f"{target_language}:{text}"

    service = QnAService(conn, translate, asyncio.Lock())
    await service.start()
    try:
        question = await service.submit(room["id"], actor_id, participant_id, "hide this", "Ada", "hidden")
        await asyncio.wait_for(started.wait(), timeout=1)
        await service.hide(room["id"], question["id"])
        release.set()

        async def translations_finished() -> bool:
            cursor = await conn.execute(
                "SELECT COUNT(*) AS pending FROM question_translations "
                "WHERE question_id=? AND status='pending'",
                (question["id"],),
            )
            return (await cursor.fetchone())["pending"] == 0

        await _wait_until(translations_finished)
        cursor = await conn.execute("SELECT status FROM questions WHERE id=?", (question["id"],))
        assert (await cursor.fetchone())["status"] == "hidden"
        assert await service.public_thread(room["id"]) == []
    finally:
        release.set()
        await service.close()


@pytest.mark.asyncio
async def test_legacy_questions_keep_unknown_nickname_and_timestamp(conn):
    event = await repo.create_event(conn, "Legacy", "en", "ko")
    room = await repo.create_session(conn, event["id"], "Old room")
    await conn.execute(
        "INSERT INTO questions "
        "(id, session_id, participant_id, mode, status, source_text, translated_text, created_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        ("legacy-id", room["id"], "old-participant", "text", "posted", "old source", "old translation", 42.5),
    )
    await conn.commit()
    service = QnAService(conn, None, asyncio.Lock())

    thread = await service.public_thread(room["id"], language="ko")
    assert thread == [
        {
            "id": "legacy-id",
            "mode": "text",
            "status": "posted",
            "source_text": "old source",
            "translated_text": "old translation",
            "nickname": None,
            "translation_status": "legacy",
            "created_at": None,
        }
    ]
