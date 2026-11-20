"""Key-independent tests for timed bilingual PCM segment preparation."""

from __future__ import annotations

import asyncio
import json
import math
import wave
from io import BytesIO
from types import SimpleNamespace

import numpy as np
import pytest

from app.translation import timed
from app.translation.providers import openai_timed
from app.translation.timed import (
    MAX_INPUT_SECONDS,
    MAX_TTS_SECONDS,
    SAMPLE_RATE,
    PreparedSegment,
    TimedAudioError,
    TimedSpan,
    prepare_segments,
)


class _Provider:
    def __init__(self, *, translated: str = "translated", audio: bytes = b"\x01\x00\x02\x00") -> None:
        self.translated = translated
        self.audio = audio
        self.translate_calls: list[tuple[str, str]] = []
        self.synthesize_calls: list[tuple[str, str]] = []

    async def translate(self, text: str, language: str, context=()) -> str:
        self.translate_calls.append((text, language))
        return self.translated

    async def synthesize(self, text: str, language: str) -> bytes:
        self.synthesize_calls.append((text, language))
        return self.audio


class _TextModel:
    """Routes gpt-4o-transcribe requests away from the whisper fakes."""

    text: object = ""

    def _text_calls(self) -> list[dict]:
        if not hasattr(self, "text_calls"):
            self.text_calls = []
        return self.text_calls

    async def _answer_text(self, kwargs):
        self._text_calls().append(kwargs)
        answer = self.text
        if callable(answer):
            return await answer()
        if isinstance(answer, BaseException):
            raise answer
        return answer


class _FakeTranscriptions(_TextModel):
    def __init__(self, response) -> None:
        self.response = response
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        if kwargs["model"] == "gpt-4o-transcribe":
            return await self._answer_text(kwargs)
        self.calls.append(kwargs)
        return self.response


class _FakeCompletions:
    def __init__(self, labels: str) -> None:
        self.labels = labels
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        message = SimpleNamespace(content=self.labels)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])


class _FakeClient:
    def __init__(self, words, labels: str) -> None:
        response = SimpleNamespace(words=words)
        self.audio = SimpleNamespace(
            transcriptions=_FakeTranscriptions(response),
            speech=SimpleNamespace(),
        )
        self.chat = SimpleNamespace(completions=_FakeCompletions(labels))

    async def close(self) -> None:
        return None


class _FakeTranslator:
    def __init__(self, api_key: str, model: str = "gpt-4o-mini") -> None:
        self.api_key = api_key
        self.contexts: list[tuple[str, ...]] = []

    async def translate_caption(self, text: str, language: str, context=()) -> str:
        self.contexts.append(tuple(context))
        return f"{language}:{text}"

    async def close(self) -> None:
        return None


def _labels(*languages: str) -> str:
    return json.dumps(
        {"labels": [{"index": index, "language": language} for index, language in enumerate(languages)]}
    )


def _interpreter(monkeypatch, words, labels: str):
    client = _FakeClient(words, labels)
    monkeypatch.setattr(openai_timed, "AsyncOpenAI", lambda **_: client)
    monkeypatch.setattr(openai_timed, "OpenAITextTranslator", _FakeTranslator)
    return openai_timed.OpenAITimedInterpreter("unit-test-key"), client


@pytest.mark.asyncio
async def test_transcribe_uses_unfixed_whisper_word_times_and_contextual_labels(monkeypatch):
    native_words = [
        {"word": " Hello", "start": 0.0, "end": 0.0},
        {"word": " there", "start": 0.1, "end": 0.5},
        {"word": " 안녕", "start": 0.6, "end": 0.8},
        {"word": " friend", "start": 0.8, "end": 0.9},
    ]
    interpreter, client = _interpreter(monkeypatch, native_words, _labels("en", "en", "ko", "en"))
    pcm = b"\x10\x20" * SAMPLE_RATE

    spans = await interpreter.transcribe(pcm)

    request = client.audio.transcriptions.calls[0]
    assert request["model"] == "whisper-1"
    assert request["response_format"] == "verbose_json"
    assert request["timestamp_granularities"] == ["word", "segment"]
    assert "language" not in request
    filename, wav_payload, content_type = request["file"]
    assert filename == "audio.wav" and content_type == "audio/wav"
    with wave.open(BytesIO(wav_payload), "rb") as source:
        assert source.getnchannels() == 1
        assert source.getsampwidth() == 2
        assert source.getframerate() == SAMPLE_RATE
        assert source.readframes(source.getnframes()) == pcm

    user_words = json.loads(client.chat.completions.calls[0]["messages"][1]["content"])
    assert user_words == [
        {"index": 0, "word": " Hello"},
        {"index": 1, "word": " there"},
        {"index": 2, "word": " 안녕"},
        {"index": 3, "word": " friend"},
    ]
    assert all("start" not in word and "end" not in word for word in user_words)

    assert [(span.language, span.text) for span in spans] == [
        ("en", "Hello there"),
        ("ko", "안녕"),
        ("en", "friend"),
    ]
    assert [(span.start_sample, span.end_sample) for span in spans] == [
        (0, round(0.5 * SAMPLE_RATE)),
        (round(0.5 * SAMPLE_RATE), round(0.8 * SAMPLE_RATE)),
        (round(0.8 * SAMPLE_RATE), SAMPLE_RATE),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "words",
    [
        [{"word": " nonfinite", "start": 0.0, "end": math.nan}],
        [{"word": " negative", "start": -0.2, "end": 0.3}],
        [{"word": " reversed", "start": 0.5, "end": 0.2}],
    ],
    ids=["nonfinite", "negative", "ends-before-start"],
)
async def test_transcribe_rejects_unusable_native_timestamps(monkeypatch, words):
    interpreter, _ = _interpreter(monkeypatch, words, _labels(*(["en"] * len(words))))

    with pytest.raises(TimedAudioError) as error:
        await interpreter.transcribe(b"\x00\x00" * SAMPLE_RATE)

    assert error.value.code == "invalid_timestamps"


@pytest.mark.asyncio
async def test_blank_symbol_words_do_not_void_the_utterance(monkeypatch):
    # Real whisper-1 output for "약 30% 줄일": the percent sign becomes a blank word.
    words = [
        {"word": "약", "start": 0.0, "end": 0.3},
        {"word": "30", "start": 0.3, "end": 0.6},
        {"word": "", "start": 0.6, "end": 0.8},
        {"word": "줄일", "start": 0.8, "end": 1.0},
    ]
    interpreter, _ = _interpreter(monkeypatch, words, _labels("ko", "ko", "ko"))

    spans = await interpreter.transcribe(b"\x10\x20" * SAMPLE_RATE)

    assert [(span.language, span.text) for span in spans] == [("ko", "약 30 줄일")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("words", "expected"),
    [
        (
            [{"word": " first", "start": 0.1, "end": 0.4}, {"word": " duplicate", "start": 0.1, "end": 0.4}],
            [(0.1, 0.4), (0.4, 0.4)],
        ),
        (
            [{"word": " later", "start": 0.4, "end": 0.6}, {"word": " backwards", "start": 0.2, "end": 0.3}],
            [(0.4, 0.6), (0.6, 0.6)],
        ),
        (
            [{"word": " one", "start": 0.0, "end": 0.5}, {"word": " overlap", "start": 0.3, "end": 0.8}],
            [(0.0, 0.5), (0.5, 0.8)],
        ),
        ([{"word": " outside", "start": 0.1, "end": 1.1}], [(0.1, 1.0)]),
    ],
    ids=["duplicate-interval", "backward-interval", "overlap", "past-the-clip"],
)
def test_out_of_order_whisper_timestamps_are_repaired_not_fatal(words, expected):
    from app.translation.providers.openai_timed import _read_native_words

    repaired = _read_native_words({"words": words}, 1.0, repair=True)

    assert [(word.start, word.end) for word in repaired] == expected
    assert [word.text for word in repaired] == [word["word"] for word in words]
    with pytest.raises(TimedAudioError):
        _read_native_words({"words": words}, 1.0)


