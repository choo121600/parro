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
import re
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


# Korean sentence-final endings (declarative, polite, question). Transcription
# models punctuate the end of any clip, so a full stop alone proves nothing.
_KOREAN_FINAL = re.compile(r"(다|요|죠|까)$")
_HANGUL = re.compile(r"[\uac00-\ud7a3]")
# English words a sentence does not end on; a trailing full stop after one is
# the model punctuating a clip cut at a breath.
_ENGLISH_CONTINUATIONS = frozenset((
    "a an the and or but so because if when while that which who to of in on at for with from by as "
    "than then like about into over after before is are was were be been am i we you they he she it "
    "my our your their this these those um uh"
).split())


def ends_sentence(text: str) -> bool:
    """Whether a draft transcript reads as a finished sentence."""
    stripped = text.strip()
    if not stripped or stripped[-1] in ",;:-…" or stripped.endswith("..."):
        return False
    word = stripped.split()[-1].strip("\"'”’)」』.!?。？！")
    if not word:
        return False
    if _HANGUL.search(word):
        return bool(_KOREAN_FINAL.search(word))
    return stripped[-1] in ".!?。？！" and word.lower() not in _ENGLISH_CONTINUATIONS


@dataclass(frozen=True, slots=True)
class DraftUpdate:
    utterance: int
    text: str  # Cumulative transcript of the open utterance so far.
    samples: int = 0  # Utterance audio the transcript covers, from its first pushed sample.


class DraftStream(Protocol):
    async def push(self, pcm: bytes, min_rms: float = 0.0) -> None:
        """Add open-utterance audio; ``min_rms`` is the room's current voicing level."""

    async def commit(self) -> None: ...

    async def flush(self) -> None:
        """Transcribe the open utterance's untranscribed audio now (the speaker paused)."""

    def updates(self) -> AsyncIterator[DraftUpdate]: ...

    async def close(self) -> None: ...


Translate = Callable[[str, str], Awaitable[str]]
Publish = Callable[[str, dict], Awaitable[None]]
_COMMIT = object()
_FLUSH = object()


class DraftCaptioner:
    def __init__(self, stream: DraftStream, translate: Translate, publish: Publish, *,
                 interval: float = DRAFT_TRANSLATE_INTERVAL_SECONDS) -> None:
        self._stream = stream
        self._translate = translate
        self._publish = publish
        self._interval = interval
        self._inbox: asyncio.Queue[tuple[bytes, float] | object] = asyncio.Queue()
        self._audio_pending = 0
        # Open utterance (commits issued) and its audio handed to the stream.
        self._open = 0
        self._open_samples = 0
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

    def push(self, pcm: bytes, min_rms: float = 0.0) -> None:
        if self.enabled and pcm and self._audio_pending < DRAFT_AUDIO_BACKLOG_FRAMES:
            self._audio_pending += 1
            self._open_samples += len(pcm) // 2
            self._inbox.put_nowait((pcm, min_rms))

    def commit(self) -> None:
        # Commits are never dropped: they keep utterance numbering aligned.
        if self.enabled:
            self._inbox.put_nowait(_COMMIT)
        self._open += 1
        self._open_samples = 0

    def flush(self) -> None:
        """The speaker paused: transcribe the open utterance up to the pause now."""
        if self.enabled:
            self._inbox.put_nowait(_FLUSH)

    def sentence_end(self, silence_samples: int) -> bool | None:
        """Whether the open utterance's draft ends a sentence at the current pause.

        None when drafts are off or the newest draft does not yet cover the
        speech before the trailing ``silence_samples`` of silence.
        """
        latest = self._latest
        if (not self.enabled or latest is None or latest.utterance != self._open
                or latest.samples < self._open_samples - silence_samples):
            return None
        return ends_sentence(latest.text)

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
            if item is _COMMIT:
                await self._stream.commit()
            elif item is _FLUSH:
                await self._stream.flush()
            else:
                self._audio_pending -= 1
                pcm, min_rms = item
                await self._stream.push(pcm, min_rms)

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
