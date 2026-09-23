"""Deterministic MockProvider — key-independent development and testing.

Emits a scripted, reproducible event sequence so the emission state machine,
meaning-safety hold, glossary enforcement, and the translate-once invariant can
be verified without any live credentials. This is the fallback that lets Phases
0–1 architecture be built and tested before the live provider spike.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

from app.translation.base import (
    Direction,
    EventType,
    TranslationEvent,
    TranslationProvider,
)


class MockProvider(TranslationProvider):
    name = "mock"
    exposes_text = True  # mock exposes text, so the whole text-level pipeline is exercisable

    def __init__(self, script: list[TranslationEvent] | None = None) -> None:
        self._script = script or []
        self._started = False
        self._audio_in: list[bytes] = []

    async def start_session(self, direction: Direction, *, glossary: dict[str, str] | None = None) -> None:
        self._started = True
        self._direction = direction

    async def send_audio(self, chunk: bytes) -> None:
        if not self._started:
            raise RuntimeError("send_audio before start_session")
        self._audio_in.append(chunk)

    async def receive_translation(self) -> AsyncIterator[TranslationEvent]:
        for event in self._script:
            yield event

    async def stop_session(self) -> None:
        self._started = False

    @staticmethod
    def default_en_to_ko_script(segment_id: str = "s1") -> list[TranslationEvent]:
        """A representative EN->KO utterance whose meaning flips at the end:
        'In the next release we will not support X' — the negation arrives late,
        so partials must be held until the final."""
        d = Direction.EN_TO_KO
        return [
            TranslationEvent(EventType.PARTIAL_TRANSCRIPT, segment_id, d, text="In the next release"),
            # low-risk, clause-complete-ish partial is safe to show
            TranslationEvent(EventType.TRANSLATED_PARTIAL, segment_id, d, text="다음 릴리스에서."),
            # high-risk: negation appearing, not stable -> must be held
            TranslationEvent(EventType.TRANSLATED_PARTIAL, segment_id, d, text="다음 릴리스에서는 지원하지 않"),
            # confirmed final -> caption immutable + TTS
            TranslationEvent(EventType.TRANSLATED_FINAL, segment_id, d, text="다음 릴리스에서는 X를 지원하지 않습니다.", stable=True),
            TranslationEvent(EventType.AUDIO_CHUNK, segment_id, d, audio=b"\x00\x01"),
        ]
