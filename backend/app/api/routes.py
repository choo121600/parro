"""Same-origin event, invitation, and text-question API."""

from __future__ import annotations

import hmac
import os
import time
from typing import Literal

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.auth import (
    AuthError,
    InvalidCredentialsError,
    InvalidInviteError,
    ResourceNotFoundError,
    SetupRequiredError,
)
from app.events import repo
from app.translation.glossary import MAX_GLOSSARY_ENTRIES, MAX_GLOSSARY_TERM_CHARS
from app.qna.service import ActorScopeError, RateLimitError, RoomNotFoundError

router = APIRouter(prefix="/api")
Role = Literal["admin", "speaker", "audience"]
Language = Literal["en", "ko"]
COOKIES = {role: f"parro_{role}_session" for role in ("admin", "speaker", "audience")}


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Login(Input):
    username: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=1024)


class RoomInput(Input):
    title: str = Field(min_length=1, max_length=100)


class CreateEvent(Input):
    name: str = Field(min_length=1, max_length=200)
    rooms: list[RoomInput] = Field(min_length=1, max_length=30)


class GlossaryEntry(Input):
    term: str = Field(min_length=1, max_length=MAX_GLOSSARY_TERM_CHARS)
    translation: str = Field(default="", max_length=MAX_GLOSSARY_TERM_CHARS)


class GlossaryInput(Input):
    entries: list[GlossaryEntry] = Field(max_length=MAX_GLOSSARY_ENTRIES)


class EventSettingsInput(Input):
    audio_enabled: bool
    questions_enabled: bool


class Join(Input):
    join_token: str = Field(min_length=1, max_length=200)
    chosen_language: Language


class Exchange(Input):
    secret: str = Field(min_length=1, max_length=200)


class SpeakerRoom(Input):
    room_id: str = Field(min_length=1, max_length=200)


class PostQuestion(Input):
    nickname: str = Field(min_length=1, max_length=80)
    text: str = Field(min_length=1, max_length=4000)
    client_request_id: str = Field(min_length=1, max_length=100)


def fail(status: int, code: str, message: str) -> None:
    raise HTTPException(status, detail={"code": code, "message": message, "retryable": status in (429, 503)})


def _origin(request: Request) -> None:
    expected = os.getenv("PARRO_PUBLIC_URL") or os.getenv("PARRO_WEB_ORIGIN", "http://localhost:5173")
    if request.headers.get("origin") != expected.rstrip("/"):
        fail(403, "origin_rejected", "This request did not originate from the Parro website.")


def _limit(request: Request, bucket: str, maximum: int) -> None:
    now = time.monotonic()
    attempts = request.app.state.access_attempts
    for key in list(attempts):
        if not attempts[key] or now - attempts[key][-1] >= 60:
            del attempts[key]
    key = (bucket, request.client.host if request.client else "unknown")
    recent = [stamp for stamp in attempts.get(key, []) if now - stamp < 60]
    if len(recent) >= maximum or (key not in attempts and len(attempts) >= 4096):
        raise HTTPException(429, detail="Too many attempts. Try again in one minute.", headers={"Retry-After": "60"})
    attempts[key] = recent + [now]


async def _actor(request: Request, roles: tuple[str, ...], *, mutation: bool = False) -> dict:
    """Called under db_lock; the header selects a cookie, never grants a role."""
    role = request.headers.get("x-parro-role", "")
    if role not in roles:
        fail(403, "role_rejected", "This action is not available to your role.")
    actor = await request.app.state.sessions.current(request.cookies.get(COOKIES[role]))
    if actor is None or actor["role"] != role:
        fail(401, "session_expired", "Please sign in or open a valid invitation again.")
    if mutation:
        _origin(request)
        if not hmac.compare_digest(request.headers.get("x-csrf-token", "").encode(), actor["csrf_token"].encode()):
            fail(403, "csrf_rejected", "Reload the page and try again.")
    return actor


async def _room(request: Request, room_id: str, actor: dict) -> dict:
    room = await repo.get_room(request.app.state.db, room_id)
    if room is None:
        fail(404, "room_not_found", "The room does not exist.")
    if actor["role"] == "speaker" and actor["room_id"] != room_id:
        fail(403, "room_scope", "This invitation belongs to another room.")
    if actor["role"] == "audience" and actor["event_id"] != room["event_id"]:
        fail(403, "event_scope", "Join this event before participating.")
    return room


