"""LiveKit publisher for ordered, short-queue bilingual PCM segments."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Awaitable, Callable, Literal

from livekit import api, rtc

from app.reliability import await_finalization, finalize_resources

Language = Literal["en", "ko"]
AudioGuard = Callable[[], Awaitable[bool | None]]

_SAMPLE_RATE = 24_000
_CHANNELS = 1
_SAMPLE_BYTES = 2
_FRAME_SAMPLES = _SAMPLE_RATE // 50  # 20 ms
_MAX_SEGMENT_SAMPLES = _SAMPLE_RATE * 30
_SOURCE_QUEUE_MS = 100
_CONNECT_TIMEOUT_SECONDS = 15.0
_IO_TIMEOUT_SECONDS = 5.0


class MediaUnavailableError(RuntimeError):
    """The LiveKit connection or publisher is not available for audio output."""


async def _finish_owned(task: asyncio.Task) -> object:
    """Drain native ownership despite repeated cancellation of the caller.

    Cancelling the SDK coroutine after its FFI request cannot cancel the native
    request. Let the SDK consume its completion and release its subscriptions.
    """
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
    return task.result()


def _mint_publisher_token(api_key: str, api_secret: str, room: str, identity: str) -> str:
    """Create a room-scoped publisher token; never expose this grant to clients."""
    token = api.AccessToken(api_key, api_secret)
    token.with_identity(identity)
    token.with_ttl(timedelta(minutes=5))
    token.with_grants(
        api.VideoGrants(
            room_join=True,
            room=room,
            can_publish=True,
            can_subscribe=False,
            can_publish_data=False,
            can_update_own_metadata=False,
        )
    )
    return token.to_jwt()


class LiveKitPublisher:
    """Publish raw mono 24 kHz PCM to the room's fixed English/Korean tracks.

    A language has one in-flight segment at a time. Concurrent calls for that
    language are rejected instead of retaining an unbounded backlog of PCM;
    the other language has an independent lock and can publish concurrently.
    """

    def __init__(self, url: str, key: str, secret: str, room_id: str) -> None:
        if not url or not key or not secret or not room_id:
            raise ValueError("LiveKit url, key, secret, and room_id are required")
        self._url = url
        self._key = key
        self._secret = secret
        self._room_name = f"parro-{room_id}"
        self._identity = f"parro-server-{room_id}"

        self._room: rtc.Room | None = None
        self._room_handlers: list[tuple[str, Callable]] = []
        self._room_lost = False
        self._reconnecting = False
        self._reconnect_event: asyncio.Event | None = None
        self._sources: dict[Language, rtc.AudioSource] = {}
        self._tracks: dict[Language, rtc.LocalAudioTrack] = {}
        self._published_tracks: set[Language] = set()
        self._language_locks = {"en": asyncio.Lock(), "ko": asyncio.Lock()}
        self._lifecycle_lock = asyncio.Lock()
        self._operations: dict[asyncio.Task[object], list[BaseException]] = {}
        self._offsets: dict[Language, int] = {"en": 0, "ko": 0}
        self._reset_generation = 0
        self._connection_generation = 0
        self._closed = False
        self._connect_task: asyncio.Task | None = None
        self._close_task: asyncio.Task | None = None

    async def start(self) -> None:
        """Connect and prepare audio tracks; publication waits for a guarded call."""
        task = asyncio.current_task()
        outcome: list[BaseException] = []
        if task is not None:
            self._operations[task] = outcome
        try:
            async with self._lifecycle_lock:
                self._ensure_open()
                await self._ensure_connected_locked()
        except BaseException as error:
            outcome.append(error)
            raise
        finally:
            if task is not None:
                self._operations.pop(task, None)

    async def publish(self, language: Language, pcm: bytes, guard: AudioGuard) -> dict[str, int]:
        """Publish one ordered PCM segment and return its sample offsets."""
        self._validate_input(language, pcm, guard)
        self._ensure_open()
        language_lock = self._language_locks[language]
        if language_lock.locked():
            raise MediaUnavailableError(f"{language} audio publisher is busy")

        task = asyncio.current_task()
        outcome: list[BaseException] = []
        if task is not None:
            self._operations[task] = outcome
        acquired = False
        source: rtc.AudioSource | None = None
        try:
            await language_lock.acquire()
            acquired = True
            source = self._sources.get(language)
            self._ensure_open()
            reset_generation = self._reset_generation
            start_sample = self._offsets[language]

            async with self._lifecycle_lock:
                self._ensure_open()
                await self._ensure_connected_locked()
                self._check_reset_generation(reset_generation)
                connection_generation = self._connection_generation
                source = self._sources[language]
                await self._publish_tracks_locked(guard, reset_generation, connection_generation)

            self._check_generations(reset_generation, connection_generation)
            for byte_start in range(0, len(pcm), _FRAME_SAMPLES * _SAMPLE_BYTES):
                frame_pcm = pcm[byte_start : byte_start + _FRAME_SAMPLES * _SAMPLE_BYTES]
                frame_samples = len(frame_pcm) // _SAMPLE_BYTES
                await self._authorize(guard, reset_generation, connection_generation)
                frame = rtc.AudioFrame(
                    data=frame_pcm,
                    sample_rate=_SAMPLE_RATE,
                    num_channels=_CHANNELS,
                    samples_per_channel=frame_samples,
                )
                try:
                    await asyncio.wait_for(
                        source.capture_frame(frame), timeout=_IO_TIMEOUT_SECONDS
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._fail_connection()
                    raise MediaUnavailableError("LiveKit audio frame capture failed") from exc

                self._check_generations(reset_generation, connection_generation)
                self._offsets[language] += frame_samples

            try:
                await source.wait_for_playout()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._fail_connection()
                raise MediaUnavailableError("LiveKit audio playout failed") from exc
            self._check_generations(reset_generation, connection_generation)
            return {"start_sample": start_sample, "end_sample": self._offsets[language]}
        except asyncio.CancelledError as cancelled:
            # Cancellation is local to this language, unlike reset/revocation.
            # Never clear a replacement source created by another connection.
            if source is not None and self._sources.get(language) is source:
                try:
                    source.clear_queue()
                except Exception as cleanup_error:
                    cancelled.add_note(
                        f"Could not clear {language} queued audio: {cleanup_error}"
                    )
                    previous = cancelled.__cause__
                    cause = cleanup_error if previous is None else BaseExceptionGroup(
                        "Original cause and language cleanup failure", [previous, cleanup_error]
                    )
                    outcome.append(cancelled)
                    raise cancelled from cause
            outcome.append(cancelled)
            raise
        except BaseException as error:
            outcome.append(error)
            raise
        finally:
            if acquired:
                language_lock.release()
            if task is not None:
                self._operations.pop(task, None)

    def reset(self) -> None:
        """Discard both source queues and reset the per-language sample offsets."""
        self._reset_generation += 1
        self._offsets = {"en": 0, "ko": 0}
        error = self._clear_queued_audio()
        if error is not None:
            raise MediaUnavailableError("could not clear LiveKit audio queues") from error

    async def close(self) -> None:
        """Cancel active publishers, disconnect, and release every audio source."""
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close_owned())
        await await_finalization(self._close_task)

    async def _close_owned(self) -> None:
        self._closed = True
        self._reset_generation += 1
        self._connection_generation += 1
        queue_error = self._clear_queued_audio()

        current = asyncio.current_task()
        operations = [task for task in self._operations if task is not current and not task.done()]
        # Capture outcome holders before operations remove themselves. Task's
        # cancelled exception is single-use and may be consumed by any waiter.
        outcomes = [self._operations[task] for task in operations]
        for task in operations:
            task.cancel()
        if operations:
            await asyncio.gather(*operations, return_exceptions=True)
        operation_errors = []
        for outcome in outcomes:
            for error in outcome:
                # Plain cancellation is requested by close. Its cleanup cause
                # is not expected and must remain structurally reachable.
                if isinstance(error, asyncio.CancelledError):
                    if error.__cause__ is not None:
                        operation_errors.append(error.__cause__)
                else:
                    operation_errors.append(error)
        if queue_error is not None:
            operation_errors.insert(0, queue_error)
        original = None
        if len(operation_errors) == 1:
            original = operation_errors[0]
        elif operation_errors:
            original = BaseExceptionGroup("LiveKit operation cleanup failures", operation_errors)

        async with self._lifecycle_lock:
            await finalize_resources(
                [("LiveKit connection", self._close_connection_locked)], original=original,
            )

    @staticmethod
    def _validate_input(language: str, pcm: bytes, guard: AudioGuard) -> None:
        if language not in ("en", "ko"):
            raise ValueError("language must be 'en' or 'ko'")
        if not isinstance(pcm, bytes):
            raise TypeError("pcm must be bytes containing mono s16le samples")
        if not pcm:
            raise ValueError("pcm must not be empty")
        if len(pcm) % _SAMPLE_BYTES:
            raise ValueError("pcm must contain an even number of bytes")
        if len(pcm) // _SAMPLE_BYTES > _MAX_SEGMENT_SAMPLES:
            raise ValueError("pcm segment must not exceed 30 seconds at 24 kHz")
        if not callable(guard):
            raise TypeError("guard must be an async callable")

    def _ensure_open(self) -> None:
        if self._closed:
            raise MediaUnavailableError("LiveKit publisher is closed")

    def _check_reset_generation(self, generation: int) -> None:
        if generation != self._reset_generation:
            self._raise_after_clearing("audio publish was invalidated by reset")

    def _check_generations(self, reset_generation: int, connection_generation: int) -> None:
        if self._closed:
            self._raise_after_clearing("LiveKit publisher is closed")
        self._check_reset_generation(reset_generation)
        if connection_generation != self._connection_generation:
            self._raise_after_clearing("LiveKit connection changed during audio publish")

    def _raise_after_clearing(self, message: str) -> None:
        error = MediaUnavailableError(message)
        clear_error = self._clear_queued_audio()
        if clear_error is not None:
            error.add_note(f"Could not clear queued audio: {clear_error}")
        raise error

    async def _authorize(
        self,
        guard: AudioGuard,
        reset_generation: int,
        connection_generation: int,
    ) -> None:
        try:
            allowed = await guard()
        except asyncio.CancelledError:
            # The publish owner performs language-local cancellation cleanup.
            raise
        except BaseException as exc:
            self._invalidate_audio()
            clear_error = self._clear_queued_audio()
            if clear_error is not None:
                exc.add_note(f"Could not clear queued audio: {clear_error}")
            raise
        if allowed is False:
            self._invalidate_audio()
            self._clear_queued_audio()
            raise PermissionError("audio publish guard denied publication")
        self._check_generations(reset_generation, connection_generation)

    def _invalidate_audio(self) -> None:
        self._reset_generation += 1

    def _clear_queued_audio(self) -> Exception | None:
        errors = []
        for source in self._sources.values():
            try:
                source.clear_queue()
            except Exception as exc:
                errors.append(exc)
        if len(errors) == 1:
            return errors[0]
        if errors:
            return ExceptionGroup("LiveKit queue clear failures", errors)
        return None

    def _fail_connection(self) -> None:
        self._room_lost = True
        self._connection_generation += 1
        self._published_tracks.clear()
        self._clear_queued_audio()

    def _is_connected(self, room: rtc.Room) -> bool:
        try:
            return room.isconnected()
        except Exception:
            return False

    async def _ensure_connected_locked(self) -> None:
        room = self._room
        if room is not None and not self._room_lost and self._is_connected(room):
            if self._reconnecting:
                reconnect_event = self._reconnect_event
                if reconnect_event is None:
                    self._fail_connection()
                else:
                    try:
                        await asyncio.wait_for(
                            reconnect_event.wait(), timeout=_CONNECT_TIMEOUT_SECONDS
                        )
                    except TimeoutError:
                        self._fail_connection()
                    if not self._room_lost and self._is_connected(room):
                        return
            else:
                return

        if room is not None or self._sources:
            await self._close_connection_locked()

        token = _mint_publisher_token(self._key, self._secret, self._room_name, self._identity)
        room = rtc.Room()
        self._room = room
        self._room_lost = False
        self._reconnecting = False
        self._reconnect_event = asyncio.Event()
        self._published_tracks.clear()
        self._connection_generation += 1

        def on_reconnecting(*_args: object) -> None:
            if self._room is room:
                self._reconnecting = True
                if self._reconnect_event is not None:
                    self._reconnect_event.clear()

        def on_reconnected(*_args: object) -> None:
            if self._room is room:
                self._reconnecting = False
                if self._reconnect_event is not None:
                    self._reconnect_event.set()

        def on_disconnected(*_args: object) -> None:
            if self._room is room:
                self._room_lost = True
                self._reconnecting = False
                if self._reconnect_event is not None:
                    self._reconnect_event.set()
                self._connection_generation += 1
                self._published_tracks.clear()
                self._clear_queued_audio()

        room.on("reconnecting", on_reconnecting)
        room.on("reconnected", on_reconnected)
        room.on("disconnected", on_disconnected)
        self._room_handlers = [
            ("reconnecting", on_reconnecting), ("reconnected", on_reconnected),
            ("disconnected", on_disconnected),
        ]
        # The public option bounds signal attempts. An outer deadline cannot
        # abort the native request: ownership remains here through completion.
        connect_task = asyncio.create_task(
            room.connect(
                self._url,
                token,
                rtc.RoomOptions(auto_subscribe=False, connect_timeout=_CONNECT_TIMEOUT_SECONDS),
            )
        )
        self._connect_task = connect_task
        try:
            await asyncio.wait_for(
                asyncio.shield(connect_task),
                timeout=_CONNECT_TIMEOUT_SECONDS,
            )
            self._ensure_open()
            if self._room is not room or self._room_lost or not self._is_connected(room):
                raise RuntimeError("LiveKit disconnected during connect")
            for language in ("en", "ko"):
                source = rtc.AudioSource(
                    sample_rate=_SAMPLE_RATE,
                    num_channels=_CHANNELS,
                    queue_size_ms=_SOURCE_QUEUE_MS,
                )
                self._sources[language] = source
                self._tracks[language] = rtc.LocalAudioTrack.create_audio_track(
                    f"parro-{language}", source
                )
        except BaseException as original:
            async def drain_connect() -> None:
                try:
                    await _finish_owned(connect_task)
                except BaseException as late_error:
                    if late_error is not original:
                        raise

            async def release_connection() -> None:
                await self._close_connection_locked(room)

            try:
                await finalize_resources(
                    [("pending LiveKit connect", drain_connect),
                     ("LiveKit connection", release_connection)], original=original,
                )
            except asyncio.CancelledError:
                raise
            except Exception as failure:
                raise MediaUnavailableError("could not connect to LiveKit room") from failure
        finally:
            if self._connect_task is connect_task:
                self._connect_task = None

    async def _publish_tracks_locked(
        self,
        guard: AudioGuard,
        reset_generation: int,
        connection_generation: int,
    ) -> None:
        await self._authorize(guard, reset_generation, connection_generation)
        room = self._room
        if room is None or self._room_lost or not self._is_connected(room):
            self._fail_connection()
            raise MediaUnavailableError("LiveKit room is disconnected")

        for language in ("en", "ko"):
            if language in self._published_tracks:
                continue
            await self._authorize(guard, reset_generation, connection_generation)
            try:
                await asyncio.wait_for(
                    room.local_participant.publish_track(self._tracks[language]),
                    timeout=_CONNECT_TIMEOUT_SECONDS,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._fail_connection()
                raise MediaUnavailableError("could not publish LiveKit audio track") from exc
            self._published_tracks.add(language)

    async def _close_connection_locked(self, room: rtc.Room | None = None) -> None:
        if room is None:
            room = self._room
        handlers = list(self._room_handlers)
        self._room_handlers.clear()
        if self._room is room:
            self._room = None
        self._room_lost = False
        self._reconnecting = False
        self._reconnect_event = None
        self._published_tracks.clear()
        sources = list(self._sources.values())
        self._sources.clear()
        self._tracks.clear()
        actions = []

        async def remove_handler(event: str, handler: Callable) -> None:
            room.off(event, handler)

        if room is not None:
            for event, handler in handlers:
                actions.append((f"LiveKit callback {event}",
                                lambda event=event, handler=handler: remove_handler(event, handler)))

        if room is not None and self._is_connected(room):
            async def disconnect() -> None:
                await _finish_owned(asyncio.create_task(room.disconnect()))
            actions.append(("LiveKit disconnect", disconnect))

        for index, source in enumerate(sources):
            async def clear(source=source) -> None:
                source.clear_queue()
            actions.append((f"LiveKit source {index} queue", clear))
            actions.append((f"LiveKit source {index} close", source.aclose))
        await finalize_resources(actions)
