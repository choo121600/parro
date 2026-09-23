"""App-WebSocket caption/state broadcast hub (ADR-2 WS side, ADR-7 fan-out).

This is the key-independent half of Media Broadcast: captions and status fan out
over the app WebSocket. The audio half (LiveKit track publish) is separate and
requires a running media server. One logical source per (session, target_lang)
is fanned out to N subscribers — cost does not scale with audience size
(translate-once -> broadcast-many).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

from app.translation.base import Direction


@dataclass(eq=False)
class Subscriber:
    queue: "asyncio.Queue[dict]" = field(default_factory=asyncio.Queue)


class BroadcastHub:
    def __init__(self) -> None:
        self._channels: dict[tuple[str, Direction], set[Subscriber]] = {}

    def subscribe(self, session_id: str, direction: Direction) -> Subscriber:
        sub = Subscriber()
        self._channels.setdefault((session_id, direction), set()).add(sub)
        return sub

    def unsubscribe(self, session_id: str, direction: Direction, sub: Subscriber) -> None:
        chan = self._channels.get((session_id, direction))
        if chan is not None:
            chan.discard(sub)
            if not chan:
                del self._channels[(session_id, direction)]

    def subscriber_count(self, session_id: str, direction: Direction) -> int:
        return len(self._channels.get((session_id, direction), ()))

    async def publish(self, session_id: str, direction: Direction, message: dict) -> int:
        """Fan a single message out to every subscriber of the channel. Returns
        the number of subscribers reached. The message is produced ONCE upstream
        (one translation session) regardless of subscriber count."""
        chan = self._channels.get((session_id, direction), set())
        for sub in chan:
            sub.queue.put_nowait(message)
        return len(chan)
