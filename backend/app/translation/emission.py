"""Emission controller: turns a provider event stream into caption/audio outputs.

It is provider-neutral (works for S2S or composable) because it consumes only the
common ``TranslationEvent`` contract. It owns the per-segment state machines and
applies meaning-safety hold + glossary enforcement centrally.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.translation.base import Direction, EventType, TranslationEvent
from app.translation.glossary import Glossary
from app.translation.segment import AudioCue, CaptionUpdate, TranslationSegment


@dataclass(slots=True)
class OriginalCaption:
    """Original-language transcript caption (audience sees original + translation)."""

    segment_id: str
    text: str


Emission = OriginalCaption | CaptionUpdate | AudioCue


class EmissionController:
    def __init__(self, direction: Direction, glossary: Glossary | None = None) -> None:
        self.direction = direction
        self.glossary = glossary
        self._segments: dict[str, TranslationSegment] = {}

    def _segment(self, segment_id: str) -> TranslationSegment:
        seg = self._segments.get(segment_id)
        if seg is None:
            seg = TranslationSegment(segment_id, self.direction)
            self._segments[segment_id] = seg
        return seg

    def handle(self, event: TranslationEvent) -> list[Emission]:
        """Route one provider event to zero or more emissions."""
        if event.type is EventType.PARTIAL_TRANSCRIPT:
            return [OriginalCaption(event.segment_id, event.text or "")]
        if event.type is EventType.TRANSLATED_PARTIAL:
            update = self._segment(event.segment_id).on_partial(event.text or "", stable=event.stable)
            return [update] if update else []
        if event.type is EventType.TRANSLATED_FINAL:
            caption, cue = self._segment(event.segment_id).on_final(event.text or "", self.glossary)
            return [caption, cue]
        # AUDIO_CHUNK from an S2S provider is passed through by the media layer;
        # the emission controller does not reshape raw provider audio here.
        return []
