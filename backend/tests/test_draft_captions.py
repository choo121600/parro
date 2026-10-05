"""Draft (in-progress) captions: offline fakes only, no provider or media calls."""

import asyncio
import base64

import pytest

from app.rooms.drafts import DraftCaptioner, DraftUpdate
from app.rooms.runtime import AudioRuntime
from app.translation.draft_stream import WindowedDraftStream
from tests.test_audio_runtime import Provider, Publisher, Rooms

VOICED = b"\xe8\x03"


class FakeDraftStream:
    """Cumulative 'transcript' = number of pushed frames in the open utterance."""

    def __init__(self):
        self.utterance = 0
        self.frames = 0
        self.updates_queue: asyncio.Queue = asyncio.Queue()
        self.commits = 0
        self.closed = False

    async def push(self, pcm):
        self.frames += 1
        await self.updates_queue.put(DraftUpdate(self.utterance, f"draft {self.utterance} x{self.frames}"))

    async def commit(self):
        self.commits += 1
        self.utterance += 1
        self.frames = 0

    async def updates(self):
        while True:
            yield await self.updates_queue.get()

    async def close(self):
        self.closed = True


class DraftProvider(Provider):
    def __init__(self):
        super().__init__()
        self.stream = FakeDraftStream()
        self.draft_translations = []

    def open_draft_stream(self):
        return self.stream

    async def translate_draft(self, text, language):
        self.draft_translations.append((text, language))
        return f"{language}~ {text}"


async def draft_runtime(monkeypatch, provider=None, **kwargs):
    monkeypatch.setattr("app.rooms.runtime.LiveKitPublisher", Publisher)
    rooms, provider = Rooms(), provider or DraftProvider()
    runtime = AudioRuntime(rooms, provider, "ws://fake", "key", "secret", **kwargs)

    async def close_socket():
        pass

    source = await runtime.open_input("room", {"id": "speaker"}, 1, 24000, close_socket)
    source.opened_at -= 5  # Tests feed faster than real time; the clock bound has its own test.
    return runtime, source, provider, rooms


async def speak(runtime, source, voiced_frames, silent_frames=80, start=0):
    for offset in range(voiced_frames + silent_frames):
        index = start + offset
        value = VOICED if offset < voiced_frames else b"\0\0"
        await runtime.feed(source, {
            "type": "frame", "sample_rate": 24000, "generation": 1,
            "sample_count": 480, "sequence": index, "start_sample": index * 480,
            "pcm": base64.b64encode(value * 480).decode(),
        })
    return start + voiced_frames + silent_frames


def drain(subscription):
    rows = []
    while not subscription.queue.empty():
        rows.append(subscription.queue.get_nowait())
    return rows


async def settle():
    for _ in range(20):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_drafts_precede_and_are_replaced_by_the_confirmed_caption(monkeypatch):
    runtime, source, provider, _ = await draft_runtime(monkeypatch)
    korean = runtime.hub.subscribe("room", "ko")
    try:
        await speak(runtime, source, voiced_frames=5, silent_frames=0)
        await settle()
        while_speaking = drain(korean)
        drafts = [row for row in while_speaking if row["type"] == "caption_draft"]
        assert drafts and not any(row["type"] == "caption" for row in while_speaking)
        assert {row["utterance"] for row in drafts} == {0}
        assert drafts[-1]["original_text"] == "draft 0 x5"
        assert all(row["generation"] == 1 and row["room_id"] == "room" for row in drafts)

        await speak(runtime, source, voiced_frames=0, silent_frames=80, start=5)
        await asyncio.wait_for(source.queue.join(), 2)
        await settle()
        rows = [row for row in drain(korean) if row["type"].startswith("caption")]
        types = [row["type"] for row in rows]
        assert "caption" in types and types[-1] == "caption_draft_clear"
        assert all(row["utterance"] == 0 for row in rows if row["type"] in ("caption", "caption_draft_clear"))
        last_caption = max(index for index, kind in enumerate(types) if kind == "caption")
        assert not any(kind == "caption_draft" for kind in types[last_caption:])
        assert provider.stream.commits == 1
    finally:
        await runtime.close()
    assert provider.stream.closed


