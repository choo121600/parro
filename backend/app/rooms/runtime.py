"""One bounded microphone/translation/media owner per room.

Audio exists only in memory. Control and source authority stay in RoomService;
network results are checked against its generation before any emission.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from collections.abc import Awaitable
from typing import Callable

import numpy as np
from livekit import rtc

from app.media.broadcast import BroadcastHub
from app.media.live import LiveKitPublisher, MediaUnavailableError
from app.rooms.drafts import DraftCaptioner
from app.reliability import await_finalization, finalize_resources
from app.rooms.service import RoomConflictError
from app.translation.glossary import caption_glossary_instruction, glossary_vocabulary
from app.translation.timed import (
    MAX_INPUT_SECONDS, TRANSCRIBE_TIMEOUT_SECONDS, TRANSLATION_CONTEXT_UTTERANCES, TimedAudioError, prepare_segments, recovery_degraded, synthesize_audio,
)

log = logging.getLogger(__name__)
RATE = 24000
MAX_CHUNK_SAMPLES = RATE * MAX_INPUT_SECONDS
# A chunk that reaches the bound is cut in the middle of its latest pause of at
# least this length, when that pause lies in the chunk's second half, so a long
# sentence splits at a breath rather than mid-word.
MIN_CUT_PAUSE_SAMPLES = int(RATE * 0.15)
PRE_ROLL_SAMPLES = int(RATE * 0.25)
# Utterance segmentation. A pause ends an utterance only once it holds enough
# speech to translate on its own; shorter fragments keep growing until a long
# pause (or the chunk bound), so sentences are not cut at every breath.
SILENCE_SAMPLES = int(RATE * 0.75)
MIN_UTTERANCE_SPEECH_SAMPLES = int(RATE * 1.5)
LONG_SILENCE_SAMPLES = int(RATE * 1.5)
# With draft captions the pause needed depends on what was said: the draft is
# re-transcribed when a pause starts, and an utterance whose draft reads as a
# finished sentence ends after a short pause, one that reads as unfinished (a
# breath mid-sentence) waits for the long pause, and one whose draft has not
# caught up with the pause yet waits a bounded time for it.
DRAFT_FLUSH_SILENCE_SAMPLES = int(RATE * 0.1)
SENTENCE_END_SILENCE_SAMPLES = int(RATE * 0.4)
DRAFT_WAIT_SILENCE_SAMPLES = int(RATE * 1.2)
VOICED_RMS = 180.0
# Steady room noise (fans, air conditioning, crowd hum) can sit above
# VOICED_RMS; a frame is voiced only when it also stands this far above the
# noise floor, which falls fast in pauses and climbs only over tens of seconds,
# so the gaps between words keep it at the room's quiet level.
NOISE_FLOOR_MARGIN = 2.5
NOISE_FLOOR_RISE_SECONDS = 20.0
NOISE_FLOOR_FALL_SECONDS = 0.1
# An utterance with less voiced audio than this is a click or mic bump and is
# never sent. Short replies ("네", "Yes", "와") hold more than this.
MIN_TRANSCRIBED_SPEECH_SAMPLES = int(RATE * 0.15)


def track_noise_floor(floor: float, rms: float, samples: int) -> float:
    """Follow the quiet level of the input: drops fast in pauses, rises slowly."""
    seconds = NOISE_FLOOR_FALL_SECONDS if rms < floor else NOISE_FLOOR_RISE_SECONDS
    return floor + min(1.0, samples / (seconds * RATE)) * (rms - floor)


def utterance_ends(silence_samples: int, speech_samples: int, buffered_samples: int,
                   sentence_end: Callable[[], bool | None] | None = None) -> bool:
    """Whether the open utterance is cut after the current frame.

    ``sentence_end`` reads the draft for the current pause (None: the draft has
    not caught up); without it, a fixed pause ends the utterance.
    """
    if buffered_samples >= MAX_CHUNK_SAMPLES:
        return True
    if silence_samples >= LONG_SILENCE_SAMPLES:
        return True
    if speech_samples < MIN_UTTERANCE_SPEECH_SAMPLES:
        return False
    if sentence_end is None:
        return silence_samples >= SILENCE_SAMPLES
    if silence_samples < SENTENCE_END_SILENCE_SAMPLES:
        return False
    finished = sentence_end()
    if finished is None:
        return silence_samples >= DRAFT_WAIT_SILENCE_SAMPLES
    return finished
# Segments of optional audio that may wait behind real-time playout per
# language; beyond this, segment audio is skipped so captions never wait.
PLAYOUT_BACKLOG_SEGMENTS = 4
# Utterances transcribed concurrently. Captions are still emitted in speech
# order; overlap keeps short consecutive utterances from building a backlog.
TRANSCRIBE_CONCURRENCY = 3
# A single utterance whose transcription fails is skipped with a gap; this many
# consecutive failures mean the provider is unusable and stop interpretation.
MAX_CONSECUTIVE_TRANSCRIPTION_FAILURES = 3
# Errors about one utterance's content (odd word timings, unusable language
# labels) say nothing about whether the provider is reachable: the utterance is
# skipped but never counts toward stopping interpretation.
UTTERANCE_CONTENT_ERRORS = frozenset(
    {"invalid_words", "invalid_timestamps", "invalid_language_labels", "empty_language_group"}
)


@dataclass
class SpeechChunk:
    pcm: bytes
    source_start: int
    received_at: float
    utterance: int = 0


@dataclass(eq=False)
class ChunkCompletion:
    pending: int = 0
    prepared: bool = False


@dataclass
class MicrophoneInput:
    room_id: str
    actor_id: str
    generation: int
    sample_rate: int
    publisher: LiveKitPublisher
    close_socket: Callable
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=3))
    buffer: bytearray = field(default_factory=bytearray)
    pre_roll: bytearray = field(default_factory=bytearray)
    resampler: rtc.AudioResampler | None = None
    task: asyncio.Task | None = None
    close_task: asyncio.Task | None = None
    socket_close_task: asyncio.Task | None = None
    preparation_task: asyncio.Task | None = None
    playout_tasks: dict[str, asyncio.Task] = field(default_factory=dict)
    playout_queues: dict[str, asyncio.Queue] = field(default_factory=lambda: {
        language: asyncio.Queue(maxsize=PLAYOUT_BACKLOG_SEGMENTS) for language in ("en", "ko")
    })
    outstanding_chunks: set[ChunkCompletion] = field(default_factory=set)
    playout_errors: dict[str, str] = field(default_factory=dict)
    playout_publish_tasks: dict[str, asyncio.Task] = field(default_factory=dict)
    active_playout_languages: set[str] = field(default_factory=set)
    expected_sequence: int = 0
    expected_sample: int = 0
    normalized_sample: int = 0
    speech_start: int = 0
    silence_samples: int = 0
    speech_samples: int = 0
    # Buffer sample offset where a chunk that reaches the bound is cut (0: at the bound).
    cut_sample: int = 0
    noise_floor: float = 0.0
    sequence: int = 0
    utterance: int = 0
    drafts: DraftCaptioner | None = None
    # The event glossary as of the latest utterance: [{"term", "translation"}].
    glossary: tuple[dict, ...] = ()
    # Whether the event lets the audience listen, as of the latest utterance.
    # Off skips speech synthesis and playout entirely; captions are unaffected.
    audio_enabled: bool = True
    # Recently captioned source text: context for translating the next utterance.
    recent_text: deque[str] = field(default_factory=lambda: deque(maxlen=TRANSLATION_CONTEXT_UTTERANCES))
    active: bool = True
    opened_at: float = field(default_factory=time.monotonic)
    # Optional code-switch recoveries the provider abandoned (primary words kept).
    recovery_degraded: list[int] = field(default_factory=lambda: [0])


class AudioRuntime:
    def __init__(self, rooms, provider, livekit_url: str | None, api_key: str | None, api_secret: str | None,
                 *, drafts: bool = True, glossary: Callable[[str], Awaitable[list[dict]]] | None = None,
                 settings: Callable[[str], Awaitable[dict]] | None = None):
        self.rooms = rooms
        # Look up a room's event glossary and settings; read once per utterance so edits apply live.
        self.glossary = glossary
        self.settings = settings
        self.provider = provider
        self.livekit_url = livekit_url
        self.api_key = api_key
        self.api_secret = api_secret
        self.drafts = drafts
        self.hub = BroadcastHub()
        self.inputs: dict[str, MicrophoneInput] = {}
        self.health: dict[str, dict] = {}
        self._closing_sources: dict[int, MicrophoneInput] = {}
        self._close_task: asyncio.Task | None = None

    @property
    def supported(self) -> bool:
        return bool(self.provider and self.livekit_url and self.api_key and self.api_secret)

    def status(self, room_id: str) -> dict:
        return {
            "audio_supported": self.supported,
            "input_connected": room_id in self.inputs,
            "input_samples": self.inputs[room_id].expected_sample if room_id in self.inputs else 0,
            "provider_state": "idle" if self.supported else "unavailable",
            "media_state": "idle" if self.supported else "unavailable",
            "error": None,
            "recovery_degraded": 0,
            **self.health.get(room_id, {}),
        }

    async def _notify(self, room_id: str, message: dict) -> None:
        for language in ("en", "ko"):
            await self.hub.publish(room_id, language, {"room_id": room_id, **message})

    async def open_input(self, room_id: str, actor: dict, generation: int, sample_rate: int, close_socket: Callable) -> MicrophoneInput:
        if not self.supported:
            raise ValueError("Audio provider and media configuration are required.")
        if sample_rate not in (16000, 22050, 24000, 32000, 44100, 48000, 88200, 96000):
            raise ValueError("Unsupported microphone sample rate.")
        await self.rooms.authorize_source(room_id, actor["id"], generation, heartbeat=True, require_running=False)
        if self._close_task is not None:
            raise ValueError("Audio runtime is closing.")
        if room_id in self.inputs:
            raise ValueError("A microphone connection already owns this room.")
        publisher = LiveKitPublisher(self.livekit_url, self.api_key, self.api_secret, room_id)
        source = MicrophoneInput(room_id, actor["id"], generation, sample_rate, publisher, close_socket)
        if sample_rate != RATE:
            source.resampler = rtc.AudioResampler(sample_rate, RATE, num_channels=1)
        self.inputs[room_id] = source
        self.health[room_id] = {"provider_state": "idle", "media_state": "idle", "error": None}
        await self._refresh_event(source)
        source.drafts = self._open_drafts(source)
        source.task = asyncio.create_task(self._consume(source), name=f"parro-room-{room_id}")
        return source

    def _open_drafts(self, source: MicrophoneInput) -> DraftCaptioner | None:
        open_stream = getattr(self.provider, "open_draft_stream", None)
        if not self.drafts or open_stream is None:
            return None
        provider_translate = getattr(self.provider, "translate_draft", None) or self.provider.translate

        async def translate(text: str, language: str) -> str:
            instruction = caption_glossary_instruction(source.glossary)
            if instruction:
                return await provider_translate(text, language, glossary=instruction)
            return await provider_translate(text, language)

        async def publish(language: str, message: dict) -> None:
            if source.active and self.inputs.get(source.room_id) is source:
                await self.hub.publish(source.room_id, language, {
                    "room_id": source.room_id, "generation": source.generation, **message,
                })

        try:
            return DraftCaptioner(open_stream(lambda: glossary_vocabulary(source.glossary)), translate, publish)
        except Exception as error:  # Drafts are optional; confirmed captions continue.
            log.warning("Draft captions unavailable (%s)", type(error).__name__)
            return None

    async def _refresh_event(self, source: MicrophoneInput) -> None:
        # A failed lookup keeps the previous value.
        if self.glossary is not None:
            try:
                source.glossary = tuple(await self.glossary(source.room_id))
            except Exception as error:
                log.warning("Glossary lookup failed (%s)", type(error).__name__)
        if self.settings is not None:
            try:
                source.audio_enabled = bool((await self.settings(source.room_id))["audio_enabled"])
            except Exception as error:
                log.warning("Event settings lookup failed (%s)", type(error).__name__)

    def _end_utterance(self, source: MicrophoneInput) -> int:
        utterance = source.utterance
        source.utterance += 1
        if source.drafts:
            source.drafts.commit()
        return utterance

    async def feed(self, source: MicrophoneInput, message: dict) -> None:
        if not source.active or self.inputs.get(source.room_id) is not source:
            raise PermissionError("The microphone connection is no longer active.")
        count = message.get("sample_count")
        if (
            message.get("type") != "frame"
            or type(count) is not int or not 0 < count <= 8192
            or any(type(message.get(key)) is not int for key in ("sample_rate", "generation", "sequence", "start_sample"))
            or message.get("sample_rate") != source.sample_rate
            or message.get("generation") != source.generation
            or message.get("sequence") != source.expected_sequence
            or message.get("start_sample") != source.expected_sample
        ):
            raise ValueError("Missing, duplicate or out-of-order microphone frame.")
        if source.expected_sample + count > (time.monotonic() - source.opened_at + 2) * source.sample_rate:
            raise ValueError("Microphone input exceeds its real-time sample clock.")
        encoded = message.get("pcm")
        if not isinstance(encoded, str) or len(encoded) > 22000:
            raise ValueError("Invalid PCM frame.")
        try:
            pcm = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error) as error:
            raise ValueError("Invalid PCM encoding.") from error
        if len(pcm) != count * 2:
            raise ValueError("PCM sample count does not match frame metadata.")
        snapshot = await self.rooms.authorize_source(
            source.room_id, source.actor_id, source.generation, heartbeat=True, require_running=False,
        )
        source.expected_sequence += 1
        source.expected_sample += count
        if not snapshot["running"]:
            if source.buffer:
                # The open utterance is discarded: retire its draft as well.
                utterance = self._end_utterance(source)
                if source.drafts:
                    source.drafts.finalize(utterance)
                await self._notify(source.room_id, {"type": "caption_draft_clear", "generation": source.generation,
                                                    "utterance": utterance})
            source.buffer.clear()
            source.pre_roll.clear()
            source.silence_samples = 0
            source.speech_samples = 0
            source.cut_sample = 0
            return
        if source.resampler:
            pcm = b"".join(bytes(frame.data) for frame in source.resampler.push(bytearray(pcm)))
        if not pcm:
            return
        samples = len(pcm) // 2
        start = source.normalized_sample
        source.normalized_sample += samples
        # This is only a bounded utterance-boundary candidate. Language comes
        # from timed transcription, never from the energy detector.
        signal = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
        rms = float(np.sqrt(np.mean(signal * signal)))
        voicing_rms = max(VOICED_RMS, NOISE_FLOOR_MARGIN * source.noise_floor)
        voiced = rms >= voicing_rms
        source.noise_floor = track_noise_floor(source.noise_floor, rms, samples)
        if not source.buffer:
            if not voiced:
                source.pre_roll.extend(pcm)
                del source.pre_roll[:-PRE_ROLL_SAMPLES * 2]
                return
            source.speech_start = start - len(source.pre_roll) // 2
            source.buffer.extend(source.pre_roll)
            source.pre_roll.clear()
            if source.drafts:
                # Pre-roll plus the first voiced frame.
                source.drafts.push(bytes(source.buffer) + pcm, voicing_rms)
        elif source.drafts:
            source.drafts.push(pcm, voicing_rms)
        source.buffer.extend(pcm)
        paused = source.silence_samples
        source.silence_samples = 0 if voiced else source.silence_samples + samples
        if voiced:
            source.speech_samples += samples
        elif source.silence_samples >= MIN_CUT_PAUSE_SAMPLES:
            source.cut_sample = len(source.buffer) // 2 - source.silence_samples // 2
        drafts = source.drafts if source.drafts and source.drafts.enabled else None
        if (drafts and paused < DRAFT_FLUSH_SILENCE_SAMPLES <= source.silence_samples
                and source.speech_samples >= MIN_TRANSCRIBED_SPEECH_SAMPLES):
            drafts.flush()
        sentence_end = (lambda: drafts.sentence_end(source.silence_samples)) if drafts else None
        if utterance_ends(source.silence_samples, source.speech_samples, len(source.buffer) // 2, sentence_end):
            # A frame may cross the bound: keep the remainder for the next
            # contiguous chunk rather than losing or duplicating any samples.
            if source.speech_samples < MIN_TRANSCRIBED_SPEECH_SAMPLES:
                utterance = self._end_utterance(source)
                if source.drafts:
                    source.drafts.finalize(utterance)
                await self._notify(source.room_id, {"type": "caption_draft_clear", "generation": source.generation,
                                                    "utterance": utterance})
                log.info("Skipped a %.1fs utterance with %.2fs of voiced audio (noise, not speech)",
                         len(source.buffer) / 2 / RATE, source.speech_samples / RATE)
                source.buffer.clear()
                source.silence_samples = 0
                source.speech_samples = 0
                source.cut_sample = 0
                return
            chunk_bytes = min(len(source.buffer), MAX_CHUNK_SAMPLES * 2)
            if len(source.buffer) // 2 >= MAX_CHUNK_SAMPLES and source.cut_sample >= MAX_CHUNK_SAMPLES // 2:
                chunk_bytes = source.cut_sample * 2
            chunk = SpeechChunk(bytes(source.buffer[:chunk_bytes]), source.speech_start, time.monotonic(),
                                self._end_utterance(source))
            del source.buffer[:chunk_bytes]
            source.speech_start += chunk_bytes // 2
            source.silence_samples = 0
            source.speech_samples = 0
            source.cut_sample = 0
            if source.queue.full():
                self.health[source.room_id] = {"provider_state": "error", "media_state": "stopped", "error": "audio_backlog_limit",
                                               "recovery_degraded": source.recovery_degraded[0]}
                await self._notify(source.room_id, {"type": "gap", "generation": source.generation, "reason": "audio_backlog_limit"})
                raise ValueError("Audio processing cannot keep up. Stop and retry.")
            source.queue.put_nowait(chunk)

    async def _consume(self, source: MicrophoneInput) -> None:
        async def guard():
            if not source.active or self.inputs.get(source.room_id) is not source:
                raise PermissionError("Source generation ended.")
            await self.rooms.authorize_source(source.room_id, source.actor_id, source.generation)
            if not source.active or self.inputs.get(source.room_id) is not source:
                raise PermissionError("Source generation ended.")

        def acknowledge(completion):
            if completion.prepared and not completion.pending and completion in source.outstanding_chunks:
                source.outstanding_chunks.remove(completion)
                source.queue.task_done()

        async def emit(language, message):
            await guard()
            await self.hub.publish(source.room_id, language, message)
            await guard()

        async def settle_draft(chunk):
            if source.drafts:
                source.drafts.finalize(chunk.utterance)
                for language in ("en", "ko"):
                    await emit(language, {"type": "caption_draft_clear", "room_id": source.room_id,
                                          "generation": source.generation, "utterance": chunk.utterance})

        async def update_media_state():
            await guard()
            if source.playout_errors:
                self.health[source.room_id].update(
                    media_state="degraded", error=next(iter(source.playout_errors.values())),
                )
            elif (source.active_playout_languages
                  or any(not queue.empty() for queue in source.playout_queues.values())
                  or any(completion.pending for completion in source.outstanding_chunks)):
                self.health[source.room_id].update(media_state="publishing", error=None)
            else:
                self.health[source.room_id].update(media_state="ready", error=None)

        async def transcribe(chunk):
            await guard()
            await self._refresh_event(source)
            vocabulary = glossary_vocabulary(source.glossary)
            try:
                return await asyncio.wait_for(
                    self.provider.transcribe(chunk.pcm, RATE, **({"vocabulary": vocabulary} if vocabulary else {})),
                    timeout=TRANSCRIBE_TIMEOUT_SECONDS,
                )
            finally:
                if self.inputs.get(source.room_id) is source:
                    self.health[source.room_id]["recovery_degraded"] = source.recovery_degraded[0]

        async def prepare():
            recovery_degraded.set(source.recovery_degraded)  # copied into each transcription task
            inflight = deque()
            failures = 0

            def start(chunk):
                completion = ChunkCompletion()
                source.outstanding_chunks.add(completion)
                inflight.append((chunk, completion, asyncio.create_task(
                    transcribe(chunk), name=f"parro-stt-{source.room_id}",
                )))

            async def await_head():
                # Keep starting newly committed utterances while the oldest one
                # is still being transcribed.
                head = inflight[0][2]
                while not head.done():
                    if len(inflight) >= TRANSCRIBE_CONCURRENCY:
                        await asyncio.wait([head])
                        break
                    getter = asyncio.ensure_future(source.queue.get())
                    try:
                        await asyncio.wait([head, getter], return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        if not getter.done():
                            getter.cancel()
                            await asyncio.gather(getter, return_exceptions=True)
                    if getter.done() and not getter.cancelled():
                        start(getter.result())
                return head.result()

            try:
                while source.active:
                    if not inflight:
                        start(await source.queue.get())
                    while len(inflight) < TRANSCRIBE_CONCURRENCY and not source.queue.empty():
                        start(source.queue.get_nowait())
                    chunk, completion, _ = inflight[0]
                    prepared = None
                    try:
                        self.health[source.room_id]["provider_state"] = "processing"
                        try:
                            spans = await await_head()
                            await guard()
                            if not spans:
                                failures = 0
                                self.health[source.room_id]["provider_state"] = "ready"
                                await settle_draft(chunk)
                                continue
                            # Captions go out as soon as text is ready; speech synthesis belongs to
                            # the optional audio branch below.
                            prepared = prepare_segments(chunk.pcm, spans, self.provider, source.sequence, RATE,
                                                        synthesize=False, context=tuple(source.recent_text),
                                                        glossary=caption_glossary_instruction(source.glossary))
                            segments = [segment async for segment in prepared]
                        except (TimedAudioError, TimeoutError) as error:
                            # One utterance's transcription/translation failing skips only
                            # that utterance; repeated failure means the provider is down.
                            if getattr(error, "code", None) not in UTTERANCE_CONTENT_ERRORS:
                                failures += 1
                                if failures >= MAX_CONSECUTIVE_TRANSCRIPTION_FAILURES:
                                    raise
                            log.warning("Utterance skipped (%s)", getattr(error, "code", type(error).__name__))
                            await guard()
                            for language in ("en", "ko"):
                                await emit(language, {"type": "gap", "room_id": source.room_id,
                                                      "generation": source.generation, "utterance": chunk.utterance,
                                                      "reason": "transcription_unavailable"})
                            await settle_draft(chunk)
                            continue
                        failures = 0
                        for segment in segments:
                            await guard()
                            if source.drafts:
                                source.drafts.finalize(chunk.utterance)  # No draft may follow a confirmed caption.
                            source.sequence = segment.sequence + 1
                            source.recent_text.append(segment.span.text)
                            for language in ("en", "ko"):
                                await emit(language, {
                                    "type": "caption", "room_id": source.room_id,
                                    "generation": source.generation, "sequence": segment.sequence,
                                    "text": segment.texts[language], "source_language": segment.span.language,
                                    "original_text": segment.texts[segment.span.language],
                                    "source_start": chunk.source_start + segment.span.start_sample,
                                    "source_end": chunk.source_start + segment.span.end_sample,
                                    "utterance": chunk.utterance, "confirmed": True,
                                })
                            # Captions are the primary output: audio playout runs in real
                            # time and must never hold back the next transcription. When a
                            # language's audio is still busy, that segment's audio is
                            # skipped (audio-only gap) instead of queueing unbounded speech.
                            for language in (("en", "ko") if source.audio_enabled else ()):
                                queue = source.playout_queues[language]
                                if queue.full():
                                    reason = "audio_behind"
                                    if source.playout_errors.get(language) == "media_unavailable":
                                        reason = "media_unavailable"
                                        retry = source.playout_publish_tasks.get(language)
                                        if retry:
                                            retry.cancel()
                                    await emit(language, {"type": "gap", "sequence": segment.sequence,
                                                          "generation": source.generation, "reason": reason})
                                    continue
                                completion.pending += 1
                                speech = None
                                if language != segment.span.language:
                                    speech = asyncio.create_task(
                                        synthesize_audio(self.provider, segment.texts[language], language),
                                        name=f"parro-tts-{source.room_id}-{language}",
                                    )
                                queue.put_nowait((segment, chunk, completion, speech))
                            await update_media_state()
                        await settle_draft(chunk)
                        await guard()
                        self.health[source.room_id]["provider_state"] = "ready"
                    finally:
                        inflight.popleft()
                        try:
                            if prepared is not None:
                                await prepared.aclose()
                        finally:
                            completion.prepared = True
                            acknowledge(completion)
            finally:
                for _, _, task in inflight:
                    task.cancel()
                await asyncio.gather(*(task for _, _, task in inflight), return_exceptions=True)

        async def play(language):
            queue = source.playout_queues[language]
            while source.active:
                segment, chunk, completion, speech = await queue.get()
                source.active_playout_languages.add(language)
                try:
                    await update_media_state()
                    pcm = segment.audio.get(language)
                    reason = None
                    if queue.full() and source.playout_errors.get(language) == "media_unavailable":
                        reason = "media_unavailable"
                    elif speech is not None and (pcm := (await speech)[0]) is None:
                        await guard()
                        reason = "speech_synthesis_unavailable"
                    elif pcm is None:
                        reason = "speech_synthesis_unavailable"
                    else:
                        await guard()
                        publish = asyncio.create_task(source.publisher.publish(language, pcm, guard))
                        source.playout_publish_tasks[language] = publish
                        try:
                            # Allow bounded connect plus the complete <=30s PCM output.
                            # Native first-connect remains independently bounded to 15s.
                            output = await asyncio.wait_for(publish, timeout=50)
                        except asyncio.CancelledError:
                            if asyncio.current_task().cancelling():
                                raise
                            await guard()
                            reason = "media_unavailable"
                        except (MediaUnavailableError, TimeoutError):
                            await guard()
                            reason = "media_unavailable"
                        else:
                            await guard()
                            await emit(language, {
                                "type": "timeline", "state": "played", "sequence": segment.sequence,
                                "generation": source.generation, "output": output,
                                "server_processing_seconds": time.monotonic() - chunk.received_at,
                            })
                    await guard()
                    if reason:
                        source.playout_errors[language] = reason
                        await update_media_state()
                        await emit(language, {"type": "gap", "sequence": segment.sequence,
                                              "generation": source.generation, "reason": reason})
                    else:
                        source.playout_errors.pop(language, None)
                finally:
                    if speech is not None and not speech.done():
                        speech.cancel()
                        await asyncio.gather(speech, return_exceptions=True)
                    publish = source.playout_publish_tasks.pop(language, None)
                    if publish:
                        publish.cancel()
                        await asyncio.gather(publish, return_exceptions=True)
                    queue.task_done()
                    completion.pending -= 1
                    source.active_playout_languages.discard(language)
                    acknowledge(completion)
                    try:
                        await update_media_state()
                    except (PermissionError, RoomConflictError):
                        pass  # Stale cleanup must not mutate replacement health.

        source.preparation_task = asyncio.create_task(prepare(), name=f"parro-prepare-{source.room_id}")
        source.playout_tasks = {
            language: asyncio.create_task(play(language), name=f"parro-play-{source.room_id}-{language}")
            for language in ("en", "ko")
        }
        tasks = [source.preparation_task, *source.playout_tasks.values()]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
            for task in done:
                task.result()
        except asyncio.CancelledError:
            raise
        except (PermissionError, RoomConflictError):
            source.active = False
        except Exception as error:
            log.warning("Room interpretation failed (%s)", type(error).__name__)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            try:
                await guard()
                self.health[source.room_id].update(provider_state="error", media_state="stopped", error="interpretation_failed")
                for language in ("en", "ko"):
                    await emit(language, {"type": "error", "generation": source.generation,
                                          "code": "interpretation_failed", "retryable": True})
                await guard()
                await self.rooms.release_source(source.room_id, source.actor_id, source.generation)
            except (PermissionError, RoomConflictError, ValueError, LookupError):
                pass  # Replacement or revocation already fenced this owner.
            finally:
                source.active = False
        finally:
            source.active = False

            async def stop_workers():
                for task in tasks:
                    task.cancel()
                results = await asyncio.gather(*tasks, return_exceptions=True)
                errors = [result for result in results
                          if isinstance(result, BaseException)
                          and not isinstance(result, (PermissionError, RoomConflictError))
                          and (not isinstance(result, asyncio.CancelledError)
                               or getattr(result, "__notes__", None))]
                if errors:
                    raise BaseExceptionGroup("Audio worker failures", errors)

            async def drain():
                for queue in source.playout_queues.values():
                    while not queue.empty():
                        speech = queue.get_nowait()[3]
                        if speech is not None:
                            speech.cancel()
                            await asyncio.gather(speech, return_exceptions=True)
                        queue.task_done()
                for completion in list(source.outstanding_chunks):
                    source.outstanding_chunks.remove(completion)
                    source.queue.task_done()
                while not source.queue.empty():
                    source.queue.get_nowait()
                    source.queue.task_done()
                source.buffer.clear()
                source.pre_roll.clear()

            async def reset_media():
                source.publisher.reset()

            await finalize_resources([
                ("audio workers", stop_workers), ("queued PCM", drain), ("media reset", reset_media),
            ], original=sys.exception())

    async def close_input(self, source: MicrophoneInput, *, close_socket: bool = False) -> None:
        source.active = False
        self._closing_sources[id(source)] = source
        owns_health = self.inputs.get(source.room_id) is source
        if self.inputs.get(source.room_id) is source:
            del self.inputs[source.room_id]

        if close_socket and source.socket_close_task is None:
            source.socket_close_task = asyncio.create_task(finalize_resources([
                ("microphone socket", source.close_socket),
            ]))
        if source.close_task is None:
            caller_task = asyncio.current_task()

            async def reset_media():
                try:
                    source.publisher.reset()
                except BaseException:
                    current = self.inputs.get(source.room_id)
                    if owns_health and (current is None or current is source):
                        self.health[source.room_id].update(media_state="degraded", error="media_cleanup_failed")
                    log.warning("Room media queue reset failed during source cleanup")
                    raise

            async def stop_source():
                if source.task and source.task is not caller_task:
                    source.task.cancel()
                    try:
                        await source.task
                    except asyncio.CancelledError as error:
                        # Worker cancellation is expected, but its cleanup errors are not.
                        if getattr(error, "__notes__", None):
                            raise

            async def drain_input():
                source.buffer.clear()
                source.pre_roll.clear()
                while not source.queue.empty():
                    source.queue.get_nowait()
                    source.queue.task_done()

            async def close_socket_owned():
                if source.socket_close_task:
                    await await_finalization(source.socket_close_task)

            async def close_drafts():
                if source.drafts:
                    await source.drafts.close()

            source.close_task = asyncio.create_task(finalize_resources([
                ("media reset", reset_media), ("source task", stop_source),
                ("input PCM", drain_input), ("microphone socket", close_socket_owned),
                ("draft captions", close_drafts), ("media publisher", source.publisher.close),
            ]))

        async def finish():
            try:
                await finalize_resources([
                    ("source resources", lambda: await_finalization(source.close_task)),
                    ("microphone socket", lambda: await_finalization(source.socket_close_task))
                ] if source.socket_close_task else [
                    ("source resources", lambda: await_finalization(source.close_task)),
                ])
            finally:
                self._closing_sources.pop(id(source), None)

        await await_finalization(asyncio.create_task(finish()))

    async def reset(self, room_id: str) -> None:
        source = self.inputs.get(room_id)
        if source:
            await self.close_input(source, close_socket=True)
        await self._notify(room_id, {"type": "reset", "reason": "source_generation_changed"})

    async def close(self) -> None:
        if self._close_task is None:
            sources = {id(source): source for source in self.inputs.values()}
            sources.update(self._closing_sources)

            async def close_sources():
                results = await asyncio.gather(
                    *(self.close_input(source, close_socket=True) for source in sources.values()),
                    return_exceptions=True,
                )
                errors = [result for result in results if isinstance(result, BaseException)]
                if errors:
                    raise BaseExceptionGroup("Microphone finalization failures", errors)

            actions = [("microphone sources", close_sources)]
            if self.provider:
                actions.append(("timed provider", self.provider.close))
            self._close_task = asyncio.create_task(finalize_resources(actions))
        await await_finalization(self._close_task)
