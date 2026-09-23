"""Live OpenAI integration test (Phase-1 spike).

SKIPPED unless OPENAI_API_KEY is set, so the default suite stays key-independent
and free. Run it live with:
    cd backend && set -a && . ../.env && set +a && uv run --extra dev pytest tests/test_openai_live.py -q
"""

from __future__ import annotations

import os

import pytest

from app.translation.base import Direction

pytestmark = pytest.mark.skipif(
    not os.getenv("OPENAI_API_KEY"), reason="requires OPENAI_API_KEY (live provider)"
)


@pytest.mark.asyncio
async def test_openai_en_to_ko_exposes_text():
    from app.translation.providers.openai_text import OpenAITextTranslator

    t = OpenAITextTranslator(
        os.environ["OPENAI_API_KEY"], model=os.getenv("OPENAI_TRANSLATION_MODEL", "gpt-4o-mini")
    )
    result = await t.translate("The scheduler retries failed tasks.", Direction.EN_TO_KO)
    assert result.text.strip()                  # non-empty translation
    assert result.exposed_text is True          # HARD criterion (ADR-1)
    assert result.total_seconds > 0             # real latency measured
    assert result.time_to_first_token <= result.total_seconds
