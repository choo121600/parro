"""Offline checks for the opt-in stored-voice harness. No provider or LiveKit network I/O."""

from __future__ import annotations

import hashlib
import json
import math
import os
import struct
import wave
from pathlib import Path

import httpx2
import pytest
from openai import AsyncOpenAI, DefaultAsyncHttpxClient

from app.translation.timed import TimedAudioError
from tests import stored_voice as sv

LIVEKIT_ENV = {"LIVEKIT_API_KEY": "offline-key", "LIVEKIT_API_SECRET": "offline-secret-with-at-least-32-bytes"}
LIVE_ENV = {**LIVEKIT_ENV, sv.LIVE_AUTHORIZATION_ENV: "1", "OPENAI_API_KEY": "sk-offline-not-a-key"}


def write_wav(path: Path, *, frequency=300, seconds=1.0, rate=24000, channels=1, silence=0.2) -> str:
    voiced = int(rate * seconds)
    quiet = [0] * int(rate * silence)
    samples = quiet + [int(4000 * math.sin(2 * math.pi * frequency * i / rate)) for i in range(voiced)] + quiet
    with wave.open(str(path), "wb") as target:
        target.setnchannels(channels)
        target.setsampwidth(2)
        target.setframerate(rate)
        target.writeframes(b"".join(struct.pack("<h", value) * channels for value in samples))
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def corpus(tmp_path):
    names = ["room-a-en-ko-en.wav", "room-b-ko-en.wav", "room-c-en-ko.wav"]
    paths, hashes = [], []
    for index, name in enumerate(names):
        path = tmp_path / name
        hashes.append(write_wav(path, frequency=300 + 200 * index, seconds=1.0 + 0.1 * index))
        paths.append(str(path))
    transcript = tmp_path / "transcript.json"
    transcript.write_text(json.dumps({"files": {
        names[0]: ["en:Welcome everyone.", "ko:오늘 발표를 시작하겠습니다.", "en:Thank you."],
        names[1]: ["ko:안녕하세요, 두 번째 세션입니다.", "en:Our topic is open source."],
        names[2]: ["en:This is the workshop room.", "ko:질문은 언제든지 환영합니다."],
    }}, ensure_ascii=False), encoding="utf-8")
    return paths, hashes, str(transcript), tmp_path


def plan_kwargs(corpus, **overrides):
    paths, hashes, transcript, tmp_path = corpus
    values = dict(run=True, fixtures=paths, approved_sha256=hashes, provider_mode="mock", max_provider_calls=0,
                  livekit_url="ws://127.0.0.1:7880", report=str(tmp_path / "report.json"), transcript=transcript,
                  environment=LIVEKIT_ENV)
    values.update(overrides)
    return values


def test_mock_plan_is_valid_and_predicts_one_chunk_per_fixture(corpus):
    plan = sv.validate_plan(**plan_kwargs(corpus))
    described = plan.describe()
    assert [room["predicted_utterance_chunks"] for room in described["rooms"]] == [1, 1, 1]
    assert [room["expected_provider_calls"] for room in described["rooms"]] == [9, 7, 7]
    assert described["provider_calls"]["expected_total_without_retries"] == 23
    assert [room["max_recovery_stt_calls"] for room in described["rooms"]] == [3, 3, 3]
    assert described["provider_calls"]["max_total_without_retries"] == 32
    assert described["provider_calls"]["upper_bound_with_sdk_retries"] == 96


@pytest.mark.parametrize(("overrides", "code"), [
    ({"provider_mode": "live", "max_provider_calls": 60,
      "environment": {**LIVEKIT_ENV, "OPENAI_API_KEY": "sk-inherited"}}, "live_authorization_required"),
    ({"provider_mode": "live", "max_provider_calls": 60,
      "environment": {**LIVE_ENV, "OPENAI_API_KEY": "  "}}, "openai_key_required"),
    ({"provider_mode": "live", "max_provider_calls": 0, "environment": LIVE_ENV}, "invalid_provider_call_budget"),
    ({"provider_mode": "live", "max_provider_calls": 201, "environment": LIVE_ENV}, "invalid_provider_call_budget"),
    ({"max_provider_calls": 5}, "mock_mode_forbids_provider_budget"),
    ({"livekit_url": "wss://127.0.0.1:7880"}, "loopback_ws_livekit_url_required"),
    ({"livekit_url": "ws://livekit.example.com:7880"}, "loopback_ws_livekit_url_required"),
    ({"environment": {}}, "livekit_credentials_required"),
    ({"timeout_seconds": 5}, "invalid_timeout_bound"),
])
def test_plan_refusals(corpus, overrides, code):
    with pytest.raises(sv.HarnessError, match=f"^{code}$"):
        sv.validate_plan(**plan_kwargs(corpus, **overrides))


