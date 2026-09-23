"""Composable audio pipeline tests (key-independent, mock STT/TTS/translate)."""

from __future__ import annotations

import pytest

from app.translation.audio import SpeechToText, TextToSpeech
from app.translation.base import Direction
from app.translation.glossary import Glossary
from app.translation.pipeline import AudioTranslationPipeline


class _MockSTT(SpeechToText):
    def __init__(self, text: str) -> None:
        self._text = text

    async def transcribe(self, audio: bytes, language: str, *, filename: str = "audio.mp3") -> str:
        return self._text


class _MockTTS(TextToSpeech):
    async def synthesize(self, text: str, language: str) -> bytes:
        return f"AUDIO[{language}]:{text}".encode()


async def _translate_en_to_ko(text: str, direction: Direction, glossary_instruction: str) -> str:
    return "스케줄러는 실패한 태스크를 재시도합니다."


@pytest.mark.asyncio
async def test_pipeline_transcribes_translates_and_synthesizes():
    pipeline = AudioTranslationPipeline(
        _MockSTT("The scheduler retries failed tasks."),
        _MockTTS(),
        _translate_en_to_ko,
        Glossary(terms={"스케줄러": "스케줄러"}),
    )
    r = await pipeline.process_chunk(b"<mp3 bytes>", Direction.EN_TO_KO)
    assert r.original_text == "The scheduler retries failed tasks."   # STT
    assert "스케줄러" in r.translated_text                            # translate + glossary
    assert r.translated_audio == b"AUDIO[ko]:" + r.translated_text.encode()  # TTS to target lang


@pytest.mark.asyncio
async def test_pipeline_short_circuits_on_silence():
    async def translate(text, direction, gi):  # should never be called
        raise AssertionError("translate called on empty transcript")

    r = await AudioTranslationPipeline(_MockSTT(""), _MockTTS(), translate).process_chunk(
        b"", Direction.KO_TO_EN
    )
    assert r.original_text == "" and r.translated_text == "" and r.translated_audio == b""