def _session_view(actor: dict | None) -> dict:
    setup_required = not (os.getenv("PARRO_ADMIN_USERNAME") and os.getenv("PARRO_ADMIN_PASSWORD_HASH"))
    if actor is None:
        return {"authenticated": False, "setup_required": setup_required, "role": None}
    return {
        "authenticated": True,
        "setup_required": setup_required,
        **{key: actor.get(key) for key in ("role", "csrf_token", "event_id", "room_id", "participant_id", "chosen_language")},
    }


def _issue(request: Request, response: Response, actor: dict) -> dict:
    public_url = os.getenv("PARRO_PUBLIC_URL") or os.getenv("PARRO_WEB_ORIGIN", "http://localhost:5173")
    response.set_cookie(
        actor["cookie_name"], actor["raw_session"], max_age=12 * 60 * 60,
        httponly=True, secure=public_url.startswith("https://"), samesite="strict", path="/api",
    )
    response.headers["Cache-Control"] = "no-store"
    return _session_view(actor)


@router.get("/me")
async def me(request: Request, role: Role) -> dict:
    async with request.app.state.db_lock:
        actor = await request.app.state.sessions.current(request.cookies.get(COOKIES[role]))
        return _session_view(actor if actor and actor["role"] == role else None)


@router.post("/admin/login")
async def login(body: Login, request: Request, response: Response) -> dict:
    _origin(request)
    _limit(request, "login", 10)
    async with request.app.state.db_lock:
        try:
            actor = await request.app.state.sessions.login(body.username, body.password)
        except SetupRequiredError:
            fail(503, "setup_required", "Configure administrator credentials on the server first.")
        except InvalidCredentialsError:
            fail(401, "invalid_credentials", "Invalid username or password.")
        old = request.cookies.get(COOKIES["admin"])
        if old:
            await request.app.state.sessions.logout(old)
    return _issue(request, response, actor)


@router.post("/admin/logout")
async def logout(request: Request, response: Response) -> dict:
    async with request.app.state.db_lock:
        await _actor(request, ("admin",), mutation=True)
        result = await request.app.state.sessions.logout(request.cookies.get(COOKIES["admin"]))
    response.delete_cookie(COOKIES["admin"], path="/api")
    return result


@router.get("/events")
async def events(request: Request) -> list[dict]:
    async with request.app.state.db_lock:
        await _actor(request, ("admin",))
        return await repo.list_events(request.app.state.db)


@router.post("/events")
async def create_event(body: CreateEvent, request: Request) -> dict:
    async with request.app.state.db_lock:
        await _actor(request, ("admin",), mutation=True)
        if not body.name.strip():
            fail(422, "invalid_name", "Enter an event name.")
        try:
            return await repo.create_event_with_rooms(
                request.app.state.db, body.name.strip(), "en", "ko", [room.title for room in body.rooms],
            )
        except ValueError as error:
            fail(422, "invalid_rooms", str(error))


@router.get("/events/{event_id}")
async def event(event_id: str, request: Request) -> dict:
    async with request.app.state.db_lock:
        await _actor(request, ("admin",))
        value = await repo.get_event(request.app.state.db, event_id)
        if value is None:
            fail(404, "event_not_found", "The event does not exist.")
        return value


@router.get("/events/{event_id}/glossary")
async def event_glossary(event_id: str, request: Request) -> dict:
    async with request.app.state.db_lock:
        await _actor(request, ("admin",))
        if await repo.get_event(request.app.state.db, event_id) is None:
            fail(404, "event_not_found", "The event does not exist.")
        return {"entries": await repo.get_glossary(request.app.state.db, event_id)}


@router.post("/events/{event_id}/glossary")
async def save_event_glossary(event_id: str, body: GlossaryInput, request: Request) -> dict:
    """Live captions use the saved glossary from their next utterance on."""
    entries, seen = [], set()
    for entry in body.entries:
        term, translation = entry.term.strip(), entry.translation.strip()
        if not term:
            fail(422, "invalid_glossary", "Glossary terms cannot be blank.")
        if term.casefold() in seen:
            fail(422, "duplicate_glossary_term", f"The term '{term}' is listed twice.")
        seen.add(term.casefold())
        entries.append({"term": term, "translation": translation})
    async with request.app.state.db_lock:
        await _actor(request, ("admin",), mutation=True)
        if await repo.get_event(request.app.state.db, event_id) is None:
            fail(404, "event_not_found", "The event does not exist.")
        return {"entries": await repo.set_glossary(request.app.state.db, event_id, entries)}


