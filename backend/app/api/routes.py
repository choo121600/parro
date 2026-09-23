"""HTTP + WebSocket API wiring the event/session repo, Q&A service, glossary, and
caption broadcast hub into a runnable service (Phase 3 backend surface).

Key-independent: no live provider is required to create events, join, post text
Q&A, or subscribe to the caption WS. The audio track (LiveKit) and live
translation are wired in later phases; caption/state fan-out already works.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

from app.events import repo
from app.qna.service import QnAService, RateLimitError
from app.translation.base import Direction

router = APIRouter()


class CreateEvent(BaseModel):
    name: str
    source_language: str = "en"
    target_language: str = "ko"


class CreateSession(BaseModel):
    title: str


class Join(BaseModel):
    chosen_language: str
    role: str = "audience"


class PostQuestion(BaseModel):
    participant_id: str
    text: str


@router.post("/events")
async def create_event(body: CreateEvent, request: Request) -> dict:
    return await repo.create_event(request.app.state.db, body.name, body.source_language, body.target_language)


@router.post("/events/{event_id}/sessions")
async def create_session(event_id: str, body: CreateSession, request: Request) -> dict:
    return await repo.create_session(request.app.state.db, event_id, body.title)


@router.get("/events/{event_id}/sessions")
async def list_sessions(event_id: str, request: Request) -> list[dict]:
    return await repo.list_sessions(request.app.state.db, event_id)


@router.post("/events/{event_id}/join")
async def join(event_id: str, body: Join, request: Request) -> dict:
    return await repo.add_participant(request.app.state.db, event_id, body.chosen_language, body.role)


@router.post("/sessions/{session_id}/questions")
async def post_question(session_id: str, body: PostQuestion, request: Request) -> dict:
    svc: QnAService = request.app.state.qna
    try:
        q = await svc.post_text_question(session_id, body.participant_id, body.text)
    except RateLimitError as e:
        raise HTTPException(status_code=429, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return {"id": q.id, "status": q.status.value, "translated_text": q.translated_text}


@router.get("/sessions/{session_id}/questions")
async def public_thread(session_id: str, request: Request) -> list[dict]:
    svc: QnAService = request.app.state.qna
    return [
        {"id": q.id, "mode": q.mode.value, "status": q.status.value,
         "source_text": q.source_text, "translated_text": q.translated_text}
        for q in await svc.public_thread(session_id)
    ]


@router.post("/questions/{question_id}/hide")
async def hide_question(question_id: str, request: Request) -> dict:
    await request.app.state.qna.moderate_hide(question_id)
    return {"id": question_id, "status": "hidden"}


_DIRECTION_TOKENS = {"en-ko": Direction.EN_TO_KO, "ko-en": Direction.KO_TO_EN}


@router.websocket("/sessions/{session_id}/captions/{direction}")
async def caption_stream(ws: WebSocket, session_id: str, direction: str) -> None:
    """Subscribe to the caption/state broadcast for one session+direction
    (``direction`` is the URL-safe token ``en-ko`` or ``ko-en``).
    Server-side audio (LiveKit) is separate; this is the WS caption channel."""
    d = _DIRECTION_TOKENS.get(direction)
    if d is None:
        await ws.close(code=4000)
        return
    hub = ws.app.state.hub
    await ws.accept()
    sub = hub.subscribe(session_id, d)
    try:
        while True:
            message = await sub.queue.get()
            await ws.send_json(message)
    except WebSocketDisconnect:
        pass
    finally:
        hub.unsubscribe(session_id, d, sub)
