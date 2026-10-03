"""Unit tests for the LiveKit media adapter; all transport objects are fakes."""

from __future__ import annotations

import asyncio
import datetime

import pytest
from livekit import api

from app.media import live


class _FakeAudioSource:
    instances: list[_FakeAudioSource] = []
    block_playout = False
    block_capture = False
    fail_capture = False

    def __init__(self, sample_rate: int, num_channels: int, queue_size_ms: int) -> None:
        self.sample_rate = sample_rate
        self.num_channels = num_channels
        self.queue_size_ms = queue_size_ms
        self.captured: list[object] = []
        self.pending: list[object] = []
        self.delivered: list[object] = []
        self.clear_count = 0
        self.closed = False
        self.playout_started = asyncio.Event()
        self.release_playout = asyncio.Event()
        self.capture_started = asyncio.Event()
        self.release_capture = asyncio.Event()
        if not type(self).block_playout:
            self.release_playout.set()
        if not type(self).block_capture:
            self.release_capture.set()
        type(self).instances.append(self)

    async def capture_frame(self, frame: object) -> None:
        if type(self).fail_capture:
            raise RuntimeError("fake capture failure")
        self.capture_started.set()
        await self.release_capture.wait()
        self.captured.append(frame)
        self.pending.append(frame)

    async def wait_for_playout(self) -> None:
        self.playout_started.set()
        await self.release_playout.wait()
        self.delivered.extend(self.pending)
        self.pending.clear()

    def clear_queue(self) -> None:
        self.clear_count += 1
        self.pending.clear()
        self.release_playout.set()
        self.release_capture.set()

    async def aclose(self) -> None:
        self.closed = True


class _FakeTrack:
    def __init__(self, name: str, source: _FakeAudioSource) -> None:
        self.name = name
        self.source = source


class _FakeParticipant:
    def __init__(self) -> None:
        self.published: list[_FakeTrack] = []

    async def publish_track(self, track: _FakeTrack) -> None:
        self.published.append(track)


class _FakeRoom:
    instances: list[_FakeRoom] = []

    def __init__(self) -> None:
        self.connected = False
        self.disconnect_count = 0
        self.connect_args: tuple[object, ...] | None = None
        self.handlers: dict[str, object] = {}
        self.local_participant = _FakeParticipant()
        type(self).instances.append(self)

    def on(self, event: str, handler: object) -> None:
        self.handlers[event] = handler

    def off(self, event: str, handler: object) -> None:
        assert self.handlers[event] is handler
        del self.handlers[event]

    async def connect(self, url: str, token: str, options: object) -> None:
        self.connect_args = (url, token, options)
        self.connected = True

    def isconnected(self) -> bool:
        return self.connected

    async def disconnect(self) -> None:
        self.disconnect_count += 1
        self.connected = False


@pytest.fixture
def fake_livekit(monkeypatch: pytest.MonkeyPatch) -> tuple[list[_FakeRoom], list[_FakeAudioSource]]:
    _FakeRoom.instances = []
    _FakeAudioSource.instances = []
    _FakeAudioSource.block_playout = False
    _FakeAudioSource.block_capture = False
    _FakeAudioSource.fail_capture = False
    monkeypatch.setattr(live.rtc, "Room", _FakeRoom)
    monkeypatch.setattr(live.rtc, "AudioSource", _FakeAudioSource)
    monkeypatch.setattr(
        live.rtc.LocalAudioTrack,
        "create_audio_track",
        staticmethod(lambda name, source: _FakeTrack(name, source)),
    )
    return _FakeRoom.instances, _FakeAudioSource.instances


async def _allow() -> None:
    return None


