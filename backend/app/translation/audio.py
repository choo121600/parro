"""Speech-to-Text and Text-to-Speech interfaces for the composable audio pipeline.

The composable path (ADR-1) is: source audio -> STT -> translation LLM -> TTS ->
target audio. Keeping STT and TTS behind interfaces means a provider swap (or a
future Speech-to-Speech provider) never leaks into the pipeline. Concrete OpenAI
adapters live in ``app.translation.providers.openai_audio``.
"""

from __future__ import annotations

import abc


class SpeechToText(abc.ABC):
    name: str = "abstract-stt"

    @abc.abstractmethod
    async def transcribe(self, audio: bytes, language: str, *, filename: str = "audio.mp3") -> str:
        """Transcribe a chunk of source-language audio to text.
        ``language`` is an ISO-639-1 code (e.g. ``en`` / ``ko``)."""


class TextToSpeech(abc.ABC):
    name: str = "abstract-tts"

    @abc.abstractmethod
    async def synthesize(self, text: str, language: str) -> bytes:
        """Synthesize target-language speech (audio bytes) from confirmed text,
        using a fixed neutral voice (ADR-6)."""
