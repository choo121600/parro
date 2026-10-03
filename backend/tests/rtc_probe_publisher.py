"""Publish bounded synthetic EN/KO tones to one local LiveKit room for RTC E2E."""

from __future__ import annotations

import argparse
import asyncio
import gc
import ipaddress
import json
import math
import os
import signal
import sys
import time
from array import array
from urllib.parse import urlsplit

from app.media.live import LiveKitPublisher


SAMPLE_RATE = 24_000
TONE_SECONDS = 1
MAX_LIFETIME_SECONDS = 60
CLEANUP_RESERVE_SECONDS = 6


def is_loopback_url(value: str) -> bool:
    try:
        url = urlsplit(value)
        hostname = url.hostname
        if url.scheme not in ("ws", "wss") or not hostname or url.username or url.password:
            return False
        if url.query or url.fragment:
            return False
        if hostname.lower().rstrip(".") == "localhost":
            return True
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def tone(frequency: int) -> bytes:
    samples = array(
        "h",
        (
            round(7_200 * math.sin(2 * math.pi * frequency * index / SAMPLE_RATE))
            for index in range(SAMPLE_RATE * TONE_SECONDS)
        ),
    )
    if sys.byteorder != "little":
        samples.byteswap()
    return samples.tobytes()


async def run(room_id: str, max_lifetime_seconds: int) -> int:
    url = os.environ.get("PARRO_RTC_PROBE_LIVEKIT_URL", "")
    api_key = os.environ.get("PARRO_RTC_PROBE_LIVEKIT_API_KEY", "")
    api_secret = os.environ.get("PARRO_RTC_PROBE_LIVEKIT_API_SECRET", "")
    if not is_loopback_url(url) or not api_key or not api_secret:
        print("RTC probe requires local LiveKit URL and test credentials.", file=sys.stderr)
        return 2

    started_at = time.monotonic()
    publish_deadline = started_at + max(1, max_lifetime_seconds - CLEANUP_RESERVE_SECONDS)
    shutdown = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, shutdown.set)
    loop.add_signal_handler(signal.SIGINT, shutdown.set)

    publisher: LiveKitPublisher | None = LiveKitPublisher(url, api_key, api_secret, room_id)
    status = 0
    en_tone = tone(440)
    ko_tone = tone(880)

    async def publish_pair() -> None:
        async def allowed() -> bool:
            return True

        await asyncio.gather(
            publisher.publish("en", en_tone, allowed),
            publisher.publish("ko", ko_tone, allowed),
        )

    try:
        await asyncio.wait_for(publisher.start(), timeout=min(16, max_lifetime_seconds - CLEANUP_RESERVE_SECONDS))
        await asyncio.wait_for(publish_pair(), timeout=max(0.1, publish_deadline - time.monotonic()))
        print(
            json.dumps(
                {
                    "event": "ready",
                    "room": f"parro-{room_id}",
                    "sample_rate": SAMPLE_RATE,
                    "channels": 1,
                    "tracks": ["parro-en", "parro-ko"],
                    "tone_frequencies_hz": [440, 880],
                },
                separators=(",", ":"),
            ),
            flush=True,
        )
        while not shutdown.is_set() and time.monotonic() < publish_deadline:
            remaining = publish_deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                await asyncio.wait_for(publish_pair(), timeout=remaining)
            except TimeoutError:
                break
    except asyncio.CancelledError:
        raise
    except Exception as error:
        print(f"RTC probe failed: {type(error).__name__}", file=sys.stderr)
        status = 1
    finally:
        if publisher is not None:
            try:
                await asyncio.wait_for(publisher.close(), timeout=CLEANUP_RESERVE_SECONDS)
            except Exception as error:
                print(f"RTC probe cleanup failed: {type(error).__name__}", file=sys.stderr)
                status = 1
            publisher = None
        del en_tone, ko_tone
        gc.collect()
    return status


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--room-id", required=True)
    parser.add_argument("--max-lifetime-seconds", type=int, default=45)
    args = parser.parse_args()
    if not args.room_id or not 10 <= args.max_lifetime_seconds <= MAX_LIFETIME_SECONDS:
        parser.error("room-id is required and max lifetime must be between 10 and 60 seconds")
    try:
        return asyncio.run(run(args.room_id, args.max_lifetime_seconds))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