@router.get("/events/{event_id}/settings")
async def event_settings(event_id: str, request: Request) -> dict:
    async with request.app.state.db_lock:
        await _actor(request, ("admin",))
        if await repo.get_event(request.app.state.db, event_id) is None:
            fail(404, "event_not_found", "The event does not exist.")
        return await repo.get_settings(request.app.state.db, event_id)


@router.post("/events/{event_id}/settings")
async def save_event_settings(event_id: str, body: EventSettingsInput, request: Request) -> dict:
    """Audiences see the change within one state refresh; audio stops from the next utterance."""
    async with request.app.state.db_lock:
        await _actor(request, ("admin",), mutation=True)
        if await repo.get_event(request.app.state.db, event_id) is None:
            fail(404, "event_not_found", "The event does not exist.")
        return await repo.set_settings(
            request.app.state.db, event_id, audio_enabled=body.audio_enabled, questions_enabled=body.questions_enabled,
        )


@router.get("/join/{token}")
async def public_event(token: str, request: Request) -> dict:
    async with request.app.state.db_lock:
        value = await repo.get_event_by_join_token(request.app.state.db, token)
        if value is None:
            fail(404, "event_not_found", "This event link is invalid.")
        return {
            "event": {**value, "join_token": token},
            "rooms": await repo.list_sessions(request.app.state.db, value["id"]),
            "settings": await repo.get_settings(request.app.state.db, value["id"]),
        }


@router.post("/events/{event_id}/join")
async def join(event_id: str, body: Join, request: Request, response: Response) -> dict:
    _origin(request)
    _limit(request, "join", 1200)
    async with request.app.state.db_lock:
        value = await repo.get_event_by_join_token(request.app.state.db, body.join_token)
        if value is None or value["id"] != event_id:
            fail(404, "event_not_found", "This event link is invalid.")
        old = request.cookies.get(COOKIES["audience"])
        existing = await request.app.state.sessions.current(old)
        if existing and existing["role"] == "audience" and existing["event_id"] == event_id:
            await request.app.state.db.execute(
                "UPDATE participants SET chosen_language=? WHERE id=?",
                (body.chosen_language, existing["participant_id"]),
            )
            await request.app.state.db.commit()
            return _session_view({**existing, "chosen_language": body.chosen_language})
        if old:
            await request.app.state.sessions.logout(old)
        actor = await request.app.state.sessions.join_audience(event_id, body.chosen_language)
    return _issue(request, response, actor)


@router.get("/events/{event_id}/sessions")
async def rooms(event_id: str, request: Request) -> list[dict]:
    async with request.app.state.db_lock:
        actor = await _actor(request, ("admin", "speaker", "audience"))
        if actor["role"] != "admin" and actor["event_id"] != event_id:
            fail(403, "event_scope", "This session belongs to another event.")
        values = await repo.list_sessions(request.app.state.db, event_id)
        return values


@router.get("/rooms/{room_id}")
async def room_info(room_id: str, request: Request) -> dict:
    async with request.app.state.db_lock:
        actor = await _actor(request, ("admin", "speaker", "audience"))
        room = await _room(request, room_id, actor)
        value = await repo.get_event(request.app.state.db, room["event_id"])
        settings = await repo.get_settings(request.app.state.db, room["event_id"])
        return {"room": room, "event": {"id": value["id"], "name": value["name"]}, "settings": settings}


@router.get("/rooms/{room_id}/speaker-invites")
async def invites(room_id: str, request: Request) -> list[dict]:
    async with request.app.state.db_lock:
        actor = await _actor(request, ("admin",))
        await _room(request, room_id, actor)
        cursor = await request.app.state.db.execute(
            "SELECT id, room_id, expires_at, revoked_at FROM speaker_invites WHERE room_id=? ORDER BY created_at DESC", (room_id,),
        )
        return [dict(row) for row in await cursor.fetchall()]


