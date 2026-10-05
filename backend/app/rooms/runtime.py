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
from dataclasses import dataclass, field
from typing import Callable

import numpy as np
from livekit import rtc

from app.media.broadcast import BroadcastHub
from app.media.live import LiveKitPublisher, MediaUnavailableError
from app.reliability import await_finalization, finalize_resources
from app.rooms.service import RoomConflictError
from app.translation.timed import TRANSCRIBE_TIMEOUT_SECONDS, prepare_segments, recovery_degraded

log = logging.getLogger(__name__)
RATE = 24000
MAX_CHUNK_SAMPLES = RATE * 8
PRE_ROLL_SAMPLES = int(RATE * 0.25)
SILENCE_SAMPLES = int(RATE * 0.45)


@dataclass
class SpeechChunk:
    pcm: bytes
    source_start: int
    received_at: float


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
        language: asyncio.Queue(maxsize=1) for language in ("en", "ko")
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
    sequence: int = 0
    active: bool = True
    opened_at: float = field(default_factory=time.monotonic)
    # Optional code-switch recoveries the provider abandoned (primary words kept).
    recovery_degraded: list[int] = field(default_factory=lambda: [0])


class AudioRuntime:
    def __init__(self, rooms, provider, livekit_url: str | None, api_key: str | None, api_secret: str | None):
        self.rooms = rooms
        self.provider = provider
        self.livekit_url = livekit_url
        self.api_key = api_key
        self.api_secret = api_secret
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
        source.task = asyncio.create_task(self._consume(source), name=f"parro-room-{room_id}")
        return source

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
            source.buffer.clear()
            source.pre_roll.clear()
            source.silence_samples = 0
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
        voiced = float(np.sqrt(np.mean(signal * signal))) >= 180.0
        if not source.buffer:
            if not voiced:
                source.pre_roll.extend(pcm)
                del source.pre_roll[:-PRE_ROLL_SAMPLES * 2]
                return
            source.speech_start = start - len(source.pre_roll) // 2
            source.buffer.extend(source.pre_roll)
            source.pre_roll.clear()
        source.buffer.extend(pcm)
        source.silence_samples = 0 if voiced else source.silence_samples + samples
        if source.silence_samples >= SILENCE_SAMPLES or len(source.buffer) >= MAX_CHUNK_SAMPLES * 2:
            # A frame may cross the bound: keep the remainder for the next
            # contiguous chunk rather than losing or duplicating any samples.
            chunk_bytes = min(len(source.buffer), MAX_CHUNK_SAMPLES * 2)
            chunk = SpeechChunk(bytes(source.buffer[:chunk_bytes]), source.speech_start, time.monotonic())
            del source.buffer[:chunk_bytes]
            source.speech_start += chunk_bytes // 2
            source.silence_samples = 0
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

        async def prepare():
            recovery_degraded.set(source.recovery_degraded)  # this task's context only
            while source.active:
                chunk = await source.queue.get()
                completion = ChunkCompletion()
                source.outstanding_chunks.add(completion)
                prepared = None
                try:
                    await guard()
                    self.health[source.room_id]["provider_state"] = "processing"
                    try:
                        spans = await asyncio.wait_for(
                            self.provider.transcribe(chunk.pcm, RATE), timeout=TRANSCRIBE_TIMEOUT_SECONDS,
                        )
                    finally:
                        if self.inputs.get(source.room_id) is source:
                            self.health[source.room_id]["recovery_degraded"] = source.recovery_degraded[0]
                    await guard()
                    if not spans:
                        self.health[source.room_id]["provider_state"] = "ready"
                        continue
                    prepared = prepare_segments(chunk.pcm, spans, self.provider, source.sequence, RATE)
                    async for segment in prepared:
                        await guard()
                        source.sequence = segment.sequence + 1
                        for language in ("en", "ko"):
                            await emit(language, {
                                "type": "caption", "room_id": source.room_id,
                                "generation": source.generation, "sequence": segment.sequence,
                                "text": segment.texts[language], "source_language": segment.span.language,
                                "original_text": segment.texts[segment.span.language],
                                "source_start": chunk.source_start + segment.span.start_sample,
                                "source_end": chunk.source_start + segment.span.end_sample,
                                "confirmed": True,
                            })
                        completion.pending += 2
                        await update_media_state()
                        for language in ("en", "ko"):
                            queue = source.playout_queues[language]
                            gap = queue.full() and source.playout_errors.get(language) == "media_unavailable"
                            if gap:
                                retry = source.playout_publish_tasks.get(language)
                                if retry:
                                    retry.cancel()
                            await queue.put((segment, chunk, completion, gap))
                            await guard()
                    await guard()
                    self.health[source.room_id]["provider_state"] = "ready"
                finally:
                    try:
                        if prepared is not None:
                            await prepared.aclose()
                    finally:
                        completion.prepared = True
                        acknowledge(completion)

        async def play(language):
            queue = source.playout_queues[language]
            while source.active:
                segment, chunk, completion, forced_gap = await queue.get()
                source.active_playout_languages.add(language)
                try:
                    await update_media_state()
                    pcm = segment.audio.get(language)
                    reason = None
                    if forced_gap or (queue.full() and source.playout_errors.get(language) == "media_unavailable"):
                        reason = "media_unavailable"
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
                        queue.get_nowait()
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

            source.close_task = asyncio.create_task(finalize_resources([
                ("media reset", reset_media), ("source task", stop_source),
                ("input PCM", drain_input), ("microphone socket", close_socket_owned),
                ("media publisher", source.publisher.close),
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
