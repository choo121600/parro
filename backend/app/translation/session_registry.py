"""translate-once invariant (ADR-7 / A3).

Cost must not scale with audience size: for each (session_id, direction) there is
EXACTLY ONE upstream ``TranslationSession``, whose output is fanned out to N
subscribers by the media layer. This registry enforces the single-session
invariant and tracks fan-out count for observability.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.translation.base import Direction, TranslationProvider


@dataclass(slots=True)
class TranslationSession:
    session_id: str
    direction: Direction
    provider: TranslationProvider
    subscriber_count: int = 0


@dataclass(slots=True)
class SessionRegistry:
    _sessions: dict[tuple[str, Direction], TranslationSession] = field(default_factory=dict)

    def get_or_create(
        self, session_id: str, direction: Direction, provider_factory
    ) -> TranslationSession:
        """Return the single session for (session_id, direction), creating it once.
        ``provider_factory`` is called only on first creation."""
        key = (session_id, direction)
        existing = self._sessions.get(key)
        if existing is not None:
            return existing
        session = TranslationSession(session_id, direction, provider_factory())
        self._sessions[key] = session
        return session

    def add_subscriber(self, session_id: str, direction: Direction) -> int:
        session = self._sessions[(session_id, direction)]
        session.subscriber_count += 1
        return session.subscriber_count

    def active_session_count(self) -> int:
        return len(self._sessions)
