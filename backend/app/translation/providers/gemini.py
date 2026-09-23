"""Gemini Live translation adapter (skeleton — implemented in the Phase-1 spike).

Phase 0 fixes the SHAPE only. The Phase-1 RISK-FIRST spike wires the live Gemini
Live session and measures EN<->KO quality/latency/streaming plus translated-text
exposure (HARD criterion, ADR-1). Requires GEMINI_API_KEY; without it the spike
is human_blocked.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

from app.translation.base import Direction, TranslationEvent, TranslationProvider


class GeminiLiveProvider(TranslationProvider):
    name = "gemini-live"
    exposes_text = True

    def __init__(self, api_key: str) -> None:
        if not api_key:
            raise ValueError("GeminiLiveProvider requires an API key (GEMINI_API_KEY).")
        self._api_key = api_key

    async def start_session(self, direction: Direction, *, glossary: dict[str, str] | None = None) -> None:
        raise NotImplementedError("Phase-1 spike: wire the Gemini Live session with live credentials.")

    async def send_audio(self, chunk: bytes) -> None:
        raise NotImplementedError("Phase-1 spike.")

    def receive_translation(self) -> AsyncIterator[TranslationEvent]:
        raise NotImplementedError("Phase-1 spike.")

    async def stop_session(self) -> None:
        raise NotImplementedError("Phase-1 spike.")
