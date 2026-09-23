"""Provider-neutral translation interface (ADR-1) and the common event contract (A6).

The whole point of this module is that neither a Speech-to-Speech (S2S) provider
nor a composable STT -> translation LLM -> TTS pipeline is allowed to leak its
shape into the rest of Parro. Every provider adapter emits the SAME four event
types so the emission state machine (see ``app.translation.segment``) can apply
meaning-safety hold, glossary substitution, and incremental caption updates
identically regardless of provider.

HARD provider-selection criterion (fact-pipeline-shape / ADR-1):
    A provider is only viable for Parro if it can expose the *translated text*
    (``translated_partial`` / ``translated_final``). Meaning-safety hold, glossary
    correction, and incremental captions are impossible on an opaque audio-only
    stream. ``exposes_text`` on the adapter records whether the HARD criterion is
    met; the Phase-1 spike selects the primary provider by measuring this plus
    quality/latency with live credentials.
"""

from __future__ import annotations

import abc
import enum
from collections.abc import AsyncIterator
from dataclasses import dataclass, field


class Direction(str, enum.Enum):
    """Translation direction. MVP is EN<->KO only; the enum is intentionally open
    so multilingual extension is a config change, not a code change."""

    EN_TO_KO = "en->ko"
    KO_TO_EN = "ko->en"


class EventType(str, enum.Enum):
    """The common provider event contract (A6). Every adapter emits only these."""

    PARTIAL_TRANSCRIPT = "partial_transcript"
    TRANSLATED_PARTIAL = "translated_partial"
    TRANSLATED_FINAL = "translated_final"
    AUDIO_CHUNK = "audio_chunk"


@dataclass(slots=True)
class TranslationEvent:
    """A single event from a provider adapter.

    Exactly one of ``text`` / ``audio`` is meaningful depending on ``type``:
      - PARTIAL_TRANSCRIPT / TRANSLATED_PARTIAL / TRANSLATED_FINAL -> ``text``
      - AUDIO_CHUNK -> ``audio`` (opus/pcm bytes)
    ``segment_id`` ties captions and audio to the same logical utterance so the
    media layer can loosely align them (A2). ``stable`` marks a translated span
    the provider considers settled (drives the emission hold->confirmed edge).
    """

    type: EventType
    segment_id: str
    direction: Direction
    text: str | None = None
    audio: bytes | None = None
    stable: bool = False
    meta: dict[str, object] = field(default_factory=dict)


class TranslationProvider(abc.ABC):
    """Abstract streaming translation session provider.

    Adapters implement a duplex streaming session: audio in, ``TranslationEvent``
    out. Concrete adapters live in ``app.translation.providers`` (openai, gemini,
    composable, mock).
    """

    #: Whether this adapter exposes translated text (HARD criterion, ADR-1).
    exposes_text: bool = False

    #: Human-facing adapter id used in ledgers/receipts and spike comparisons.
    name: str = "abstract"

    @abc.abstractmethod
    async def start_session(self, direction: Direction, *, glossary: "dict[str, str] | None" = None) -> None:
        """Open a streaming session for one direction. ``glossary`` is passed to the
        provider as instruction context when supported (fact-glossary-injection)."""

    @abc.abstractmethod
    async def send_audio(self, chunk: bytes) -> None:
        """Feed a chunk of source-language audio into the open session."""

    @abc.abstractmethod
    def receive_translation(self) -> AsyncIterator[TranslationEvent]:
        """Async-iterate translation events for the open session."""

    @abc.abstractmethod
    async def stop_session(self) -> None:
        """Close the session and release provider resources."""
