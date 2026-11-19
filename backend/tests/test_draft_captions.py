"""Draft (in-progress) captions: offline fakes only, no provider or media calls."""

import asyncio
import base64

import pytest

from app.rooms.drafts import DraftCaptioner, DraftUpdate
from app.rooms.runtime import AudioRuntime
from app.translation.draft_stream import CumulativeDraftStream
from tests.test_audio_runtime import Provider, Publisher, Rooms

VOICED = b"\xe8\x03"


class FakeDraftStream:
    """Cumulative 'transcript' = number of pushed frames in the open utterance."""

    def __init__(self):
        self.utterance = 0
        self.frames = 0
        self.updates_queue: asyncio.Queue = asyncio.Queue()
        self.commits = 0
        self.flushes = 0
        self.closed = False

    async def push(self, pcm, min_rms=0.0):
        self.frames += 1
        await self.updates_queue.put(DraftUpdate(self.utterance, f"draft {self.utterance} x{self.frames}"))

    async def commit(self):
        self.commits += 1
        self.utterance += 1
        self.frames = 0

    async def flush(self):
        self.flushes += 1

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

    def open_draft_stream(self, vocabulary=None):
        self.vocabulary = vocabulary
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
        await speak(runtime, source, voiced_frames=20, silent_frames=0)
        await settle()
        while_speaking = drain(korean)
        drafts = [row for row in while_speaking if row["type"] == "caption_draft"]
        assert drafts and not any(row["type"] == "caption" for row in while_speaking)
        assert {row["utterance"] for row in drafts} == {0}
        assert drafts[-1]["original_text"] == "draft 0 x20"
        assert all(row["generation"] == 1 and row["room_id"] == "room" for row in drafts)

        await speak(runtime, source, voiced_frames=0, silent_frames=80, start=20)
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
        await speak(runtime, source, voiced_frames=20)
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
async def test_cumulative_stream_retranscribes_the_whole_utterance_and_replaces_the_draft():
    requests = []

    async def transcribe(pcm):
        requests.append(len(pcm) // 2)
        return f"t{len(requests)}"

    stream = CumulativeDraftStream(transcribe)
    updates = stream.updates()
    try:
        await stream.push(tone(0.5))
        assert await asyncio.wait_for(anext(updates), 1) == DraftUpdate(0, "t1", 12000)
        await stream.push(tone(0.25))
        await stream.push(tone(0.25))
        # The draft is replaced by a transcript of the utterance from its first word.
        assert await asyncio.wait_for(anext(updates), 1) == DraftUpdate(0, "t2", 24000)
        assert requests == [12000, 24000]
        await stream.commit()
        await stream.push(tone(0.5))
        assert await asyncio.wait_for(anext(updates), 1) == DraftUpdate(1, "t3", 12000)
        assert requests[-1] == 12000  # The next utterance starts from its own audio only.
    finally:
        await stream.close()


@pytest.mark.asyncio
async def test_cumulative_stream_skips_audio_below_the_rooms_voicing_level():
    requests = []

    async def transcribe(pcm):
        requests.append(len(pcm) // 2)
        return f"t{len(requests)}"

    stream = CumulativeDraftStream(transcribe)
    updates = stream.updates()
    try:
        # Loud enough for a quiet room, but only hum in a room whose voicing level is 1500.
        await stream.push(tone(0.5), min_rms=1500)
        await stream.push(tone(0.5, amplitude=2000), min_rms=1500)
        assert await asyncio.wait_for(anext(updates), 1) == DraftUpdate(0, "t1", 24000)
        assert requests == [24000]
    finally:
        await stream.close()


@pytest.mark.asyncio
async def test_captioner_forwards_the_voicing_level_to_the_stream():
    levels = []

    class Stream(FakeDraftStream):
        async def push(self, pcm, min_rms=0.0):
            levels.append(min_rms)

    captioner = DraftCaptioner(Stream(), translate=lambda text, language: asyncio.sleep(0, text), publish=lambda *_: asyncio.sleep(0))
    try:
        captioner.push(tone(0.1), 900.0)
        await settle()
        assert levels == [900.0]
    finally:
        await captioner.close()


@pytest.mark.asyncio
async def test_cumulative_stream_runs_one_request_and_covers_new_audio_with_the_next():
    started = asyncio.Event()
    release = asyncio.Event()
    requests = []

    async def transcribe(pcm):
        requests.append(len(pcm) // 2)
        started.set()
        await release.wait()
        return f"t{len(requests)}"

    stream = CumulativeDraftStream(transcribe)
    updates = stream.updates()
    first = asyncio.ensure_future(anext(updates))
    try:
        await stream.push(tone(0.5))
        await asyncio.wait_for(started.wait(), 1)
        await stream.push(tone(2))  # Arrives while the first request runs.
        release.set()
        assert await asyncio.wait_for(first, 1) == DraftUpdate(0, "t1", 12000)
        assert await asyncio.wait_for(anext(updates), 1) == DraftUpdate(0, "t2", 60000)
        assert requests == [12000, 60000]  # No backlog: one request covered all new audio.
    finally:
        await stream.close()


@pytest.mark.asyncio
async def test_cumulative_stream_skips_silence_failures_and_committed_utterances():
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def transcribe(pcm):
        calls.append(len(pcm) // 2)
        if len(calls) == 1:
            raise TimeoutError("slow request")
        if len(calls) == 2:
            started.set()
            await release.wait()
        return f"t{len(calls)}"

    stream = CumulativeDraftStream(transcribe)
    updates = stream.updates()
    pending = asyncio.ensure_future(anext(updates))
    try:
        await stream.push(tone(0.5))  # Fails: no draft, the stream keeps going.
        await settle()
        await stream.push(tone(0.5, amplitude=0))  # Nothing new was said: not sent.
        await settle()
        assert calls == [12000]
        await stream.push(tone(0.5))
        await asyncio.wait_for(started.wait(), 1)
        await stream.commit()  # The utterance ends while its draft request runs.
        release.set()
        await settle()
        assert not pending.done()  # A late transcript of a committed utterance is dropped.
        await stream.push(tone(0.5))
        assert await asyncio.wait_for(pending, 1) == DraftUpdate(1, "t3", 12000)
    finally:
        await stream.close()


@pytest.mark.asyncio
async def test_cumulative_stream_flush_transcribes_the_speech_before_a_pause_at_once():
    requests = []

    async def transcribe(pcm):
        requests.append(len(pcm) // 2)
        return f"t{len(requests)}"

    stream = CumulativeDraftStream(transcribe)
    updates = stream.updates()
    pending = asyncio.ensure_future(anext(updates))
    try:
        await stream.push(tone(0.3))
        await stream.push(tone(0.1, amplitude=0))  # Less than a step: no request yet.
        await settle()
        assert not pending.done()
        await stream.flush()  # The speaker paused: transcribe now, the pause included.
        assert await asyncio.wait_for(pending, 1) == DraftUpdate(0, "t1", 9600)
        await stream.flush()  # Nothing new since: no request.
        await settle()
        assert requests == [9600]
    finally:
        await stream.close()


class PauseDraftStream(FakeDraftStream):
    """Answers a flush with a transcript of everything pushed so far."""

    def __init__(self, text):
        super().__init__()
        self.text = text
        self.samples = 0

    async def push(self, pcm, min_rms=0.0):
        self.samples += len(pcm) // 2

    async def commit(self):
        await super().commit()
        self.samples = 0

    async def flush(self):
        await super().flush()
        await self.updates_queue.put(DraftUpdate(self.utterance, self.text, self.samples))


@pytest.mark.asyncio
@pytest.mark.parametrize("text, pause", [
    ("오늘 이야기는 여기까지입니다.", 0.4),  # A finished sentence ends quickly.
    ("배포 파이프라인을 운영하면서", 1.5),  # A breath mid-sentence does not cut it.
])
async def test_runtime_pause_length_follows_the_draft(monkeypatch, text, pause):
    from tests.test_audio_runtime import feed_pattern

    provider = DraftProvider()
    provider.stream = PauseDraftStream(text)
    runtime, source, provider, _ = await draft_runtime(monkeypatch, provider)
    lengths = []

    async def transcribe(pcm, rate):
        from app.translation.timed import TimedSpan

        lengths.append(len(pcm) // 2 / 24000)
        return [TimedSpan(0, len(pcm) // 2, "ko", "문장")]

    provider.transcribe = transcribe
    try:
        for frames in range(round(2.0 * 50)):
            await feed_pattern(runtime, source, [(True, 0.02)])
        for _ in range(round(2.0 * 50)):
            await feed_pattern(runtime, source, [(False, 0.02)])
            await settle()  # Let the draft answer the flush, as it would in real time.
        await asyncio.wait_for(source.queue.join(), 2)
        assert provider.stream.flushes == 1
        assert lengths == [pytest.approx(2.0 + pause, abs=0.05)]
    finally:
        await runtime.close()


@pytest.mark.parametrize("text, finished", [
    ("오늘 발표는 여기까지입니다.", True), ("질문 있으신가요?", True), ("그렇죠", True),
    ("그래서 저희는.", False), ("배포 파이프라인을 운영하면서,", False), ("했는데", False),
    ("We shipped it last week.", True), ("Does that make sense?", True),
    ("So we decided to.", False), ("and then the", False), ("Airflow DAG 에서 돌리고 있어요.", True),
    ("", False), ("...", False),
])
def test_sentence_end_reads_the_draft_ending(text, finished):
    from app.rooms.drafts import ends_sentence

    assert ends_sentence(text) is finished


@pytest.mark.asyncio
async def test_captioner_reports_a_sentence_end_only_once_the_draft_covers_the_pause():
    stream = FakeDraftStream()

    async def translate(text, language, context=()):
        return text

    async def publish(language, message):
        pass

    captioner = DraftCaptioner(stream, translate, publish, interval=0)
    try:
        captioner.push(tone(1.0))
        captioner.push(tone(0.3, amplitude=0))
        await settle()
        await stream.updates_queue.put(DraftUpdate(0, "감사합니다.", 12000))
        await settle()
        pause = int(24000 * 0.3)
        assert captioner.sentence_end(pause) is None  # The draft stops before the speech did.
        await stream.updates_queue.put(DraftUpdate(0, "감사합니다.", 24000))
        await settle()
        assert captioner.sentence_end(pause) is True
        await stream.updates_queue.put(DraftUpdate(0, "감사하고", 24000))
        await settle()
        assert captioner.sentence_end(pause) is False
        captioner.flush()
        await settle()
        assert stream.flushes == 1
        captioner.commit()  # A new utterance has no draft yet.
        assert captioner.sentence_end(0) is None
    finally:
        await captioner.close()


@pytest.mark.asyncio
async def test_draft_recognition_prompt_follows_the_event_glossary(monkeypatch):
    from app.translation.providers.openai_timed import OpenAITimedInterpreter

    interpreter = OpenAITimedInterpreter("test-key")
    prompts = []

    async def transcribe_draft(pcm, prompt, model="gpt-4o-mini-transcribe"):
        prompts.append((prompt, model))
        return "draft"

    monkeypatch.setattr(interpreter, "_transcribe_draft", transcribe_draft)
    terms = ["Airflow"]
    stream = interpreter.open_draft_stream(lambda: terms)
    updates = stream.updates()
    try:
        await stream.push(tone(0.5))
        await asyncio.wait_for(anext(updates), 1)
        terms.append("DAG")
        await stream.push(tone(0.5))
        await asyncio.wait_for(anext(updates), 1)
        assert prompts == [("Glossary: Airflow.", "gpt-4o-mini-transcribe"),
                           ("Glossary: Airflow, DAG.", "gpt-4o-mini-transcribe")]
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
        assert list(provider.vocabulary()) == ["Airflow"]  # Recognition hints for the draft stream.
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_draft_text_drops_glossary_prompt_echo(monkeypatch):
    from app.translation.providers.openai_timed import OpenAITimedInterpreter

    interpreter = OpenAITimedInterpreter("test-key")
    answers = iter(["Glossary: Airflow, DAG.", "오늘 Airflow DAG 이야기"])

    async def transcribe_draft(pcm, prompt, model="gpt-4o-mini-transcribe"):
        return next(answers)

    monkeypatch.setattr(interpreter, "_transcribe_draft", transcribe_draft)
    stream = interpreter.open_draft_stream(lambda: ["Airflow", "DAG"])
    updates = stream.updates()
    try:
        pending = asyncio.ensure_future(anext(updates))
        await stream.push(tone(0.5))  # The echo-only draft is dropped instead of shown.
        await asyncio.sleep(0.1)
        assert not pending.done()
        await stream.push(tone(0.5))
        update = await asyncio.wait_for(pending, 1)
        assert update.text == "오늘 Airflow DAG 이야기"
    finally:
        await stream.close()
