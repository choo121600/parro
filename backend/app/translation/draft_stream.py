"""Draft transcript of an open utterance from short sequential audio windows.

Batch transcription models only return text for audio they have received, so
the open utterance is transcribed in windows of about one second. Each window
is transcribed once, with the utterance's text so far as context, and the
cumulative text is published as a draft. When transcription falls behind,
queued windows of the current utterance are merged into one request instead of
growing a backlog; windows of committed utterances are discarded because their
confirmed captions are already on the way.
"""

from __future__ import annotations

import asyncio
import logging
from typing import AsyncIterator, Awaitable, Callable

import numpy as np

from app.rooms.drafts import DraftUpdate
from app.translation.timed import SAMPLE_RATE, SAMPLE_WIDTH_BYTES

log = logging.getLogger(__name__)
DRAFT_WINDOW_SAMPLES = SAMPLE_RATE  # One second per draft request.
# Windows quieter than this are skipped: silence invites hallucinated text.
DRAFT_WINDOW_MIN_RMS = 180.0
DRAFT_PROMPT_CHARS = 200

TranscribeWindow = Callable[[bytes, str], Awaitable[str]]


class WindowedDraftStream:
    def __init__(self, transcribe_window: TranscribeWindow, *, window_samples: int = DRAFT_WINDOW_SAMPLES) -> None:
        self._transcribe = transcribe_window
        self._window_bytes = window_samples * SAMPLE_WIDTH_BYTES
        self._utterance = 0
        self._pending = bytearray()
        self._windows: list[tuple[int, bytes]] = []
        self._ready = asyncio.Event()
        self._closed = False
        self._texts: dict[int, str] = {}

    async def push(self, pcm: bytes) -> None:
        self._pending.extend(pcm)
        while len(self._pending) >= self._window_bytes:
            self._windows.append((self._utterance, bytes(self._pending[:self._window_bytes])))
            del self._pending[:self._window_bytes]
            self._ready.set()

    async def commit(self) -> None:
        # The remainder (< one window) is left to the confirmed caption.
        self._pending.clear()
        self._texts.pop(self._utterance, None)
        self._utterance += 1
        self._windows = [window for window in self._windows if window[0] >= self._utterance]

    async def updates(self) -> AsyncIterator[DraftUpdate]:
        while not self._closed:
            await self._ready.wait()
            self._ready.clear()
            windows = [window for window in self._windows if window[0] == self._utterance]
            self._windows = []
            if not windows:
                continue
            utterance = windows[0][0]
            pcm = b"".join(window for _, window in windows)
            signal = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
            if float(np.sqrt(np.mean(signal * signal))) < DRAFT_WINDOW_MIN_RMS:
                continue
            context = self._texts.get(utterance, "")
            try:
                text = (await self._transcribe(pcm, context[-DRAFT_PROMPT_CHARS:])).strip()
            except Exception as error:  # One slow or failed window must not end drafts.
                log.info("Draft window skipped (%s)", type(error).__name__)
                continue
            if utterance != self._utterance or not text:
                continue  # Committed meanwhile: the confirmed caption supersedes it.
            combined = f"{context} {text}".strip()
            self._texts[utterance] = combined
            yield DraftUpdate(utterance, combined)

    async def close(self) -> None:
        self._closed = True
        self._ready.set()