@pytest.mark.asyncio
async def test_transcribe_rejects_model_authored_timing_and_misaligned_label_indexes(monkeypatch):
    word = [{"word": " hello", "start": 0.0, "end": 0.4}]
    response = json.dumps({"labels": [{"index": 0, "language": "en", "start": 0.0, "end": 1.0}]})
    interpreter, client = _interpreter(monkeypatch, word, response)

    with pytest.raises(TimedAudioError) as error:
        await interpreter.transcribe(b"\x10\x20" * SAMPLE_RATE)

    assert error.value.code == "invalid_language_labels"
    schema = client.chat.completions.calls[0]["response_format"]["json_schema"]["schema"]
    label_fields = schema["properties"]["labels"]["items"]["properties"]
    assert set(label_fields) == {"index", "language"}

    bad_indexes = _labels("en", "ko")
    interpreter, _ = _interpreter(monkeypatch, word, bad_indexes)
    with pytest.raises(TimedAudioError) as error:
        await interpreter.transcribe(b"\x10\x20" * SAMPLE_RATE)
    assert error.value.code == "invalid_language_labels"


@pytest.mark.asyncio
async def test_transcribe_enforces_eight_second_input_boundary(monkeypatch):
    interpreter, client = _interpreter(
        monkeypatch,
        [{"word": " at", "start": 0.0, "end": 8.0}],
        _labels("en"),
    )
    exact_limit = b"\x00\x00" * (SAMPLE_RATE * MAX_INPUT_SECONDS)

    spans = await interpreter.transcribe(exact_limit)
    assert spans[0].end_sample == len(exact_limit) // 2

    with pytest.raises(TimedAudioError) as error:
        await interpreter.transcribe(exact_limit + b"\x00\x00")
    assert error.value.code == "input_too_long"
    assert len(client.audio.transcriptions.calls) == 1


def _voiced(layout: list[tuple[float, float, bool]]) -> bytes:
    """S16LE PCM: a loud tone where ``voiced`` is true, digital silence elsewhere."""
    parts = []
    for start, end, voiced in layout:
        count = round(end * SAMPLE_RATE) - round(start * SAMPLE_RATE)
        if voiced:
            phase = np.arange(count) * (2 * np.pi * 220 / SAMPLE_RATE)
            parts.append((np.sin(phase) * 8000).astype("<i2").tobytes())
        else:
            parts.append(b"\x00\x00" * count)
    return b"".join(parts)


def _words(*items: tuple[str, float, float]) -> list[dict]:
    return [{"word": text, "start": start, "end": end} for text, start, end in items]


class _ScriptedTranscriptions(_TextModel):
    """Answers each request by the sample count of the WAV it receives."""

    def __init__(self, script: dict[int, object]) -> None:
        self.script = script
        self.calls: list[bytes] = []
        self.granularities: list[list[str]] = []

    async def create(self, **kwargs):
        if kwargs["model"] == "gpt-4o-transcribe":
            return await self._answer_text(kwargs)
        _, wav_payload, _ = kwargs["file"]
        with wave.open(BytesIO(wav_payload), "rb") as source:
            pcm = source.readframes(source.getnframes())
        self.calls.append(pcm)
        self.granularities.append(kwargs["timestamp_granularities"])
        answer = self.script[len(pcm) // 2]
        if callable(answer):
            return await answer()
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, SimpleNamespace):
            return answer
        if "segment" in kwargs["timestamp_granularities"]:
            return _response(answer, _segment(0.0, len(pcm) / 2 / SAMPLE_RATE))
        return SimpleNamespace(words=answer)


def _segment(start: float, end: float, *, no_speech: float = 0.02, logprob: float = -0.2) -> dict:
    return {"start": start, "end": end, "no_speech_prob": no_speech, "avg_logprob": logprob}


def _response(words: list[dict], *segments: dict) -> SimpleNamespace:
    return SimpleNamespace(words=words, segments=list(segments))


def _scripted_interpreter(monkeypatch, script: dict[int, object], labels: str):
    interpreter, client = _interpreter(monkeypatch, [], labels)
    client.audio.transcriptions = _ScriptedTranscriptions(script)
    return interpreter, client


_CODE_SWITCHED = [
    (0.0, 1.0, True),     # en "Welcome everyone."
    (1.0, 1.05, False),   # 50 ms switch pause, far below a 150 ms phrase pause
    (1.05, 2.5, True),    # ko "오늘 시작합니다."
    (2.5, 2.58, False),
    (2.58, 3.2, True),    # en "Thank you."
    (3.2, 3.5, False),
]


@pytest.mark.asyncio
async def test_code_switched_chunk_recovers_dropped_phrases_as_ordered_spans(monkeypatch):
    degraded = _bind_degraded_counter()
    pcm = _voiced(_CODE_SWITCHED)
    script = {
        # whisper keeps only the Korean phrase and stretches its first word over
        # the dropped English audio, as observed live.
        round(3.5 * SAMPLE_RATE): _words((" 오늘", 0.0, 1.6), (" 시작합니다.", 1.6, 2.5)),
        round(1.05 * SAMPLE_RATE): _words((" Welcome", 0.0, 0.5), (" everyone.", 0.5, 1.0)),
        round(1.0 * SAMPLE_RATE): _words((" Thank", 0.1, 0.4), (" you.", 0.4, 0.7)),
    }
    interpreter, client = _scripted_interpreter(
        monkeypatch, script, _labels("en", "en", "ko", "ko", "en", "en"),
    )

    spans = await interpreter.transcribe(pcm)

    calls = client.audio.transcriptions.calls
    assert calls == [
        pcm,
        pcm[: round(1.05 * SAMPLE_RATE) * 2],
        pcm[round(2.5 * SAMPLE_RATE) * 2:],
    ]
    # Every request asks for segment scores (silence and invented-phrase cleanup).
    assert client.audio.transcriptions.granularities == [
        ["word", "segment"], ["word", "segment"], ["word", "segment"],
    ]
    user_words = json.loads(client.chat.completions.calls[0]["messages"][1]["content"])
    assert [word["word"] for word in user_words] == [
        " Welcome", " everyone.", " 오늘", " 시작합니다.", " Thank", " you.",
    ]
    assert [(span.language, span.text) for span in spans] == [
        ("en", "Welcome everyone."),
        ("ko", "오늘 시작합니다."),
        ("en", "Thank you."),
    ]
    # Recovered word times are offset into the chunk, so each span holds its own audio.
    assert [(span.start_sample, span.end_sample) for span in spans] == [
        (0, round(1.0 * SAMPLE_RATE)),
        (round(1.0 * SAMPLE_RATE), round(2.5 * SAMPLE_RATE)),
        (round(2.5 * SAMPLE_RATE), round(3.5 * SAMPLE_RATE)),
    ]
    voiced = [(start, end) for start, end, is_voiced in _CODE_SWITCHED if is_voiced]
    for span, (start, end) in zip(spans, voiced, strict=True):
        assert span.start_sample <= round(start * SAMPLE_RATE)
        assert round(end * SAMPLE_RATE) <= span.end_sample
    assert degraded == [0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "layout",
    [
        [(0.0, 2.0, True)],
        [(0.0, 0.9, True), (0.9, 1.15, False), (1.15, 2.0, True)],
    ],
    ids=["no-pause", "phrase-pause"],
)
async def test_fully_covered_single_language_chunk_costs_exactly_one_request(monkeypatch, layout):
    pcm = _voiced(layout)
    script = {
        round(2.0 * SAMPLE_RATE): _words(
            (" Our", 0.0, 0.3), (" topic", 0.3, 0.9), (" is", 1.15, 1.4), (" open", 1.4, 2.0),
        ),
    }
    interpreter, client = _scripted_interpreter(monkeypatch, script, _labels(*["en"] * 4))

    spans = await interpreter.transcribe(pcm)

    assert client.audio.transcriptions.calls == [pcm]
    assert [(span.language, span.start_sample, span.end_sample) for span in spans] == [
        ("en", 0, round(2.0 * SAMPLE_RATE)),
    ]