def test_live_plan_requires_exact_hash_and_three_fixtures(corpus):
    paths, hashes, _, _ = corpus
    live = {"provider_mode": "live", "max_provider_calls": 60, "environment": LIVE_ENV}
    assert sv.validate_plan(**plan_kwargs(corpus, **live)).max_provider_calls == 60
    with pytest.raises(sv.HarnessError, match="^exact_audio_fixture_approval_required$"):
        sv.validate_plan(**plan_kwargs(corpus, approved_sha256=[hashes[0], hashes[2], hashes[1]], **live))
    with pytest.raises(sv.HarnessError, match="^exactly_three_fixtures_and_hashes_required$"):
        sv.validate_plan(**plan_kwargs(corpus, fixtures=paths[:2], approved_sha256=hashes[:2], **live))
    with pytest.raises(sv.HarnessError, match="^distinct_fixtures_required$"):
        sv.validate_plan(**plan_kwargs(corpus, fixtures=[paths[0]] * 3, approved_sha256=[hashes[0]] * 3,
                                       transcript=None, **live))


def test_cli_refuses_inherited_key_without_authorization(corpus, monkeypatch, capsys):
    paths, hashes, transcript, tmp_path = corpus
    monkeypatch.setenv("OPENAI_API_KEY", "sk-inherited")
    monkeypatch.delenv(sv.LIVE_AUTHORIZATION_ENV, raising=False)
    for key, value in LIVEKIT_ENV.items():
        monkeypatch.setenv(key, value)
    argv = ["--run", "--provider-mode", "live", "--max-provider-calls", "60", "--livekit-url", "ws://127.0.0.1:7880",
            "--report", str(tmp_path / "r.json"), "--fixtures", *paths, "--approved-sha256", *hashes]
    assert sv.main(argv) == 2
    assert json.loads(capsys.readouterr().out)["failures"] == ["live_authorization_required"]
    assert not (tmp_path / "r.json").exists()


