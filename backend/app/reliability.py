"""Reliability primitives (Phase 5, decision priority #1: Reliability).

Provider/LiveKit-independent, deterministically unit-testable:
  - ReconnectPolicy: exponential backoff schedule with a max cap + attempt ceiling.
  - ConnectionStatus / StatusBoard: the mic / AI provider / media server / audience
    status surfaced in every client (spec §17).
  - DegradationController: when the audio path fails, captions persist
    (graceful degradation — plan Phase-5 test '강제 실패 -> 자막 지속').

Running these against a live system (real reconnect, live measurement) is the
operator-gated part; the logic here is fully testable now.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field


@dataclass(slots=True)
class ReconnectPolicy:
    base_delay: float = 0.5
    factor: float = 2.0
    max_delay: float = 30.0
    max_attempts: int = 10

    def delay_for(self, attempt: int) -> float:
        """Backoff delay for a 1-based attempt, capped at ``max_delay``."""
        if attempt < 1:
            raise ValueError("attempt is 1-based")
        return min(self.base_delay * (self.factor ** (attempt - 1)), self.max_delay)

    def should_retry(self, attempt: int) -> bool:
        return attempt <= self.max_attempts

    def schedule(self) -> list[float]:
        return [self.delay_for(a) for a in range(1, self.max_attempts + 1)]


class ConnectionStatus(str, enum.Enum):
    CONNECTED = "connected"
    RECONNECTING = "reconnecting"
    FAILED = "failed"


class Mode(str, enum.Enum):
    FULL = "full"            # audio + captions
    TEXT_ONLY = "text_only"  # audio failed, captions persist (degraded)
    DOWN = "down"            # both failed


@dataclass(slots=True)
class StatusBoard:
    """Live status surfaced in every client (§17)."""

    microphone: ConnectionStatus = ConnectionStatus.FAILED
    ai_provider: ConnectionStatus = ConnectionStatus.FAILED
    media_server: ConnectionStatus = ConnectionStatus.FAILED
    audience_count: int = 0

    def as_dict(self) -> dict:
        return {
            "microphone": self.microphone.value,
            "ai_provider": self.ai_provider.value,
            "media_server": self.media_server.value,
            "audience_count": self.audience_count,
        }


class DegradationController:
    """Decide the audience experience mode from channel health. Meaning: if audio
    fails but captions still flow, we degrade to text-only rather than going dark."""

    @staticmethod
    def mode(*, audio_ok: bool, captions_ok: bool) -> Mode:
        if audio_ok and captions_ok:
            return Mode.FULL
        if captions_ok:
            return Mode.TEXT_ONLY   # graceful degradation
        return Mode.DOWN