@pytest.mark.asyncio
async def test_recovery_is_capped_to_three_regions_with_the_most_uncovered_speech(monkeypatch):
    pcm = _voiced([(0.0, 6.0, True)])
    regions = [(0.0, 1.0), (2.9, 4.0), (4.1, 6.0)]
    script: dict[int, object] = {
        round(6.0 * SAMPLE_RATE): _words(
            (" a", 1.0, 1.1), (" b", 2.0, 2.1), (" c", 2.8, 2.9), (" d", 4.0, 4.1),
        ),
    }
    for start, end in regions:
        script[round(end * SAMPLE_RATE) - round(start * SAMPLE_RATE)] = []
    interpreter, client = _scripted_interpreter(monkeypatch, script, _labels(*["en"] * 4))

    await interpreter.transcribe(pcm)

    calls = client.audio.transcriptions.calls
    assert len(calls) == 4
    expected = {
        pcm[round(start * SAMPLE_RATE) * 2: round(end * SAMPLE_RATE) * 2]
        for start, end in regions
    }
    assert set(calls[1:]) == expected


_KO_PRIMARY = _words((" 오늘", 1.05, 1.6), (" 시작합니다.", 1.6, 2.5))
_KO_SPANS = [("ko", "오늘 시작합니다.", 0, round(3.5 * SAMPLE_RATE))]


def _span_tuples(spans):
    return [(span.language, span.text, span.start_sample, span.end_sample) for span in spans]


def _bind_degraded_counter() -> list[int]:
    counter = [0]
    timed.recovery_degraded.set(counter)  # the calling test task's context only
    return counter


def _recovery_degraded(caplog, code: str) -> bool:
    return any(
        record.getMessage() == f"Code-switch recovery degraded to primary words: {code}"
        for record in caplog.records
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("head", "tail", "code"),
    [
        (_words((" Welcome", 0.0, 1.2)), _words((" Thank", 0.1, 0.7)), "invalid_timestamps"),
        ([{"word": " Welcome", "start": 0.0}], [], "invalid_words"),
        (SimpleNamespace(words=_words((" Welcome", 0.0, 0.5))), [], "invalid_words"),
    ],
    ids=["out-of-region", "malformed-word", "missing-segments"],
)
async def test_malformed_recovery_degrades_to_primary_words(monkeypatch, caplog, head, tail, code):
    degraded = _bind_degraded_counter()
    pcm = _voiced(_CODE_SWITCHED)
    script = {
        round(3.5 * SAMPLE_RATE): _KO_PRIMARY,
        round(1.05 * SAMPLE_RATE): head,
        round(1.0 * SAMPLE_RATE): tail,
    }
    interpreter, client = _scripted_interpreter(monkeypatch, script, _labels("ko", "ko"))

    spans = await interpreter.transcribe(pcm)

    assert _span_tuples(spans) == _KO_SPANS
    assert _recovery_degraded(caplog, code)
    assert "Welcome" not in caplog.text
    assert degraded == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "code"),
    [(TimeoutError(), "transcription_timeout"), (RuntimeError("provider detail"), "transcription_failed")],
    ids=["timeout", "failure"],
)
async def test_region_failure_degrades_to_primary_words_and_drains_siblings(
    monkeypatch, caplog, failure, code,
):
    degraded = _bind_degraded_counter()
    pcm = _voiced(_CODE_SWITCHED)
    sibling_cancelled = asyncio.Event()

    async def slow_sibling():
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            sibling_cancelled.set()
            raise

    async def failing():
        await asyncio.sleep(0)
        raise failure

    script = {
        round(3.5 * SAMPLE_RATE): _words((" 오늘", 1.05, 1.6), (" 시작합니다.", 1.6, 2.5)),
        round(1.05 * SAMPLE_RATE): slow_sibling,
        round(1.0 * SAMPLE_RATE): failing,
    }
    interpreter, client = _scripted_interpreter(monkeypatch, script, _labels("ko", "ko"))

    spans = await interpreter.transcribe(pcm)

    assert _span_tuples(spans) == _KO_SPANS
    assert sibling_cancelled.is_set()
    assert len(client.audio.transcriptions.calls) == 3
    assert _recovery_degraded(caplog, code)
    assert "provider detail" not in caplog.text
    user_words = json.loads(client.chat.completions.calls[0]["messages"][1]["content"])
    assert [word["word"] for word in user_words] == [" 오늘", " 시작합니다."]
    assert degraded == [1]


@pytest.mark.asyncio
async def test_recovery_request_timeout_is_bounded_by_the_chunk_deadline(monkeypatch):
    pcm = _voiced(_CODE_SWITCHED)
    monkeypatch.setattr(openai_timed, "_TRANSCRIBE_DEADLINE_SECONDS", 13.0)
    timeouts: list[float] = []
    real_wait_for = asyncio.wait_for

    async def recording_wait_for(awaitable, timeout):
        timeouts.append(timeout)
        return await real_wait_for(awaitable, timeout)

    monkeypatch.setattr(openai_timed.asyncio, "wait_for", recording_wait_for)
    script = {
        round(3.5 * SAMPLE_RATE): _KO_PRIMARY,
        round(1.05 * SAMPLE_RATE): [],
        round(1.0 * SAMPLE_RATE): [],
    }
    interpreter, _ = _scripted_interpreter(monkeypatch, script, _labels("ko", "ko"))

    await interpreter.transcribe(pcm)

    primary, *recovery, labeling, accurate_text = timeouts
    assert primary == 30
    assert len(recovery) == 2
    assert all(4.0 < timeout <= 13.0 - 8.0 for timeout in recovery)
    assert labeling == 20
    assert 0 < accurate_text <= 13.0 - 1.0


@pytest.mark.asyncio
async def test_recovery_is_skipped_when_the_chunk_deadline_is_near(monkeypatch, caplog):
    degraded = _bind_degraded_counter()
    pcm = _voiced(_CODE_SWITCHED)
    monkeypatch.setattr(openai_timed, "_TRANSCRIBE_DEADLINE_SECONDS", 9.5)
    interpreter, client = _scripted_interpreter(
        monkeypatch, {round(3.5 * SAMPLE_RATE): _KO_PRIMARY}, _labels("ko", "ko"),
    )

    spans = await interpreter.transcribe(pcm)

    assert _span_tuples(spans) == _KO_SPANS
    assert client.audio.transcriptions.calls == [pcm]
    assert "Code-switch recovery skipped: transcription deadline near" in caplog.text
    assert degraded == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("no_speech", "logprob", "dropped"),
    [
        (0.9, -1.4, True),     # whisper's skip rule: no_speech > 0.6 and avg_logprob <= -1.0
        (0.61, -1.0, True),    # both boundaries inclusive on the skip side
        (0.6, -1.4, False),    # no_speech_prob must exceed 0.6
        (0.9, -0.99, False),   # confident decoding is kept despite high no_speech_prob
        (0.4, -3.0, False),    # low confidence alone never drops a short other-language clip
    ],
    ids=["skip", "skip-boundary", "no-speech-boundary", "confident", "low-confidence-only"],
)
async def test_recovered_words_follow_whispers_no_speech_rule(monkeypatch, no_speech, logprob, dropped):
    pcm = _voiced(_CODE_SWITCHED)
    applause = _response(
        _words((" Hello", 0.1, 0.4), (" all", 0.4, 0.9)),
        _segment(0.0, 1.05, no_speech=no_speech, logprob=logprob),
    )
    script = {
        round(3.5 * SAMPLE_RATE): _KO_PRIMARY,
        round(1.05 * SAMPLE_RATE): applause,
        round(1.0 * SAMPLE_RATE): _words((" Thank", 0.1, 0.4), (" you.", 0.4, 0.7)),
    }
    head = [] if dropped else [" Hello", " all"]
    interpreter, client = _scripted_interpreter(
        monkeypatch, script, _labels(*["en"] * len(head), "ko", "ko", "en", "en"),
    )

    spans = await interpreter.transcribe(pcm)

    user_words = json.loads(client.chat.completions.calls[0]["messages"][1]["content"])
    assert [word["word"] for word in user_words] == [*head, " 오늘", " 시작합니다.", " Thank", " you."]
    assert [span.language for span in spans] == (["ko", "en"] if dropped else ["en", "ko", "en"])