@pytest.mark.asyncio
async def test_draft_translation_is_throttled_and_coalesced(monkeypatch):
    runtime, source, provider, _ = await draft_runtime(monkeypatch)
    english = runtime.hub.subscribe("room", "en")
    try:
        await speak(runtime, source, voiced_frames=10, silent_frames=0)
        for _ in range(100):
            if provider.draft_translations:
                break
            await asyncio.sleep(0.01)
        await settle()
        # Only one translation round (both languages) within the 1s interval,
        # even though ten draft updates arrived.
        assert sorted(language for _, language in provider.draft_translations) == ["en", "ko"]
        drafts = [row for row in drain(english) if row["type"] == "caption_draft"]
        assert len(drafts) >= 10
        translated = [row for row in drafts if row["text"] is not None]
        assert translated and translated[-1]["text"].startswith("en~ draft 0")
        assert drafts[0]["text"] is None  # The original shows before any translation.
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_stopping_interpretation_retires_the_open_draft(monkeypatch):
    runtime, source, provider, rooms = await draft_runtime(monkeypatch)
    korean = runtime.hub.subscribe("room", "ko")
    try:
        end = await speak(runtime, source, voiced_frames=4, silent_frames=0)
        await settle()
        rooms.running = False
        await speak(runtime, source, voiced_frames=1, silent_frames=0, start=end)
        await settle()
        rows = drain(korean)
        assert rows[-1] == {"room_id": "room", "type": "caption_draft_clear", "generation": 1, "utterance": 0}
        assert source.utterance == 1 and provider.stream.commits == 1
        assert not source.buffer
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_draft_failure_never_affects_confirmed_captions(monkeypatch):
    provider = DraftProvider()

    async def broken_push(pcm):
        raise RuntimeError("draft provider down")

    provider.stream.push = broken_push
    runtime, source, _, rooms = await draft_runtime(monkeypatch, provider)
    korean = runtime.hub.subscribe("room", "ko")
    try:
        await speak(runtime, source, voiced_frames=5)
        await asyncio.wait_for(source.queue.join(), 2)
        await settle()
        rows = drain(korean)
        assert not source.drafts.enabled
        assert [row["type"] for row in rows if row["type"] == "caption"] == ["caption", "caption"]
        assert not any(row["type"] == "caption_draft" for row in rows)
        assert rooms.running and source.active
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_drafts_can_be_disabled_and_need_a_draft_capable_provider(monkeypatch):
    runtime, source, _, _ = await draft_runtime(monkeypatch, drafts=False)
    try:
        assert source.drafts is None
    finally:
        await runtime.close()
    runtime, source, _, _ = await draft_runtime(monkeypatch, Provider())
    try:
        assert source.drafts is None
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_captioner_drops_late_drafts_for_finalized_utterances():
    published = []
    stream = FakeDraftStream()
    release = asyncio.Event()

    async def translate(text, language, context=()):
        await release.wait()
        return f"{language}: {text}"

    async def publish(language, message):
        published.append((language, message))

    captioner = DraftCaptioner(stream, translate, publish, interval=0)
    try:
        captioner.push(b"\x01\0")
        await settle()
        assert [message["text"] for _, message in published] == [None, None]
        captioner.finalize(0)
        release.set()  # A translation finishing after the final must not resurrect the draft.
        await settle()
        assert len(published) == 2
        await stream.updates_queue.put(DraftUpdate(0, "late"))
        await settle()
        assert len(published) == 2
    finally:
        await captioner.close()


def tone(seconds, amplitude=1000):
    return amplitude.to_bytes(2, "little", signed=True) * int(24000 * seconds)


@pytest.mark.asyncio
async def test_windowed_stream_publishes_cumulative_text_per_utterance():
    requests = []

    async def transcribe(pcm, prompt):
        requests.append((len(pcm) // 2, prompt))
        return f"w{len(requests)}"

    stream = WindowedDraftStream(transcribe)
    updates = stream.updates()
    try:
        await stream.push(tone(1.5))
        assert await asyncio.wait_for(anext(updates), 1) == DraftUpdate(0, "w1")
        await stream.push(tone(0.5))
        assert await asyncio.wait_for(anext(updates), 1) == DraftUpdate(0, "w1 w2")
        assert requests == [(24000, ""), (24000, "w1")]
        await stream.commit()
        await stream.push(tone(0.5) + tone(0.5, amplitude=0) + tone(1))
        # Both windows were queued before the worker woke: one merged request, fresh context.
        assert await asyncio.wait_for(anext(updates), 1) == DraftUpdate(1, "w3")
        assert requests[-1][1] == ""
    finally:
        await stream.close()


@pytest.mark.asyncio
async def test_windowed_stream_merges_backlog_and_skips_silence_and_committed_audio():
    started = asyncio.Event()
    release = asyncio.Event()
    requests = []

    async def transcribe(pcm, prompt):
        requests.append(len(pcm) // 2)
        started.set()
        await release.wait()
        return "text"

    stream = WindowedDraftStream(transcribe)
    updates = stream.updates()
    first = asyncio.ensure_future(anext(updates))
    try:
        await stream.push(tone(1))
        await asyncio.wait_for(started.wait(), 1)
        await stream.push(tone(2))  # Two windows queue while the first request runs.
        release.set()
        assert (await asyncio.wait_for(first, 1)).text == "text"
        assert (await asyncio.wait_for(anext(updates), 1)).text == "text text"
        assert requests == [24000, 48000]  # The backlog became one merged request.

        await stream.push(tone(1, amplitude=0))  # Silence is never sent.
        await stream.push(tone(1))
        await stream.commit()  # Committed before transcription: discarded.
        await stream.push(tone(1))
        update = await asyncio.wait_for(anext(updates), 1)
        assert update == DraftUpdate(1, "text") and requests == [24000, 48000, 24000]
    finally:
        await stream.close()


@pytest.mark.asyncio
async def test_windowed_stream_survives_a_failed_window():
    calls = 0

    async def transcribe(pcm, prompt):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TimeoutError("slow window")
        return "ok"

    stream = WindowedDraftStream(transcribe)
    updates = stream.updates()
    try:
        await stream.push(tone(1))
        pending = asyncio.ensure_future(anext(updates))
        await settle()
        await stream.push(tone(1))
        assert await asyncio.wait_for(pending, 1) == DraftUpdate(0, "ok")
    finally:
        await stream.close()


@pytest.mark.asyncio
async def test_draft_translation_uses_the_event_glossary_from_the_start(monkeypatch):
    class GlossaryDraftProvider(DraftProvider):
        async def translate_draft(self, text, language, glossary=""):
            self.draft_translations.append((language, glossary))
            return f"{language}~ {text}"

    async def glossary(room):
        return [{"term": "Airflow", "translation": ""}]

    # The glossary is read when the microphone connects, before any utterance is confirmed.
    runtime, source, provider, _ = await draft_runtime(monkeypatch, GlossaryDraftProvider(), glossary=glossary)
    try:
        await speak(runtime, source, voiced_frames=3, silent_frames=0)
        for _ in range(100):
            if provider.draft_translations:
                break
            await asyncio.sleep(0.01)
        assert provider.draft_translations
        assert all(instruction.endswith('"Airflow".') for _, instruction in provider.draft_translations)
    finally:
        await runtime.close()
