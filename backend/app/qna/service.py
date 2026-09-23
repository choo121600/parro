"""Q&A service (fact-qna-model / fact-qna-abuse).

Text Q&A is the MVP gate: free public thread, auto-translated, rate-limited, with
moderator hide/delete. Voice Q&A is experimental: it only advances an approval
state machine here; opening the live push-to-talk mic + reverse audio requires
media infra (human_blocked) and is intentionally not simulated.

Translation is injected (``translate``) so this logic is provider-independent and
testable with the deterministic mock/glossary path.
"""

from __future__ import annotations

import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable

import aiosqlite

from app.qna.models import Question, QuestionMode, QuestionStatus


class RateLimitError(RuntimeError):
    pass


class QnAService:
    def __init__(
        self,
        conn: aiosqlite.Connection,
        translate: Callable[[str], Awaitable[str]],
        *,
        max_per_window: int = 5,
        window_seconds: float = 30.0,
        now: Callable[[], float] = time.monotonic,
    ) -> None:
        self._conn = conn
        self._translate = translate
        self._max = max_per_window
        self._window = window_seconds
        self._now = now
        self._recent: dict[str, deque[float]] = {}

    def _check_rate(self, participant_id: str) -> None:
        t = self._now()
        dq = self._recent.setdefault(participant_id, deque())
        while dq and t - dq[0] > self._window:
            dq.popleft()
        if len(dq) >= self._max:
            raise RateLimitError(f"rate limit: max {self._max} questions per {self._window:g}s")
        dq.append(t)

    async def post_text_question(self, session_id: str, participant_id: str, source_text: str) -> Question:
        """Text question -> public thread immediately, auto-translated. No approval
        needed (approval is voice-only)."""
        if not source_text.strip():
            raise ValueError("empty question")
        self._check_rate(participant_id)
        q = Question(
            id=str(uuid.uuid4()),
            session_id=session_id,
            participant_id=participant_id,
            mode=QuestionMode.TEXT,
            status=QuestionStatus.POSTED,
            source_text=source_text,
            translated_text=await self._translate(source_text),
            created_at=self._now(),
        )
        await self._insert(q)
        return q

    async def request_voice_question(self, session_id: str, participant_id: str) -> Question:
        """Voice question -> awaits moderator approval (status POSTED). The live mic
        path is human_blocked (needs media infra) and is not opened here."""
        self._check_rate(participant_id)
        q = Question(
            id=str(uuid.uuid4()),
            session_id=session_id,
            participant_id=participant_id,
            mode=QuestionMode.VOICE,
            status=QuestionStatus.POSTED,
            source_text=None,
            translated_text=None,
            created_at=self._now(),
        )
        await self._insert(q)
        return q

    async def approve_voice(self, question_id: str) -> None:
        await self._set_status(question_id, QuestionStatus.APPROVED, require_mode=QuestionMode.VOICE)

    async def moderate_hide(self, question_id: str) -> None:
        await self._set_status(question_id, QuestionStatus.HIDDEN)

    async def public_thread(self, session_id: str) -> list[Question]:
        """Visible public thread: everything except hidden/rejected."""
        cur = await self._conn.execute(
            "SELECT * FROM questions WHERE session_id=? AND status NOT IN ('hidden','rejected') ORDER BY created_at",
            (session_id,),
        )
        rows = await cur.fetchall()
        return [self._row(r) for r in rows]

    async def _insert(self, q: Question) -> None:
        await self._conn.execute(
            "INSERT INTO questions (id, session_id, participant_id, mode, status, source_text, translated_text, created_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (q.id, q.session_id, q.participant_id, q.mode.value, q.status.value, q.source_text, q.translated_text, q.created_at),
        )
        await self._conn.commit()

    async def _set_status(self, question_id: str, status: QuestionStatus, *, require_mode: QuestionMode | None = None) -> None:
        cur = await self._conn.execute("SELECT mode FROM questions WHERE id=?", (question_id,))
        row = await cur.fetchone()
        if row is None:
            raise KeyError(question_id)
        if require_mode is not None and row["mode"] != require_mode.value:
            raise ValueError(f"question {question_id} is not {require_mode.value}")
        await self._conn.execute("UPDATE questions SET status=? WHERE id=?", (status.value, question_id))
        await self._conn.commit()

    @staticmethod
    def _row(r: aiosqlite.Row) -> Question:
        return Question(
            id=r["id"],
            session_id=r["session_id"],
            participant_id=r["participant_id"],
            mode=QuestionMode(r["mode"]),
            status=QuestionStatus(r["status"]),
            source_text=r["source_text"],
            translated_text=r["translated_text"],
            created_at=r["created_at"],
        )
