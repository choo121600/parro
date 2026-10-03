"""Durable text-question queue and public room threads."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

import aiosqlite

Translate = Callable[[str, str], Awaitable[str | None]]
_MAX_QUESTION_LENGTH = 4000
_MAX_NICKNAME_LENGTH = 80
_MAX_REQUEST_ID_LENGTH = 128
_RATE_LIMIT = 5
_RATE_WINDOW = timedelta(seconds=30)
_TRANSLATION_TIMEOUT_SECONDS = 20.0
_WORKER_RETRY_SECONDS = 1.0


class RateLimitError(RuntimeError):
    """The actor has already submitted five questions in the last 30 seconds."""


class RequestConflictError(ValueError):
    """An actor reused a request id for a different room or payload."""


class InvalidQuestionError(ValueError):
    """The question text, nickname, or request identity is invalid."""


class ActorScopeError(PermissionError):
    """The actor is not an active audience session for the supplied participant."""


class RoomNotFoundError(LookupError):
    """The requested room does not exist."""


class QuestionNotFoundError(KeyError):
    """The requested question does not belong to the supplied room."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _timestamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def _epoch(value: str | None) -> float | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC).timestamp()


def _parse_expiry(value: str) -> datetime | None:
    try:
        expiry = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        return None
    return expiry.astimezone(UTC) if expiry.tzinfo is not None else None


def _translation_status(status: str | None, *, legacy: bool = False) -> str:
    if legacy:
        return "legacy"
    return {
        "pending": "pending",
        "completed": "complete",
        "failed": "failed",
        "unavailable": "unavailable",
    }.get(status or "", "unavailable")


def _question_dict(row: aiosqlite.Row) -> dict:
    has_details = row["detail_question_id"] is not None
    legacy = not has_details
    return {
        "id": row["id"],
        "mode": row["mode"],
        "status": row["status"],
        "source_text": row["source_text"],
        "translated_text": row["selected_translation"] if row["selected_translation"] is not None else row["legacy_translation"],
        "nickname": row["nickname"] if has_details else None,
        "translation_status": _translation_status(row["selected_status"] if has_details else None, legacy=legacy),
        "created_at": _epoch(row["detail_created_at"]) if has_details else None,
    }


