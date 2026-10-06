"""Parro API lifecycle: one SQLite owner and one durable question worker."""

from __future__ import annotations

import asyncio
import contextlib
import os

from fastapi import FastAPI, Request

from app.api.routes import router
from app.api.audio_routes import router as audio_router
from app.auth import SessionService
from app.config import Settings
from app.db import connect
from app.events import repo as events_repo
from app.qna.service import QnAService
from app.reliability import finalize_resources
from app.rooms.runtime import AudioRuntime
from app.rooms.service import RoomService


def _db_path(config: Settings) -> str:
    explicit = os.getenv("PARRO_DB_PATH")
    if explicit:
        return explicit
    marker = ":///"
    return config.database_url.split(marker, 1)[1] if marker in config.database_url else config.database_url


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    config = Settings.from_env()
    conn = await connect(_db_path(config))
    translator = None
    interpreter = None
    audio = None
    qna = None
    original = None
    try:
        app.state.db = conn
        app.state.db_lock = asyncio.Lock()
        app.state.sessions = SessionService(conn)
        app.state.access_attempts = {}
        app.state.rooms = RoomService(conn, app.state.db_lock)
        await app.state.rooms.reset_after_restart()
        if config.openai_api_key:
            from app.translation.providers.openai_text import OpenAITextTranslator
            from app.translation.providers.openai_timed import OpenAITimedInterpreter

            translator = OpenAITextTranslator(
                config.openai_api_key, model=os.getenv("OPENAI_TRANSLATION_MODEL", "gpt-4o-mini"),
            )
            interpreter = OpenAITimedInterpreter(
                config.openai_api_key, translation_model=os.getenv("OPENAI_TRANSLATION_MODEL", "gpt-4o-mini"),
            )
        async def room_glossary(room_id: str) -> list[dict]:
            async with app.state.db_lock:
                return await events_repo.get_room_glossary(conn, room_id)

        async def room_settings(room_id: str) -> dict:
            async with app.state.db_lock:
                return await events_repo.get_room_settings(conn, room_id)

        audio = AudioRuntime(
            app.state.rooms, interpreter, config.livekit_url, config.livekit_api_key, config.livekit_api_secret,
            drafts=os.getenv("PARRO_DRAFT_CAPTIONS", "1") != "0", glossary=room_glossary,
            settings=room_settings,
        )
        app.state.audio = audio
        qna = QnAService(conn, translator.translate_to if translator else None, app.state.db_lock)
        app.state.qna = qna
        await qna.start()
        yield
    except BaseException as error:
        original = error
        raise
    finally:
        actions = []
        if audio:
            actions.append(("audio runtime", audio.close))
        elif interpreter:
            actions.append(("timed interpreter", interpreter.close))
        if qna:
            actions.append(("question worker", qna.close))
        if translator:
            actions.append(("question translator", translator.close))
        actions.append(("SQLite", conn.close))
        await finalize_resources(actions, original=original)


app = FastAPI(title="Parro", version="0.1.0", lifespan=lifespan)
app.include_router(router)
app.include_router(audio_router)


@app.middleware("http")
async def response_security(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/readyz")
async def readyz() -> dict[str, object]:
    config = Settings.from_env()
    return {
        "status": "ok",
        "provider_credentials_available": bool(config.openai_api_key),
        "source_language": config.source_language,
        "target_language": config.target_language,
        "audio_supported": bool(config.openai_api_key and config.livekit_url and config.livekit_api_key and config.livekit_api_secret),
    }
