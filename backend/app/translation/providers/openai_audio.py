"""OpenAI STT (Whisper) and TTS adapters for the composable audio pipeline.

STT: ``audio.transcriptions`` (whisper-1). TTS: ``audio.speech`` with a single
fixed neutral voice (ADR-6) reused for every speaker and both languages. Keys are
server-side only.
"""

from __future__ import annotations

from openai import AsyncOpenAI

from app.translation.audio import SpeechToText, TextToSpeech


class OpenAISTT(SpeechToText):
    name = "openai-whisper"

    def __init__(self, api_key: str, model: str = "whisper-1") -> None:
        if not api_key:
            raise ValueError("OpenAISTT requires an API key (OPENAI_API_KEY).")
        self._client = AsyncOpenAI(api_key=api_key)
        self._model = model

    async def transcribe(self, audio: bytes, language: str, *, filename: str = "audio.mp3") -> str:
        resp = await self._client.audio.transcriptions.create(
            model=self._model,
            file=(filename, audio),
            language=language,
        )
        return (resp.text or "").strip()


class OpenAITTS(TextToSpeech):
    name = "openai-tts"

    def __init__(self, api_key: str, model: str = "tts-1", voice: str = "alloy") -> None:
        if not api_key:
            raise ValueError("OpenAITTS requires an API key (OPENAI_API_KEY).")
        self._client = AsyncOpenAI(api_key=api_key)
        self._model = model
        self._voice = voice  # fixed neutral voice for all speakers/languages (ADR-6)

    async def synthesize(self, text: str, language: str) -> bytes:
        resp = await self._client.audio.speech.create(
            model=self._model,
            voice=self._voice,
            input=text,
            response_format="mp3",
        )
        return resp.content
