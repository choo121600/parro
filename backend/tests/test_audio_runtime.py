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

    async def translate(self, text, language, context=()):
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
    source.opened_at -= 5  # Tests feed faster than real time; the clock bound has its own test.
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
    # 0.6 s of speech is a short fragment: only a long (1.5 s) pause ends it.
    for index in range(30 + 80):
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
    def __init__(self, maxsize=1):
        super().__init__(maxsize=maxsize)
        self.saturated = asyncio.Event()

    def put_nowait(self, item):
        super().put_nowait(item)
        if self.full():
            self.saturated.set()


async def scheduling_runtime(monkeypatch, playout_slots=1):
    runtime, source, provider, rooms = await open_runtime(monkeypatch)
    started = {language: asyncio.Event() for language in ("en", "ko")}
    release = {language: asyncio.Event() for language in ("en", "ko")}
    finished = {language: asyncio.Event() for language in ("en", "ko")}
    calls = []

    async def transcribe(pcm, rate):
        calls.append(pcm)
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
    source.playout_queues = {language: EventQueue(playout_slots) for language in ("en", "ko")}
    return runtime, source, rooms, started, release, finished, calls


def enqueue_chunks(source, count=3):
    for index in range(count):
        source.queue.put_nowait(SpeechChunk(bytes([index + 1, 0]) * 4, index * 4, 0))


def drain(subscription):
    rows = []
    while not subscription.queue.empty():
        rows.append(subscription.queue.get_nowait())
    return rows


def test_default_playout_backlog_is_bounded():
    from app.rooms.runtime import PLAYOUT_BACKLOG_SEGMENTS, MicrophoneInput

    queues = MicrophoneInput.__dataclass_fields__["playout_queues"].default_factory()
    assert {language: queue.maxsize for language, queue in queues.items()} == {
        "en": PLAYOUT_BACKLOG_SEGMENTS, "ko": PLAYOUT_BACKLOG_SEGMENTS,
    }