class QnAService:
    """Persist submitted text immediately and translate it asynchronously.

    ``lock`` is the application's shared SQLite-operation lock. Translation
    callbacks are always awaited after releasing it.
    """

    def __init__(
        self,
        conn: aiosqlite.Connection,
        translate: Translate | None,
        lock: asyncio.Lock,
    ) -> None:
        self._conn = conn
        self._translate = translate
        self._lock = lock
        self._wake = asyncio.Event()
        self._worker: asyncio.Task | None = None
        self._closed = False

    async def start(self) -> None:
        """Start one consumer, which also resumes persisted pending work."""
        if self._worker is not None and not self._worker.done():
            return
        self._closed = False
        self._worker = asyncio.create_task(self._worker_loop(), name="parro-qna-translations")
        self._wake.set()

    async def close(self) -> None:
        """Stop the consumer; interrupted translation remains pending for restart."""
        self._closed = True
        self._wake.set()
        worker = self._worker
        self._worker = None
        if worker is not None:
            worker.cancel()
            try:
                await worker
            except asyncio.CancelledError:
                pass

    async def submit(
        self,
        room_id: str,
        actor_id: str,
        participant_id: str,
        text: str,
        nickname: str,
        client_request_id: str,
    ) -> dict:
        """Persist a scoped text question and durable translation jobs."""
        normalized_text = self._validated_text(text)
        normalized_nickname = self._validated_nickname(nickname)
        if not isinstance(client_request_id, str) or not client_request_id.strip() or len(client_request_id) > _MAX_REQUEST_ID_LENGTH:
            raise InvalidQuestionError("A valid client request id is required.")
        client_request_id = client_request_id.strip()
        if not isinstance(room_id, str) or not room_id or not isinstance(actor_id, str) or not actor_id:
            raise InvalidQuestionError("A valid room and actor are required.")
        if not isinstance(participant_id, str) or not participant_id:
            raise InvalidQuestionError("A valid participant is required.")

        async with self._lock:
            await self._conn.execute("BEGIN IMMEDIATE")
            try:
                now = _utc_now()
                now_text = _timestamp(now)
                now_epoch = now.timestamp()
                cur = await self._conn.execute(
                    "SELECT r.id AS room_id, r.event_id, e.source_language, e.target_language "
                    "FROM sessions AS r JOIN events AS e ON e.id=r.event_id WHERE r.id=?",
                    (room_id,),
                )
                room = await cur.fetchone()
                if room is None:
                    raise RoomNotFoundError("The requested room does not exist.")

                cur = await self._conn.execute(
                    "SELECT a.id, a.role, a.event_id, a.room_id, a.invite_id, a.participant_id, "
                    "a.expires_at, a.revoked_at, "
                    "p.event_id AS participant_event_id, p.role AS participant_role, p.chosen_language "
                    "FROM access_sessions AS a "
                    "JOIN participants AS p ON p.id=a.participant_id "
                    "WHERE a.id=? AND a.participant_id=?",
                    (actor_id, participant_id),
                )
                actor = await cur.fetchone()
                expiry = _parse_expiry(actor["expires_at"]) if actor is not None else None
                if (
                    actor is None
                    or actor["role"] != "audience"
                    or actor["room_id"] is not None
                    or actor["invite_id"] is not None
                    or actor["revoked_at"] is not None
                    or expiry is None
                    or expiry <= now
                    or actor["participant_role"] != "audience"
                ):
                    raise ActorScopeError("The actor is not an active audience session for this participant.")

                cur = await self._conn.execute(
                    "SELECT q.id, q.session_id AS room_id, q.participant_id, q.mode, q.status, "
                    "q.source_text, q.translated_text AS legacy_translation, "
                    "d.nickname, d.created_at AS detail_created_at, d.translation_status, "
                    "t.translated_text AS selected_translation, t.status AS selected_status, "
                    "d.question_id AS detail_question_id "
                    "FROM question_details AS d "
                    "JOIN questions AS q ON q.id=d.question_id "
                    "LEFT JOIN question_translations AS t ON t.question_id=q.id AND t.language=? "
                    "WHERE d.actor_id=? AND d.client_request_id=?",
                    (actor["chosen_language"], actor_id, client_request_id),
                )
                existing = await cur.fetchone()
                if existing is not None:
                    if (
                        existing["room_id"] != room_id
                        or existing["participant_id"] != participant_id
                        or existing["source_text"] != normalized_text
                        or existing["nickname"] != normalized_nickname
                    ):
                        raise RequestConflictError("The client request id was already used for another payload.")
                    if (
                        actor["event_id"] != room["event_id"]
                        or actor["participant_event_id"] != room["event_id"]
                    ):
                        raise ActorScopeError("The actor is not active for this room.")
                    await self._conn.commit()
                    return _question_dict(existing)

                if (
                    actor["event_id"] != room["event_id"]
                    or actor["participant_event_id"] != room["event_id"]
                ):
                    raise ActorScopeError("The actor is not active for this room.")

                window_start = _timestamp(now - _RATE_WINDOW)
                cur = await self._conn.execute(
                    "SELECT COUNT(*) AS n FROM question_details WHERE actor_id=? AND created_at>=?",
                    (actor_id, window_start),
                )
                if (await cur.fetchone())["n"] >= _RATE_LIMIT:
                    raise RateLimitError("Question rate limit exceeded.")

                question_id = uuid.uuid4().hex
                translation_state = "pending" if self._translate is not None else "unavailable"
                await self._conn.execute(
                    "INSERT INTO questions "
                    "(id, session_id, participant_id, mode, status, source_text, translated_text, created_at) "
                    "VALUES (?,?,?,?,?,?,NULL,?)",
                    (question_id, room_id, participant_id, "text", "posted", normalized_text, now_epoch),
                )
                await self._conn.execute(
                    "INSERT INTO question_details "
                    "(question_id, nickname, actor_id, client_request_id, created_at, translation_status) "
                    "VALUES (?,?,?,?,?,?)",
                    (question_id, normalized_nickname, actor_id, client_request_id, now_text, translation_state),
                )
                languages = tuple(dict.fromkeys((room["source_language"], room["target_language"])))
                await self._conn.executemany(
                    "INSERT INTO question_translations (question_id, language, status, updated_at) "
                    "VALUES (?,?,?,?)",
                    [(question_id, language, translation_state, now_text) for language in languages],
                )
                await self._conn.commit()
            except BaseException:
                await self._conn.rollback()
                raise

            if translation_state == "pending":
                self._wake.set()
            return {
                "id": question_id,
                "mode": "text",
                "status": "posted",
                "source_text": normalized_text,
                "translated_text": None,
                "nickname": normalized_nickname,
                "translation_status": _translation_status(translation_state),
                "created_at": now_epoch,
            }

    async def public_thread(self, room_id: str, language: str = "en") -> list[dict]:
        """Return visible room questions with translation for the selected language."""
        async with self._lock:
            cur = await self._conn.execute(
                "SELECT q.id, q.mode, q.status, q.source_text, "
                "q.translated_text AS legacy_translation, d.question_id AS detail_question_id, "
                "d.nickname, d.created_at AS detail_created_at, d.translation_status, "
                "t.translated_text AS selected_translation, t.status AS selected_status "
                "FROM questions AS q "
                "LEFT JOIN question_details AS d ON d.question_id=q.id "
                "LEFT JOIN question_translations AS t ON t.question_id=q.id AND t.language=? "
                "WHERE q.session_id=? AND q.status NOT IN ('hidden','rejected') "
                "ORDER BY q.rowid",
                (language, room_id),
            )
            return [_question_dict(row) for row in await cur.fetchall()]

    async def hide(self, room_id: str, question_id: str) -> dict:
        """Hide one room's question without touching queued translation state."""
        async with self._lock:
            await self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = await self._conn.execute(
                    "SELECT id FROM questions WHERE id=? AND session_id=?",
                    (question_id, room_id),
                )
                if await cur.fetchone() is None:
                    raise QuestionNotFoundError("The question does not belong to this room.")
                await self._conn.execute(
                    "UPDATE questions SET status='hidden' WHERE id=? AND session_id=?",
                    (question_id, room_id),
                )
                cur = await self._conn.execute(
                    "SELECT q.id, q.mode, q.status, q.source_text, "
                    "q.translated_text AS legacy_translation, d.question_id AS detail_question_id, "
                    "d.nickname, d.created_at AS detail_created_at, d.translation_status, "
                    "t.translated_text AS selected_translation, t.status AS selected_status "
                    "FROM questions AS q "
                    "LEFT JOIN question_details AS d ON d.question_id=q.id "
                    "LEFT JOIN question_translations AS t ON t.question_id=q.id AND t.language='en' "
                    "WHERE q.id=? AND q.session_id=?",
                    (question_id, room_id),
                )
                hidden_question = await cur.fetchone()
                await self._conn.commit()
            except BaseException:
                await self._conn.rollback()
                raise
        return _question_dict(hidden_question)

    @staticmethod
    def _validated_text(text: str) -> str:
        if not isinstance(text, str):
            raise InvalidQuestionError("Question text must be text.")
        if len(text) > _MAX_QUESTION_LENGTH:
            raise InvalidQuestionError("Question text exceeds 4000 characters.")
        normalized = text.strip()
        if not normalized:
            raise InvalidQuestionError("Question text cannot be empty.")
        return normalized

    @staticmethod
    def _validated_nickname(nickname: str) -> str:
        if not isinstance(nickname, str):
            raise InvalidQuestionError("A nickname is required.")
        if len(nickname) > _MAX_NICKNAME_LENGTH:
            raise InvalidQuestionError("Nickname exceeds 80 characters.")
        normalized = nickname.strip()
        if not normalized:
            raise InvalidQuestionError("A nickname is required.")
        return normalized

    async def _worker_loop(self) -> None:
        while not self._closed:
            try:
                job = await self._next_pending_job()
                if job is None:
                    try:
                        await asyncio.wait_for(self._wake.wait(), timeout=30.0)
                    except TimeoutError:
                        pass
                    continue
                await self._translate_job(job)
            except asyncio.CancelledError:
                raise
            except Exception:
                # A transient DB failure must leave the durable job pending and
                # must not terminate the only consumer. No provider error is logged.
                await asyncio.sleep(_WORKER_RETRY_SECONDS)

    async def _next_pending_job(self) -> aiosqlite.Row | None:
        async with self._lock:
            self._wake.clear()
            cur = await self._conn.execute(
                "SELECT t.question_id, t.language, q.source_text "
                "FROM question_translations AS t "
                "JOIN questions AS q ON q.id=t.question_id "
                "WHERE t.status='pending' AND q.mode='text' "
                "ORDER BY q.rowid, t.language LIMIT 1"
            )
            return await cur.fetchone()

    async def _translate_job(self, job: aiosqlite.Row) -> None:
        if self._translate is None:
            translated_text = None
            status = "unavailable"
        else:
            try:
                translated_text = await asyncio.wait_for(
                    self._translate(job["source_text"], job["language"]),
                    timeout=_TRANSLATION_TIMEOUT_SECONDS,
                )
                if translated_text is None:
                    status = "unavailable"
                elif not isinstance(translated_text, str) or not translated_text.strip():
                    status = "failed"
                    translated_text = None
                else:
                    status = "completed"
                    translated_text = translated_text.strip()
            except asyncio.CancelledError:
                raise
            except Exception:
                status = "failed"
                translated_text = None

        updated_at = _timestamp(_utc_now())
        async with self._lock:
            await self._conn.execute("BEGIN IMMEDIATE")
            try:
                await self._conn.execute(
                    "UPDATE question_translations SET translated_text=?, status=?, updated_at=? "
                    "WHERE question_id=? AND language=? AND status='pending'",
                    (translated_text, status, updated_at, job["question_id"], job["language"]),
                )
                cur = await self._conn.execute(
                    "SELECT status FROM question_translations WHERE question_id=?",
                    (job["question_id"],),
                )
                statuses = [row["status"] for row in await cur.fetchall()]
                if statuses:
                    if "pending" in statuses:
                        aggregate = "pending"
                    elif "failed" in statuses:
                        aggregate = "failed"
                    elif "unavailable" in statuses:
                        aggregate = "unavailable"
                    else:
                        aggregate = "completed"
                    await self._conn.execute(
                        "UPDATE question_details SET translation_status=? WHERE question_id=?",
                        (aggregate, job["question_id"]),
                    )
                await self._conn.commit()
            except BaseException:
                await self._conn.rollback()
                raise