@pytest.mark.asyncio
async def test_only_words_inside_non_speech_segments_are_dropped(monkeypatch):
    pcm = _voiced(_CODE_SWITCHED)
    mixed = _response(
        _words((" noise", 0.0, 0.3), (" Welcome", 0.5, 0.8), (" everyone.", 0.8, 1.0)),
        _segment(0.0, 0.4, no_speech=0.7, logprob=-1.2),
        _segment(0.4, 1.05),
    )
    script = {
        round(3.5 * SAMPLE_RATE): _KO_PRIMARY,
        round(1.05 * SAMPLE_RATE): mixed,
        round(1.0 * SAMPLE_RATE): [],
    }
    interpreter, client = _scripted_interpreter(monkeypatch, script, _labels("en", "en", "ko", "ko"))

    await interpreter.transcribe(pcm)

    user_words = json.loads(client.chat.completions.calls[0]["messages"][1]["content"])
    assert [word["word"] for word in user_words] == [" Welcome", " everyone.", " 오늘", " 시작합니다."]


@pytest.mark.asyncio
async def test_recovered_words_duplicating_adjacent_primary_words_are_dropped(monkeypatch):
    pcm = _voiced(_CODE_SWITCHED)
    script = {
        round(3.5 * SAMPLE_RATE): _KO_PRIMARY,
        # Timestamp drift: the head gap re-hears the first Korean word, the tail
        # gap re-hears the last one; punctuation and case do not matter.
        round(1.05 * SAMPLE_RATE): _words(
            (" Welcome", 0.0, 0.5), (" everyone.", 0.5, 0.95), (" 오늘!", 0.95, 1.05),
        ),
        round(1.0 * SAMPLE_RATE): _words(
            (" 시작합니다", 0.0, 0.08), (" THANK", 0.1, 0.4), (" you.", 0.4, 0.7),
        ),
    }
    interpreter, client = _scripted_interpreter(
        monkeypatch, script, _labels("en", "en", "ko", "ko", "en", "en"),
    )

    await interpreter.transcribe(pcm)

    user_words = json.loads(client.chat.completions.calls[0]["messages"][1]["content"])
    assert [word["word"] for word in user_words] == [
        " Welcome", " everyone.", " 오늘", " 시작합니다.", " THANK", " you.",
    ]


@pytest.mark.asyncio
async def test_recovery_clip_holding_only_glossary_words_is_dropped(monkeypatch):
    pcm = _voiced(_CODE_SWITCHED)
    script = {
        round(3.5 * SAMPLE_RATE): _KO_PRIMARY,
        # The head clip is a piece of the prompt; the tail clip is real speech.
        round(1.05 * SAMPLE_RATE): _words((" Korea", 0.1, 0.4), (" User", 0.4, 0.7), (" Group", 0.7, 1.0)),
        round(1.0 * SAMPLE_RATE): _words((" Thank", 0.1, 0.4), (" you.", 0.4, 0.7)),
    }
    interpreter, client = _scripted_interpreter(monkeypatch, script, _labels("ko", "ko", "en", "en"))

    spans = await interpreter.transcribe(pcm, vocabulary=GLOSSARY_TERMS)

    user_words = json.loads(client.chat.completions.calls[0]["messages"][1]["content"])
    assert [word["word"] for word in user_words] == [" 오늘", " 시작합니다.", " Thank", " you."]
    assert [span.language for span in spans] == ["ko", "en"]


def test_one_hangul_word_labelled_english_joins_the_korean_caption():
    words = [openai_timed._Word(text, start, end) for text, start, end in (
        (" 질문", 0.0, 0.4), (" 플리즈", 0.4, 0.8), (" 다음으로", 0.8, 1.2), (" Welcome", 1.2, 1.6), (" all", 1.6, 2.0),
    )]
    spans = openai_timed._spans_from_words(words, ["ko", "en", "ko", "en", "en"], 2 * SAMPLE_RATE)
    assert [(span.language, span.text) for span in spans] == [("ko", "질문 플리즈 다음으로"), ("en", "Welcome all")]

    leading = openai_timed._spans_from_words(words[1:3], ["en", "ko"], SAMPLE_RATE)
    assert [(span.language, span.text, span.start_sample) for span in leading] == [("ko", "플리즈 다음으로", 0)]

    # A one-word run in its own script is real code-switching and stays its own caption.
    own = openai_timed._spans_from_words(words[2:4], ["ko", "en"], 2 * SAMPLE_RATE)
    assert [span.language for span in own] == ["ko", "en"]


class _RoutingProvider(_Provider):
    pass


async def _prepare_all(pcm, spans):
    return [segment async for segment in prepare_segments(pcm, spans, _RoutingProvider())]


@pytest.mark.asyncio
async def test_recovery_only_word_labeled_unknown_is_dropped_and_spans_stay_routable(monkeypatch, caplog):
    degraded = _bind_degraded_counter()
    pcm = _voiced(_CODE_SWITCHED)
    script = {
        round(3.5 * SAMPLE_RATE): _KO_PRIMARY,
        round(1.05 * SAMPLE_RATE): _words((" Welcome", 0.0, 0.9)),
        round(1.0 * SAMPLE_RATE): _words((" Mm", 0.1, 0.6)),
    }
    interpreter, _ = _scripted_interpreter(
        monkeypatch, script, _labels("en", "ko", "ko", "unknown"),
    )

    spans = await interpreter.transcribe(pcm)

    assert [(span.language, span.text) for span in spans] == [
        ("en", "Welcome"), ("ko", "오늘 시작합니다."),
    ]
    assert spans[-1].end_sample == len(pcm) // 2
    assert len(await _prepare_all(pcm, spans)) == 2
    assert "Code-switch recovery dropped words: unknown_language" in caplog.text
    assert "Mm" not in caplog.text
    assert degraded == [1]


@pytest.mark.asyncio
async def test_zero_length_recovered_edge_word_is_discarded_before_labeling(monkeypatch):
    pcm = _voiced(_CODE_SWITCHED)
    script = {
        round(3.5 * SAMPLE_RATE): _KO_PRIMARY,
        round(1.05 * SAMPLE_RATE): [],
        round(1.0 * SAMPLE_RATE): _words((" uh", 0.0, 0.0), (" Thank", 0.1, 0.4), (" you.", 0.4, 0.7)),
    }
    interpreter, client = _scripted_interpreter(
        monkeypatch, script, _labels("ko", "ko", "en", "en"),
    )

    spans = await interpreter.transcribe(pcm)

    user_words = json.loads(client.chat.completions.calls[0]["messages"][1]["content"])
    assert [word["word"] for word in user_words] == [" 오늘", " 시작합니다.", " Thank", " you."]
    assert [(span.language, span.text) for span in spans] == [
        ("ko", "오늘 시작합니다."), ("en", "Thank you."),
    ]