@pytest.mark.asyncio
async def test_handshake_budget_does_not_delay_stalled_frame_failure(fake_livekit, monkeypatch):
    original_connect = _FakeRoom.connect

    async def delayed_connect(self, *args):
        await asyncio.sleep(0.02)
        await original_connect(self, *args)

    monkeypatch.setattr(_FakeRoom, "connect", delayed_connect)
    monkeypatch.setattr(live, "_CONNECT_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(live, "_IO_TIMEOUT_SECONDS", 0.005)
    _FakeAudioSource.block_capture = True
    publisher = live.LiveKitPublisher("wss://livekit.invalid", "key", "test-secret-with-at-least-32-bytes", "room")
    try:
        await publisher.start()
        with pytest.raises(live.MediaUnavailableError, match="frame capture failed"):
            await asyncio.wait_for(publisher.publish("en", b"\x01\0" * 480, _allow), timeout=0.2)
        assert not fake_livekit[1][0].delivered
    finally:
        await publisher.close()


def _frame_bytes(frame: object) -> bytes:
    return frame.data.cast("B").tobytes()


@pytest.mark.asyncio
async def test_publish_preserves_pcm_format_language_track_and_order(fake_livekit):
    rooms, sources = fake_livekit
    publisher = live.LiveKitPublisher("wss://livekit.invalid", "key", "secret", "event")
    english = bytes(range(256)) * 4  # 512 mono samples; a partial final 20 ms frame
    korean = b"\x01\x80" * 480

    en_result = await publisher.publish("en", english, _allow)
    ko_result = await publisher.publish("ko", korean, _allow)

    assert en_result == {"start_sample": 0, "end_sample": len(english) // 2}
    assert ko_result == {"start_sample": 0, "end_sample": len(korean) // 2}
    assert [track.name for track in rooms[0].local_participant.published] == [
        "parro-en",
        "parro-ko",
    ]
    assert len(sources) == 2
    en_source, ko_source = sources
    en_track, ko_track = rooms[0].local_participant.published
    assert en_track.source is en_source
    assert ko_track.source is ko_source
    assert (en_source.sample_rate, en_source.num_channels, en_source.queue_size_ms) == (
        24_000,
        1,
        100,
    )
    assert b"".join(_frame_bytes(frame) for frame in en_source.delivered) == english
    assert b"".join(_frame_bytes(frame) for frame in ko_source.delivered) == korean
    assert all(frame.sample_rate == 24_000 for frame in en_source.delivered + ko_source.delivered)
    assert all(frame.num_channels == 1 for frame in en_source.delivered + ko_source.delivered)
    assert [frame.samples_per_channel for frame in en_source.delivered] == [480, 32]
    assert rooms[0].connect_args is not None
    token = rooms[0].connect_args[1]
    grants = api.TokenVerifier(
        "key", "secret", leeway=datetime.timedelta(seconds=0)
    ).verify(token).video
    assert grants is not None
    assert grants.room == "parro-event"
    assert grants.room_join is True
    assert grants.can_publish is True
    assert grants.can_subscribe is False
    assert grants.can_publish_data is False
    assert grants.can_update_own_metadata is False
    assert grants.room_admin is None
    assert grants.room_create is None
    assert grants.room_list is None
    assert grants.room_record is None
    assert grants.ingress_admin is None
    assert rooms[0].connect_args[2].auto_subscribe is False

    await publisher.close()


def _reachable_errors(error):
    seen = set()
    pending = [error]
    while pending:
        item = pending.pop()
        if id(item) in seen:
            continue
        seen.add(id(item))
        yield item
        if isinstance(item, BaseExceptionGroup):
            pending.extend(item.exceptions)
        if item.__cause__ is not None:
            pending.append(item.__cause__)


@pytest.mark.asyncio
async def test_close_preserves_cancellation_and_all_failed_owned_closers(fake_livekit, monkeypatch):
    rooms, sources = fake_livekit
    publisher = live.LiveKitPublisher("wss://livekit.invalid", "key", "secret", "event")
    await publisher.start()
    started, release = asyncio.Event(), asyncio.Event()
    errors = [RuntimeError("disconnect"), RuntimeError("source-en"), RuntimeError("source-ko")]
    attempts = []

    async def disconnect():
        attempts.append("disconnect")
        started.set()
        await release.wait()
        raise errors[0]  # fails before simulated transport teardown

    monkeypatch.setattr(rooms[0], "disconnect", disconnect)
    for index, source in enumerate(sources):
        async def close_source(index=index):
            attempts.append(index)
            raise errors[index + 1]  # fails before closed=True
        monkeypatch.setattr(source, "aclose", close_source)
    primary = asyncio.CancelledError("original close cancellation")
    real_finalization = live.await_finalization

    async def finalization(task):
        await real_finalization(task, original=primary)

    monkeypatch.setattr(live, "await_finalization", finalization)
    task = asyncio.create_task(publisher.close())
    await started.wait()
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError) as caught:
        await task
    assert caught.value is primary
    assert all(any(item is error for item in _reachable_errors(primary)) for error in errors)
    assert attempts == ["disconnect", 0, 1]
    assert all(not source.closed for source in sources)
    assert rooms[0].connected
    monkeypatch.setattr(live, "await_finalization", real_finalization)
    with pytest.raises(BaseExceptionGroup) as cached:
        await publisher.close()
    assert cached.value is publisher._close_task.exception()
    assert attempts == ["disconnect", 0, 1]
    assert publisher._room is None and publisher._sources == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_connect_primary_retains_late_error_and_every_cleanup_failure(
    fake_livekit, monkeypatch, cancel
):
    rooms, sources = fake_livekit
    publisher = live.LiveKitPublisher("wss://livekit.invalid", "key", "secret", "event")
    requested, interrupted, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    primary = asyncio.CancelledError("connect cancelled") if cancel else TimeoutError("deadline")
    late = RuntimeError("late native failure")
    errors = [RuntimeError("disconnect before release"), RuntimeError("en close"), RuntimeError("ko close")]
    attempts = []

    async def connect(room, *args):
        room.connected = True
        for index in range(2):
            source = _FakeAudioSource(24000, 1, 100)
            async def close_source(index=index):
                attempts.append(index)
                raise errors[index + 1]
            source.aclose = close_source
            publisher._sources[("en", "ko")[index]] = source
        requested.set()
        await release.wait()
        raise late

    async def disconnect(room):
        attempts.append("disconnect")
        raise errors[0]

    real_wait_for = asyncio.wait_for

    async def expire(awaitable, timeout):
        if timeout == live._CONNECT_TIMEOUT_SECONDS:
            await requested.wait()
            awaitable.cancel()  # cancel only the outer shield, not owned connect
            interrupted.set()
            raise primary
        return await real_wait_for(awaitable, timeout)

    monkeypatch.setattr(_FakeRoom, "connect", connect)
    monkeypatch.setattr(_FakeRoom, "disconnect", disconnect)
    monkeypatch.setattr(live.asyncio, "wait_for", expire)
    task = asyncio.create_task(publisher.start())
    await interrupted.wait()
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError if cancel else live.MediaUnavailableError) as caught:
        await task
    assert (caught.value if cancel else caught.value.__cause__) is primary
    assert all(any(item is error for item in _reachable_errors(primary))
               for error in [late, *errors])
    assert attempts == ["disconnect", 0, 1]
    assert all(not source.closed for source in sources)
    assert publisher._room is None and publisher._sources == {}
    assert publisher._connect_task is None
    assert not publisher._lifecycle_lock.locked()


@pytest.mark.asyncio
async def test_guard_rejection_discards_queued_frames_and_stops_segment(fake_livekit):
    _, sources = fake_livekit
    publisher = live.LiveKitPublisher("wss://livekit.invalid", "key", "secret", "event")
    guard_calls = 0

    async def revoke_after_one_frame() -> bool:
        nonlocal guard_calls
        guard_calls += 1
        return guard_calls <= 4

    with pytest.raises(PermissionError, match="guard denied"):
        await publisher.publish("en", b"\x10\x00" * 960, revoke_after_one_frame)

    en_source = sources[0]
    assert len(en_source.captured) == 1
    assert en_source.pending == []
    assert en_source.delivered == []
    assert en_source.clear_count >= 1
    await publisher.close()


@pytest.mark.asyncio
async def test_reset_clears_both_queues_and_sample_offsets(fake_livekit):
    _, sources = fake_livekit
    publisher = live.LiveKitPublisher("wss://livekit.invalid", "key", "secret", "event")

    assert await publisher.publish("en", b"\x01\x00" * 480, _allow) == {
        "start_sample": 0,
        "end_sample": 480,
    }
    assert await publisher.publish("en", b"\x02\x00" * 480, _allow) == {
        "start_sample": 480,
        "end_sample": 960,
    }
    assert b"".join(_frame_bytes(frame) for frame in sources[0].delivered) == (
        b"\x01\x00" * 480 + b"\x02\x00" * 480
    )
    await publisher.publish("ko", b"\x03\x00" * 480, _allow)
    publisher.reset()

    assert len(sources) == 2
    assert all(source.clear_count > 0 for source in sources)
    assert await publisher.publish("en", b"\x04\x00" * 480, _allow) == {
        "start_sample": 0,
        "end_sample": 480,
    }
    assert await publisher.publish("ko", b"\x05\x00" * 480, _allow) == {
        "start_sample": 0,
        "end_sample": 480,
    }
    await publisher.close()


@pytest.mark.asyncio
async def test_close_cancels_playout_waiter_and_releases_room_and_sources(fake_livekit):
    rooms, sources = fake_livekit
    _FakeAudioSource.block_playout = True
    publisher = live.LiveKitPublisher("wss://livekit.invalid", "key", "secret", "event")
    await publisher.start()
    publish_task = asyncio.create_task(
        publisher.publish("en", b"\x01\x00" * 480, _allow)
    )
    await sources[0].playout_started.wait()

    await publisher.close()

    with pytest.raises(asyncio.CancelledError):
        await publish_task
    assert rooms[0].disconnect_count == 1
    assert all(source.closed for source in sources)
    with pytest.raises(live.MediaUnavailableError, match="closed"):
        await publisher.publish("en", b"\x01\x00" * 480, _allow)


@pytest.mark.asyncio
async def test_reset_fences_capture_already_in_progress(fake_livekit):
    _, sources = fake_livekit
    _FakeAudioSource.block_capture = True
    publisher = live.LiveKitPublisher("wss://livekit.invalid", "key", "secret", "event")
    await publisher.start()
    publish_task = asyncio.create_task(
        publisher.publish("en", b"\x01\x00" * 480, _allow)
    )
    await sources[0].capture_started.wait()

    publisher.reset()

    with pytest.raises(live.MediaUnavailableError, match="invalidated by reset"):
        await publish_task
    assert sources[0].pending == []
    _FakeAudioSource.block_capture = False
    assert await publisher.publish("en", b"\x02\x00" * 480, _allow) == {
        "start_sample": 0,
        "end_sample": 480,
    }
    await publisher.close()


@pytest.mark.asyncio
async def test_concurrent_same_language_is_rejected_instead_of_buffered(fake_livekit):
    _, sources = fake_livekit
    _FakeAudioSource.block_playout = True
    publisher = live.LiveKitPublisher("wss://livekit.invalid", "key", "secret", "event")
    await publisher.start()
    first = asyncio.create_task(publisher.publish("ko", b"\x01\x00" * 480, _allow))
    await sources[1].playout_started.wait()

    with pytest.raises(live.MediaUnavailableError, match="busy"):
        await publisher.publish("ko", b"\x02\x00" * 480, _allow)
    assert [bytes(frame.data) for frame in sources[1].captured] == [b"\x01\x00" * 480]

    sources[1].release_playout.set()
    assert await first == {"start_sample": 0, "end_sample": 480}
    await publisher.close()


@pytest.mark.asyncio
async def test_input_format_and_duration_are_validated_before_connect(fake_livekit):
    rooms, _ = fake_livekit
    publisher = live.LiveKitPublisher("wss://livekit.invalid", "key", "secret", "event")

    for language, pcm, error in (
        ("ja", b"\x00\x00", ValueError),
        ("en", b"", ValueError),
        ("en", b"\x00", ValueError),
        ("en", b"\x00\x00" * (24_000 * 30 + 1), ValueError),
        ("en", bytearray(b"\x00\x00"), TypeError),
    ):
        with pytest.raises(error):
            await publisher.publish(language, pcm, _allow)

    assert rooms == []
    await publisher.close()


@pytest.mark.asyncio
async def test_disconnect_reconnects_and_publishes_tracks_once_on_new_room(fake_livekit):
    rooms, _ = fake_livekit
    publisher = live.LiveKitPublisher("wss://livekit.invalid", "key", "secret", "event")

    await publisher.publish("en", b"\x01\x00" * 480, _allow)
    first_room = rooms[0]
    first_room.connected = False
    first_room.handlers["disconnected"]("network loss")

    result = await publisher.publish("ko", b"\x02\x00" * 480, _allow)

    assert result == {"start_sample": 0, "end_sample": 480}
    assert len(rooms) == 2
    assert [track.name for track in rooms[0].local_participant.published] == [
        "parro-en",
        "parro-ko",
    ]
    assert [track.name for track in rooms[1].local_participant.published] == [
        "parro-en",
        "parro-ko",
    ]
    await publisher.close()


@pytest.mark.asyncio
async def test_sdk_auto_reconnect_keeps_existing_track_publications(fake_livekit):
    rooms, _ = fake_livekit
    publisher = live.LiveKitPublisher("wss://livekit.invalid", "key", "secret", "event")

    await publisher.publish("en", b"\x01\x00" * 480, _allow)
    room = rooms[0]
    room.handlers["reconnecting"]()
    room.handlers["reconnected"]()
    await publisher.publish("ko", b"\x02\x00" * 480, _allow)

    assert len(rooms) == 1
    assert [track.name for track in room.local_participant.published] == [
        "parro-en",
        "parro-ko",
    ]
    await publisher.close()


@pytest.mark.asyncio
async def test_transport_failure_clears_audio_and_returns_explicit_error(fake_livekit):
    rooms, sources = fake_livekit
    _FakeAudioSource.fail_capture = True
    publisher = live.LiveKitPublisher("wss://livekit.invalid", "key", "secret", "event")

    with pytest.raises(live.MediaUnavailableError, match="capture failed"):
        await publisher.publish("en", b"\x01\x00" * 480, _allow)

    assert sources[0].pending == []
    assert sources[0].clear_count > 0
    _FakeAudioSource.fail_capture = False
    assert await publisher.publish("en", b"\x01\x00" * 480, _allow) == {
        "start_sample": 0,
        "end_sample": 480,
    }
    assert len(rooms) == 2
    await publisher.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stall", ["capture", "playout", "guard"])
@pytest.mark.parametrize("cleanup_fails", [False, True])
async def test_cancel_ko_preserves_queued_en_and_surfaces_local_cleanup_error(
    fake_livekit, monkeypatch, stall, cleanup_fails
):
    rooms, sources = fake_livekit
    _FakeAudioSource.block_playout = True
    publisher = live.LiveKitPublisher("wss://livekit.invalid", "key", "secret", "event")
    await publisher.start()
    en_source, ko_source = sources
    en_pcm = b"\x01\x00" * 480
    en_task = asyncio.create_task(publisher.publish("en", en_pcm, _allow))
    await asyncio.wait_for(en_source.playout_started.wait(), timeout=1)
    publications = list(rooms[0].local_participant.published)
    generations = (publisher._reset_generation, publisher._connection_generation)
    guard_started = asyncio.Event()
    guard_release = asyncio.Event()

    async def stalled_guard():
        guard_started.set()
        await guard_release.wait()

    if stall == "capture":
        ko_source.release_capture.clear()
        started = ko_source.capture_started
    elif stall == "playout":
        started = ko_source.playout_started
    else:
        started = guard_started
    ko_task = asyncio.create_task(
        publisher.publish("ko", b"\x02\x00" * 480, stalled_guard if stall == "guard" else _allow)
    )
    await asyncio.wait_for(started.wait(), timeout=1)
    clear_ko = ko_source.clear_queue
    cleanup_error = RuntimeError("native KO clear failure")

    def failing_clear():
        ko_source.clear_count += 1
        raise cleanup_error

    if cleanup_fails:
        monkeypatch.setattr(ko_source, "clear_queue", failing_clear)
    ko_task.cancel()
    with pytest.raises(asyncio.CancelledError) as cancelled:
        await asyncio.wait_for(ko_task, timeout=1)
    if cleanup_fails:
        assert any("native KO clear failure" in note for note in cancelled.value.__notes__)
        assert any(error is cleanup_error for error in _reachable_errors(cancelled.value))
        monkeypatch.setattr(ko_source, "clear_queue", clear_ko)
    assert ko_source.clear_count == 1
    assert en_source.clear_count == 0
    assert [_frame_bytes(frame) for frame in en_source.pending] == [en_pcm]
    assert publisher._offsets["en"] == 480
    assert publisher._offsets["ko"] == (480 if stall == "playout" else 0)
    assert (publisher._reset_generation, publisher._connection_generation) == generations
    assert rooms[0].local_participant.published == publications
    assert publisher._published_tracks == {"en", "ko"}
    assert not publisher._language_locks["ko"].locked()

    en_source.release_playout.set()
    assert await asyncio.wait_for(en_task, timeout=1) == {"start_sample": 0, "end_sample": 480}
    assert [_frame_bytes(frame) for frame in en_source.delivered] == [en_pcm]
    before_reset = [source.clear_count for source in sources]
    publisher.reset()
    assert [source.clear_count for source in sources] == [count + 1 for count in before_reset]
    assert publisher._offsets == {"en": 0, "ko": 0}
    await publisher.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("native_error", [False, True])
@pytest.mark.parametrize("interruption", ["cancel", "timeout", "close"])
async def test_pending_native_connect_is_drained_before_release(
    fake_livekit, monkeypatch, native_error, interruption
):
    rooms, sources = fake_livekit
    native_requested = asyncio.Event()
    connect_release = asyncio.Event()
    disconnect_started = asyncio.Event()
    disconnect_release = asyncio.Event()

    class NativeBoundaryRoom(_FakeRoom):
        # These are modeled transport resources, not proof that the SDK
        # deterministically disposes its Python FFI handle wrappers.
        async def connect(self, url, token, options):
            # Model the SDK after request dispatch: both queues are owned and
            # the native request will complete even if its Python waiter dies.
            assert options.connect_timeout > 0
            self.connect_args = (url, token, options)
            self.subscriptions = {"room", "connect-callback"}
            self.handles = set()
            self.participants = set()
            self.connect_cancelled = False
            native_requested.set()
            try:
                await connect_release.wait()
            except asyncio.CancelledError:
                self.connect_cancelled = True
                raise
            finally:
                self.subscriptions.discard("connect-callback")
            if native_error:
                self.subscriptions.discard("room")
                raise RuntimeError("native connect rejected")
            self.connected = True
            self.handles = {"room", "participant"}
            self.participants = {"local"}

        async def disconnect(self):
            assert self.connected
            disconnect_started.set()
            await disconnect_release.wait()
            self.subscriptions.clear()
            self.handles.clear()
            self.participants.clear()
            await super().disconnect()

    monkeypatch.setattr(live.rtc, "Room", NativeBoundaryRoom)
    if interruption == "timeout":
        monkeypatch.setattr(live, "_CONNECT_TIMEOUT_SECONDS", 0.001)
    publisher = live.LiveKitPublisher("wss://livekit.invalid", "key", "secret", "event")
    task = asyncio.create_task(publisher.publish("ko", b"\x02\x00" * 480, _allow))
    await asyncio.wait_for(native_requested.wait(), timeout=1)
    close_task = None
    if interruption == "cancel":
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
    elif interruption == "close":
        close_task = asyncio.create_task(publisher.close())
        await asyncio.sleep(0)
        close_task.cancel()
        await asyncio.sleep(0)
        close_task.cancel()
    else:
        # A timer expires only the outer shield, never the native SDK waiter.
        expired = asyncio.Event()
        asyncio.get_running_loop().call_later(0.01, expired.set)
        await expired.wait()
    assert not task.done()
    assert rooms[0].subscriptions == {"room", "connect-callback"}
    connect_release.set()
    if not native_error:
        await asyncio.wait_for(disconnect_started.wait(), timeout=1)
        if interruption == "cancel":
            task.cancel()
        elif close_task is not None:
            close_task.cancel()
        await asyncio.sleep(0)
        assert rooms[0].handles == {"room", "participant"}
        disconnect_release.set()
    expected = live.MediaUnavailableError if interruption == "timeout" else asyncio.CancelledError
    with pytest.raises(expected) as failure:
        await asyncio.wait_for(task, timeout=1)
    if interruption == "timeout":
        assert isinstance(failure.value.__cause__, TimeoutError)
    if close_task is not None:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(close_task, timeout=1)
    assert not rooms[0].connect_cancelled
    assert rooms[0].subscriptions == set()
    assert rooms[0].handles == set()
    assert rooms[0].participants == set()
    assert rooms[0].disconnect_count == (0 if native_error else 1)
    assert rooms[0].handlers == {}
    assert sources == []
    assert publisher._room is None
    assert publisher._room_handlers == []
    assert publisher._operations == {}
    assert publisher._connect_task is None
    assert not publisher._lifecycle_lock.locked()
    assert not publisher._language_locks["ko"].locked()
    if interruption == "close" and native_error:
        with pytest.raises(RuntimeError, match="native connect rejected") as cached:
            await publisher.close()
        assert cached.value is publisher._close_task.exception()
        async def another_close_waiter():
            with pytest.raises(RuntimeError) as repeated:
                await publisher.close()
            assert repeated.value is cached.value
        await asyncio.gather(another_close_waiter(), another_close_waiter())
        assert publisher._operations == {}
    else:
        await publisher.close()


@pytest.mark.asyncio
async def test_cancel_during_track_publication_does_not_deadlock_or_clear_en(
    fake_livekit, monkeypatch
):
    rooms, sources = fake_livekit
    track_started = asyncio.Event()
    track_release = asyncio.Event()
    original_publish = _FakeParticipant.publish_track

    async def stalled_publish(self, track):
        if track.name == "parro-ko":
            track_started.set()
            await track_release.wait()
        await original_publish(self, track)

    monkeypatch.setattr(_FakeParticipant, "publish_track", stalled_publish)
    publisher = live.LiveKitPublisher("wss://livekit.invalid", "key", "secret", "event")
    await publisher.start()
    task = asyncio.create_task(publisher.publish("ko", b"\x02\x00" * 480, _allow))
    await asyncio.wait_for(track_started.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=1)
    assert [source.clear_count for source in sources] == [0, 1]
    assert [track.name for track in rooms[0].local_participant.published] == ["parro-en"]
    assert not publisher._lifecycle_lock.locked()
    track_release.set()
    assert await asyncio.wait_for(
        publisher.publish("en", b"\x01\x00" * 480, _allow), timeout=1
    ) == {"start_sample": 0, "end_sample": 480}
    assert [track.name for track in rooms[0].local_participant.published] == [
        "parro-en", "parro-ko"
    ]
    await publisher.close()
