"""Live OpenAI audio round-trip test (Phase-1 audio spike).

SKIPPED unless OPENAI_API_KEY is set. Proves the STT + TTS adapters work against
the real API by synthesizing Korean speech and transcribing it back.

Run live:  cd backend && set -a && . ../.env && set +a && uv run --extra dev pytest tests/test_openai_audio_live.py -q
"""

from __future__ import annotations

import os

import pytest

pytestmark = pytest.mark.skipif(
    not os.getenv("OPENAI_API_KEY"), reason="requires OPENAI_API_KEY (live provider)"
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