@pytest.mark.asyncio
async def test_recovered_words_breaking_span_building_fall_back_to_primary_spans(monkeypatch, caplog):
    degraded = _bind_degraded_counter()
    pcm = _voiced(_CODE_SWITCHED)
    # A short recovered word right at the gap edge, labeled differently from the
    # primary word it touches, makes an empty language group once rounded.
    script = {
        round(3.5 * SAMPLE_RATE): _KO_PRIMARY,
        round(1.05 * SAMPLE_RATE): [],
        round(1.0 * SAMPLE_RATE): _words((" uh", 0.0, 0.00002), (" Thank", 0.1, 0.4)),
    }
    monkeypatch.setattr(openai_timed, "_MIN_RECOVERED_WORD_SECONDS", 0.0)
    interpreter, client = _scripted_interpreter(
        monkeypatch, script, _labels("ko", "ko", "en", "ko"),
    )

    spans = await interpreter.transcribe(pcm)

    assert _span_tuples(spans) == _KO_SPANS
    assert _recovery_degraded(caplog, "empty_language_group")
    assert len(client.chat.completions.calls) == 1
    assert len(await _prepare_all(pcm, spans)) == 1
    assert degraded == [1]


@pytest.mark.asyncio
async def test_primary_word_labeled_unknown_joins_the_preceding_language(monkeypatch):
    pcm = _voiced(_CODE_SWITCHED)
    script = {
        round(3.5 * SAMPLE_RATE): _KO_PRIMARY,
        round(1.05 * SAMPLE_RATE): [],
        round(1.0 * SAMPLE_RATE): _words((" Thank", 0.1, 0.4)),
    }
    interpreter, _ = _scripted_interpreter(
        monkeypatch, script, _labels("ko", "unknown", "en"),
    )

    spans = await interpreter.transcribe(pcm)

    assert [span.language for span in spans] == ["ko", "en"]
    assert len(await _prepare_all(pcm, spans)) == 2


@pytest.mark.asyncio
async def test_utterance_with_only_unknown_words_has_no_captions(monkeypatch):
    words = [{"word": " Hmm", "start": 0.1, "end": 0.5}]
    interpreter, _ = _interpreter(monkeypatch, words, _labels("unknown"))
    assert await interpreter.transcribe(_voiced([(0.0, 1.0, True)])) == []


@pytest.mark.asyncio
async def test_primary_only_span_failure_is_not_masked(monkeypatch):
    words = [{"word": " a", "start": 0.0, "end": 0.0}, {"word": " b", "start": 0.1, "end": 0.5}]
    interpreter, client = _interpreter(monkeypatch, words, _labels("en", "ko"))

    with pytest.raises(TimedAudioError) as error:
        await interpreter.transcribe(b"\x00\x00" * SAMPLE_RATE)
    assert error.value.code == "empty_language_group"
    assert len(client.audio.transcriptions.calls) == 1


@pytest.mark.asyncio
async def test_stretched_last_word_is_bounded_and_its_dropped_tail_recovered(monkeypatch):
    pcm = _voiced(_CODE_SWITCHED[:4] + [(2.58, 3.5, True)])
    script = {
        # whisper keeps the opening phrases and stretches the last word to chunk end.
        round(3.5 * SAMPLE_RATE): _words(
            (" Welcome", 0.0, 1.0), (" 오늘", 1.05, 1.6), (" 시작합니다.", 1.6, 3.5),
        ),
        round(1.0 * SAMPLE_RATE): _words((" Thank", 0.1, 0.4), (" you.", 0.4, 0.9)),
    }
    interpreter, client = _scripted_interpreter(
        monkeypatch, script, _labels("en", "ko", "ko", "en", "en"),
    )

    spans = await interpreter.transcribe(pcm)

    assert client.audio.transcriptions.calls[1] == pcm[round(2.5 * SAMPLE_RATE) * 2:]
    assert [(span.language, span.start_sample, span.end_sample) for span in spans] == [
        ("en", 0, round(1.0 * SAMPLE_RATE)),
        ("ko", round(1.0 * SAMPLE_RATE), round(2.5 * SAMPLE_RATE)),
        ("en", round(2.5 * SAMPLE_RATE), round(3.5 * SAMPLE_RATE)),
    ]


@pytest.mark.parametrize(
    ("words", "pauses", "expected"),
    [
        # No pause inside the stretched word: keep the last/first second of it.
        ([(0.0, 2.5), (2.5, 3.0)], [], [(1.5, 2.5), (2.5, 3.0)]),
        ([(0.0, 0.5), (0.5, 3.0)], [], [(0.0, 0.5), (0.5, 1.5)]),
        # A single word is both first and last: its start moves to the latest pause...
        ([(0.0, 3.0)], [(0.8, 1.0), (2.0, 2.2)], [(2.2, 3.0)]),
        # ...and when still too long, its end is bounded from the new start.
        ([(0.0, 3.0)], [(0.4, 0.5)], [(0.5, 1.5)]),
        # A single word without pauses keeps the first second after its start trim.
        ([(0.0, 3.0)], [], [(2.0, 3.0)]),
        # Words at most one second long are never changed.
        ([(0.0, 1.0), (1.0, 2.0)], [(0.4, 0.5)], [(0.0, 1.0), (1.0, 2.0)]),
    ],
    ids=[
        "first-no-pause", "last-no-pause", "single-word-pauses", "single-word-both-edges",
        "single-word-no-pause", "short",
    ],
)
def test_bound_stretched_edges_branches(words, pauses, expected):
    bounded = openai_timed._bound_stretched_edges(
        [openai_timed._Word("w", start, end) for start, end in words], pauses,
    )
    assert [(word.start, word.end) for word in bounded] == pytest.approx(expected)


@pytest.mark.asyncio
async def test_first_request_failure_sends_no_recovery_requests(monkeypatch):
    pcm = _voiced(_CODE_SWITCHED)
    interpreter, client = _scripted_interpreter(
        monkeypatch, {round(3.5 * SAMPLE_RATE): RuntimeError("down")}, _labels("en"),
    )

    with pytest.raises(TimedAudioError) as error:
        await interpreter.transcribe(pcm)

    assert error.value.code == "transcription_failed"
    assert len(client.audio.transcriptions.calls) == 1


@pytest.mark.asyncio
async def test_prepare_segments_routes_original_bytes_and_translated_tts_by_language():
    pcm = bytes(range(64))
    spans = [
        TimedSpan(2, 6, "en", "Hello."),
        TimedSpan(10, 14, "ko", "안녕하세요."),
    ]
    provider = _Provider()

    prepared = [
        segment
        async for segment in prepare_segments(pcm, spans, provider, first_sequence=17)
    ]

    assert [segment.sequence for segment in prepared] == [17, 18]
    assert all(isinstance(segment, PreparedSegment) for segment in prepared)
    assert prepared[0].span is spans[0]
    assert prepared[0].texts == {"en": "Hello.", "ko": "translated"}
    assert prepared[0].audio == {"en": pcm[4:12], "ko": b"\x01\x00\x02\x00"}
    assert prepared[1].texts == {"ko": "안녕하세요.", "en": "translated"}
    assert prepared[1].audio == {"ko": pcm[20:28], "en": b"\x01\x00\x02\x00"}
    assert all(segment.audio_errors == {} for segment in prepared)
    assert all(segment.sample_rate == SAMPLE_RATE for segment in prepared)
    assert provider.translate_calls == [("Hello.", "ko"), ("안녕하세요.", "en")]


@pytest.mark.asyncio
async def test_reversed_provider_completion_never_reorders_emission():
    completion_order: list[str] = []

    class ReversedProvider(_Provider):
        async def synthesize(self, text: str, language: str) -> bytes:
            if language == "ko":
                await asyncio.sleep(0.03)
            completion_order.append(language)
            return b"\x01\x00"

    pcm = b"\x00\x00" * 12
    spans = [TimedSpan(0, 4, "en", "first"), TimedSpan(5, 9, "ko", "second")]
    prepared = [
        segment
        async for segment in prepare_segments(pcm, spans, ReversedProvider(), first_sequence=30)
    ]

    assert completion_order == ["en", "ko"]
    assert [segment.sequence for segment in prepared] == [30, 31]
    assert [segment.span.text for segment in prepared] == ["first", "second"]


