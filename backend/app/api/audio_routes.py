"""Authenticated control, microphone ingestion and listener state transport."""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import secrets
from typing import Literal

from anyio import CancelScope
from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from pydantic import Field

from app.api.routes import COOKIES, Input, Language, Role, _actor, _origin, _room, fail
from app.events import repo
from app.media.livekit_token import mint_listener_token
from app.rooms.service import RoomConflictError

router = APIRouter(prefix="/api")

# A speaker socket silent this long (no frames at all, not merely quiet speech) is dropped.
MIC_STALL_SECONDS = 30


class Generation(Input):
    generation: int = Field(ge=0)


class Epoch(Input):
    expected_epoch: int = Field(ge=0)


class Delegate(Epoch):
    speaker_session_id: str = Field(min_length=1, max_length=100)


class Command(Epoch):
    command_id: str = Field(min_length=1, max_length=100)
    action: Literal["start", "stop"]


async def _access(request: Request, room_id: str, roles: tuple[str, ...], mutation: bool = False):
    async with request.app.state.db_lock:
        actor = await _actor(request, roles, mutation=mutation)
        await _room(request, room_id, actor)
        return actor


async def _call(operation):
    try:
        return await operation
    except PermissionError:
        fail(403, "room_authorization", "This room permission is no longer valid.")
    except RoomConflictError as error:
        fail(409, "room_conflict", str(error))
    except LookupError:
        fail(404, "room_not_found", "The room or participant does not exist.")
    except ValueError as error:
        fail(422, "invalid_command", str(error))


async def snapshot(app, room_id: str, actor: dict):
    value = await app.state.rooms.state(room_id, actor["id"])
    async with app.state.db_lock:
        settings = await repo.get_room_settings(app.state.db, room_id)
    return {
        **value, **app.state.audio.status(room_id), **settings,
        "source_is_mine": value.get("source_owner_id") == actor["id"],
        "can_control": (actor["role"] == "admin" and value["control_holder"] == "admin")
        or (actor["role"] == "speaker" and value.get("holder_id") == actor["id"]),
    }


@router.get("/rooms/{room_id}/state")
async def state(room_id: str, request: Request):
    actor = await _access(request, room_id, ("admin", "speaker", "audience"))
    return await _call(snapshot(request.app, room_id, actor))


@router.post("/rooms/{room_id}/source/claim")
async def claim(room_id: str, request: Request):
    actor = await _access(request, room_id, ("speaker",), True)
    if not request.app.state.audio.supported:
        fail(503, "audio_unavailable", "Configure the audio provider and media service first.")
    return await _call(request.app.state.rooms.claim_source(room_id, actor["id"]))


@router.post("/rooms/{room_id}/source/release")
async def release(room_id: str, body: Generation, request: Request):
    actor = await _access(request, room_id, ("speaker",), True)
    result = await _call(request.app.state.rooms.release_source(room_id, actor["id"], body.generation))
    await request.app.state.audio.reset(room_id)
    return result


@router.post("/rooms/{room_id}/control/delegate")
async def delegate(room_id: str, body: Delegate, request: Request):
    actor = await _access(request, room_id, ("admin",), True)
    return await _call(request.app.state.rooms.delegate(room_id, actor["id"], body.expected_epoch, body.speaker_session_id))


@router.post("/rooms/{room_id}/control/reclaim")
async def reclaim(room_id: str, body: Epoch, request: Request):
    actor = await _access(request, room_id, ("admin",), True)
    return await _call(request.app.state.rooms.reclaim(room_id, actor["id"], body.expected_epoch))


@router.post("/rooms/{room_id}/control/renew")
async def renew(room_id: str, body: Epoch, request: Request):
    actor = await _access(request, room_id, ("speaker",), True)
    return await _call(request.app.state.rooms.renew_control(room_id, actor["id"], body.expected_epoch))


@router.post("/rooms/{room_id}/commands")
async def command(room_id: str, body: Command, request: Request):
    actor = await _access(request, room_id, ("admin", "speaker"), True)
    if body.action == "start" and not request.app.state.audio.supported:
        fail(503, "audio_unavailable", "Audio provider and media service are unavailable.")
    result = await _call(request.app.state.rooms.command(room_id, actor["id"], body.expected_epoch, body.command_id, body.action))
    source = request.app.state.audio.inputs.get(room_id)
    if source and source.generation != result["source_generation"]:
        await request.app.state.audio.reset(room_id)
    return result


