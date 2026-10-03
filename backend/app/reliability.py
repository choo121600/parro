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

import asyncio
import enum
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field


async def await_finalization(
    task: asyncio.Task[None], *, original: BaseException | None = None,
) -> None:
    """Join owned cleanup despite repeated caller cancellation; never abandon it."""
    failure = original
    cleanup_error = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as error:
            if failure is None:
                failure = error
        except BaseException:
            break
    try:
        task.result()
    except BaseException as error:
        if failure is None:
            raise
        cleanup_error = error
        failure.add_note(f"Secondary finalization failure: {type(error).__name__}")
    if failure is not None:
        if cleanup_error is not None and cleanup_error is not failure:
            if failure.__cause__ is not None and failure.__cause__ is not cleanup_error:
                cleanup_error = BaseExceptionGroup(
                    "Original cause and secondary cleanup failures",
                    [failure.__cause__, cleanup_error],
                )
            raise failure from cleanup_error
        raise failure


async def finalize_resources(
    actions: Iterable[tuple[str, Callable[[], Awaitable[None]]]],
    *, original: BaseException | None = None, timeout: float = 30,
) -> None:
    """Attempt every named close, then report failures without replacing original.

    Each close has a cooperative timeout; timed-out cancellation is joined.
    Closers must honor cancellation. Caller cancellation cannot interrupt ownership.
    """
    async def finish():
        errors = []
        for name, close in actions:
            try:
                await asyncio.wait_for(close(), timeout=timeout)
            except BaseException as error:
                error.add_note(f"Finalizing resource: {name}")
                errors.append(error)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup("Resource finalization failures", errors)

    await await_finalization(asyncio.create_task(finish()), original=original)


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