@pytest.mark.asyncio
async def test_tts_failure_preserves_translated_text_and_original_audio_as_gap():
    class FailedTTS(_Provider):
        async def synthesize(self, text: str, language: str) -> bytes:
            raise TimeoutError("private provider detail must not escape")

    pcm = b"\x12\x34" * 10
    span = TimedSpan(1, 5, "ko", "원문")
    segment = anext(prepare_segments(pcm, [span], FailedTTS()))
    prepared = await segment

    assert prepared.texts == {"ko": "원문", "en": "translated"}
    assert prepared.audio["ko"] == pcm[2:10]
    assert prepared.audio["en"] is None
    assert prepared.audio_errors == {"en": "tts_timeout"}
    assert "private provider detail" not in str(prepared.audio_errors)


@pytest.mark.asyncio
async def test_translation_failure_is_explicit_and_does_not_emit_success():
    class FailedTranslation(_Provider):
        async def translate(self, text: str, language: str, context=()) -> str:
            raise RuntimeError("provider internals")

    generator = prepare_segments(
        b"\x00\x00" * 4,
        [TimedSpan(0, 2, "en", "hello")],
        FailedTranslation(),
    )
    with pytest.raises(TimedAudioError) as error:
        await anext(generator)
    assert error.value.code == "translation_failed"


@pytest.mark.asyncio
async def test_unknown_language_and_bad_span_boundaries_are_rejected_before_provider_calls():
    pcm = b"\x00\x00" * 20
    provider = _Provider()

    with pytest.raises(TimedAudioError) as error:
        await anext(
            prepare_segments(pcm, [TimedSpan(0, 2, "unknown", "unclear")], provider)
        )
    assert error.value.code == "unknown_language"

    invalid = [
        [TimedSpan(0, 5, "en", "first"), TimedSpan(0, 5, "ko", "duplicate")],
        [TimedSpan(5, 9, "en", "later"), TimedSpan(2, 4, "ko", "backward")],
        [TimedSpan(19, 21, "en", "outside")],
    ]
    expected = ["spans_overlap", "spans_overlap", "span_out_of_bounds"]
    for bad_spans, code in zip(invalid, expected, strict=True):
        with pytest.raises(TimedAudioError) as error:
            await anext(prepare_segments(pcm, bad_spans, provider))
        assert error.value.code == code
    assert provider.translate_calls == []


@pytest.mark.asyncio
async def test_tts_output_over_thirty_seconds_is_a_gap_not_wrong_language_audio():
    class TooLongTTS(_Provider):
        async def synthesize(self, text: str, language: str) -> bytes:
            return b"\x00\x00" * (SAMPLE_RATE * (MAX_TTS_SECONDS + 1))

    pcm = b"\x56\x78" * 4
    prepared = await anext(
        prepare_segments(pcm, [TimedSpan(0, 2, "en", "hello")], TooLongTTS())
    )
    assert prepared.texts["ko"] == "translated"
    assert prepared.audio["ko"] is None
    assert prepared.audio["en"] == pcm[:4]
    assert prepared.audio_errors == {"ko": "tts_output_too_long"}


@pytest.mark.asyncio
async def test_prepare_segments_rejects_oversized_individual_input_span():
    pcm = b"\x00\x00" * (SAMPLE_RATE * (MAX_INPUT_SECONDS + 1))
    generator = prepare_segments(
        pcm,
        [TimedSpan(0, len(pcm) // 2, "en", "too long")],
        _Provider(),
    )
    with pytest.raises(TimedAudioError) as error:
        await anext(generator)
    assert error.value.code == "invalid_span"


@pytest.mark.asyncio
async def test_transcribe_returns_no_spans_for_an_utterance_without_words(monkeypatch):
    interpreter, client = _interpreter(monkeypatch, [], _labels())
    assert await interpreter.transcribe(b"\x10\x20" * SAMPLE_RATE) == []
    assert not client.chat.completions.calls  # No labelling call for an empty utterance.


_MIXED_WORDS = [
    {"word": " Hello", "start": 0.0, "end": 0.3},
    {"word": " there", "start": 0.3, "end": 0.5},
    {"word": " 운영", "start": 0.6, "end": 0.8},
    {"word": " 기용", "start": 0.8, "end": 0.95},
]


def _accurate_interpreter(monkeypatch, words, labels: str, text):
    interpreter, client = _interpreter(monkeypatch, words, labels)
    client.audio.transcriptions.text = text
    return interpreter, client


@pytest.mark.asyncio
async def test_single_language_span_takes_the_accurate_transcript(monkeypatch):
    words = [{"word": " 운영", "start": 0.0, "end": 0.4}, {"word": " 기용", "start": 0.4, "end": 0.9}]
    interpreter, client = _accurate_interpreter(
        monkeypatch, words, _labels("ko", "ko"), "운영 비용을 줄였습니다.",
    )
    pcm = b"\x10\x20" * SAMPLE_RATE

    spans = await interpreter.transcribe(pcm, vocabulary=("Airflow",))

    assert _span_tuples(spans) == [("ko", "운영 비용을 줄였습니다.", 0, SAMPLE_RATE)]
    (request,) = client.audio.transcriptions.text_calls
    assert request["response_format"] == "text"
    assert request["prompt"] == "Glossary: Airflow."
    assert "language" not in request
    _, wav_payload, _ = request["file"]
    with wave.open(BytesIO(wav_payload), "rb") as source:
        assert source.readframes(source.getnframes()) == pcm


@pytest.mark.asyncio
async def test_code_switched_chunks_keep_whisper_text(monkeypatch):
    # gpt-4o-transcribe translates or drops the minority language of mixed speech.
    interpreter, _ = _accurate_interpreter(
        monkeypatch, _MIXED_WORDS, _labels("en", "en", "ko", "ko"), "와주셔서 감사합니다. 운영 비용.",
    )

    spans = await interpreter.transcribe(b"\x10\x20" * SAMPLE_RATE)

    assert [(span.language, span.text) for span in spans] == [("en", "Hello there"), ("ko", "운영 기용")]


@pytest.mark.asyncio
@pytest.mark.parametrize(("language", "text"), [
    ("ko", "We cut operating costs."),         # translated into English
    ("en", "운영 비용을 줄였습니다."),          # translated into Korean
    ("en", "1234"),                           # no English letters at all
])
async def test_accurate_text_in_the_wrong_script_keeps_whisper_text(monkeypatch, caplog, language, text):
    words = [{"word": " heard", "start": 0.0, "end": 0.9}]
    interpreter, _ = _accurate_interpreter(monkeypatch, words, _labels(language), text)

    spans = await interpreter.transcribe(b"\x10\x20" * SAMPLE_RATE)

    assert [(span.language, span.text) for span in spans] == [(language, "heard")]
    assert "Accurate transcript unavailable, keeping whisper text: script_mismatch" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [RuntimeError("api down"), "", " ... ", "Glossary: Airflow."])
async def test_unusable_accurate_transcript_keeps_whisper_text(monkeypatch, caplog, text):
    words = [{"word": " 운영", "start": 0.0, "end": 0.4}, {"word": " 기용", "start": 0.4, "end": 0.9}]
    interpreter, _ = _accurate_interpreter(monkeypatch, words, _labels("ko", "ko"), text)

    spans = await interpreter.transcribe(b"\x10\x20" * SAMPLE_RATE, vocabulary=("Airflow",))

    assert [(span.language, span.text) for span in spans] == [("ko", "운영 기용")]
    assert "Accurate transcript unavailable, keeping whisper text" in caplog.text


@pytest.mark.asyncio
async def test_chunks_whisper_trimmed_as_noise_keep_whisper_text(monkeypatch, caplog):
    # The text model has no silence scores: it would caption the noise whisper dropped.
    words = [
        {"word": " 안녕하세요", "start": 0.0, "end": 0.5},
        {"word": " 자막", "start": 0.6, "end": 0.8},
        {"word": " 제공", "start": 0.8, "end": 1.0},
    ]
    interpreter, client = _accurate_interpreter(
        monkeypatch, words, _labels("ko"), "안녕하세요 시청해 주셔서 감사합니다",
    )
    client.audio.transcriptions.response = SimpleNamespace(
        words=words,
        segments=[_text_segment(0.0, 0.5, " 안녕하세요"), _text_segment(0.6, 1.0, " 자막 제공")],
    )

    spans = await interpreter.transcribe(b"\x10\x20" * SAMPLE_RATE)

    assert [(span.language, span.text) for span in spans] == [("ko", "안녕하세요")]


@pytest.mark.asyncio
async def test_accurate_text_far_longer_than_whisper_keeps_whisper_text(monkeypatch, caplog):
    words = [{"word": " 네", "start": 0.0, "end": 0.9}]
    interpreter, _ = _accurate_interpreter(
        monkeypatch, words, _labels("ko"), "네 그리고 다음 슬라이드로 넘어가 보겠습니다",
    )

    spans = await interpreter.transcribe(b"\x10\x20" * SAMPLE_RATE)

    assert [(span.language, span.text) for span in spans] == [("ko", "네")]
    assert "keeping whisper text: longer_than_speech" in caplog.text


@pytest.mark.asyncio
async def test_accurate_transcript_timeout_keeps_whisper_text(monkeypatch, caplog):
    monkeypatch.setattr(openai_timed, "_TRANSCRIBE_DEADLINE_SECONDS", 1.3)
    words = [{"word": " 운영", "start": 0.0, "end": 0.4}]

    async def never():
        await asyncio.sleep(60)

    interpreter, _ = _accurate_interpreter(monkeypatch, words, _labels("ko"), never)

    spans = await interpreter.transcribe(b"\x10\x20" * SAMPLE_RATE)

    assert [(span.language, span.text) for span in spans] == [("ko", "운영")]
    assert "text_transcription_timeout" in caplog.text


@pytest.mark.asyncio
async def test_whisper_gate_drops_speechless_chunks_even_when_the_text_model_hears_words(monkeypatch):
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow_text():
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    interpreter, _ = _accurate_interpreter(monkeypatch, [], _labels(), slow_text)

    assert await interpreter.transcribe(b"\x10\x20" * SAMPLE_RATE) == []
    assert cancelled.is_set() or not started.is_set()


@pytest.mark.asyncio
async def test_caption_translation_sends_context_separately_from_the_utterance(monkeypatch):
    from app.translation.providers import openai_text

    sent = []

    class _Stream:
        def __init__(self):
            self.done = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self.done:
                raise StopAsyncIteration
            self.done = True
            return SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="번역"))])

    async def create(**kwargs):
        sent.append(kwargs["messages"])
        return _Stream()

    translator = openai_text.OpenAITextTranslator("key")
    translator._client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    assert await translator.translate_caption("the scheduler", "ko", ["We use Airflow.", " "]) == "번역"
    assert await translator.translate_caption("hello", "ko") == "번역"
    with_context, without = sent
    assert with_context[1]["content"] == (
        "Preceding speech (context only, do not translate):\nWe use Airflow.\n\nCurrent utterance:\nthe scheduler"
    )
    assert "Translate only the current utterance" in with_context[0]["content"]
    assert without[1]["content"] == "hello"


