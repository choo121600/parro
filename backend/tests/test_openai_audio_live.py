"""Live OpenAI audio round-trip test (Phase-1 audio spike).

SKIPPED unless PARRO_RUN_LIVE_PROVIDER_TESTS is exactly '1' and OPENAI_API_KEY
is nonblank. When separately authorized, this uses paid STT + TTS calls to
synthesize Korean speech and transcribe it back. An inherited key is not opt-in.

Only after explicit cost authorization, with the key supplied securely:
    PARRO_RUN_LIVE_PROVIDER_TESTS=1 uv run --extra dev pytest tests/test_openai_audio_live.py -q
The flag is a technical guard, not permission for paid or public execution.
"""

from __future__ import annotations

import os

import pytest

pytestmark = pytest.mark.skipif(
    os.getenv("PARRO_RUN_LIVE_PROVIDER_TESTS") != "1" or not os.getenv("OPENAI_API_KEY", "").strip(),
    reason="requires explicit PARRO_RUN_LIVE_PROVIDER_TESTS=1 and nonblank OPENAI_API_KEY (paid provider)",
)


@pytest.mark.asyncio
async def test_tts_then_stt_round_trip():
    from app.translation.providers.openai_audio import OpenAISTT, OpenAITTS

    key = os.environ["OPENAI_API_KEY"]
    audio = await OpenAITTS(key).synthesize("안녕하세요, 실시간 통역 테스트입니다.", "ko")
    assert len(audio) > 1000                    # real mp3 payload
    assert audio[:3] == b"ID3" or audio[0] == 0xFF   # mp3 header

    transcript = await OpenAISTT(key).transcribe(audio, "ko", filename="sample.mp3")
    assert transcript.strip()                   # transcribed something back
