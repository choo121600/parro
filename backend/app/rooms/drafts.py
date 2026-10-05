"""Best-effort draft captions for the utterance that is still being spoken.

Confirmed captions come from the timed pipeline once an utterance ends. While
the speaker is still talking, a provider draft stream turns the open
utterance's audio into a cumulative transcript; the draft is shown faintly and
replaced by the confirmed caption. Drafts are strictly optional: any failure
disables them for the source and never touches the confirmed pipeline.

Utterances are numbered by commit order. The runtime commits exactly once per
speech chunk it hands to the confirmed pipeline, so a draft's utterance number
equals the matching chunk's number.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import AsyncIterator, Awaitable, Callable, Protocol

log = logging.getLogger(__name__)
LANGUAGES = ("en", "ko")
# Draft translations are refreshed at most this often per source; the original
# text is shown immediately. Bounded so cost stays proportional to speech time.
DRAFT_TRANSLATE_INTERVAL_SECONDS = 1.0
DRAFT_TRANSLATE_TIMEOUT_SECONDS = 4.0
# Audio frames waiting for the draft stream; beyond this, draft audio is dropped.
DRAFT_AUDIO_BACKLOG_FRAMES = 64


@dataclass(frozen=True, slots=True)
class DraftUpdate:
    utterance: int
    text: str  # Cumulative transcript of the open utterance so far.


class DraftStream(Protocol):
    async def push(self, pcm: bytes) -> None: ...

    async def commit(self) -> None: ...

    def updates(self) -> AsyncIterator[DraftUpdate]: ...

    async def close(self) -> None: ...


Translate = Callable[[str, str], Awaitable[str]]
Publish = Callable[[str, dict], Awaitable[None]]


class DraftCaptioner:
    def __init__(self, stream: DraftStream, translate: Translate, publish: Publish, *,
                 interval: float = DRAFT_TRANSLATE_INTERVAL_SECONDS) -> None:
        self._stream = stream
        self._translate = translate
        self._publish = publish
        self._interval = interval
        self._inbox: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._audio_pending = 0
        self._finalized = -1
        self._latest: DraftUpdate | None = None
        self._translated: dict[int, dict[str, str]] = {}
        self._changed = asyncio.Event()
        self._last_translation = float("-inf")
        self.enabled = True
        self._tasks = [
            asyncio.create_task(self._guarded(self._pump()), name="parro-draft-pump"),
            asyncio.create_task(self._guarded(self._receive()), name="parro-draft-receive"),
            asyncio.create_task(self._guarded(self._translate_loop()), name="parro-draft-translate"),
        ]

    def push(self, pcm: bytes) -> None:
        if self.enabled and pcm and self._audio_pending < DRAFT_AUDIO_BACKLOG_FRAMES:
            self._audio_pending += 1
            self._inbox.put_nowait(pcm)

    def commit(self) -> None:
        # Commits are never dropped: they keep utterance numbering aligned.
        if self.enabled:
            self._inbox.put_nowait(None)

    def finalize(self, utterance: int) -> None:
        """The confirmed pipeline has settled this utterance; never draft it again."""
        self._finalized = max(self._finalized, utterance)
        for key in [key for key in self._translated if key <= self._finalized]:
            del self._translated[key]

    async def close(self) -> None:
        self.enabled = False
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        try:
            await self._stream.close()
        except Exception as error:  # Optional feature: cleanup failure is only logged.
            log.warning("Draft caption stream close failed (%s)", type(error).__name__)

    async def _guarded(self, work: Awaitable[None]) -> None:
        try:
            await work
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if self.enabled:
                log.warning("Draft captions disabled for this source (%s)", type(error).__name__)
            self.enabled = False

    async def _pump(self) -> None:
        while True:
            item = await self._inbox.get()
            if item is None:
                await self._stream.commit()
            else:
                self._audio_pending -= 1
                await self._stream.push(item)

    async def _receive(self) -> None:
        async for update in self._stream.updates():
            if update.utterance <= self._finalized or not update.text.strip():
                continue
            self._latest = update
            await self._emit(update)
            self._changed.set()

    async def _translate_loop(self) -> None:
        while True:
            await self._changed.wait()
            self._changed.clear()
            delay = self._last_translation + self._interval - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)  # Coalesce: only the newest text is translated.
            update = self._latest
            if update is None or update.utterance <= self._finalized:
                continue
            self._last_translation = time.monotonic()
            results = await asyncio.gather(*(
                asyncio.wait_for(self._translate(update.text, language), DRAFT_TRANSLATE_TIMEOUT_SECONDS)
                for language in LANGUAGES
            ), return_exceptions=True)
            if update.utterance <= self._finalized:
                continue
            translated = self._translated.setdefault(update.utterance, {})
            for language, result in zip(LANGUAGES, results):
                if isinstance(result, str) and result.strip():
                    translated[language] = result.strip()
            latest = self._latest
            if latest is not None and latest.utterance == update.utterance:
                await self._emit(latest)

    async def _emit(self, update: DraftUpdate) -> None:
        translated = self._translated.get(update.utterance, {})
        for language in LANGUAGES:
            if update.utterance <= self._finalized:
                return
            await self._publish(language, {
                "type": "caption_draft", "utterance": update.utterance,
                "original_text": update.text, "text": translated.get(language),
            })
