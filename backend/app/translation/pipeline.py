"""Composable audio translation pipeline (ADR-1 composable path).

source audio --STT--> source text --translate--> target text --TTS--> target audio

Batch/chunked mode: each audio chunk is transcribed and translated as a settled
("confirmed") segment, so it directly yields the original caption + translated
caption + translated audio the clients render. Streaming meaning-safety hold
(app.translation.segment) applies to the lower-latency Realtime path added later.

Provider-neutral: STT, TTS, and the translate step are all injected, so the same
pipeline runs against OpenAI, a mock, or a future Speech-to-Speech provider.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from app.translation.audio import SpeechToText, TextToSpeech
from app.translation.base import Direction
from app.translation.glossary import Glossary

# ISO-639-1 source/target per direction (MVP EN<->KO; extendable).
_LANGS: dict[Direction, tuple[str, str]] = {
    Direction.EN_TO_KO: ("en", "ko"),
    Direction.KO_TO_EN: ("ko", "en"),
}

Translate = Callable[[str, Direction, str], Awaitable[str]]


@dataclass(slots=True)
class AudioTranslationResult:
    direction: Direction
    original_text: str
    translated_text: str
    translated_audio: bytes


class AudioTranslationPipeline:
    def __init__(
        self,
        stt: SpeechToText,
        tts: TextToSpeech,
        translate: Translate,
        glossary: Glossary | None = None,
    ) -> None:
        self._stt = stt
        self._tts = tts
        self._translate = translate
        self._glossary = glossary

    async def process_chunk(self, audio: bytes, direction: Direction) -> AudioTranslationResult:
        src, tgt = _LANGS[direction]
        original = await self._stt.transcribe(audio, src)
        if not original:
            return AudioTranslationResult(direction, "", "", b"")
        glossary_instruction = self._glossary.as_instruction() if self._glossary else ""
        translated = await self._translate(original, direction, glossary_instruction)
        if self._glossary:
            # Enforce registered terminology on the confirmed segment (Critic C6).
            translated = self._glossary.enforce(translated)
        audio_out = await self._tts.synthesize(translated, tgt) if translated else b""
        return AudioTranslationResult(direction, original, translated, audio_out)