@router.post("/rooms/{room_id}/speaker-invites")
async def issue_invite(room_id: str, request: Request) -> dict:
    async with request.app.state.db_lock:
        actor = await _actor(request, ("admin",), mutation=True)
        await _room(request, room_id, actor)
        result = await request.app.state.sessions.create_invite(room_id)
    await request.app.state.rooms.state(room_id, actor["id"])
    await request.app.state.audio.reset(room_id)
    return {**result, "id": result["invite_id"]}


@router.post("/speaker-invites/{invite_id}/revoke")
async def revoke(invite_id: str, request: Request) -> dict:
    async with request.app.state.db_lock:
        actor = await _actor(request, ("admin",), mutation=True)
        cursor = await request.app.state.db.execute("SELECT room_id FROM speaker_invites WHERE id=?", (invite_id,))
        invitation = await cursor.fetchone()
        try:
            result = await request.app.state.sessions.revoke_invite(invite_id)
        except InvalidInviteError:
            fail(404, "invite_not_found", "The invitation does not exist.")
    if invitation:
        room_id = invitation["room_id"]
        current = await request.app.state.rooms.state(room_id, actor["id"])
        source = request.app.state.audio.inputs.get(room_id)
        if source and source.generation != current["source_generation"]:
            await request.app.state.audio.reset(room_id)
    return result


@router.post("/speaker/exchange")
async def exchange(body: Exchange, request: Request, response: Response) -> dict:
    _origin(request)
    _limit(request, "exchange", 60)
    async with request.app.state.db_lock:
        try:
            actor = await request.app.state.sessions.exchange_invite(body.secret)
        except (InvalidInviteError, ResourceNotFoundError):
            fail(410, "invite_invalid", "This invitation is invalid, expired, or revoked.")
        except AuthError:
            fail(403, "access_denied", "The invitation cannot be used.")
    return _issue(request, response, actor)


@router.post("/speaker/room")
async def speaker_room(body: SpeakerRoom, request: Request, response: Response) -> dict:
    async with request.app.state.db_lock:
        actor = await _actor(request, ("speaker",), mutation=True)
        previous = actor["room_id"]
        try:
            moved = await request.app.state.sessions.switch_speaker_room(actor["id"], body.room_id)
        except InvalidInviteError:
            fail(401, "session_expired", "Please open a valid invitation again.")
        except ResourceNotFoundError:
            fail(404, "room_not_found", "The room does not exist in this event.")
    # Settle the old room: the revoked session no longer owns its source or control.
    current = await request.app.state.rooms.settle(previous)
    source = request.app.state.audio.inputs.get(previous)
    if source and source.generation != current["source_generation"]:
        await request.app.state.audio.reset(previous)
    return _issue(request, response, moved)


@router.get("/rooms/{room_id}/questions")
async def questions(room_id: str, request: Request, language: Language = "en") -> list[dict]:
    async with request.app.state.db_lock:
        actor = await _actor(request, ("admin", "speaker"))
        await _room(request, room_id, actor)
    return await request.app.state.qna.public_thread(room_id, language)


@router.post("/rooms/{room_id}/questions")
async def question(room_id: str, body: PostQuestion, request: Request) -> dict:
    async with request.app.state.db_lock:
        actor = await _actor(request, ("audience",), mutation=True)
        await _room(request, room_id, actor)
        if not (await repo.get_room_settings(request.app.state.db, room_id))["questions_enabled"]:
            fail(403, "questions_disabled", "The organizer is not taking questions for this event.")
    _limit(request, "question", 1200)
    try:
        return await request.app.state.qna.submit(
            room_id, actor["id"], actor["participant_id"], body.text, body.nickname, body.client_request_id,
        )
    except RateLimitError as error:
        raise HTTPException(429, detail=str(error), headers={"Retry-After": "30"}) from error
    except ActorScopeError:
        fail(401, "session_expired", "Rejoin the event before sending a question.")
    except RoomNotFoundError:
        fail(404, "room_not_found", "The room does not exist.")
    except ValueError as error:
        fail(422, "invalid_question", str(error))


@router.post("/rooms/{room_id}/questions/{question_id}/hide")
async def hide(room_id: str, question_id: str, request: Request) -> dict:
    async with request.app.state.db_lock:
        actor = await _actor(request, ("admin",), mutation=True)
        await _room(request, room_id, actor)
    try:
        return await request.app.state.qna.hide(room_id, question_id)
    except KeyError:
        fail(404, "question_not_found", "The question does not exist in this room.")