def test_caption_glossary_instruction_and_vocabulary():
    from app.translation.glossary import caption_glossary_instruction, glossary_vocabulary

    assert caption_glossary_instruction([]) == ""
    entries = [{"term": "Airflow", "translation": ""}, {"term": "DAG", "translation": "대그"},
               {"term": "Task", "translation": "태스크"}]
    assert caption_glossary_instruction(entries) == (
        'Always render these terms with the given translation (in either direction): "DAG" -> "대그"; "Task" -> "태스크". '
        'Keep these names and terms exactly as written, untranslated: "Airflow".'
    )
    assert glossary_vocabulary(entries) == ["Airflow", "DAG", "대그", "Task", "태스크"]


@pytest.mark.asyncio
async def test_glossary_vocabulary_is_sent_as_the_recognition_prompt(monkeypatch):
    interpreter, client = _interpreter(monkeypatch, [{"word": " airflow", "start": 0.1, "end": 0.5}], _labels("en"))
    await interpreter.transcribe(_voiced([(0.0, 1.0, True)]), vocabulary=["Airflow", "대그"])
    await interpreter.transcribe(_voiced([(0.0, 1.0, True)]))
    prompts = [call.get("prompt") for call in client.audio.transcriptions.calls]
    # Gap-recovery requests of the same utterance carry the prompt as well.
    with_glossary = len(prompts) // 2
    assert prompts[:with_glossary] == ["Glossary: Airflow, 대그."] * with_glossary
    assert prompts[with_glossary:] == [None] * with_glossary


GLOSSARY_TERMS = ["Airflow", "Dag", "Airflow Korea User Group", "Airflow 한국 사용자 모임"]


@pytest.mark.parametrize(("heard", "kept"), [
    # Whisper reads the prompt back on quiet audio: the whole list, a labelled term, or a run of terms.
    ("Airflow, Dag, Airflow Korea User Group, Airflow 한국 사용자 모임.", ""),
    ("Glossary: Airflow.", ""),
    ("오늘은 Airflow Korea User Group, Airflow 한국 사용자 모임 소개입니다", "오늘은 소개입니다"),
    # Terms really said once, or two short terms in a row, are speech.
    ("Airflow Korea User Group에서 Airflow 이야기를 합니다", "Airflow Korea User Group에서 Airflow 이야기를 합니다"),
    ("Airflow Dag 만들기", "Airflow Dag 만들기"),
    ("Glossary 정리", "Glossary 정리"),
    # A transcript that is only glossary words is a piece of the prompt; a lone term stays.
    ("Korea User Group", ""),
    ("Airflow, Dag.", ""),
    ("사용자 모임", ""),
    ("Airflow.", "Airflow."),
    # A piece of an entry tacked onto speech in the other script is prompt; the
    # full term, a piece the next word continues, or same-script speech stays.
    ("이 프로젝트를 만들었대 Korea User Group", "이 프로젝트를 만들었대"),
    ("Korea User Group 오늘은 시작합니다", "오늘은 시작합니다"),
    ("We started it, 사용자 모임.", "We started it,"),
    ("이건 Airflow Korea User Group", "이건 Airflow Korea User Group"),
    ("Welcome to the Korea User Group", "Welcome to the Korea User Group"),
    ("저희는 한국 사용자 모임", "저희는 한국 사용자 모임"),
    # Word endings Whisper writes alone when a clip starts mid-word.
    ("tion 그래서 시작했습니다", "그래서 시작했습니다"),
    ("tion", ""),
    ("Integration matters", "Integration matters"),
    # A decoding loop keeps one copy; a word said twice stays.
    ("Airflow Airflow Airflow Airflow 시작", "Airflow 시작"),
    ("감사합니다 감사합니다 감사합니다", "감사합니다"),
    ("정말 정말 좋아요", "정말 정말 좋아요"),
    ("한국 사용자 모임 한국 사용자 모임 한국 사용자 모임 입니다", "한국 사용자 모임 입니다"),
])
def test_transcript_drops_glossary_prompt_echo_and_loops(heard, kept):
    assert openai_timed._clean_text(heard, GLOSSARY_TERMS) == kept


def test_loop_cleanup_applies_without_a_glossary():
    assert openai_timed._clean_text("yes yes yes yes", []) == "yes"