def test_cli_without_run_only_prints_plan(corpus, monkeypatch, capsys):
    paths, hashes, transcript, tmp_path = corpus
    for key, value in LIVEKIT_ENV.items():
        monkeypatch.setenv(key, value)
    assert sv.main(["--livekit-url", "ws://127.0.0.1:7880", "--report", str(tmp_path / "r.json"),
                    "--fixtures", *paths, "--approved-sha256", *hashes, "--transcript", transcript]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["mode"] == "plan" and printed["run_requested"] is False
    assert not (tmp_path / "r.json").exists()


@pytest.mark.parametrize(("options", "code"), [
    ({"rate": 16000}, "invalid_live_fixture_format"),
    ({"channels": 2}, "invalid_live_fixture_format"),
    ({"seconds": 7.4, "silence": 0.1}, "invalid_live_fixture_format"),  # 7.6 s > 7.5 s cap
    ({"rate": 24000, "seconds": 7.0, "silence": 0, "channels": 4}, "oversize_live_fixture"),
])
def test_fixture_rejections(corpus, options, code):
    _, hashes, _, tmp_path = corpus
    bad = tmp_path / "bad.wav"
    digest = write_wav(bad, **options)
    paths = [str(bad), *corpus[0][1:]]
    with pytest.raises(sv.HarnessError, match=f"^{code}$"):
        sv.validate_plan(**plan_kwargs(corpus, fixtures=paths, approved_sha256=[digest, *hashes[1:]], transcript=None))


async def test_budget_counts_sdk_retries_and_never_sends_the_refused_attempt():
    sent = []

    def handler(request):
        sent.append(request.url.path)
        return httpx2.Response(500, headers={"retry-after-ms": "1"}, json={"error": {"message": "x"}})

    budget = sv.ProviderBudget(2)
    http = DefaultAsyncHttpxClient(transport=sv.BudgetedTransport(httpx2.MockTransport(handler), budget, "interpreter"),
                                   trust_env=False, follow_redirects=False)
    client = AsyncOpenAI(api_key="sk-offline", max_retries=2, http_client=http)
    try:
        with pytest.raises(sv.ProviderBudgetExceeded):
            await client.audio.speech.create(model="gpt-4o-mini-tts", voice="alloy", input="hi", response_format="pcm")
    finally:
        await client.close()
    assert sent == ["/v1/audio/speech", "/v1/audio/speech"]
    report = budget.report()
    assert (report["attempted"], report["sent"], report["refused"]) == (3, 2, 1)
    assert report["endpoints"]["tts"]["responses"] == {"500": 2}


async def test_budget_rejects_foreign_targets_before_sending():
    sent = []
    transport = sv.BudgetedTransport(httpx2.MockTransport(lambda request: sent.append(1)), sv.ProviderBudget(5), "x")
    with pytest.raises(sv.ProviderTargetRejected):
        await transport.handle_async_request(httpx2.Request("POST", "https://api.openai.com.evil.test/v1/audio/speech"))
    with pytest.raises(sv.ProviderTargetRejected):
        await transport.handle_async_request(httpx2.Request("POST", "http://api.openai.com/v1/audio/speech"))
    assert sent == []
    with pytest.raises(sv.HarnessError, match="^invalid_provider_call_budget$"):
        sv.ProviderBudget(201)


async def test_real_interpreter_clients_are_replaced_and_share_one_budget():
    from app.translation.providers.openai_text import OpenAITextTranslator
    from app.translation.providers.openai_timed import OpenAITimedInterpreter

    sent = []

    def handler(request):
        sent.append(request.url.path)
        return httpx2.Response(200, content=b"\x01\x00" * 480, headers={"content-type": "audio/pcm"})

    interpreter = OpenAITimedInterpreter("sk-offline")
    question = OpenAITextTranslator("sk-offline")
    budget = sv.ProviderBudget(1)
    clients = await sv.install_provider_budget(interpreter, budget, question_translator=question,
                                               transport_factory=lambda: httpx2.MockTransport(handler))
    try:
        assert len(clients) == 3
        assert interpreter._client.max_retries == 2 and str(interpreter._client.base_url) == "https://api.openai.com/v1/"
        assert await interpreter.synthesize("hello", "en") == b"\x01\x00" * 480
        with pytest.raises(TimedAudioError) as refused:
            await interpreter.synthesize("again", "ko")
        assert refused.value.code == "tts_failed"
        with pytest.raises(sv.ProviderBudgetExceeded):
            await question._client.chat.completions.create(model="gpt-4o-mini", messages=[{"role": "user", "content": "q"}])
    finally:
        await interpreter.close()
        await question.close()
    assert sent == ["/v1/audio/speech"]
    report = budget.report()
    assert report["endpoints"]["tts"] == {"attempted": 2, "sent": 1, "refused": 1, "responses": {"200": 1},
                                          "transport_errors": {}}
    assert report["endpoints"]["question_language_labeling"]["refused"] == 1


def make_listener(now):
    receipt = sv.Receipt(0, "room-a", "en")
    return sv.VoiceListener(sv.DriverConfig("http://127.0.0.1:1", "ws://127.0.0.1:2", "sv-test"), receipt, None,
                            rtc_enabled=False, clock=lambda: now[0])


def test_unsubscribe_after_room_settled_is_informational_but_before_is_a_failure():
    now = [10.0]
    settled = make_listener(now)
    settled.record({"type": "caption", "room_id": "room-a", "sequence": 0, "text": "hi", "source_language": "en",
                    "generation": 1, "confirmed": True, "source_start": 0, "source_end": 10}, 10.5)
    settled.close_window(12.0)
    now[0] = 15.0  # teardown stop command unpublishes the room's tracks
    settled.fail("selected_track_unsubscribed")
    report = sv._listener_report(settled, 1.0, 4.0)
    assert settled.receipt.failure is None and report["failure"] is None
    assert report["failure_events"] == [{"code": "selected_track_unsubscribed", "received_offset_seconds": 14.0,
                                         "after_completion": True}]
    assert (report["caption_count"], report["timeline_count"], report["gap_count"]) == (1, 0, 0)

    playing = make_listener(now)
    now[0] = 6.0  # mid-playout loss, before the room settled
    playing.fail("selected_track_unsubscribed")
    playing.close_window(12.0)
    playing.fail("caption_stream_ended")
    assert playing.receipt.failure == "selected_track_unsubscribed"
    assert [event["after_completion"] for event in playing.failure_events] == [False, True]

    closing = make_listener(now)
    closing.closing = True
    closing.fail("selected_track_unsubscribed")
    assert closing.receipt.failure is None and closing.failure_events == []


class FakePublisher:
    instances = []

    def __init__(self, url, key, secret, room_id):
        self.room_id = room_id
        self.offsets = {"en": 0, "ko": 0}
        self.closed = False
        self.instances.append(self)

    def reset(self):
        pass

    async def publish(self, language, pcm, guard):
        await guard()
        start = self.offsets[language]
        self.offsets[language] = start + len(pcm) // 2
        return {"start_sample": start, "end_sample": self.offsets[language]}

    async def close(self):
        self.closed = True


async def test_mock_three_room_run_end_to_end(corpus, monkeypatch):
    import app.rooms.runtime as runtime

    FakePublisher.instances = []
    monkeypatch.setattr(runtime, "LiveKitPublisher", FakePublisher)
    monkeypatch.setenv("OPENAI_API_KEY", "")
    before = {key: os.environ.get(key) for key in ("PARRO_PUBLIC_URL", "PARRO_DB_PATH", "LIVEKIT_URL", "OPENAI_API_KEY")}
    plan = sv.validate_plan(**plan_kwargs(corpus, timeout_seconds=60, no_rtc=True))

    report = await sv.run_harness(plan)

    assert {key: os.environ.get(key) for key in before} == before
    assert report["failures"] == [], json.dumps([{k: v for k, v in room.items() if k != "expected_segments"}
                                                 for room in report["rooms"]], ensure_ascii=False)[:6000]
    assert report["failures"] == [] and report["cleanup_failures"] == [] and report["orphan_tasks"] == []
    assert report["success"] is True and report["expectations_met"] is True
    assert report["cross_room_isolation"] is True
    assert report["provider_budget"]["network_attempts"] == 0
    assert report["provider_stages"]["interpreter"] == "TranscriptMockInterpreter"
    assert report["provider_stages"]["stages"]["transcribe"]["calls"] == 3
    assert report["provider_stages"]["stages"]["translate"]["calls"] == 7
    assert len({room["room_id"] for room in report["rooms"]}) == 3
    expected = [["en", "ko", "en"], ["ko", "en"], ["en", "ko"]]
    for room, languages in zip(report["rooms"], expected, strict=True):
        assert room["completion"] == "settled" and room["errors"] == []
        assert room["received_source_languages"] == languages
        assert room["isolation"]["content"]["violations"] == []
        for language in ("en", "ko"):
            listener = room["listeners"][language]
            assert len(listener["captions"]) == listener["caption_count"] == len(room["expected_segments"])
            assert listener["timeline_count"] == listener["caption_count"] and listener["failure_events"] == []
            assert listener["timeline_ordered"] and listener["all_captions_played"]
            assert listener["timeline_audio_seconds"]["original"] > 0
            assert listener["timeline_audio_seconds"]["translated"] > 0
            assert listener["first_translated_audio"] is not None
    assert report["latency_seconds"]["first_caption"]["count"] == 3
    assert all(publisher.closed for publisher in FakePublisher.instances)
    assert json.loads(plan.report_path.read_text(encoding="utf-8"))["run_id"] == report["run_id"]
    assert report["app"]["port"] not in sv.FORBIDDEN_PORTS


def test_recovery_call_prediction_matches_the_interpreter_cap():
    from app.translation.providers import openai_timed

    assert sv.MAX_RECOVERY_STT_CALLS_PER_CHUNK == openai_timed._MAX_RECOVERY_REQUESTS
