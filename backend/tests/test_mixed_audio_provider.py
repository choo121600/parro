"""Explicitly gated provider probe using synthetic, TTS-generated speech.

This probe is not a physical-microphone or human-corpus validation result. It
keeps all generated PCM in memory and must only be run deliberately with
``PARRO_RUN_LIVE_AUDIO=1`` and ``OPENAI_API_KEY`` set.
"""

from __future__ import annotations

import os

import pytest

from app.translation.providers.openai_timed import OpenAITimedInterpreter
from app.translation.timed import MAX_TTS_SECONDS, SAMPLE_RATE, SAMPLE_WIDTH_BYTES, prepare_segments

_LIVE_ENABLED = os.getenv("PARRO_RUN_LIVE_AUDIO") == "1" and bool(os.getenv("OPENAI_API_KEY"))
pytestmark = pytest.mark.skipif(
    not _LIVE_ENABLED,
    reason="requires PARRO_RUN_LIVE_AUDIO=1 and OPENAI_API_KEY (live provider; synthetic TTS only)",
)

_SYNTHETIC_MIXED_PHRASES = (
    (("The deployment is ready.", "en"), ("다음 배포는 준비됐습니다.", "ko"), ("We can continue now.", "en")),
    (("The scheduler", "en"), ("는 다음 요청을 처리합니다.", "ko"), ("and retries failed tasks.", "en")),
    (("Please check", "en"), ("서버 상태", "ko"), ("before we start.", "en")),
)


@pytest.mark.asyncio
async def test_synthetic_tts_en_ko_en_phrases_preserve_timing_and_both_audio_branches():
    interpreter = OpenAITimedInterpreter(os.environ["OPENAI_API_KEY"])
    try:
        for phrase_index, parts in enumerate(_SYNTHETIC_MIXED_PHRASES):
            # A monolingual TTS instruction can omit later clauses in a mixed
            # prompt (observed by two transcribers). Generate each clause in its
            # own language, concatenate in memory, and retain all three parts.
            # This is not continuous human speech or physical-device evidence.
            source_parts = [await interpreter.synthesize(text, language) for text, language in parts]
            source_pcm = b"".join(source_parts)
            assert source_pcm and len(source_pcm) % SAMPLE_WIDTH_BYTES == 0
            spans = await interpreter.transcribe(source_pcm, sample_rate=SAMPLE_RATE)

            assert spans
            assert spans[0].start_sample == 0
            assert spans[-1].end_sample == len(source_pcm) // SAMPLE_WIDTH_BYTES
            assert all(span.language in ("en", "ko") for span in spans)
            assert spans[0].language == "en"
            assert spans[-1].language == "en", {
                "phrase_index": phrase_index,
                "source_seconds": len(source_pcm) / (SAMPLE_RATE * SAMPLE_WIDTH_BYTES),
                "spans": [(span.language, span.text) for span in spans],
            }
            assert "ko" in [span.language for span in spans]
            assert all(
                current.start_sample == previous.end_sample
                for previous, current in zip(spans, spans[1:])
            )

            first_sequence = phrase_index * 100
            prepared = [
                segment
                async for segment in prepare_segments(
                    source_pcm,
                    spans,
                    interpreter,
                    first_sequence=first_sequence,
                    sample_rate=SAMPLE_RATE,
                )
            ]
            assert len(prepared) == len(spans)
            for offset, (segment, span) in enumerate(zip(prepared, spans, strict=True)):
                source_slice = source_pcm[
                    span.start_sample * SAMPLE_WIDTH_BYTES : span.end_sample * SAMPLE_WIDTH_BYTES
                ]
                target_language = "ko" if span.language == "en" else "en"
                assert segment.sequence == first_sequence + offset
                assert segment.span == span
                assert segment.sample_rate == SAMPLE_RATE
                assert segment.texts[span.language] == span.text
                assert segment.texts[target_language].strip()
                assert segment.audio[span.language] == source_slice
                target_audio = segment.audio[target_language]
                assert isinstance(target_audio, bytes) and target_audio
                assert len(target_audio) % SAMPLE_WIDTH_BYTES == 0
                assert len(target_audio) <= SAMPLE_RATE * SAMPLE_WIDTH_BYTES * MAX_TTS_SECONDS
                assert segment.audio_errors == {}
    finally:
        await interpreter.close()
