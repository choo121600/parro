"""OpenAI Realtime translation adapter (skeleton — implemented in the Phase-1 spike).

Phase 0 fixes the SHAPE only. The Phase-1 RISK-FIRST spike wires the live
Realtime session and measures EN<->KO quality/latency/streaming and, critically,
whether translated text is exposed (HARD criterion, ADR-1). Requires
OPENAI_API_KEY; without it the spike is human_blocked.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

from app.translation.base import Direction, TranslationEvent, TranslationProvider


class OpenAIRealtimeProvider(TranslationProvider):
    name = "openai-realtime"
    # Realtime exposes input/output transcripts; final confirmation of generation
    # ordering for meaning-safety hold is validated in the Phase-1 spike.
    exposes_text = True

    def __init__(self, api_key: str) -> None:
        if not api_key:
            raise ValueError("OpenAIRealtimeProvider requires an API key (OPENAI_API_KEY).")
        self._api_key = api_key

    async def start_session(self, direction: Direction, *, glossary: dict[str, str] | None = None) -> None:
        raise NotImplementedError("Phase-1 spike: wire the OpenAI Realtime session with live credentials.")

    async def send_audio(self, chunk: bytes) -> None:
        raise NotImplementedError("Phase-1 spike.")

    def receive_translation(self) -> AsyncIterator[TranslationEvent]:
        raise NotImplementedError("Phase-1 spike.")

    async def stop_session(self) -> None:
        raise NotImplementedError("Phase-1 spike.")
