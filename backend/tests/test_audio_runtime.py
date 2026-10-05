"""In-memory scheduler tests, not live media or microphone evidence."""

import asyncio
import base64

import pytest

from app.reliability import finalize_resources
from app.rooms.runtime import AudioRuntime, SpeechChunk
from app.translation.providers.openai_timed import OpenAITimedInterpreter
from app.translation.timed import TRANSCRIBE_TIMEOUT_SECONDS, TimedSpan, note_recovery_degraded


class Rooms:
    generation = 1
    running = True

    async def authorize_source(self, room, actor, generation, **kwargs):
        if generation != self.generation:
            raise PermissionError("revoked")
        return {"running": self.running}

    async def release_source(self, room, actor, generation):
        assert generation == self.generation
        self.generation += 1
        self.running = False


class Provider:
    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.blocked = False
        self.source = None

    async def transcribe(self, pcm, rate):
        self.source = pcm
        self.started.set()
        if self.blocked:
            await self.release.wait()
        count = len(pcm) // 2
        return [TimedSpan(0, count // 2, "en", "hello"), TimedSpan(count // 2, count, "ko", "안녕")]

    async def translate(self, text, language):
        return f"{language}: {text}"

    async def synthesize(self, text, language):
        return b"\x01\0" * 480

    async def close(self):
        pass


class Publisher:
    def __init__(self, *args):
        self.published = []
        self.resets = 0

    async def publish(self, language, pcm, guard):
        await guard()
        self.published.append((language, pcm))
        return {"start_sample": 0, "end_sample": len(pcm) // 2}

    def reset(self):
        self.resets += 1

    async def close(self):
        pass


def failure_leaves(error):
    if isinstance(error, BaseExceptionGroup):
        return [leaf for child in error.exceptions for leaf in failure_leaves(child)]
    return [error]


@pytest.mark.asyncio
async def test_close_waits_for_all_sources_then_both_provider_clients(monkeypatch):
    runtime, first, _, _ = await open_runtime(monkeypatch)
    second = await runtime.open_input("second", {"id": "speaker"}, 1, 24000, first.close_socket)
    pending = asyncio.Event()
    release = asyncio.Event()
    completed = []
    publisher_error = RuntimeError("first publisher close")
    sdk_error = RuntimeError("audio SDK close")

    async def failed_publisher():
        completed.append("first")
        raise publisher_error

    async def pending_publisher():
        pending.set()
        await release.wait()
        completed.append("second")

    async def audio_client_close():
        assert completed == ["first", "second"]
        completed.append("audio SDK")
        raise sdk_error

    async def text_client_close():
        completed.append("text SDK")

    from types import SimpleNamespace
    provider = OpenAITimedInterpreter.__new__(OpenAITimedInterpreter)
    provider._client = SimpleNamespace(close=audio_client_close)
    provider._translator = SimpleNamespace(close=text_client_close)
    provider._close_task = None
    runtime.provider = provider
    first.publisher.close = failed_publisher
    second.publisher.close = pending_publisher
    closing = asyncio.create_task(runtime.close())
    await asyncio.wait_for(pending.wait(), 2)
    assert not closing.done() and completed == ["first"]
    release.set()
    with pytest.raises(BaseExceptionGroup) as result:
        await closing
    assert publisher_error in failure_leaves(result.value)
    assert sdk_error in failure_leaves(result.value)
    assert completed == ["first", "second", "audio SDK", "text SDK"]
    with pytest.raises(BaseExceptionGroup):
        await runtime.close()
    assert completed == ["first", "second", "audio SDK", "text SDK"]


@pytest.mark.asyncio
async def test_repeated_cancellation_waits_for_owned_source_cleanup(monkeypatch):
    runtime, source, _, _ = await open_runtime(monkeypatch)
    entered = asyncio.Event()
    release = asyncio.Event()
    cancellation_seen = asyncio.Event()
    calls = []

    async def publisher_close():
        calls.append("publisher")
        entered.set()
        await release.wait()

    source.publisher.close = publisher_close
    closing = asyncio.create_task(runtime.close_input(source, close_socket=True))
    await asyncio.wait_for(entered.wait(), 2)
    closing.cancel("first caller cancellation")
    # A callback is an event-loop boundary, not a real-time sleep.
    asyncio.get_running_loop().call_soon(cancellation_seen.set)
    await cancellation_seen.wait()
    closing.cancel("second caller cancellation")
    assert not closing.done()
    release.set()
    with pytest.raises(asyncio.CancelledError, match="first caller cancellation"):
        await closing
    assert source.close_task.done() and source.socket_close_task.done()
    assert not runtime._closing_sources
    await runtime.close_input(source, close_socket=True)
    assert calls == ["publisher"]
    await runtime.close()


@pytest.mark.asyncio
async def test_socket_and_task_failures_do_not_skip_publisher(monkeypatch):
    runtime, source, _, _ = await open_runtime(monkeypatch)
    source.task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await source.task
    task_error = RuntimeError("owned task failure")
    socket_error = RuntimeError("owned socket failure")
    completed = []

    async def failed_task():
        raise task_error

    source.task = asyncio.create_task(failed_task())
    with pytest.raises(RuntimeError):
        await source.task

    async def failed_socket():
        completed.append("socket")
        raise socket_error

    async def publisher_close():
        completed.append("publisher")

    source.close_socket = failed_socket
    source.publisher.close = publisher_close
    with pytest.raises(BaseExceptionGroup) as result:
        await runtime.close_input(source, close_socket=True)
    assert task_error in failure_leaves(result.value)
    assert socket_error in failure_leaves(result.value)
    assert completed == ["socket", "publisher"]
    assert not runtime.inputs and source.close_task.done()
    await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_type", [asyncio.CancelledError, RuntimeError])
async def test_finalization_preserves_original_failure_and_secondary_errors(failure_type):
    original = failure_type("body failure")
    cleanup_failure = ValueError("cleanup failed")
    attempted = []

    async def fail():
        attempted.append("failed")
        raise cleanup_failure

    async def finish():
        attempted.append("finished")

    with pytest.raises(failure_type) as result:
        await finalize_resources([("first", fail), ("second", finish)], original=original)
    assert result.value is original
    assert attempted == ["failed", "finished"]
    assert original.__cause__ is cleanup_failure
    assert any("ValueError" in note for note in original.__notes__)


async def open_runtime(monkeypatch):
    monkeypatch.setattr("app.rooms.runtime.LiveKitPublisher", Publisher)
    rooms, provider = Rooms(), Provider()
    runtime = AudioRuntime(rooms, provider, "ws://fake", "key", "secret")
    async def close_socket():
        pass
    source = await runtime.open_input("room", {"id": "speaker"}, 1, 24000, close_socket)
    return runtime, source, provider, rooms


@pytest.mark.asyncio
async def test_failed_media_reset_still_fences_input_and_clears_pcm(monkeypatch, caplog):
    from app.media.live import MediaUnavailableError

    runtime, source, _, rooms = await open_runtime(monkeypatch)
    source.buffer.extend(b"\x01\0" * 480)
    source.pre_roll.extend(b"\x01\0" * 480)
    closed = []

    def failing_reset():
        raise MediaUnavailableError("native queue is unavailable")

    async def close_publisher():
        closed.append(True)

    monkeypatch.setattr(source.publisher, "reset", failing_reset)
    monkeypatch.setattr(source.publisher, "close", close_publisher)
    try:
        with pytest.raises((RuntimeError, BaseExceptionGroup)):
            await runtime.close_input(source)
        assert not source.active
        assert not source.buffer and not source.pre_roll
        assert source.task.done()
        assert not runtime.status("room")["input_connected"]
        assert runtime.status("room")["error"] == "media_cleanup_failed"
        assert closed == [True]
        assert "queue reset failed" in caplog.text
        rooms.generation = 2
        replacement = await runtime.open_input("room", {"id": "speaker"}, 2, 24000, source.close_socket)
        with pytest.raises((RuntimeError, BaseExceptionGroup)):
            await runtime.close_input(source)
        assert runtime.inputs["room"] is replacement
        assert runtime.status("room")["media_state"] == "idle"
        assert runtime.status("room")["error"] is None
    finally:
        await runtime.close()


async def utterance(runtime, source):
    for index in range(55):
        value = b"\xe8\x03" if index < 30 else b"\0\0"
        await runtime.feed(source, {
            "type": "frame", "sample_rate": 24000, "generation": 1,
            "sample_count": 480, "sequence": index, "start_sample": index * 480,
            "pcm": base64.b64encode(value * 480).decode(),
        })


@pytest.mark.asyncio
async def test_original_and_translated_segments_reach_language_outputs_in_order(monkeypatch):
    runtime, source, provider, _ = await open_runtime(monkeypatch)
    english = runtime.hub.subscribe("room", "en")
    unrelated = runtime.hub.subscribe("other-room", "en")
    try:
        await utterance(runtime, source)
        await asyncio.wait_for(source.queue.join(), timeout=2)
        outputs = source.publisher.published
        midpoint = len(provider.source) // 4 * 2
        assert [pcm for lang, pcm in outputs if lang == "en"] == [provider.source[:midpoint], b"\x01\0" * 480]
        assert [pcm for lang, pcm in outputs if lang == "ko"] == [b"\x01\0" * 480, provider.source[midpoint:]]
        messages = []
        while not english.queue.empty():
            messages.append(english.queue.get_nowait())
        captions = [message for message in messages if message["type"] == "caption"]
        assert [caption["sequence"] for caption in captions] == [0, 1]
        assert [caption["text"] for caption in captions] == ["hello", "en: 안녕"]
        assert [caption["original_text"] for caption in captions] == ["hello", "안녕"]
        assert [caption["source_language"] for caption in captions] == ["en", "ko"]
        assert unrelated.queue.empty()
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_revocation_during_stt_discards_late_captions_and_audio(monkeypatch):
    runtime, source, provider, rooms = await open_runtime(monkeypatch)
    provider.blocked = True
    captions = runtime.hub.subscribe("room", "en")
    try:
        await utterance(runtime, source)
        await asyncio.wait_for(provider.started.wait(), timeout=2)
        rooms.generation = 2
        provider.release.set()
        await asyncio.wait_for(source.task, timeout=2)
        assert not source.publisher.published
        assert captions.queue.empty()
        assert source.publisher.resets > 0
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_microphone_cannot_upload_faster_than_real_time(monkeypatch):
    runtime, source, _, _ = await open_runtime(monkeypatch)
    try:
        source.expected_sample = 24000 * 10
        with pytest.raises(ValueError, match="real-time sample clock"):
            await runtime.feed(source, {"type": "frame", "sample_rate": 24000, "generation": 1, "sequence": 0, "start_sample": source.expected_sample, "sample_count": 480, "pcm": base64.b64encode(b"\0\0" * 480).decode()})
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_total_transcription_failure_stops_and_fences_source(monkeypatch):
    runtime, source, provider, rooms = await open_runtime(monkeypatch)
    async def fail(*args):
        raise RuntimeError("test transcription failure")
    provider.transcribe = fail
    messages = runtime.hub.subscribe("room", "en")
    try:
        await utterance(runtime, source)
        with pytest.raises(BaseExceptionGroup):
            await asyncio.wait_for(source.task, timeout=2)
        assert not rooms.running and rooms.generation == 2
        assert not source.active and not source.publisher.published
        assert messages.queue.get_nowait()["type"] == "error"
        assert runtime.status("room")["provider_state"] == "error"
    finally:
        with pytest.raises(BaseExceptionGroup):
            await runtime.close()


@pytest.mark.asyncio
async def test_media_only_failure_preserves_captions_and_source(monkeypatch):
    from app.media.live import MediaUnavailableError
    runtime, source, _, rooms = await open_runtime(monkeypatch)
    async def failed_media(language, pcm, guard):
        await guard()
        if language == "ko":
            raise MediaUnavailableError("test transport failure")
        return {"start_sample": 0, "end_sample": len(pcm) // 2}
    source.publisher.publish = failed_media
    messages = runtime.hub.subscribe("room", "ko")
    try:
        await utterance(runtime, source)
        await asyncio.wait_for(source.queue.join(), timeout=2)
        rows = []
        while not messages.queue.empty():
            rows.append(messages.queue.get_nowait())
        assert [row["sequence"] for row in rows if row["type"] == "caption"] == [0, 1]
        assert len([row for row in rows if row["type"] == "gap"]) == 2
        assert rooms.running and rooms.generation == 1
        assert runtime.status("room")["media_state"] == "degraded"
    finally:
        await runtime.close()


class EventQueue(asyncio.Queue):
    def __init__(self):
        super().__init__(maxsize=1)
        self.backpressured = asyncio.Event()

    async def put(self, item):
        if self.full():
            self.backpressured.set()
        await super().put(item)


async def scheduling_runtime(monkeypatch):
    runtime, source, provider, rooms = await open_runtime(monkeypatch)
    started = {language: asyncio.Event() for language in ("en", "ko")}
    release = {language: asyncio.Event() for language in ("en", "ko")}
    finished = {language: asyncio.Event() for language in ("en", "ko")}
    calls = []
    second_stt = asyncio.Event()

    async def transcribe(pcm, rate):
        calls.append(pcm)
        if len(calls) == 2:
            second_stt.set()
        return [TimedSpan(0, len(pcm) // 2, "en", str(len(calls)))]

    async def publish(language, pcm, guard):
        await guard()
        started[language].set()
        await release[language].wait()
        await guard()
        source.publisher.published.append((language, pcm))
        finished[language].set()
        return {"start_sample": 0, "end_sample": len(pcm) // 2}

    provider.transcribe = transcribe
    source.publisher.publish = publish
    source.playout_queues = {language: EventQueue() for language in ("en", "ko")}
    return runtime, source, rooms, started, release, finished, calls, second_stt


def enqueue_chunks(source, count=3):
    for index in range(count):
        source.queue.put_nowait(SpeechChunk(bytes([index + 1, 0]) * 4, index * 4, 0))


@pytest.mark.asyncio
async def test_preparation_overlaps_playout_with_bounded_fifo_and_join(monkeypatch):
    runtime, source, _, started, release, finished, calls, second_stt = await scheduling_runtime(monkeypatch)
    english = runtime.hub.subscribe("room", "en")
    korean = runtime.hub.subscribe("room", "ko")
    try:
        enqueue_chunks(source)
        await asyncio.wait_for(started["en"].wait(), 2)
        await asyncio.wait_for(started["ko"].wait(), 2)
        await asyncio.wait_for(second_stt.wait(), 2)
        await asyncio.wait_for(source.playout_queues["en"].backpressured.wait(), 2)
        assert len(calls) >= 2  # Next STT started before either real-time output finished.
        assert not finished["en"].is_set() and not finished["ko"].is_set()
        for subscription in (english, korean):
            early_captions = [row["sequence"] for row in subscription.queue._queue if row["type"] == "caption"]
            assert early_captions == [0, 1, 2]  # Both captions precede either blocked put/playout.
        assert all(queue.maxsize == 1 for queue in source.playout_queues.values())
        assert source.playout_queues["en"].qsize() == 1
        assert len(source.playout_tasks) == 2
        source.queue.put_nowait(SpeechChunk(b"\x04\0" * 4, 12, 0))
        assert source.queue.qsize() == 1  # Producer is backpressured, not spawning more work.
        assert len(calls) == 3
        joining = asyncio.create_task(source.queue.join())
        release["ko"].set()
        await asyncio.wait_for(finished["ko"].wait(), 2)
        assert not joining.done()  # The English branch still owns unfinished chunks.
        release["en"].set()
        await asyncio.wait_for(joining, 2)
        assert len(calls) == 4
        for subscription in (english, korean):
            rows = []
            while not subscription.queue.empty():
                rows.append(subscription.queue.get_nowait())
            assert [row["sequence"] for row in rows if row["type"] == "caption"] == [0, 1, 2, 3]
            assert [row["sequence"] for row in rows if row["type"] == "timeline"] == [0, 1, 2, 3]
        assert [pcm for language, pcm in source.publisher.published if language == "en"] == calls
        assert not source.outstanding_chunks
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_close_drains_blocked_playout_and_all_chunk_acknowledgements(monkeypatch):
    runtime, source, _, started, _, _, _, _ = await scheduling_runtime(monkeypatch)
    enqueue_chunks(source)
    await asyncio.wait_for(started["en"].wait(), 2)
    await asyncio.wait_for(source.playout_queues["en"].backpressured.wait(), 2)
    await runtime.close_input(source)
    await asyncio.wait_for(source.queue.join(), 2)
    await asyncio.gather(*(queue.join() for queue in source.playout_queues.values()))
    assert source.preparation_task.done()
    assert all(task.done() for task in source.playout_tasks.values())
    assert all(queue.empty() for queue in source.playout_queues.values())
    assert not source.outstanding_chunks and not source.publisher.published
    await runtime.close()


@pytest.mark.asyncio
async def test_revoked_playout_cancels_pending_outputs_without_touching_replacement(monkeypatch):
    runtime, source, rooms, started, release, _, _, _ = await scheduling_runtime(monkeypatch)
    rows = runtime.hub.subscribe("room", "en")
    try:
        enqueue_chunks(source)
        await asyncio.wait_for(started["en"].wait(), 2)
        rooms.generation = 2
        del runtime.inputs["room"]
        replacement = await runtime.open_input("room", {"id": "speaker"}, 2, 24000, source.close_socket)
        release["en"].set()
        release["ko"].set()
        await asyncio.wait_for(source.task, 2)
        await asyncio.wait_for(source.queue.join(), 2)
        assert runtime.inputs["room"] is replacement
        assert runtime.status("room")["media_state"] == "idle"
        assert runtime.status("room")["error"] is None
        assert not source.publisher.published
        assert replacement.publisher.resets == 0
        messages = []
        while not rows.queue.empty():
            messages.append(rows.queue.get_nowait())
        assert not any(row["type"] in ("timeline", "gap", "error") for row in messages)
        await runtime.close_input(source)
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_provider_fatal_cancels_blocked_media_and_drains_input(monkeypatch):
    runtime, source, rooms, started, _, _, _, _ = await scheduling_runtime(monkeypatch)
    calls = 0

    async def transcribe(pcm, rate):
        nonlocal calls
        calls += 1
        if calls == 2:
            await started["en"].wait()
            raise RuntimeError("fatal transcription")
        return [TimedSpan(0, len(pcm) // 2, "en", "first")]

    runtime.provider.transcribe = transcribe
    try:
        enqueue_chunks(source)
        with pytest.raises(BaseExceptionGroup):
            await asyncio.wait_for(source.task, 2)
        await asyncio.wait_for(source.queue.join(), 2)
        assert rooms.generation == 2 and not rooms.running
        assert not source.active and not source.publisher.published
        assert all(task.done() for task in source.playout_tasks.values())
        assert not source.outstanding_chunks
        assert runtime.status("room")["provider_state"] == "error"
    finally:
        with pytest.raises(BaseExceptionGroup):
            await runtime.close()


@pytest.mark.asyncio
async def test_tts_gap_acknowledges_branch_without_losing_confirmed_caption(monkeypatch):
    runtime, source, provider, rooms = await open_runtime(monkeypatch)
    korean = runtime.hub.subscribe("room", "ko")

    async def transcribe(pcm, rate):
        return [TimedSpan(0, len(pcm) // 2, "en", "confirmed source")]

    async def fail_tts(text, language):
        raise RuntimeError("synthesis unavailable")

    provider.transcribe = transcribe
    provider.synthesize = fail_tts
    try:
        enqueue_chunks(source, 1)
        await asyncio.wait_for(source.queue.join(), 2)
        rows = []
        while not korean.queue.empty():
            rows.append(korean.queue.get_nowait())
        assert [row["type"] for row in rows] == ["caption", "gap"]
        assert rows[0]["text"] == "ko: confirmed source"
        assert rows[1]["reason"] == "speech_synthesis_unavailable"
        assert [language for language, _ in source.publisher.published] == ["en"]
        assert rooms.running and rooms.generation == 1
        assert not source.outstanding_chunks
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_sustained_media_outage_gaps_full_pending_slot_and_recovers(monkeypatch):
    from app.media.live import MediaUnavailableError

    runtime, source, provider, rooms = await open_runtime(monkeypatch)
    korean = runtime.hub.subscribe("room", "ko")
    retry_started = asyncio.Event()
    retry_cancelled = asyncio.Event()
    never_release = asyncio.Event()
    recovered = asyncio.Event()
    attempts = 0

    async def transcribe(pcm, rate):
        return [TimedSpan(0, len(pcm) // 2, "en", "confirmed")]

    async def publish(language, pcm, guard):
        nonlocal attempts
        await guard()
        if language == "ko":
            attempts += 1
            if attempts == 2:
                retry_started.set()
                try:
                    await never_release.wait()
                except asyncio.CancelledError:
                    retry_cancelled.set()
                    raise
            if not recovered.is_set():
                raise MediaUnavailableError("outage")
        return {"start_sample": 0, "end_sample": len(pcm) // 2}

    provider.transcribe = transcribe
    source.publisher.publish = publish
    try:
        enqueue_chunks(source, 1)
        await asyncio.wait_for(source.queue.join(), 2)  # Establish known media-only failure.
        enqueue_chunks(source, 1)
        await asyncio.wait_for(retry_started.wait(), 2)
        enqueue_chunks(source, 3)  # More work than the failed language's pending capacity.
        await asyncio.wait_for(retry_cancelled.wait(), 2)
        await asyncio.wait_for(source.queue.join(), 2)
        assert rooms.running and rooms.generation == 1 and source.active
        assert runtime.status("room")["provider_state"] == "ready"
        assert source.playout_queues["ko"].maxsize == 1
        recovered.set()
        enqueue_chunks(source, 1)
        await asyncio.wait_for(source.queue.join(), 2)
        rows = []
        while not korean.queue.empty():
            rows.append(korean.queue.get_nowait())
        assert [row["sequence"] for row in rows if row["type"] == "caption"] == list(range(6))
        assert [row["sequence"] for row in rows if row["type"] == "gap"] == list(range(5))
        assert [row["sequence"] for row in rows if row["type"] == "timeline"] == [5]
        assert not source.playout_publish_tasks and not source.outstanding_chunks
        assert runtime.status("room")["media_state"] == "ready"
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_media_readiness_waits_for_both_language_branches(monkeypatch):
    runtime, source, _, started, release, _, _, _ = await scheduling_runtime(monkeypatch)
    try:
        enqueue_chunks(source, 1)
        await asyncio.wait_for(started["en"].wait(), 2)
        await asyncio.wait_for(started["ko"].wait(), 2)
        joining = asyncio.create_task(source.queue.join())
        release["ko"].set()
        await asyncio.wait_for(source.playout_queues["ko"].join(), 2)
        assert source.active_playout_languages == {"en"}
        assert runtime.status("room")["media_state"] == "publishing"
        assert not joining.done()
        release["en"].set()
        await asyncio.wait_for(joining, 2)
        assert not source.active_playout_languages
        assert runtime.status("room")["media_state"] == "ready"
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_provider_processing_covers_translation_and_synthesis(monkeypatch):
    runtime, source, provider, _ = await open_runtime(monkeypatch)
    translating = asyncio.Event()
    translated = asyncio.Event()
    synthesizing = asyncio.Event()
    synthesized = asyncio.Event()

    async def transcribe(pcm, rate):
        return [TimedSpan(0, len(pcm) // 2, "en", "confirmed")]

    async def translate(text, language):
        translating.set()
        await translated.wait()
        return "번역"

    async def synthesize(text, language):
        synthesizing.set()
        await synthesized.wait()
        return b"\x01\0" * 4

    provider.transcribe = transcribe
    provider.translate = translate
    provider.synthesize = synthesize
    try:
        enqueue_chunks(source, 1)
        await asyncio.wait_for(translating.wait(), 2)
        assert runtime.status("room")["provider_state"] == "processing"
        translated.set()
        await asyncio.wait_for(synthesizing.wait(), 2)
        assert runtime.status("room")["provider_state"] == "processing"
        synthesized.set()
        await asyncio.wait_for(source.queue.join(), 2)
        assert runtime.status("room")["provider_state"] == "ready"

        async def empty_transcription(pcm, rate):
            return []

        provider.transcribe = empty_transcription
        enqueue_chunks(source, 1)
        await asyncio.wait_for(source.queue.join(), 2)
        assert runtime.status("room")["provider_state"] == "ready"
        assert source.sequence == 1
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_degraded_recoveries_are_counted_per_room_without_leaking(monkeypatch):
    runtime, source, provider, _ = await open_runtime(monkeypatch)

    async def transcribe(pcm, rate):
        note_recovery_degraded()
        note_recovery_degraded()
        return [TimedSpan(0, len(pcm) // 2, "en", "confirmed")]

    provider.transcribe = transcribe
    try:
        assert runtime.status("room")["recovery_degraded"] == 0
        enqueue_chunks(source, 1)
        await asyncio.wait_for(source.queue.join(), 2)
        assert runtime.status("room")["recovery_degraded"] == 2
        assert runtime.status("room")["provider_state"] == "ready"
        assert runtime.status("other-room")["recovery_degraded"] == 0
        note_recovery_degraded()  # Outside a room task: no counter is bound.
        assert source.recovery_degraded == [2]
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_runtime_bounds_transcription_by_the_shared_budget(monkeypatch):
    runtime, source, provider, _ = await open_runtime(monkeypatch)
    timeouts = []
    wait_for = asyncio.wait_for

    async def recording_wait_for(awaitable, timeout):
        if getattr(awaitable, "__qualname__", "").endswith("transcribe"):
            timeouts.append(timeout)
        return await wait_for(awaitable, timeout)

    async def transcribe(pcm, rate):
        return []

    provider.transcribe = transcribe
    monkeypatch.setattr("app.rooms.runtime.asyncio.wait_for", recording_wait_for)
    try:
        enqueue_chunks(source, 1)
        await wait_for(source.queue.join(), 2)
        assert timeouts == [TRANSCRIBE_TIMEOUT_SECONDS]
    finally:
        await runtime.close()
