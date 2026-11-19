"""Draft transcript of the open utterance while the speaker is still talking.

Batch transcription models only return text for audio they have received, so
the open utterance is re-transcribed from its first word every half second of
new speech and each result replaces the previous draft. Measured on the stored
talk corpus (docs/GUIDE.md, issue #7), this was faster and more accurate than
both alternatives tried: transcribing independent one-second windows and
concatenating them (context lost at window edges), and an OpenAI Realtime
transcription session (text only arrives after each commit, and its per-commit
latency was higher than a batch request).
"""

from __future__ import annotations

import asyncio
import logging
from typing import AsyncIterator, Awaitable, Callable

import numpy as np

from app.rooms.drafts import DraftUpdate
from app.translation.timed import SAMPLE_RATE, SAMPLE_WIDTH_BYTES

log = logging.getLogger(__name__)
# Requests quieter than this are skipped: silence invites hallucinated text.
# The runtime raises the bar with each push to its noise-adapted voicing level,
# so a noisy room's hum is not drafted either.
DRAFT_MIN_RMS = 180.0


def _rms(pcm: bytes) -> float:
    signal = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
    return float(np.sqrt(np.mean(signal * signal))) if signal.size else 0.0


# New voiced audio needed before the open utterance is transcribed again.
CUMULATIVE_STEP_SAMPLES = SAMPLE_RATE // 2
TranscribeUtterance = Callable[[bytes], Awaitable[str]]


class CumulativeDraftStream:
    """Re-transcribe the whole open utterance whenever enough new speech arrived.

    Each request sees the utterance from its first word, so the draft has the
    same acoustic context as the confirmed caption and simply replaces the
    previous draft. One request runs at a time: audio that arrives meanwhile is
    covered by the next request, so the refresh rate adapts to the provider's
    latency instead of building a backlog.
    """

    def __init__(self, transcribe: TranscribeUtterance, *, step_samples: int = CUMULATIVE_STEP_SAMPLES) -> None:
        self._transcribe = transcribe
        self._step_bytes = step_samples * SAMPLE_WIDTH_BYTES
        self._utterance = 0
        self._audio = bytearray()
        self._unsent = 0
        self._flush = False
        self._min_rms = DRAFT_MIN_RMS
        self._ready = asyncio.Event()
        self._closed = False

    async def push(self, pcm: bytes, min_rms: float = DRAFT_MIN_RMS) -> None:
        self._min_rms = max(DRAFT_MIN_RMS, min_rms)
        self._audio.extend(pcm)
        self._unsent += len(pcm)
        if self._unsent >= self._step_bytes:
            self._ready.set()

    async def commit(self) -> None:
        self._utterance += 1
        self._audio.clear()
        self._unsent = 0
        self._flush = False

    async def flush(self) -> None:
        # The speaker paused: the audio up to the pause is transcribed without
        # waiting for a full step, so the endpointer sees how the sentence ends.
        if self._unsent:
            self._flush = True
            self._ready.set()

    async def updates(self) -> AsyncIterator[DraftUpdate]:
        while not self._closed:
            await self._ready.wait()
            self._ready.clear()
            flush, self._flush = self._flush, False
            if not self._unsent or (self._unsent < self._step_bytes and not flush):
                continue
            fresh = bytes(self._audio[-self._unsent:])
            self._unsent = 0
            # A flush follows speech by definition (the runtime only flushes a
            # voiced utterance); its fresh audio is mostly the pause itself.
            if not flush and _rms(fresh) < self._min_rms:
                continue  # Nothing new was said; silence invites hallucinated text.
            utterance, pcm = self._utterance, bytes(self._audio)
            try:
                text = (await self._transcribe(pcm)).strip()
            except Exception as error:  # One slow or failed request must not end drafts.
                log.info("Draft transcription skipped (%s)", type(error).__name__)
                text = ""
            if self._unsent >= self._step_bytes or self._flush:
                self._ready.set()
            if utterance == self._utterance and text:
                yield DraftUpdate(utterance, text, len(pcm) // SAMPLE_WIDTH_BYTES)

    async def close(self) -> None:
        self._closed = True
        self._ready.set()
