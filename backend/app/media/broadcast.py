"""Bounded room/language caption fan-out, independent from audio delivery."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field


@dataclass(eq=False)
class Subscriber:
    queue: asyncio.Queue[dict] = field(default_factory=lambda: asyncio.Queue(maxsize=64))


class BroadcastHub:
    def __init__(self) -> None:
        self._channels: dict[tuple[str, str], set[Subscriber]] = {}

    def subscribe(self, room_id: str, language: str) -> Subscriber:
        if language not in ("en", "ko"):
            raise ValueError("Unsupported language")
        channel = self._channels.setdefault((room_id, language), set())
        if len(channel) >= 500:
            raise ValueError("Caption subscriber capacity reached")
        sub = Subscriber()
        channel.add(sub)
        return sub

    def unsubscribe(self, room_id: str, language: str, sub: Subscriber) -> None:
        channel = self._channels.get((room_id, language))
        if channel is not None:
            channel.discard(sub)
            if not channel:
                del self._channels[(room_id, language)]

    def subscriber_count(self, room_id: str, language: str) -> int:
        return len(self._channels.get((room_id, language), ()))

    async def publish(self, room_id: str, language: str, message: dict) -> int:
        channel = self._channels.get((room_id, language), ())
        for sub in channel:
            if sub.queue.full():
                while not sub.queue.empty():
                    sub.queue.get_nowait()
                sub.queue.put_nowait({"type": "gap", "room_id": room_id, "reason": "slow_consumer"})
            sub.queue.put_nowait(message)
        return len(channel)