@pytest.mark.asyncio
async def test_captions_never_wait_for_busy_audio_playout(monkeypatch):
    runtime, source, _, started, release, finished, calls = await scheduling_runtime(monkeypatch)
    english = runtime.hub.subscribe("room", "en")
    korean = runtime.hub.subscribe("room", "ko")
    try:
        enqueue_chunks(source, 3)
        await asyncio.wait_for(started["en"].wait(), 2)
        await asyncio.wait_for(started["ko"].wait(), 2)
        for _ in range(100):
            if source.queue.empty():
                break
            await asyncio.sleep(0.01)
        for index in (3, 4):  # The bounded input queue keeps draining while audio is blocked.
            source.queue.put_nowait(SpeechChunk(bytes([index + 1, 0]) * 4, index * 4, 0))
        # Playout of the first segment is blocked, yet every chunk is transcribed
        # and captioned: audio cannot backpressure the caption pipeline.
        await asyncio.wait_for(source.playout_queues["en"].saturated.wait(), 2)
        for _ in range(100):
            if len(calls) == 5 and source.queue.empty():
                break
            await asyncio.sleep(0.01)
        assert len(calls) == 5 and source.queue.empty()
        assert not finished["en"].is_set() and not finished["ko"].is_set()
        for subscription in (english, korean):
            rows = drain(subscription)
            assert [row["sequence"] for row in rows if row["type"] == "caption"] == [0, 1, 2, 3, 4]
            gaps = [row for row in rows if row["type"] == "gap"]
            # Slot 0 is playing, slot 1 is queued; later audio is skipped quietly.
            assert [row["sequence"] for row in gaps] == [2, 3, 4]
            assert {row["reason"] for row in gaps} == {"audio_behind"}
        joining = asyncio.create_task(source.queue.join())
        release["ko"].set()
        await asyncio.wait_for(finished["ko"].wait(), 2)
        assert not joining.done()  # The English branch still owns unfinished chunks.
        release["en"].set()
        await asyncio.wait_for(joining, 2)
        assert [pcm for language, pcm in source.publisher.published if language == "en"] == calls[:2]
        assert not source.outstanding_chunks
        assert runtime.status("room")["media_state"] == "ready"
        assert source.active
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_close_drains_blocked_playout_and_all_chunk_acknowledgements(monkeypatch):
    runtime, source, _, started, _, _, _ = await scheduling_runtime(monkeypatch)
    enqueue_chunks(source)
    await asyncio.wait_for(started["en"].wait(), 2)
    await asyncio.wait_for(source.playout_queues["en"].saturated.wait(), 2)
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
    runtime, source, rooms, started, release, _, _ = await scheduling_runtime(monkeypatch)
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
    runtime, source, rooms, started, _, _, _ = await scheduling_runtime(monkeypatch)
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
    source.playout_queues = {language: asyncio.Queue(maxsize=1) for language in ("en", "ko")}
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
        gaps = [row for row in rows if row["type"] == "gap"]
        assert sorted(row["sequence"] for row in gaps) == list(range(5))
        assert {row["reason"] for row in gaps} == {"media_unavailable"}
        assert [row["sequence"] for row in rows if row["type"] == "timeline"] == [5]
        assert not source.playout_publish_tasks and not source.outstanding_chunks
        assert runtime.status("room")["media_state"] == "ready"
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_media_readiness_waits_for_both_language_branches(monkeypatch):
    runtime, source, _, started, release, _, _ = await scheduling_runtime(monkeypatch)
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
async def test_provider_processing_covers_translation_and_synthesis_is_audio_only(monkeypatch):
    runtime, source, provider, _ = await open_runtime(monkeypatch)
    translating = asyncio.Event()
    translated = asyncio.Event()
    synthesizing = asyncio.Event()
    synthesized = asyncio.Event()

    async def transcribe(pcm, rate):
        return [TimedSpan(0, len(pcm) // 2, "en", "confirmed")]

    async def translate(text, language, context=()):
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
        # Speech synthesis belongs to the optional audio branch: the caption
        # pipeline is already done and ready for the next chunk.
        for _ in range(50):
            if runtime.status("room")["provider_state"] == "ready":
                break
            await asyncio.sleep(0)
        assert runtime.status("room")["provider_state"] == "ready"
        assert runtime.status("room")["media_state"] == "publishing"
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


@pytest.mark.asyncio
async def test_captions_do_not_wait_for_speech_synthesis(monkeypatch):
    runtime, source, provider, _ = await open_runtime(monkeypatch)
    korean = runtime.hub.subscribe("room", "ko")
    synthesizing = asyncio.Event()
    release = asyncio.Event()

    async def synthesize(text, language):
        synthesizing.set()
        await release.wait()
        return b"\x01\0" * 4

    provider.synthesize = synthesize
    try:
        enqueue_chunks(source, 1)
        await asyncio.wait_for(synthesizing.wait(), 2)
        rows = []
        while not korean.queue.empty():
            rows.append(korean.queue.get_nowait())
        assert [row["text"] for row in rows if row["type"] == "caption"] == ["ko: hello", "안녕"]
        release.set()
        await asyncio.wait_for(source.queue.join(), 2)
        assert len([1 for language, _ in source.publisher.published if language == "ko"]) == 2
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_consecutive_utterances_are_transcribed_concurrently_but_captioned_in_order(monkeypatch):
    from app.rooms.runtime import TRANSCRIBE_CONCURRENCY

    runtime, source, provider, _ = await open_runtime(monkeypatch)
    english = runtime.hub.subscribe("room", "en")
    gates = [asyncio.Event() for _ in range(4)]
    started = []

    async def transcribe(pcm, rate):
        index = pcm[0] - 1
        started.append(index)
        await gates[index].wait()
        return [TimedSpan(0, len(pcm) // 2, "en", f"utterance {index}")]

    provider.transcribe = transcribe
    try:
        enqueue_chunks(source, 3)
        for _ in range(100):
            if len(started) == TRANSCRIBE_CONCURRENCY:
                break
            await asyncio.sleep(0)
        assert started == [0, 1, 2]
        source.queue.put_nowait(SpeechChunk(b"\x04\0" * 4, 12, 0))
        await asyncio.sleep(0.01)
        assert started == [0, 1, 2]  # Bounded: the fourth waits for a free slot.
        gates[2].set()
        gates[1].set()
        await asyncio.sleep(0.01)
        assert not [row for row in english.queue._queue if row["type"] == "caption"]  # Head still pending.
        gates[0].set()
        gates[3].set()
        await asyncio.wait_for(source.queue.join(), 2)
        rows = [english.queue.get_nowait() for _ in range(english.queue.qsize())]
        assert [row["text"] for row in rows if row["type"] == "caption"] == [f"utterance {i}" for i in range(4)]
        assert [row["sequence"] for row in rows if row["type"] == "caption"] == [0, 1, 2, 3]
        assert not source.outstanding_chunks
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_failed_utterance_transcription_is_skipped_until_failures_repeat(monkeypatch):
    from app.translation.timed import TimedAudioError

    runtime, source, provider, rooms = await open_runtime(monkeypatch)
    korean = runtime.hub.subscribe("room", "ko")
    outcomes = ["fail", "ok", "fail", "fail", "fail"]

    async def transcribe(pcm, rate):
        if outcomes.pop(0) == "fail":
            raise TimedAudioError("transcription_failed")
        return [TimedSpan(0, len(pcm) // 2, "en", "kept")]

    provider.transcribe = transcribe
    try:
        enqueue_chunks(source, 2)
        await asyncio.wait_for(source.queue.join(), 2)
        rows = [korean.queue.get_nowait() for _ in range(korean.queue.qsize())]
        assert [(row["type"], row.get("reason")) for row in rows if row["type"] in ("gap", "caption")] == [
            ("gap", "transcription_unavailable"), ("caption", None),
        ]
        assert rooms.running and source.active
        enqueue_chunks(source, 3)
        with pytest.raises(BaseExceptionGroup):
            await asyncio.wait_for(source.task, 2)
        assert not rooms.running
        assert runtime.status("room")["error"] == "interpretation_failed"
    finally:
        with pytest.raises(BaseExceptionGroup):
            await runtime.close()


@pytest.mark.asyncio
async def test_utterance_content_errors_never_stop_interpretation(monkeypatch):
    from app.translation.timed import TimedAudioError

    runtime, source, provider, rooms = await open_runtime(monkeypatch)
    korean = runtime.hub.subscribe("room", "ko")
    outcomes = ["invalid_timestamps", "invalid_words", "empty_language_group", "invalid_timestamps", "ok"]

    async def transcribe(pcm, rate):
        outcome = outcomes.pop(0)
        if outcome != "ok":
            raise TimedAudioError(outcome)
        return [TimedSpan(0, len(pcm) // 2, "en", "kept")]

    provider.transcribe = transcribe
    try:
        enqueue_chunks(source, 3)
        await asyncio.wait_for(source.queue.join(), 2)
        enqueue_chunks(source, 2)
        await asyncio.wait_for(source.queue.join(), 2)
        rows = [korean.queue.get_nowait() for _ in range(korean.queue.qsize())]
        kinds = [row["type"] for row in rows if row["type"] in ("gap", "caption")]
        assert kinds == ["gap", "gap", "gap", "gap", "caption"]
        assert rooms.running and source.active
        assert runtime.status("room")["error"] is None
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_failed_utterance_translation_is_skipped_not_fatal(monkeypatch):
    runtime, source, provider, rooms = await open_runtime(monkeypatch)
    korean = runtime.hub.subscribe("room", "ko")
    outcomes = ["fail", "ok"]

    async def transcribe(pcm, rate):
        return [TimedSpan(0, len(pcm) // 2, "en", "hello")]

    async def translate(text, language, context=()):
        if outcomes.pop(0) == "fail":
            raise RuntimeError("translation down")
        return f"{language}: {text}"

    provider.transcribe = transcribe
    provider.translate = translate
    try:
        enqueue_chunks(source, 2)
        await asyncio.wait_for(source.queue.join(), 2)
        rows = [korean.queue.get_nowait() for _ in range(korean.queue.qsize())]
        assert [(row["type"], row.get("reason")) for row in rows if row["type"] in ("gap", "caption")] == [
            ("gap", "transcription_unavailable"), ("caption", None),
        ]
        assert rooms.running and source.active
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_captions_are_translated_with_the_preceding_utterances_as_context(monkeypatch):
    runtime, source, provider, _ = await open_runtime(monkeypatch)
    contexts = []

    async def transcribe(pcm, rate):
        index = pcm[0] - 1
        half = len(pcm) // 4
        return [TimedSpan(0, half, "en", f"u{index}a"), TimedSpan(half, half * 2, "en", f"u{index}b")]

    async def translate(text, language, context=()):
        if language == "ko":
            contexts.append((text, tuple(context)))
        return f"{language}: {text}"

    provider.transcribe = transcribe
    provider.translate = translate
    try:
        enqueue_chunks(source, 3)
        await asyncio.wait_for(source.queue.join(), 2)
        assert sorted(contexts) == sorted([
            ("u0a", ()), ("u0b", ("u0a",)),
            ("u1a", ("u0a", "u0b")), ("u1b", ("u0a", "u0b", "u1a")),
            ("u2a", ("u0b", "u1a", "u1b")), ("u2b", ("u1a", "u1b", "u2a")),
        ])
    finally:
        await runtime.close()


def test_utterance_segmentation_waits_for_enough_speech_or_a_long_pause():
    from app.rooms.runtime import (
        LONG_SILENCE_SAMPLES, MAX_CHUNK_SAMPLES, MIN_UTTERANCE_SPEECH_SAMPLES, SILENCE_SAMPLES, utterance_ends,
    )

    enough = MIN_UTTERANCE_SPEECH_SAMPLES
    assert not utterance_ends(int(24000 * 0.45), enough, enough * 2)  # A breath no longer cuts a sentence.
    assert utterance_ends(SILENCE_SAMPLES, enough, enough * 2)
    assert not utterance_ends(SILENCE_SAMPLES, enough - 1, enough * 2)  # A short fragment keeps growing...
    assert utterance_ends(LONG_SILENCE_SAMPLES, 1, enough)  # ...until a long pause.
    assert utterance_ends(0, enough, MAX_CHUNK_SAMPLES)  # The chunk bound always cuts.


def test_draft_text_decides_how_long_a_pause_ends_an_utterance():
    from app.rooms.runtime import (
        DRAFT_WAIT_SILENCE_SAMPLES, LONG_SILENCE_SAMPLES, MIN_UTTERANCE_SPEECH_SAMPLES,
        SENTENCE_END_SILENCE_SAMPLES, SILENCE_SAMPLES, utterance_ends,
    )

    enough, buffered = MIN_UTTERANCE_SPEECH_SAMPLES, MIN_UTTERANCE_SPEECH_SAMPLES * 2
    finished, unfinished, stale = (lambda: True), (lambda: False), (lambda: None)
    # A finished sentence ends after a short pause...
    assert not utterance_ends(SENTENCE_END_SILENCE_SAMPLES - 1, enough, buffered, finished)
    assert utterance_ends(SENTENCE_END_SILENCE_SAMPLES, enough, buffered, finished)
    assert not utterance_ends(SENTENCE_END_SILENCE_SAMPLES, enough - 1, buffered, finished)
    # ...a breath mid-sentence waits for the long pause...
    assert not utterance_ends(LONG_SILENCE_SAMPLES - 1, enough, buffered, unfinished)
    assert utterance_ends(LONG_SILENCE_SAMPLES, enough, buffered, unfinished)
    # ...and a draft that has not caught up is waited for, within a bound.
    assert not utterance_ends(SILENCE_SAMPLES, enough, buffered, stale)
    assert utterance_ends(DRAFT_WAIT_SILENCE_SAMPLES, enough, buffered, stale)


async def feed_pattern(runtime, source, pattern):
    """Feed (voiced, seconds) runs as 20 ms frames."""
    index = source.expected_sequence
    for voiced, seconds in pattern:
        for _ in range(round(seconds * 50)):
            await runtime.feed(source, {
                "type": "frame", "sample_rate": 24000, "generation": 1,
                "sample_count": 480, "sequence": index, "start_sample": index * 480,
                "pcm": base64.b64encode((b"\xe8\x03" if voiced else b"\0\0") * 480).decode(),
            })
            index += 1


@pytest.mark.asyncio
async def test_short_fragments_separated_by_breaths_form_one_utterance(monkeypatch):
    runtime, source, provider, _ = await open_runtime(monkeypatch)
    source.opened_at -= 30
    lengths = []

    async def transcribe(pcm, rate):
        lengths.append(len(pcm) // 2 / 24000)
        return [TimedSpan(0, len(pcm) // 2, "en", "sentence")]

    provider.transcribe = transcribe
    try:
        # Three 0.6 s fragments with 0.8 s breaths form one utterance; it ends at the
        # first 0.75 s pause once it holds 1.5 s of speech.
        await feed_pattern(runtime, source, [(True, 0.6), (False, 0.8)] * 3 + [(False, 1.0)])
        await asyncio.wait_for(source.queue.join(), 2)
        assert len(lengths) == 1 and lengths[0] == pytest.approx(0.6 * 3 + 0.8 * 2 + 0.75, abs=0.1)
        # 2 s of speech then a 0.8 s pause ends right away.
        await feed_pattern(runtime, source, [(True, 2.0), (False, 0.8)])
        await asyncio.wait_for(source.queue.join(), 2)
        assert len(lengths) == 2 and lengths[1] == pytest.approx(2.0 + 0.75, abs=0.3)
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_a_sentence_reaching_the_chunk_bound_splits_at_its_latest_breath(monkeypatch):
    runtime, source, provider, _ = await open_runtime(monkeypatch)
    source.opened_at -= 30
    lengths = []

    async def transcribe(pcm, rate):
        lengths.append(len(pcm) // 2 / 24000)
        return [TimedSpan(0, len(pcm) // 2, "en", "sentence")]

    provider.transcribe = transcribe
    try:
        # Continuous speech with a 0.3 s breath at 7 s and a 0.1 s gap (too short to
        # be a breath) at 10 s: the 12 s bound cuts mid-breath, not mid-word.
        await feed_pattern(runtime, source, [(True, 7.0), (False, 0.3), (True, 3.0), (False, 0.1), (True, 3.0)])
        await asyncio.wait_for(source.queue.join(), 2)
        assert len(lengths) == 1 and lengths[0] == pytest.approx(7.15, abs=0.03)
        # The rest of the sentence ends at the next long pause.
        await feed_pattern(runtime, source, [(False, 2.0)])
        await asyncio.wait_for(source.queue.join(), 2)
        assert len(lengths) == 2 and lengths[1] == pytest.approx(0.15 + 3.0 + 0.1 + 3.0 + 1.5, abs=0.03)
        # A breath only in the first half is too early: the bound cuts exactly at 12 s.
        await feed_pattern(runtime, source, [(True, 2.0), (False, 0.3), (True, 10.0)])
        await asyncio.wait_for(source.queue.join(), 2)
        assert len(lengths) == 3 and lengths[2] == pytest.approx(12.0, abs=0.03)
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_event_glossary_reaches_recognition_and_translation_and_updates_live(monkeypatch):
    runtime, source, provider, _ = await open_runtime(monkeypatch)
    glossary = [{"term": "Airflow", "translation": ""}]
    runtime.glossary = lambda room: asyncio.sleep(0, list(glossary))
    calls = []

    async def transcribe(pcm, rate, vocabulary=()):
        calls.append(("stt", tuple(vocabulary)))
        return [TimedSpan(0, len(pcm) // 2, "en", "airflow dags")]

    async def translate(text, language, context=(), glossary=""):
        calls.append((language, glossary))
        return f"{language}: {text}"

    provider.transcribe = transcribe
    provider.translate = translate
    try:
        enqueue_chunks(source, 1)
        await asyncio.wait_for(source.queue.join(), 2)
        assert calls == [("stt", ("Airflow",)), ("ko", 'Keep these names and terms exactly as written, untranslated: "Airflow".')]
        glossary.append({"term": "DAG", "translation": "대그"})
        calls.clear()
        enqueue_chunks(source, 1)
        await asyncio.wait_for(source.queue.join(), 2)
        assert calls == [
            ("stt", ("Airflow", "DAG", "대그")),
            ("ko", 'Always render these terms with the given translation (in either direction): "DAG" -> "대그". '
                   'Keep these names and terms exactly as written, untranslated: "Airflow".'),
        ]
        glossary.clear()
        calls.clear()
        enqueue_chunks(source, 1)
        await asyncio.wait_for(source.queue.join(), 2)
        assert calls == [("stt", ()), ("ko", "")]  # An emptied glossary is no longer sent.
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_failed_glossary_lookup_keeps_the_previous_glossary(monkeypatch):
    runtime, source, provider, _ = await open_runtime(monkeypatch)
    source.glossary = ({"term": "Airflow", "translation": ""},)

    async def broken(room):
        raise RuntimeError("database busy")

    runtime.glossary = broken
    seen = []

    async def transcribe(pcm, rate, vocabulary=()):
        seen.append(tuple(vocabulary))
        return [TimedSpan(0, len(pcm) // 2, "en", "hello")]

    provider.transcribe = transcribe
    try:
        enqueue_chunks(source, 1)
        await asyncio.wait_for(source.queue.join(), 2)
        assert seen == [("Airflow",)]
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_listening_turned_off_skips_speech_but_keeps_captions_and_follows_changes(monkeypatch):
    runtime, source, provider, _ = await open_runtime(monkeypatch)
    korean = runtime.hub.subscribe("room", "ko")
    settings = {"audio_enabled": False, "questions_enabled": True}

    async def room_settings(room):
        return dict(settings)

    runtime.settings = room_settings
    synthesized = []

    async def synthesize(text, language):
        synthesized.append(language)
        return b"\x01\0" * 4

    provider.synthesize = synthesize
    try:
        enqueue_chunks(source, 1)
        await asyncio.wait_for(source.queue.join(), 2)
        rows = []
        while not korean.queue.empty():
            rows.append(korean.queue.get_nowait())
        assert [row["text"] for row in rows if row["type"] == "caption"] == ["ko: hello", "안녕"]
        assert synthesized == [] and source.publisher.published == []
        assert not any(row["type"] == "gap" for row in rows)  # Off is a setting, not a failure.

        settings["audio_enabled"] = True  # Applies from the next utterance.
        enqueue_chunks(source, 1)
        await asyncio.wait_for(source.queue.join(), 2)
        assert synthesized and source.publisher.published
    finally:
        await runtime.close()


async def feed_levels(runtime, source, pattern):
    """Feed (amplitude, seconds) runs of a constant level as 20 ms frames."""
    index = source.expected_sequence
    for amplitude, seconds in pattern:
        for _ in range(round(seconds * 50)):
            await runtime.feed(source, {
                "type": "frame", "sample_rate": 24000, "generation": 1,
                "sample_count": 480, "sequence": index, "start_sample": index * 480,
                "pcm": base64.b64encode(int(amplitude).to_bytes(2, "little", signed=True) * 480).decode(),
            })
            index += 1


@pytest.mark.asyncio
async def test_clicks_and_steady_room_noise_never_reach_transcription(monkeypatch):
    runtime, source, provider, _ = await open_runtime(monkeypatch)
    source.opened_at -= 300
    lengths = []

    async def transcribe(pcm, rate):
        lengths.append(len(pcm) // 2 / 24000)
        return [TimedSpan(0, len(pcm) // 2, "en", "sentence")]

    provider.transcribe = transcribe
    try:
        # A 0.1 s click or mic bump in silence is not sent: Whisper invents credits for it.
        await feed_levels(runtime, source, [(1000, 0.1), (0, 2.0)])
        await asyncio.sleep(0.05)
        assert lengths == []
        # A short reply ("네", 0.25 s) is sent.
        await feed_levels(runtime, source, [(1000, 0.25), (0, 2.0)])
        await asyncio.wait_for(source.queue.join(), 2)
        assert len(lengths) == 1
        lengths.clear()
        # Steady fan noise above the absolute threshold becomes the noise floor
        # within tens of seconds; after that it is no longer sent ...
        await feed_levels(runtime, source, [(300, 60.0)])
        await asyncio.wait_for(source.queue.join(), 2)
        lengths.clear()
        await feed_levels(runtime, source, [(300, 30.0)])
        await asyncio.sleep(0.05)
        assert lengths == []
        # ... while speech standing well above it is still transcribed.
        await feed_levels(runtime, source, [(1500, 2.0), (300, 1.0)])
        await asyncio.wait_for(source.queue.join(), 2)
        assert len(lengths) == 1 and lengths[0] == pytest.approx(2.0 + 0.75 + 0.25, abs=0.3)
    finally:
        await runtime.close()


def test_noise_floor_drops_in_pauses_and_rises_slowly():
    from app.rooms.runtime import track_noise_floor

    floor = 0.0
    for _ in range(50):  # 1 s of speech-level audio
        floor = track_noise_floor(floor, 1500.0, 480)
    assert floor < 1500.0 / 2.5 * 0.2
    for _ in range(5):  # a 0.1 s pause between words
        floor = track_noise_floor(floor, 20.0, 480)
    assert floor < 40.0

