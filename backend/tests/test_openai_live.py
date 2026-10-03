"""Live OpenAI integration test (Phase-1 spike).

SKIPPED unless PARRO_RUN_LIVE_PROVIDER_TESTS is exactly '1' and OPENAI_API_KEY
is nonblank. An inherited key alone does not authorize paid translation calls.
Only after explicit cost authorization, with the key supplied securely:
    PARRO_RUN_LIVE_PROVIDER_TESTS=1 uv run --extra dev pytest tests/test_openai_live.py -q
The flag is a technical guard, not permission for paid or public execution.
"""

from __future__ import annotations

import os

import pytest

from app.translation.base import Direction

pytestmark = pytest.mark.skipif(
    os.getenv("PARRO_RUN_LIVE_PROVIDER_TESTS") != "1" or not os.getenv("OPENAI_API_KEY", "").strip(),
    reason="requires explicit PARRO_RUN_LIVE_PROVIDER_TESTS=1 and nonblank OPENAI_API_KEY (paid provider)",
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
