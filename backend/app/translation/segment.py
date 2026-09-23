"""Provider-independent translation emission state machine (ADR-4).

State flow: partial -> risk_check -> (hold | show) -> confirmed -> tts_emitted.

Meaning-safety > latency (fact-latency-priority): a partial translation is shown
as an incremental caption ONLY when it is low-risk. High-risk partials — Korean
sentence-final negation not yet settled, or a mid-clause fragment that could read
as the opposite meaning before it completes — are HELD (no caption, no audio)
until the provider confirms the segment. TTS never speaks unconfirmed text
(spoken audio cannot be un-said).
"""

from __future__ import annotations

import enum
from dataclasses import dataclass

from app.translation.base import Direction
from app.translation.glossary import Glossary

# Negation markers in the *target* (translated) language. If a not-yet-stable
# partial contains one, the meaning may still flip, so we hold it.
_NEGATION: dict[Direction, tuple[str, ...]] = {
    Direction.EN_TO_KO: ("안", "않", "없", "못", "아니"),  # translated text is KO
    Direction.KO_TO_EN: ("not", "n't", "no", "never", "cannot", "can't"),  # translated text is EN
}
_TERMINAL = ".?!。？！…"


def is_high_risk(text: str, direction: Direction, *, stable: bool) -> bool:
    """Conservative meaning-safety heuristic (Critic C3). A stable/confirmed span
    is never high-risk. Otherwise a partial is high-risk when it carries a negation
    marker (meaning may flip) or is not clause-complete (mid-sentence fragment)."""
    if stable:
        return False
    t = text.strip()
    if not t:
        return True
    clause_complete = t[-1] in _TERMINAL
    tokens = t.lower().split()
    has_negation = any(
        marker in t if direction is Direction.EN_TO_KO else (marker in tokens or marker in t.lower())
        for marker in _NEGATION[direction]
    )
    return has_negation or not clause_complete


class SegmentState(str, enum.Enum):
    PARTIAL = "partial"
    HOLD = "hold"
    CONFIRMED = "confirmed"
    TTS_EMITTED = "tts_emitted"


@dataclass(slots=True)
class CaptionUpdate:
    segment_id: str
    text: str
    confirmed: bool


@dataclass(slots=True)
class AudioCue:
    """Signal to speak confirmed text via the fixed neutral TTS (ADR-6)."""

    segment_id: str
    text: str


class TranslationSegment:
    """One logical utterance moving through the emission state machine."""

    def __init__(self, segment_id: str, direction: Direction) -> None:
        self.segment_id = segment_id
        self.direction = direction
        self.state = SegmentState.PARTIAL
        self.caption_text = ""

    def on_partial(self, text: str, *, stable: bool = False) -> CaptionUpdate | None:
        """Handle a translated_partial. Returns a caption update when the partial
        is safe to show now, or ``None`` when the span is held for safety."""
        if self.state in (SegmentState.CONFIRMED, SegmentState.TTS_EMITTED):
            return None
        if is_high_risk(text, self.direction, stable=stable):
            self.state = SegmentState.HOLD
            return None
        self.state = SegmentState.PARTIAL
        self.caption_text = text
        return CaptionUpdate(self.segment_id, text, confirmed=False)

    def on_final(self, text: str, glossary: Glossary | None = None) -> tuple[CaptionUpdate, AudioCue]:
        """Handle a translated_final: apply glossary enforcement, confirm the
        caption (immutable), and cue TTS exactly once."""
        confirmed = glossary.enforce(text) if glossary else text
        self.caption_text = confirmed
        self.state = SegmentState.TTS_EMITTED
        return (
            CaptionUpdate(self.segment_id, confirmed, confirmed=True),
            AudioCue(self.segment_id, confirmed),
        )
