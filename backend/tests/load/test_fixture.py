"""Offline fixture, real-router and bounded-provider contracts; no SFU or AI."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import wave
from dataclasses import replace

import httpx
import numpy as np
import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.events import repo
from app.translation.timed import prepare_segments
from tests.load import (
    MarkerError, classify_tone, decode_mock_marker, encode_mock_marker,
    mock_source_pcm, sine_pcm, tone_expectations,
)
from tests.load.app import (
    InstrumentedTimedProvider, LoadAppConfigError, LoadAppSettings,
    MockTimedInterpreter, ProviderCallBudgetExceeded, ProviderTargetRejected,
    ProviderTelemetry, _BudgetedAsyncTransport, _OutboundRequestBudget,
    _live_interpreter, create_load_app, settings_from_environment,
    validate_app_settings,
    _fixture_sha256,
)


@pytest.fixture(scope="module")
def settings():
    return LoadAppSettings(
        provider_mode="mock", run_id="offline-fixture-run", source_language="en",
        api_origin="http://testserver", livekit_url="ws://media.invalid",
        livekit_public_url="wss://public-media.invalid", livekit_api_key="fixture-key",
        livekit_api_secret="fixture-only-secret-at-least-thirty-two-bytes",
        admin_username="fixture-admin", admin_password_hash=PasswordHasher().hash("fixture-password"),
    )


async def login(client):
    response = await client.post("/api/admin/login", json={
        "username": "fixture-admin", "password": "fixture-password",
    })
    assert response.status_code == 200
    return {"X-Parro-Role": "admin", "X-CSRF-Token": response.json()["csrf_token"]}


@pytest.mark.asyncio
async def test_factory_uses_supplied_auth_origin_and_restores_environment(settings, monkeypatch):
    monkeypatch.setenv("PARRO_ADMIN_USERNAME", "unrelated-admin")
    monkeypatch.setenv("PARRO_ADMIN_PASSWORD_HASH", "unrelated-hash")
    monkeypatch.setenv("PARRO_PUBLIC_URL", "https://unrelated.invalid")
    monkeypatch.setenv("PARRO_DB_PATH", "/never/open/the/meetup.db")
    app = create_load_app(settings)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=settings.api_origin,
                                    headers={"Origin": settings.api_origin}) as client:
            assert (await client.get("/api/load-test/identity")).status_code == 403
            rejected = await client.post("/api/admin/login", headers={"Origin": "https://unrelated.invalid"},
                                        json={"username": "fixture-admin", "password": "fixture-password"})
            assert rejected.status_code == 403
            admin = await login(client)
            identity = (await client.get("/api/load-test/identity", headers=admin)).json()
            assert identity["run_id"] == settings.run_id
            assert identity["isolation"] == "fresh-in-memory-disposable"
            assert identity["api_origin"] == settings.api_origin
            assert len(identity["room_ids"]) == len(set(identity["room_ids"])) == 3
            assert identity["tone_expectations_hz"] == tone_expectations(identity["room_ids"])
            assert identity["source_language"] == "en"
            assert identity["listener_languages"] == ["en", "ko"]
            assert "join_token" not in identity
            for secret in (settings.admin_password_hash, settings.livekit_api_secret, "fixture-password"):
                assert secret not in json.dumps(identity)
            event = (await client.get(f"/api/events/{identity['event_id']}", headers=admin)).json()
            assert event["join_token"]
            telemetry = (await client.get("/api/load-test/telemetry", headers=admin)).json()
            assert event["join_token"] not in json.dumps(telemetry)
            assert telemetry["provider"]["provider_upstream_requests"] == 0
            assert "excludes" in telemetry["source_input_queue"]["scope"]
            conn, provider = app.state.db, app.state.audio.provider.provider
            watchdog, qna = app.state.source_watchdog_task, app.state.qna
    assert provider.closed
    assert watchdog.done() and qna._worker is None
    with pytest.raises(ValueError):
        await conn.execute("SELECT id FROM events")
    assert os.environ["PARRO_ADMIN_USERNAME"] == "unrelated-admin"
    assert os.environ["PARRO_PUBLIC_URL"] == "https://unrelated.invalid"
    assert os.environ["PARRO_DB_PATH"] == "/never/open/the/meetup.db"


@pytest.mark.asyncio
async def test_join_languages_csrf_cleanup_and_participant_ownership(settings):
    app = create_load_app(settings)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=settings.api_origin,
                                    headers={"Origin": settings.api_origin}) as client:
            admin = await login(client)
            identity = (await client.get("/api/load-test/identity", headers=admin)).json()
            event = (await client.get(f"/api/events/{identity['event_id']}", headers=admin)).json()
            joined = await client.post(f"/api/events/{event['id']}/join", json={
                "join_token": event["join_token"], "chosen_language": "ko",
            })
            assert joined.status_code == 200 and joined.json()["chosen_language"] == "ko"
            participant = joined.json()["participant_id"]
            audience = {"X-Parro-Role": "audience", "X-CSRF-Token": joined.json()["csrf_token"]}
            token = await client.post(f"/api/rooms/{identity['room_ids'][0]}/media-token", headers=audience, json={})
            assert token.status_code == 200
            from livekit.api import TokenVerifier
            grant = TokenVerifier(settings.livekit_api_key, settings.livekit_api_secret).verify(token.json()["token"]).video
            assert grant.can_subscribe and not grant.can_publish and not grant.can_publish_data
            assert grant.room == f"parro-{identity['room_ids'][0]}"
            assert (await client.get("/api/load-test/identity", headers=audience)).status_code == 403
            body = {"participant_ids": [participant]}
            for headers in ({"X-Parro-Role": "admin"}, {**admin, "Origin": "https://evil.invalid"}):
                assert (await client.post("/api/load-test/cleanup", headers=headers, json=body)).status_code == 403
            assert (await client.post("/api/load-test/cleanup", headers=admin,
                                      json={"participant_ids": ["not-owned"]})).status_code == 403
            assert (await client.post("/api/load-test/cleanup", headers=admin,
                                      json={"participant_ids": [participant, participant]})).status_code == 422
            cleaned = await client.post("/api/load-test/cleanup", headers=admin, json=body)
            assert cleaned.json() == {"audience_sessions_revoked": 1}
            assert (await client.get("/api/me?role=audience")).json()["authenticated"] is False
            assert (await client.post("/api/load-test/cleanup", headers=admin, json=body)).json() == {"audience_sessions_revoked": 0}
            cursor = await app.state.db.execute("SELECT COUNT(*) FROM participants")
            assert (await cursor.fetchone())[0] == 1  # revoke, never unsafe data deletion
            foreign = await repo.create_event(app.state.db, "not the fixture", "en", "ko")
            assert (await client.get("/api/load-test/identity", headers=admin)).status_code == 409
            assert (await client.post("/api/load-test/cleanup", headers=admin, json=body)).status_code == 409
            cursor = await app.state.db.execute("SELECT id FROM events WHERE id=?", (foreign["id"],))
            assert await cursor.fetchone() is not None


@pytest.mark.asyncio
async def test_overlapping_lifespans_rejected_and_instances_have_fresh_ids(settings):
    first, second = create_load_app(settings), create_load_app(settings)
    async with first.router.lifespan_context(first):
        room_ids = set(first.state.load_fixture["room_ids"])
        with pytest.raises(LoadAppConfigError, match="one isolated"):
            async with second.router.lifespan_context(second):
                raise AssertionError("must not activate overlapping credential environments")
    async with second.router.lifespan_context(second):
        assert room_ids.isdisjoint(second.state.load_fixture["room_ids"])


def _wav(path):
    with wave.open(str(path), "wb") as file:
        file.setnchannels(1)
        file.setsampwidth(2)
        file.setframerate(24000)
        file.writeframes(sine_pcm(480))


def test_server_fixture_hash_and_format_use_one_bounded_snapshot(tmp_path, monkeypatch):
    from pathlib import Path

    path = tmp_path / "approved.wav"
    _wav(path)
    raw = path.read_bytes()
    sizes = []

    class Snapshot(io.BytesIO):
        def read(self, size=-1):
            sizes.append(size)
            return super().read(size)

    monkeypatch.setattr(Path, "open", lambda *args, **kwargs: Snapshot(raw))
    assert _fixture_sha256(str(path)) == hashlib.sha256(raw).hexdigest()
    assert sizes == [1024 * 1024 + 1]


@pytest.mark.parametrize("case", ["oversize", "truncated", "partial", "invalid", "dc"])
def test_server_fixture_snapshot_rejects_oversize_or_incoherent_pcm(tmp_path, case):
    path = tmp_path / "input.wav"
    _wav(path)
    raw = path.read_bytes()
    if case == "oversize":
        raw = b"x" * (1024 * 1024 + 1)
    elif case == "truncated":
        raw = raw[:-2]
    elif case == "invalid":
        raw = b"invalid WAV"
    else:
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(24000)
            audio.writeframes(b"\x01" * 2401 if case == "partial" else b"\x20\x03" * 12000)
        raw = buffer.getvalue()
    path.write_bytes(raw)
    with pytest.raises(LoadAppConfigError):
        _fixture_sha256(str(path))


def test_server_fixture_hash_failure_is_safe(tmp_path, monkeypatch):
    import tests.load.app as fixture_app

    path = tmp_path / "fixture.wav"
    _wav(path)

    def fail(*args):
        raise RuntimeError("private hash detail")

    monkeypatch.setattr(fixture_app.hashlib, "sha256", fail)
    with pytest.raises(LoadAppConfigError, match="live WAV fixture cannot be hashed"):
        _fixture_sha256(str(path))


def test_live_bounds_allow_approved_long_run_but_never_default_live(settings, tmp_path):
    fixture = tmp_path / "consented.wav"
    _wav(fixture)
    live = replace(settings, provider_mode="live", live_provider_authorized=True,
                   openai_api_key="unused-offline-key", authorized_audio_fixture=str(fixture),
                   provider_call_budget=65536, max_active_source_seconds=1800)
    assert len(validate_app_settings(live)) == 64
    assert validate_app_settings(replace(live, provider_call_budget=6000))
    assert validate_app_settings(replace(live, max_active_source_seconds=2100))
    for field, value in (("provider_call_budget", 65537), ("provider_call_budget", 0),
                         ("provider_call_budget", True), ("max_active_source_seconds", 2101),
                         ("max_active_source_seconds", 0), ("live_provider_authorized", False),
                         ("authorized_audio_fixture", ""), ("openai_api_key", "")):
        with pytest.raises(LoadAppConfigError):
            validate_app_settings(replace(live, **{field: value}))
    with pytest.raises(LoadAppConfigError):
        create_load_app(settings_from_environment({}))
    for field, value in (("provider_call_budget", 1), ("live_provider_authorized", True),
                         ("source_language", "ja"), ("api_origin", "https://user:secret@example.org"),
                         ("api_origin", "https://example.org/path"), ("provider_mode", "production")):
        with pytest.raises(LoadAppConfigError):
            validate_app_settings(replace(settings, **{field: value}))


@pytest.mark.asyncio
async def test_both_provider_sdk_clients_use_same_exact_budget(settings, tmp_path, monkeypatch):
    fixture = tmp_path / "consented.wav"
    _wav(fixture)
    calls = []

    async def respond(request):
        calls.append(request.url.path)
        if request.url.path.endswith("transcriptions"):
            return httpx.Response(200, json={"text": "hello", "words": [{"word": "hello", "start": 0, "end": 0.5}]})
        if request.url.path.endswith("speech"):
            return httpx.Response(200, content=sine_pcm(720), headers={"content-type": "audio/pcm"})
        payload = json.loads(request.content)
        if payload.get("stream"):
            event = {"id": "offline", "object": "chat.completion.chunk", "created": 1,
                     "model": "offline", "choices": [{"index": 0, "delta": {"content": "번역"}, "finish_reason": None}]}
            return httpx.Response(200, content=f"data: {json.dumps(event, ensure_ascii=False)}\n\ndata: [DONE]\n\n".encode(),
                                  headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"labels":[{"index":0,"language":"en"}]}'}}]})

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(respond))
    live = replace(settings, provider_mode="live", live_provider_authorized=True, openai_api_key="offline-key",
                   authorized_audio_fixture=str(fixture), provider_call_budget=5)
    telemetry = ProviderTelemetry()
    provider = await _live_interpreter(live, telemetry)
    try:
        assert provider._client.max_retries == provider._translator._client.max_retries == 0
        await provider.transcribe(sine_pcm(480))
        assert await provider.translate("hello", "ko") == "번역"
        assert await provider.synthesize("번역", "ko")
        # whisper timing + gpt-4o-transcribe text, labels, translation, speech.
        # The two transcriptions run concurrently with labelling, so their order varies.
        assert sorted(calls) == ["/v1/audio/speech", "/v1/audio/transcriptions", "/v1/audio/transcriptions",
                                 "/v1/chat/completions", "/v1/chat/completions"]
        with pytest.raises(Exception):
            await provider.translate("cannot leave budget", "ko")
        assert telemetry.upstream_requests == len(calls) == 5
        assert telemetry.upstream_rejected == 1
    finally:
        await provider.close()
    assert provider._client.is_closed() and provider._translator._client.is_closed()


@pytest.mark.asyncio
async def test_transport_budget_is_atomic_shared_and_counts_failed_requests_and_sdk_retries():
    telemetry = ProviderTelemetry()
    budget = _OutboundRequestBudget(3, telemetry)
    actual = []

    async def failure(request):
        actual.append(request.url.path)
        await asyncio.sleep(0)
        return httpx.Response(500, json={"error": {"message": "private ignored detail"}})

    clients = [httpx.AsyncClient(transport=_BudgetedAsyncTransport(httpx.MockTransport(failure), budget)) for _ in range(2)]
    try:
        results = await asyncio.gather(*(clients[index % 2].post("https://api.openai.com/v1/test")
                                         for index in range(12)), return_exceptions=True)
        assert len(actual) == telemetry.upstream_requests == 3
        assert sum(isinstance(result, ProviderCallBudgetExceeded) for result in results) == 9
        with pytest.raises(ProviderTargetRejected):
            await clients[0].post("https://attacker.invalid/v1/test")
    finally:
        await asyncio.gather(*(client.aclose() for client in clients))

    from openai import AsyncOpenAI
    telemetry = ProviderTelemetry()
    budget = _OutboundRequestBudget(2, telemetry)
    actual.clear()
    sdk = AsyncOpenAI(api_key="offline", max_retries=2, http_client=httpx.AsyncClient(
        transport=_BudgetedAsyncTransport(httpx.MockTransport(failure), budget)))
    sdk._calculate_retry_timeout = lambda *args: 0
    try:
        with pytest.raises(Exception):
            await sdk.chat.completions.create(model="offline", messages=[{"role": "user", "content": "fixture"}])
        assert len(actual) == telemetry.upstream_requests == 2
        assert telemetry.upstream_rejected == 1
    finally:
        await sdk.close()


@pytest.mark.asyncio
async def test_immutable_room_language_sequence_context_survives_interleaved_preparation():
    rooms = ("room-a", "room-b", "room-c")
    tones = tone_expectations(rooms)
    provider = MockTimedInterpreter("offline-fixture-run", set(rooms), "en")

    async def prepare(room, sequence):
        pcm = mock_source_pcm("offline-fixture-run", room, "en", sequence, tones)
        spans = await provider.transcribe(pcm)
        await asyncio.sleep(0)
        result = [segment async for segment in prepare_segments(pcm, spans, provider, first_sequence=sequence)]
        return room, result[0]

    for sequence in (0, 1):
        results = await asyncio.gather(*(prepare(room, sequence) for room in rooms))
        for room, segment in results:
            assert segment.sequence == sequence
            for language in ("en", "ko"):
                context = json.loads(segment.texts[language])
                assert (context["room_id"], context["sequence"], context["language"]) == (room, sequence, language)
                assert classify_tone(segment.audio[language], tones) == (room, language)
    with pytest.raises(ValueError, match="contiguous"):
        await provider.transcribe(mock_source_pcm("offline-fixture-run", rooms[0], "en", 1, tones))
    with pytest.raises(ValueError, match="language"):
        await provider.transcribe(mock_source_pcm("offline-fixture-run", rooms[0], "ko", 2, tones))
    with pytest.raises(ValueError, match="Unowned"):
        await provider.transcribe(mock_source_pcm("foreign-fixture-run", rooms[0], "en", 2, tones))


def test_codec_tolerant_frequency_identity_and_ingestion_only_markers():
    tones = tone_expectations(("room-a", "room-b", "room-c"))
    rng = np.random.default_rng(7)
    for room, languages in tones.items():
        for language, frequency in languages.items():
            time_axis = np.arange(6000) / 24000
            # Decode-like gain, phase, quantization, noise and 6 Hz drift. No claim
            # that this is an actual Opus encode/decode or physical measurement.
            decoded = (1800 * np.sin(2 * np.pi * (frequency + 6) * time_axis + 1.2)
                       + rng.normal(0, 100, len(time_axis))).astype("<i2").tobytes()
            assert classify_tone(decoded, tones) == (room, language)
    for pcm in (b"\0\0" * 6000, b"\x20\x03" * 6000, sine_pcm(2500),
                (np.frombuffer(sine_pcm(480), dtype="<i2").astype(np.int32)
                 + np.frombuffer(sine_pcm(720), dtype="<i2")).astype("<i2").tobytes()):
        with pytest.raises(MarkerError):
            classify_tone(pcm, tones)
    marker = encode_mock_marker("offline-fixture-run", "room-a", "en", 9)
    assert decode_mock_marker(marker + sine_pcm(480)).sequence == 9
    corrupted = bytearray(marker)
    corrupted[-1] ^= 1
    with pytest.raises(MarkerError, match="checksum"):
        decode_mock_marker(bytes(corrupted))
    with pytest.raises(MarkerError, match="missing"):
        decode_mock_marker(sine_pcm(480))


class FakePublisher:
    instances = []

    def __init__(self, *args):
        self.closed = False
        self.resets = 0
        self.outputs = {}
        self.instances.append(self)

    def reset(self):
        self.resets += 1

    async def publish(self, language, pcm, guard):
        await guard()
        self.outputs[language] = pcm
        return {"start_sample": 0, "end_sample": len(pcm) // 2}

    async def close(self):
        self.closed = True


def test_real_ws_hello_frame_fencing_and_source_cleanup(settings, monkeypatch):
    import app.rooms.runtime as runtime

    FakePublisher.instances = []
    monkeypatch.setattr(runtime, "LiveKitPublisher", FakePublisher)
    app = create_load_app(settings)
    with TestClient(app, headers={"Origin": settings.api_origin}) as client:
        logged_in = client.post("/api/admin/login", json={"username": "fixture-admin", "password": "fixture-password"})
        admin = {"X-Parro-Role": "admin", "X-CSRF-Token": logged_in.json()["csrf_token"]}
        identity = client.get("/api/load-test/identity", headers=admin).json()
        room = identity["room_ids"][0]
        invitation = client.post(f"/api/rooms/{room}/speaker-invites", headers=admin, json={}).json()
        speaker = client.post("/api/speaker/exchange", json={"secret": invitation["secret"]}).json()
        headers = {"X-Parro-Role": "speaker", "X-CSRF-Token": speaker["csrf_token"]}
        claimed = client.post(f"/api/rooms/{room}/source/claim", headers=headers, json={}).json()
        assert client.post(f"/api/rooms/{room}/source/claim", headers=headers, json={}).status_code == 409
        assert client.post(f"/api/rooms/{identity['room_ids'][1]}/source/claim", headers=headers, json={}).status_code == 403
        command = {"expected_epoch": claimed["control_epoch"], "command_id": "offline-start", "action": "start"}
        assert client.post(f"/api/rooms/{room}/commands", headers=headers, json=command).status_code == 403
        assert client.post(f"/api/rooms/{room}/commands", headers=admin, json=command).json()["running"]
        hello = {"type": "hello", "generation": claimed["source_generation"], "sample_rate": 24000,
                 "csrf_token": speaker["csrf_token"]}
        with client.websocket_connect(f"/api/rooms/{room}/audio-input") as ws:
            ws.send_json({**hello, "csrf_token": "not-the-token"})
            with pytest.raises(WebSocketDisconnect):
                ws.receive_json()
        with client.websocket_connect(f"/api/rooms/{room}/audio-input") as ws:
            ws.send_json(hello)
            assert ws.receive_json() == {"type": "ready", "generation": claimed["source_generation"]}
            assert client.post("/api/load-test/cleanup", headers=admin, json={}).status_code == 409
            ws.send_json({"type": "frame", "generation": claimed["source_generation"], "sample_rate": 24000,
                          "sequence": 4, "start_sample": 0, "sample_count": 480,
                          "pcm": base64.b64encode(sine_pcm(480, 480)).decode()})
            with pytest.raises(WebSocketDisconnect) as closed:
                ws.receive_json()
            assert closed.value.code == 4400
        snapshot = client.get(f"/api/rooms/{room}/state", headers=admin).json()
        assert not snapshot["source_ready"] and not snapshot["input_connected"]
        telemetry = client.get("/api/load-test/telemetry", headers=admin).json()
        assert telemetry["source"]["active"] == 0
        assert telemetry["source"]["opened"] == telemetry["source"]["closed"] == 1
    assert all(publisher.closed for publisher in FakePublisher.instances)


@pytest.mark.asyncio
async def test_provider_cancellation_balances_telemetry_without_payload_leaks():
    started = asyncio.Event()

    class BlockingProvider:
        closed = False

        async def transcribe(self, *args):
            started.set()
            await asyncio.Future()

        async def close(self):
            self.closed = True

    raw, telemetry = BlockingProvider(), ProviderTelemetry()
    provider = InstrumentedTimedProvider(raw, telemetry)
    task = asyncio.create_task(provider.transcribe(b"private-audio", 24000))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await provider.close()
    report = telemetry.snapshot(0)
    assert report["provider_stages"]["transcribe"]["active"] == 0
    assert report["provider_stages"]["transcribe"]["cancellations"] == 1
    assert report["provider_stages"]["transcribe"]["duration_seconds"]["count"] == 1
    assert "private-audio" not in json.dumps(report)
    assert raw.closed


@pytest.mark.asyncio
async def test_real_runtime_prepares_both_tones_and_whole_chunk_drain(settings, monkeypatch):
    import app.rooms.runtime as runtime

    monkeypatch.setattr(runtime, "LiveKitPublisher", FakePublisher)
    app = create_load_app(settings)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=settings.api_origin,
                                    headers={"Origin": settings.api_origin}) as client:
            admin = await login(client)
            identity = (await client.get("/api/load-test/identity", headers=admin)).json()
            room = identity["room_ids"][0]
            invitation = (await client.post(f"/api/rooms/{room}/speaker-invites", headers=admin, json={})).json()
            speaker_view = (await client.post("/api/speaker/exchange", json={"secret": invitation["secret"]})).json()
            speaker = {"X-Parro-Role": "speaker", "X-CSRF-Token": speaker_view["csrf_token"]}
            claim = (await client.post(f"/api/rooms/{room}/source/claim", headers=speaker, json={})).json()
            started = await client.post(f"/api/rooms/{room}/commands", headers=admin, json={
                "action": "start", "expected_epoch": claim["control_epoch"], "command_id": "runtime-offline-start",
            })
            assert started.status_code == 200
            actor = await app.state.sessions.current(client.cookies.get("parro_speaker_session"))

            async def close_socket():
                return None  # no network socket exists in this runtime-only test

            source = await app.state.audio.open_input(room, actor, claim["source_generation"], 24000, close_socket)
            source.opened_at -= 5  # Fed faster than real time.
            subscriptions = {language: app.state.audio.hub.subscribe(room, language) for language in ("en", "ko")}
            try:
                pcm = mock_source_pcm(settings.run_id, room, "en", 0, identity["tone_expectations_hz"]) + b"\0\0" * 38400
                for sequence, start in enumerate(range(0, len(pcm), 960)):
                    frame = pcm[start:start + 960]
                    await app.state.audio.feed(source, {
                        "type": "frame", "generation": claim["source_generation"], "sample_rate": 24000,
                        "sequence": sequence, "start_sample": start // 2, "sample_count": len(frame) // 2,
                        "pcm": base64.b64encode(frame).decode(),
                    })
                await asyncio.wait_for(source.queue.join(), timeout=3)
                assert not source.outstanding_chunks
                assert all(queue.empty() for queue in source.playout_queues.values())
                for language in ("en", "ko"):
                    assert classify_tone(source.publisher.outputs[language], identity["tone_expectations_hz"]) == (room, language)
                    caption = subscriptions[language].queue.get_nowait()
                    timeline = subscriptions[language].queue.get_nowait()
                    assert (caption["type"], caption["room_id"], caption["sequence"], caption["confirmed"]) == ("caption", room, 0, True)
                    assert timeline["type"] == "timeline" and timeline["state"] == "played"
                    assert timeline["server_processing_seconds"] >= 0
            finally:
                for language, sub in subscriptions.items():
                    app.state.audio.hub.unsubscribe(room, language, sub)
                await app.state.audio.close_input(source)
                await app.state.rooms.release_source(room, actor["id"], claim["source_generation"])
            assert source.publisher.closed
            assert not app.state.audio.inputs


@pytest.mark.asyncio
async def test_source_time_fence_and_teardown_failure_are_not_silent(settings, monkeypatch):
    import app.rooms.runtime as runtime

    monkeypatch.setattr(runtime, "LiveKitPublisher", FakePublisher)
    original_origin = os.environ.get("PARRO_PUBLIC_URL")
    app = create_load_app(replace(settings, max_active_source_seconds=1))
    with pytest.raises(RuntimeError, match="teardown could not close"):
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=settings.api_origin,
                                        headers={"Origin": settings.api_origin}) as client:
                admin = await login(client)
                room = app.state.load_fixture["room_ids"][0]
                invite = (await client.post(f"/api/rooms/{room}/speaker-invites", headers=admin, json={})).json()
                view = (await client.post("/api/speaker/exchange", json={"secret": invite["secret"]})).json()
                headers = {"X-Parro-Role": "speaker", "X-CSRF-Token": view["csrf_token"]}
                claim = (await client.post(f"/api/rooms/{room}/source/claim", headers=headers, json={})).json()
                actor = await app.state.sessions.current(client.cookies.get("parro_speaker_session"))

                async def close_socket():
                    return None

                source = await app.state.audio.open_input(room, actor, claim["source_generation"], 24000, close_socket)
                source.opened_at -= 2
                with pytest.raises(ValueError, match="source-time"):
                    await app.state.audio.feed(source, {})
                await app.state.audio.close_input(source)
                await app.state.rooms.release_source(room, actor["id"], claim["source_generation"])
                with pytest.raises(ValueError, match="source-time"):
                    await app.state.audio.open_input(room, actor, claim["source_generation"], 24000, close_socket)
                assert app.state.source_telemetry.source_timeouts == 1
                assert app.state.source_telemetry.elapsed_by_room[room] >= 2
                original_close = app.state.audio.close

                async def failing_close():
                    await original_close()
                    raise RuntimeError("private-resource-detail")

                app.state.audio.close = failing_close
                conn, qna, watchdog = app.state.db, app.state.qna, app.state.source_watchdog_task
    assert qna._worker is None and watchdog.done()
    assert os.environ.get("PARRO_PUBLIC_URL") == original_origin
    with pytest.raises(ValueError):
        await conn.execute("SELECT 1")


@pytest.mark.asyncio
async def test_cancelled_fixture_owner_closes_tasks_db_and_restores_environment(settings):
    app = create_load_app(settings)
    ready = asyncio.Event()
    original_origin = os.environ.get("PARRO_PUBLIC_URL")

    async def owner():
        async with app.router.lifespan_context(app):
            ready.set()
            await asyncio.Future()

    task = asyncio.create_task(owner())
    await ready.wait()
    conn = app.state.db
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert app.state.source_watchdog_task.done()
    assert app.state.audio.provider.provider.closed
    assert app.state.qna._worker is None
    assert os.environ.get("PARRO_PUBLIC_URL") == original_origin
    with pytest.raises(ValueError):
        await conn.execute("SELECT 1")


@pytest.mark.asyncio
async def test_inner_publisher_failure_closes_sibling_provider_qna_and_db(settings, monkeypatch):
    import app.rooms.runtime as runtime

    monkeypatch.setattr(runtime, "LiveKitPublisher", FakePublisher)
    app = create_load_app(settings)
    original_origin = os.environ.get("PARRO_PUBLIC_URL")
    failure = ValueError("injected inner publisher failure")
    sources = []
    with pytest.raises(RuntimeError, match="teardown could not close") as caught:
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=settings.api_origin,
                headers={"Origin": settings.api_origin},
            ) as client:
                admin = await login(client)
                for room in app.state.load_fixture["room_ids"][:2]:
                    invite = (await client.post(
                        f"/api/rooms/{room}/speaker-invites", headers=admin, json={},
                    )).json()
                    view = (await client.post("/api/speaker/exchange", json={"secret": invite["secret"]})).json()
                    headers = {"X-Parro-Role": "speaker", "X-CSRF-Token": view["csrf_token"]}
                    claim = (await client.post(f"/api/rooms/{room}/source/claim", headers=headers, json={})).json()
                    actor = await app.state.sessions.current(client.cookies.get("parro_speaker_session"))

                    async def close_socket():
                        return None

                    sources.append(await app.state.audio.open_input(
                        room, actor, claim["source_generation"], 24000, close_socket,
                    ))
                original_close = sources[0].publisher.close

                async def failing_close():
                    await original_close()
                    raise failure

                sources[0].publisher.close = failing_close
                conn = app.state.db
    assert isinstance(caught.value.__cause__, ExceptionGroup)
    assert caught.value.__cause__.exceptions == (failure,)
    assert all(source.publisher.closed and source.task.done() for source in sources)
    assert not app.state.audio.inputs
    assert app.state.audio.provider.provider.closed
    assert app.state.qna._worker is None and app.state.source_watchdog_task.done()
    assert os.environ.get("PARRO_PUBLIC_URL") == original_origin
    with pytest.raises(ValueError):
        await conn.execute("SELECT 1")


@pytest.mark.asyncio
async def test_repeated_fixture_owner_cancellation_joins_provider_cleanup(settings):
    app = create_load_app(settings)
    ready, closing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original_origin = os.environ.get("PARRO_PUBLIC_URL")

    async def owner():
        async with app.router.lifespan_context(app):
            provider = app.state.audio.provider.provider
            original_close = provider.close

            async def delayed_close():
                closing.set()
                await release.wait()
                await original_close()

            provider.close = delayed_close
            ready.set()
            await asyncio.Future()

    task = asyncio.create_task(owner())
    try:
        await asyncio.wait_for(ready.wait(), timeout=2)
        conn = app.state.db
        task.cancel()
        await asyncio.wait_for(closing.wait(), timeout=2)
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2)
        assert app.state.audio.provider.provider.closed
        assert app.state.qna._worker is None and app.state.source_watchdog_task.done()
        assert os.environ.get("PARRO_PUBLIC_URL") == original_origin
        with pytest.raises(ValueError):
            await conn.execute("SELECT 1")
    finally:
        release.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("construction_stage", ["text_sdk", "text_http", "text_transport"])
@pytest.mark.parametrize("cancelled", [False, True])
async def test_actual_live_lifespan_partial_factory_failure_owns_all_acquisitions(
    settings, tmp_path, monkeypatch, construction_stage, cancelled,
):
    import openai
    import tests.load.app as fixture_app
    import app.translation.providers.openai_timed as timed

    fixture = tmp_path / "authorized.wav"
    _wav(fixture)
    live = replace(settings, provider_mode="live", live_provider_authorized=True,
                   openai_api_key="offline-only", authorized_audio_fixture=str(fixture), provider_call_budget=6000)
    primary = asyncio.CancelledError("factory cancellation") if cancelled else ValueError("factory sentinel")
    secondary = RuntimeError("SDK close failed before HTTP close")
    closing, release = asyncio.Event(), asyncio.Event()
    transports, clients, sdks, originals = [], [], [], []
    before = {name: os.environ.get(name) for name in (
        "PARRO_PUBLIC_URL", "PARRO_ADMIN_USERNAME", "PARRO_ADMIN_PASSWORD_HASH", "PARRO_LIVEKIT_PUBLIC_URL",
    )}

    class Original:
        closed = False

        async def close(self):
            self.closed = True

    class Interpreter:
        def __init__(self, key):
            audio, text = Original(), Original()
            originals.extend((audio, text))
            self._client = audio
            self._translator = text

    class Transport:
        def __init__(self, **kwargs):
            if len(transports) == 1 and construction_stage == "text_transport":
                raise primary
            self.closed = False
            transports.append(self)

        async def aclose(self):
            self.closed = True

    class Http:
        def __init__(self, *, transport, **kwargs):
            if len(clients) == 1 and construction_stage == "text_http":
                raise primary
            self.transport, self.closed = transport, False
            clients.append(self)

        async def aclose(self):
            self.closed = True
            await self.transport.aclose()

    class SDK:
        def __init__(self, *, http_client, **kwargs):
            if sdks:
                raise primary
            self.http, self.close_attempted = http_client, False
            sdks.append(self)

        async def close(self):
            self.close_attempted = True
            closing.set()
            await release.wait()
            # Explicit fallback HTTP ownership must survive this failure.
            raise secondary

    monkeypatch.setattr(timed, "OpenAITimedInterpreter", Interpreter)
    monkeypatch.setattr(fixture_app.httpx, "AsyncHTTPTransport", Transport)
    monkeypatch.setattr(fixture_app.httpx, "AsyncClient", Http)
    monkeypatch.setattr(openai, "AsyncOpenAI", SDK)
    app = create_load_app(live)

    async def owner():
        async with app.router.lifespan_context(app):
            pytest.fail("partial factory must never transfer a provider or yield")

    task = asyncio.create_task(owner())
    try:
        await asyncio.wait_for(closing.wait(), timeout=2)
        conn = app.state.db
        if cancelled:
            for _ in range(2):
                task.cancel()
                await asyncio.sleep(0)
                assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError if cancelled else ValueError) as caught:
            await asyncio.wait_for(task, timeout=2)
        assert caught.value is primary
        assert caught.value.__cause__ is secondary
        assert sdks[0].close_attempted
        assert all(item.closed for item in originals + clients + transports)
        assert len(transports) == (1 if construction_stage == "text_transport" else 2)
        assert len(clients) == (2 if construction_stage == "text_sdk" else 1)
        assert not hasattr(app.state, "audio") and not hasattr(app.state, "qna")
        assert not hasattr(app.state, "source_watchdog_task")
        assert {name: os.environ.get(name) for name in before} == before
        with pytest.raises(ValueError):
            await conn.execute("SELECT 1")
    finally:
        release.set()
        if not task.done():
            await asyncio.gather(task, return_exceptions=True)
