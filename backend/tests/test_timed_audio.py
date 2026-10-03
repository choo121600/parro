"""Key-independent tests for timed bilingual PCM segment preparation."""

from __future__ import annotations

import asyncio
import json
import math
import wave
from io import BytesIO
from types import SimpleNamespace

import pytest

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

    async def translate(self, text: str, language: str) -> str:
        self.translate_calls.append((text, language))
        return self.translated

    async def synthesize(self, text: str, language: str) -> bytes:
        self.synthesize_calls.append((text, language))
        return self.audio


class _FakeTranscriptions:
    def __init__(self, response) -> None:
        self.response = response
        self.calls: list[dict] = []

    async def create(self, **kwargs):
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
    def __init__(self, api_key: str) -> None:
        self.api_key = api_key

    async def translate_to(self, text: str, language: str) -> str:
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
    assert request["timestamp_granularities"] == ["word"]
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
        [
            {"word": " first", "start": 0.1, "end": 0.4},
            {"word": " duplicate", "start": 0.1, "end": 0.4},
        ],
        [
            {"word": " later", "start": 0.4, "end": 0.6},
            {"word": " backwards", "start": 0.2, "end": 0.3},
        ],
        [{"word": " outside", "start": 0.1, "end": 1.1}],
        [{"word": " nonfinite", "start": 0.0, "end": math.nan}],
    ],
    ids=["duplicate-interval", "backward-interval", "out-of-bounds", "nonfinite"],
)
async def test_transcribe_rejects_fake_or_invalid_native_timestamps(monkeypatch, words):
    interpreter, _ = _interpreter(monkeypatch, words, _labels(*(["en"] * len(words))))

    with pytest.raises(TimedAudioError) as error:
        await interpreter.transcribe(b"\x00\x00" * SAMPLE_RATE)

    assert error.value.code == "invalid_timestamps"


@pytest.mark.asyncio
async def test_transcribe_rejects_model_authored_timing_and_misaligned_label_indexes(monkeypatch):
    word = [{"word": " hello", "start": 0.0, "end": 0.4}]
    response = json.dumps({"labels": [{"index": 0, "language": "en", "start": 0.0, "end": 1.0}]})
    interpreter, client = _interpreter(monkeypatch, word, response)

    with pytest.raises(TimedAudioError) as error:
        await interpreter.transcribe(b"\x00\x00" * SAMPLE_RATE)

    assert error.value.code == "invalid_language_labels"
    schema = client.chat.completions.calls[0]["response_format"]["json_schema"]["schema"]
    label_fields = schema["properties"]["labels"]["items"]["properties"]
    assert set(label_fields) == {"index", "language"}

    bad_indexes = _labels("en", "ko")
    interpreter, _ = _interpreter(monkeypatch, word, bad_indexes)
    with pytest.raises(TimedAudioError) as error:
        await interpreter.transcribe(b"\x00\x00" * SAMPLE_RATE)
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
        async def translate(self, text: str, language: str) -> str:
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