@router.post("/rooms/{room_id}/media-token")
async def media_token(room_id: str, request: Request):
    actor = await _access(request, room_id, ("audience",), True)
    async with request.app.state.db_lock:
        if not (await repo.get_room_settings(request.app.state.db, room_id))["audio_enabled"]:
            fail(403, "audio_disabled", "The organizer turned off listening for this event.")
    runtime = request.app.state.audio
    public_url = os.getenv("PARRO_LIVEKIT_PUBLIC_URL")
    if not runtime.supported or not public_url:
        fail(503, "media_unavailable", "The public media address has not been configured.")
    token = mint_listener_token(
        runtime.api_key, runtime.api_secret, room=f"parro-{room_id}",
        identity=f"aud-{actor['id']}-{secrets.token_hex(6)}",
    )
    return {"url": public_url, "token": token, "room_id": room_id}


async def _ws_actor(ws: WebSocket, role: str, room_id: str) -> dict:
    if role not in COOKIES:
        raise PermissionError("Invalid role")
    async with ws.app.state.db_lock:
        actor = await ws.app.state.sessions.current(ws.cookies.get(COOKIES[role]))
        if actor is None or actor["role"] != role:
            raise PermissionError("Expired session")
        await _room(ws, room_id, actor)
        return actor


@router.websocket("/rooms/{room_id}/audio-input")
async def audio_input(ws: WebSocket, room_id: str):
    source = None
    actor = None
    try:
        _origin(ws)
        actor = await _ws_actor(ws, "speaker", room_id)
        await ws.accept()
        hello = await asyncio.wait_for(ws.receive_json(), timeout=10)
        if not isinstance(hello, dict) or hello.get("type") != "hello":
            raise ValueError("Microphone handshake required")
        csrf = hello.get("csrf_token")
        if not isinstance(csrf, str) or not hmac.compare_digest(csrf.encode(), actor["csrf_token"].encode()):
            raise PermissionError("Invalid CSRF token")
        generation, rate = hello.get("generation"), hello.get("sample_rate")
        if type(generation) is not int or type(rate) is not int:
            raise ValueError("Invalid microphone format")
        source = await ws.app.state.audio.open_input(
            room_id, actor, generation, rate, lambda: _close_socket(ws, 4009, "Source generation changed"),
        )
        await ws.send_json({"type": "ready", "generation": generation})
        while True:
            raw = await asyncio.wait_for(ws.receive_text(), timeout=MIC_STALL_SECONDS)
            if len(raw) > 32768:
                raise ValueError("Microphone frame too large")
            message = json.loads(raw)
            if not isinstance(message, dict):
                raise ValueError("Invalid frame")
            await ws.app.state.audio.feed(source, message)
    except WebSocketDisconnect:
        pass
    except (PermissionError, RoomConflictError, HTTPException):
        await _close_socket(ws, 4009, "Microphone permission or generation changed")
    except (ValueError, asyncio.TimeoutError):
        await _close_socket(ws, 4400, "Invalid or stalled microphone input")
    finally:
        with CancelScope(shield=True):
            if source:
                try:
                    await ws.app.state.audio.close_input(source)
                finally:
                    if actor:
                        try:
                            await ws.app.state.rooms.release_source(room_id, actor["id"], source.generation)
                        except (PermissionError, ValueError, LookupError):
                            pass  # Already released/revoked/new generation: never release its replacement.


async def _close_socket(ws: WebSocket, code: int, reason: str):
    try:
        await ws.close(code=code, reason=reason)
    except (RuntimeError, WebSocketDisconnect):
        pass  # The peer or an explicit room reset already closed this socket.


@router.websocket("/rooms/{room_id}/stream")
async def stream(ws: WebSocket, room_id: str, role: Role = "audience", language: Language = "ko"):
    subscription = None
    try:
        _origin(ws)
        actor = await _ws_actor(ws, role, room_id)
        await ws.accept()
        subscription = ws.app.state.audio.hub.subscribe(room_id, language)
        await ws.send_json({"type": "state", "snapshot": await snapshot(ws.app, room_id, actor)})
        while True:
            actor = await _ws_actor(ws, role, room_id)
            try:
                message = await asyncio.wait_for(subscription.queue.get(), timeout=2)
                # Revocation may have happened during the queue wait.
                await _ws_actor(ws, role, room_id)
                await ws.send_json(message)
            except asyncio.TimeoutError:
                await ws.send_json({"type": "state", "snapshot": await snapshot(ws.app, room_id, actor)})
    except WebSocketDisconnect:
        pass
    except (PermissionError, ValueError, HTTPException):
        await _close_socket(ws, 4403, "Room access is no longer available")
    finally:
        if subscription:
            ws.app.state.audio.hub.unsubscribe(room_id, language, subscription)