@pytest.mark.asyncio
async def test_transcribe_drops_prompt_echo_words(monkeypatch):
    native_words = _words(
        (" 오늘", 0.0, 0.3), (" Airflow,", 0.3, 0.5), (" Dag,", 0.5, 0.6),
        (" Airflow", 0.6, 0.7), (" Korea", 0.7, 0.8), (" User", 0.8, 0.9), (" Group", 0.9, 1.0),
    )
    interpreter, client = _interpreter(monkeypatch, native_words, _labels("ko"))
    spans = await interpreter.transcribe(_voiced([(0.0, 1.0, True)]), vocabulary=GLOSSARY_TERMS)

    assert [span.text for span in spans] == ["오늘"]
    sent = json.loads(client.chat.completions.calls[0]["messages"][1]["content"])
    assert [item["word"] for item in sent] == [" 오늘"]  # Echo words never reach labelling or translation.


@pytest.mark.asyncio
async def test_transcribe_returns_nothing_when_only_the_prompt_came_back(monkeypatch):
    native_words = _words((" Glossary:", 0.0, 0.3), (" Airflow.", 0.3, 0.6))
    interpreter, client = _interpreter(monkeypatch, native_words, _labels())
    assert await interpreter.transcribe(_voiced([(0.0, 1.0, True)]), vocabulary=GLOSSARY_TERMS) == []
    assert client.chat.completions.calls == []


def _text_segment(start: float, end: float, text: str, no_speech: float = 0.05, logprob: float = -0.3) -> dict:
    return {"start": start, "end": end, "text": text, "no_speech_prob": no_speech, "avg_logprob": logprob}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "segment",
    [
        _text_segment(0.5, 1.0, " 자막 제공 배경음악"),
        _text_segment(0.5, 1.0, " 한국어 자막 제공 및 영상 제공 및 협조해 주신 모든 분들께 감사드립니다"),
        _text_segment(0.5, 1.0, " 시청해 주셔서 감사합니다"),
        _text_segment(0.5, 1.0, " Thank you for watching!"),
        _text_segment(0.5, 1.0, " Thanks", no_speech=0.9, logprob=-1.4),
    ],
    ids=["subtitle-credit", "long-credit", "outro", "english-outro", "scored-silence"],
)
async def test_primary_transcript_drops_invented_or_silent_segments(monkeypatch, segment):
    words = [
        {"word": " Hello", "start": 0.0, "end": 0.2},
        {"word": " there", "start": 0.2, "end": 0.4},
        {"word": " 끝", "start": 0.6, "end": 0.9},
    ]
    interpreter, client = _interpreter(monkeypatch, words, _labels("en", "en"))
    client.audio.transcriptions.response = SimpleNamespace(
        words=words, segments=[_text_segment(0.0, 0.45, " Hello there"), segment],
    )

    spans = await interpreter.transcribe(b"\x10\x20" * SAMPLE_RATE)

    assert [span.text for span in spans] == ["Hello there"]


@pytest.mark.asyncio
async def test_real_thanks_and_missing_segments_are_kept(monkeypatch):
    words = [{"word": " 감사합니다", "start": 0.0, "end": 0.5}]
    interpreter, client = _interpreter(monkeypatch, words, _labels("ko"))
    client.audio.transcriptions.response = SimpleNamespace(words=words, segments=[_text_segment(0.0, 0.5, " 감사합니다")])
    assert [span.text for span in await interpreter.transcribe(b"\x10\x20" * SAMPLE_RATE)] == ["감사합니다"]

    client.audio.transcriptions.response = SimpleNamespace(words=words)
    assert [span.text for span in await interpreter.transcribe(b"\x10\x20" * SAMPLE_RATE)] == ["감사합니다"]


def test_draft_text_drops_sentences_with_invented_phrases():
    assert openai_timed._clean_text("오늘 발표를 시작합니다. 자막 제공 배경음악", ()) == "오늘 발표를 시작합니다."
    assert openai_timed._clean_text("감사합니다", ()) == "감사합니다"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("[Music] Hello everyone", "Hello everyone"),
        ("(박수) 오늘 발표를 시작합니다", "오늘 발표를 시작합니다"),
        ("Thank you (audience laughing) so much", "Thank you so much"),
        ("♪ ♪", ""),
        ("오늘 발표 ♪", "오늘 발표"),
        ("ご視聴ありがとうございました", ""),
        ("请不吝点赞 订阅 转发 打赏支持明镜与点点栏目", ""),
        ("Untertitel im Auftrag des ZDF, 2017", ""),
        ("Transcribed by ESO", ""),
        ("version 2.0 (beta) is out", "version 2.0 is out"),
    ],
)
def test_sound_captions_and_foreign_credits_are_dropped(text, expected):
    assert openai_timed._clean_text(text, ()) == expected


@pytest.mark.asyncio
async def test_annotation_only_segment_is_not_speech(monkeypatch):
    words = [
        {"word": " Hello", "start": 0.0, "end": 0.3},
        {"word": " Applause", "start": 0.5, "end": 0.9},
    ]
    interpreter, client = _interpreter(monkeypatch, words, _labels("en"))
    client.audio.transcriptions.response = SimpleNamespace(
        words=words, segments=[_text_segment(0.0, 0.4, " Hello"), _text_segment(0.5, 1.0, " [Applause]")],
    )

    spans = await interpreter.transcribe(b"\x10\x20" * SAMPLE_RATE)

    assert [span.text for span in spans] == ["Hello"]


def test_a_sentence_repeated_three_times_keeps_one_copy():
    sentence = "오늘 발표에 와 주셔서 정말 감사합니다"
    assert openai_timed._clean_text(" ".join([sentence] * 3), ()) == sentence
    assert openai_timed._clean_text(" ".join([sentence] * 2), ()) == " ".join([sentence] * 2)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("한국어 · 자막 제공 및 자막 제공 배달의민족", ""),
        ("오늘 발표를 시작합니다 자막 제공 배달의민족", "오늘 발표를 시작합니다"),
        ("Subtitle provided by Baedal Minjok.", ""),
        ("배달의민족 사례를 소개합니다. 시청해 주셔서 감사합니다.", "배달의민족 사례를 소개합니다."),
    ],
)
def test_credit_sentences_drop_from_the_phrase_to_the_sentence_end(text, expected):
    assert openai_timed._clean_text(text, ()) == expected


@pytest.mark.asyncio
async def test_credit_words_are_dropped_even_when_segments_miss_them(monkeypatch):
    words = [
        {"word": " 안녕하세요.", "start": 0.0, "end": 0.4},
        {"word": " 자막", "start": 0.5, "end": 0.6},
        {"word": " 제공", "start": 0.6, "end": 0.7},
        {"word": " 배달의민족", "start": 0.7, "end": 0.9},
    ]
    interpreter, client = _interpreter(monkeypatch, words, _labels("ko"))
    client.audio.transcriptions.response = SimpleNamespace(
        words=words, segments=[_text_segment(0.0, 1.0, " 안녕하세요.")],
    )

    spans = await interpreter.transcribe(b"\x10\x20" * SAMPLE_RATE)

    assert [span.text for span in spans] == ["안녕하세요."]


def _burst(voiced_seconds: float, total_seconds: float = 2.0) -> bytes:
    voiced = round(voiced_seconds * SAMPLE_RATE)
    return b"\x10\x20" * voiced + b"\0\0" * (round(total_seconds * SAMPLE_RATE) - voiced)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("voiced", "text", "kept"),
    [
        (0.25, " 네.", True),
        (0.25, " Yes.", True),
        (0.4, " 와 진짜요?", True),
        (0.5, " 감사합니다.", True),
        (0.3, " 한국어 자막 제공 및 자막 제공 배달의민족", False),
        (0.3, " Subtitle provided by Baedal Minjok.", False),
        (0.3, " 오늘은 날씨가 정말 좋네요 여러분", False),
    ],
)
async def test_short_replies_stay_but_sentences_longer_than_the_speech_are_dropped(monkeypatch, voiced, text, kept):
    words = [{"word": " " + part, "start": 0.0, "end": voiced} for part in text.split()]
    interpreter, _ = _interpreter(monkeypatch, words, _labels(*(["ko"] * len(words))))

    spans = await interpreter.transcribe(_burst(voiced))

    assert bool(spans) is kept
