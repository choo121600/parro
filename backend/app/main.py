"""Parro backend entrypoint (FastAPI + asyncio).

Wires the event/session repo, Q&A service, glossary, and caption broadcast hub
into a runnable service. Provider credentials are optional at this layer:
creating events, joining, text Q&A, and the caption WS work without a live
provider; live translation/audio is layered on in later phases.
"""

from __future__ import annotations

import contextlib
import os

from fastapi import FastAPI

from app.api.routes import router
from app.config import settings
from app.db import connect
from app.media.broadcast import BroadcastHub
from app.qna.service import QnAService
from app.translation.text import make_translator


def _build_translator():
    """Real OpenAI EN<->KO translation when a key is configured; otherwise the
    provider-independent glossary stand-in. Text Q&A (Korean audience -> English
    speaker) uses KO->EN."""
    if settings.openai_api_key:
        from app.translation.base import Direction
        from app.translation.providers.openai_text import OpenAITextTranslator

        translator = OpenAITextTranslator(
            settings.openai_api_key,
            model=os.getenv("OPENAI_TRANSLATION_MODEL", "gpt-4o-mini"),
        )

        async def translate(text: str) -> str:
            return (await translator.translate(text, Direction.KO_TO_EN)).text

        return translate
    return make_translator({})


def _db_path() -> str:
    # Accept a plain path or a sqlite+aiosqlite:/// URL; default to a local file.
    raw = os.getenv("PARRO_DB_PATH")
    if raw:
        return raw
    url = settings.database_url
    marker = ":///"
    return url.split(marker, 1)[1] if marker in url else "parro.db"


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    conn = await connect(_db_path())
    app.state.db = conn
    app.state.hub = BroadcastHub()
    # Provider-independent translator (glossary enforcement). A live provider
    # replaces the core with real EN<->KO translation in later phases.
    app.state.qna = QnAService(conn, _build_translator())
    try:
        yield
    finally:
        await conn.close()


app = FastAPI(title="Parro", version="0.0.0", lifespan=lifespan)
app.include_router(router)


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/readyz")
async def readyz() -> dict[str, object]:
    """Readiness + capability probe; never leaks credentials (security constraint)."""
    return {
        "status": "ok",
        "provider_credentials_available": settings.provider_credentials_available(),
        "source_language": settings.source_language,
        "target_language": settings.target_language,
    }
