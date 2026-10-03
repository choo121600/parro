"""Phase 2 (key-independent) app-WS broadcast fan-out tests.

Covers translate-once -> broadcast-many for the caption/state WS channel and the
WS fan-out portion of Critic C5 (150 subscribers). LiveKit audio broadcast +
audio load test are out of scope here (require a running media server).
"""

from __future__ import annotations

import pytest

from app.media.broadcast import BroadcastHub


@pytest.mark.asyncio
async def test_single_publish_fans_out_to_all_subscribers():
    hub = BroadcastHub()
    subs = [hub.subscribe("ev1", "ko") for _ in range(150)]
    assert hub.subscriber_count("ev1", "ko") == 150

    reached = await hub.publish("ev1", "ko", {"caption": "다음 릴리스에서는 X를 지원하지 않습니다."})
    assert reached == 150  # one produced message, fanned out to 150 (translate-once)

    for sub in subs:
        msg = sub.queue.get_nowait()
        assert msg["caption"].endswith("않습니다.")


@pytest.mark.asyncio
async def test_channels_are_isolated_by_session_and_direction():
    hub = BroadcastHub()
    a = hub.subscribe("ev1", "ko")
    b = hub.subscribe("ev1", "en")

    await hub.publish("ev1", "ko", {"caption": "ko-side"})
    assert a.queue.qsize() == 1
    assert b.queue.qsize() == 0  # different direction channel untouched


@pytest.mark.asyncio
async def test_unsubscribe_removes_channel_when_empty():
    hub = BroadcastHub()
    sub = hub.subscribe("ev2", "ko")
    hub.unsubscribe("ev2", "ko", sub)
    assert hub.subscriber_count("ev2", "ko") == 0
    reached = await hub.publish("ev2", "ko", {"caption": "noone"})
    assert reached == 0


@pytest.mark.asyncio
async def test_slow_caption_consumer_has_bounded_queue_and_explicit_gap():
    hub = BroadcastHub()
    sub = hub.subscribe("room", "en")
    for sequence in range(70):
        await hub.publish("room", "en", {"sequence": sequence})
    messages = []
    while not sub.queue.empty():
        messages.append(sub.queue.get_nowait())
    assert len(messages) <= 64
    assert messages[0]["type"] == "gap"
    assert messages[-1]["sequence"] == 69
