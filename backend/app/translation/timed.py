"""Timed bilingual audio primitives and ordered segment preparation."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal, Protocol

Language = Literal["en", "ko", "unknown"]
SUPPORTED_LANGUAGES = ("en", "ko")
SAMPLE_RATE = 24_000
SAMPLE_WIDTH_BYTES = 2
MAX_INPUT_SECONDS = 12
MAX_TTS_SECONDS = 30
TRANSLATION_TIMEOUT_SECONDS = 20
# Preceding utterances given to caption translation as context.
TRANSLATION_CONTEXT_UTTERANCES = 3
TTS_TIMEOUT_SECONDS = 30
# Whole-chunk transcription budget the room runtime enforces around
# SegmentProvider.transcribe; providers plan internal requests against it.
TRANSCRIBE_TIMEOUT_SECONDS = 30
# Event counter of optional code-switch recoveries a provider abandoned (the
# chunk kept its primary words). The runtime binds one per microphone
# connection in that connection's preparation task.
recovery_degraded: ContextVar[list[int] | None] = ContextVar("recovery_degraded", default=None)


def note_recovery_degraded() -> None:
    counter = recovery_degraded.get()
    if counter is not None:
        counter[0] += 1


_MAX_PREPARED_IN_FLIGHT = 4
_MAX_TTS_BYTES = SAMPLE_RATE * SAMPLE_WIDTH_BYTES * MAX_TTS_SECONDS

_ERROR_CODES = frozenset(
    {
        "invalid_pcm",
        "unsupported_sample_rate",
        "input_too_long",
        "invalid_span",
        "span_out_of_bounds",
        "spans_overlap",
        "invalid_sequence",
        "unknown_language",
        "translation_timeout",
        "translation_failed",
        "translation_empty",
        "tts_timeout",
        "tts_failed",
        "tts_output_too_long",
        "tts_invalid_audio",
        "transcription_timeout",
        "transcription_failed",
        "invalid_words",
        "invalid_timestamps",
        "language_labeling_timeout",
        "language_labeling_failed",
        "invalid_language_labels",
        "empty_language_group",
    }
)


class TimedAudioError(RuntimeError):
    """A bounded, safe error code for a failed timed-audio operation."""

    def __init__(self, code: str) -> None:
        if code not in _ERROR_CODES:
            raise ValueError("Unknown timed audio error code.")
        self.code = code
        super().__init__(f"Timed audio operation failed: {code}")


@dataclass(frozen=True, slots=True)
class TimedSpan:
    start_sample: int
    end_sample: int
    language: Language
    text: str


@dataclass(frozen=True, slots=True)
class PreparedSegment:
    sequence: int
    span: TimedSpan
    texts: dict[str, str]
    audio: dict[str, bytes | None]
    audio_errors: dict[str, str]
    sample_rate: int = SAMPLE_RATE


class SegmentProvider(Protocol):
    async def translate(self, text: str, language: str, context: Sequence[str] = (), glossary: str = "") -> str: ...

    async def synthesize(self, text: str, language: str) -> bytes: ...


def _validate_pcm(pcm: bytes, sample_rate: int) -> int:
    if not isinstance(pcm, bytes) or len(pcm) % SAMPLE_WIDTH_BYTES:
        raise TimedAudioError("invalid_pcm")
    if sample_rate != SAMPLE_RATE:
        raise TimedAudioError("unsupported_sample_rate")
    return len(pcm) // SAMPLE_WIDTH_BYTES


def _validate_spans(
    pcm_samples: int,
    spans: Sequence[TimedSpan],
    first_sequence: int,
) -> None:
    if not isinstance(first_sequence, int) or isinstance(first_sequence, bool) or first_sequence < 0:
        raise TimedAudioError("invalid_sequence")

    previous_end = 0
    for span in spans:
        if (
            not isinstance(span, TimedSpan)
            or not isinstance(span.start_sample, int)
            or isinstance(span.start_sample, bool)
            or not isinstance(span.end_sample, int)
            or isinstance(span.end_sample, bool)
            or not isinstance(span.text, str)
            or span.language not in (*SUPPORTED_LANGUAGES, "unknown")
            or span.end_sample <= span.start_sample
            or span.end_sample - span.start_sample > SAMPLE_RATE * MAX_INPUT_SECONDS
        ):
            raise TimedAudioError("invalid_span")
        if span.start_sample < 0 or span.end_sample > pcm_samples:
            raise TimedAudioError("span_out_of_bounds")
        if span.start_sample < previous_end:
            raise TimedAudioError("spans_overlap")
        if span.language == "unknown":
            raise TimedAudioError("unknown_language")
        if not span.text.strip():
            raise TimedAudioError("invalid_span")
        previous_end = span.end_sample


def _tts_error_code(exc: Exception) -> str:
    if isinstance(exc, TimeoutError):
        return "tts_timeout"
    if isinstance(exc, TimedAudioError) and exc.code in {
        "tts_output_too_long",
        "tts_invalid_audio",
        "tts_failed",
        "tts_timeout",
    }:
        return exc.code
    return "tts_failed"


async def synthesize_audio(
    provider: SegmentProvider, text: str, language: str,
) -> tuple[bytes | None, str | None]:
    """Optional speech for a caption: (PCM, None) or (None, error code)."""
    try:
        audio = await asyncio.wait_for(provider.synthesize(text, language), timeout=TTS_TIMEOUT_SECONDS)
    except Exception as exc:
        return None, _tts_error_code(exc)
    if not isinstance(audio, bytes) or not audio or len(audio) % 2:
        return None, "tts_invalid_audio"
    if len(audio) > _MAX_TTS_BYTES:
        return None, "tts_output_too_long"
    return audio, None


async def _prepare_one(
    pcm: bytes,
    span: TimedSpan,
    provider: SegmentProvider,
    sequence: int,
    synthesize: bool = True,
    context: Sequence[str] = (),
    glossary: str = "",
) -> PreparedSegment:
    source_bytes = pcm[
        span.start_sample * SAMPLE_WIDTH_BYTES : span.end_sample * SAMPLE_WIDTH_BYTES
    ]
    target_language = "ko" if span.language == "en" else "en"
    try:
        translated_text = await asyncio.wait_for(
            # Only a configured glossary is passed, so providers without one keep their signature.
            provider.translate(span.text, target_language, context, **({"glossary": glossary} if glossary else {})),
            timeout=TRANSLATION_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        raise TimedAudioError("translation_timeout") from None
    except TimedAudioError:
        raise
    except Exception:
        raise TimedAudioError("translation_failed") from None

    if not isinstance(translated_text, str) or not translated_text.strip():
        raise TimedAudioError("translation_empty")
    translated_text = translated_text.strip()

    texts = {span.language: span.text, target_language: translated_text}
    audio: dict[str, bytes | None] = {span.language: source_bytes}
    audio_errors: dict[str, str] = {}
    if synthesize:
        audio[target_language], error = await synthesize_audio(provider, translated_text, target_language)
        if error:
            audio_errors[target_language] = error

    return PreparedSegment(
        sequence=sequence,
        span=span,
        texts=texts,
        audio=audio,
        audio_errors=audio_errors,
    )


async def prepare_segments(
    pcm: bytes,
    spans: Sequence[TimedSpan],
    provider: SegmentProvider,
    first_sequence: int = 0,
    sample_rate: int = SAMPLE_RATE,
    synthesize: bool = True,
    context: Sequence[str] = (),
    glossary: str = "",
) -> AsyncIterator[PreparedSegment]:
    """Prepare original/translated audio and yield in source speech order.

    With ``synthesize=False`` translated speech is left to the caller (absent
    from ``audio``) so captions are not held back by speech synthesis.

    At most four segments are prepared concurrently. Completion order never
    changes sequence or emission order; closing the generator cancels queued work.
    """
    pcm_samples = _validate_pcm(pcm, sample_rate)
    _validate_spans(pcm_samples, spans, first_sequence)

    pending: dict[int, asyncio.Task[PreparedSegment]] = {}
    next_index = 0
    next_emission = 0
    try:
        for span in spans:
            # Each span is translated with the speech before it (earlier spans included).
            preceding = tuple([*context, *(item.text for item in spans[:next_index])][-TRANSLATION_CONTEXT_UTTERANCES:])
            pending[next_index] = asyncio.create_task(
                _prepare_one(pcm, span, provider, first_sequence + next_index, synthesize, preceding, glossary)
            )
            next_index += 1
            if len(pending) >= _MAX_PREPARED_IN_FLIGHT:
                task = pending.pop(next_emission)
                yield await task
                next_emission += 1

        while pending:
            task = pending.pop(next_emission)
            yield await task
            next_emission += 1
    finally:
        for task in pending.values():
            task.cancel()
        if pending:
            await asyncio.gather(*pending.values(), return_exceptions=True)
