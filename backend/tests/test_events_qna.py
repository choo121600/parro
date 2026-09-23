"""Phase 3/4 (key-independent) tests: event/session persistence + text Q&A.

Event lifecycle (event > sessions, non-enumerable ids) and the text-Q&A MVP gate
(post/translate/rate-limit/moderate) are verified with in-memory SQLite + the
deterministic translator. Live voice audio + broadcast are out of scope here.
"""

from __future__ import annotations

import pytest

from app.db import connect
from app.events import repo
from app.translation.text import make_translator
from app.qna.models import QuestionMode, QuestionStatus
from app.qna.service import QnAService, RateLimitError


@pytest.fixture
async def conn():
    c = await connect(":memory:")
    yield c
    await c.close()


@pytest.mark.asyncio
async def test_event_session_participant_lifecycle(conn):
    event = await repo.create_event(conn, "Apache Community Meetup", "en", "ko")
    assert len(event["id"]) >= 16 and event["join_token"]        # non-enumerable
    s1 = await repo.create_session(conn, event["id"], "Keynote")
    await repo.create_session(conn, event["id"], "Airflow Deep Dive")
    await repo.set_session_live(conn, s1["id"], True)
    sessions = await repo.list_sessions(conn, event["id"])
    assert len(sessions) == 2                                     # event > multiple sessions
    assert any(s["is_live"] for s in sessions)
    p = await repo.add_participant(conn, event["id"], "ko")
    assert p["role"] == "audience"


@pytest.mark.asyncio
async def test_text_qna_posts_translated_and_rate_limits(conn):
    event = await repo.create_event(conn, "Meetup", "en", "ko")
    session = await repo.create_session(conn, event["id"], "Talk")
    translate = make_translator({"scheduler": "스케줄러"})
    svc = QnAService(conn, translate, max_per_window=3, window_seconds=1000.0, now=lambda: 0.0)

    q = await svc.post_text_question(session["id"], "p1", "how does the scheduler retry")
    assert q.mode is QuestionMode.TEXT and q.status is QuestionStatus.POSTED
    assert "스케줄러" in (q.translated_text or "")                # auto-translated + glossary

    await svc.post_text_question(session["id"], "p1", "second")
    await svc.post_text_question(session["id"], "p1", "third")
    with pytest.raises(RateLimitError):
        await svc.post_text_question(session["id"], "p1", "fourth")  # over the limit

    with pytest.raises(ValueError):
        await svc.post_text_question(session["id"], "p2", "   ")      # empty rejected


@pytest.mark.asyncio
async def test_voice_qna_requires_approval_and_moderation_hides(conn):
    event = await repo.create_event(conn, "Meetup", "en", "ko")
    session = await repo.create_session(conn, event["id"], "Talk")
    svc = QnAService(conn, make_translator({}), now=lambda: 0.0)

    v = await svc.request_voice_question(session["id"], "p1")
    assert v.mode is QuestionMode.VOICE and v.status is QuestionStatus.POSTED  # awaits approval
    await svc.approve_voice(v.id)

    t = await svc.post_text_question(session["id"], "p2", "hello")
    await svc.moderate_hide(t.id)
    thread = await svc.public_thread(session["id"])
    ids = {q.id for q in thread}
    assert t.id not in ids                       # hidden removed from public thread
    assert v.id in ids                           # approved voice question remains
