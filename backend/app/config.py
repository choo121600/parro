"""Runtime configuration. Secrets stay server-side only (security constraint):
API keys are read from the environment and NEVER sent to any client."""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(slots=True, frozen=True)
class Settings:
    # Provider credentials (server-side only; may be unset in dev/CI).
    openai_api_key: str | None = None
    gemini_api_key: str | None = None
    # LiveKit (self-hosted); tokens are minted server-side (ADR-2 / A5).
    livekit_url: str | None = None
    livekit_api_key: str | None = None
    livekit_api_secret: str | None = None
    # SQLite durable store (ADR-3).
    database_url: str = "sqlite+aiosqlite:///./parro.db"
    # MVP language scope (constraint:scope-en-ko); architecture stays multilingual.
    source_language: str = "en"
    target_language: str = "ko"
    # Perceived-latency *target* (fact-latency-priority: goal, not a hard cap).
    latency_target_seconds: float = 3.0
    # Audience microphones and persisted audio are outside the product scope.
    audience_mic_default_off: bool = True
    store_audio: bool = False

    @classmethod
    def from_env(cls) -> "Settings":
        defaults = cls()
        return cls(
            openai_api_key=os.getenv("OPENAI_API_KEY"),
            gemini_api_key=os.getenv("GEMINI_API_KEY"),
            livekit_url=os.getenv("LIVEKIT_URL"),
            livekit_api_key=os.getenv("LIVEKIT_API_KEY"),
            livekit_api_secret=os.getenv("LIVEKIT_API_SECRET"),
            database_url=os.getenv("DATABASE_URL", defaults.database_url),
            source_language=os.getenv("PARRO_SOURCE_LANGUAGE", defaults.source_language),
            target_language=os.getenv("PARRO_TARGET_LANGUAGE", defaults.target_language),
        )

    def provider_credentials_available(self) -> bool:
        """True when at least one live translation provider is usable. Phase-1
        spike is human_blocked when this is False."""
        return bool(self.openai_api_key or self.gemini_api_key)

    def security_selfcheck(self) -> list[str]:
        """Return a list of security-invariant violations (empty == compliant).
        Enforces the spec's security defaults without exposing any secret."""
        violations: list[str] = []
        if not self.audience_mic_default_off:
            violations.append("audience microphones must be OFF by default")
        if self.store_audio:
            violations.append("audio must not be stored by default")
        return violations


settings = Settings.from_env()
