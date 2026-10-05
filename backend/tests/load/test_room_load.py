"""Deterministic offline native-driver contracts; no AI or media connections."""

from __future__ import annotations

import asyncio
import base64
import gc
import hashlib
import io
import json
import os
import select
import signal
import subprocess
import sys
import time
import weakref
import wave
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from livekit import rtc

from tests.load import sine_pcm, tone_expectations
from tests.load import room_load as load


@pytest.fixture
def environment():
    return {"PARRO_LOAD_APPROVED_TARGET": "http://127.0.0.1:8787", "PARRO_LOAD_ALLOW_LOOPBACK": "1",
            "PARRO_LOAD_APPROVED_MEDIA_URL": "ws://127.0.0.1:7880", "PARRO_LOAD_RUN_ID": "offline-driver-run",
            "PARRO_LOAD_ADMIN_USERNAME": "private-admin", "PARRO_LOAD_ADMIN_PASSWORD": "private-password"}


@pytest.fixture
def config(environment):
    return load.validate_config(run=True, base_url=environment["PARRO_LOAD_APPROVED_TARGET"],
                                rooms=("room-a", "room-b", "room-c"), listeners_per_room=2,
                                duration_seconds=3, warmup_seconds=5, drain_seconds=5, environment=environment)


def identity(config):
    return {"test_fixture": True, "isolation": "fresh-in-memory-disposable", "run_id": config.run_id,
            "provider_mode": config.provider_mode, "api_origin": config.base_url,
            "livekit_public_url": config.media_url, "room_ids": list(config.rooms), "event_id": "fixture-event",
            "source_language": "en", "listener_languages": ["en", "ko"],
            "tone_expectations_hz": tone_expectations(config.rooms), "max_active_source_seconds": config.source_budget_required,
            "max_provider_calls": config.provider_call_budget, "authorized_audio_fixture_sha256": config.fixture_sha256}


def test_target_requires_exact_opt_in_remote_https_and_separate_loopback(environment):
    args = dict(run=True, base_url="http://127.0.0.1:8787", rooms=("a", "b", "c"), environment=environment)
    with pytest.raises(load.LoadError, match="explicit_run"):
        load.validate_config(**{**args, "run": False})
    with pytest.raises(load.LoadError, match="exact_target"):
        load.validate_config(**{**args, "base_url": "http://localhost:8787"})
    with pytest.raises(load.LoadError, match="loopback_authorization"):
        load.validate_config(**{**args, "environment": {**environment, "PARRO_LOAD_ALLOW_LOOPBACK": "0"}})
    for url in ("https://u:p@example.org", "https://example.org/path", "https://example.org?secret=1", "https://example.org:99999"):
        with pytest.raises(load.LoadError, match="invalid_target"):
            load.validate_config(**{**args, "base_url": url})
    remote = {**environment, "PARRO_LOAD_APPROVED_TARGET": "https://approved.example.org",
              "PARRO_LOAD_APPROVED_MEDIA_URL": "wss://rtc.example.org", "PARRO_LOAD_REMOTE_AUTHORIZED": "1"}
    result = load.validate_config(**{**args, "base_url": remote["PARRO_LOAD_APPROVED_TARGET"], "environment": remote})
    assert result.duration_seconds == 1800 and result.listeners_per_room == 150
    with pytest.raises(load.LoadError, match="remote_https"):
        load.validate_config(**{**args, "base_url": remote["PARRO_LOAD_APPROVED_TARGET"],
                                "environment": {**remote, "PARRO_LOAD_REMOTE_AUTHORIZED": "0"}})
    with pytest.raises(load.LoadError, match="admin_credentials"):
        load.validate_config(**{**args, "environment": {**environment, "PARRO_LOAD_ADMIN_PASSWORD": ""}})


@pytest.mark.parametrize("field,value", [("listeners_per_room", 151), ("listeners_per_room", True),
                                        ("duration_seconds", 1801), ("duration_seconds", 0),
                                        ("warmup_seconds", 241), ("drain_seconds", 121),
                                        ("rss_limit_mb", 0), ("receipt_window_seconds", 61),
                                        ("rooms", ("a", "a", "c")), ("provider_mode", "fake")])
def test_numeric_room_mode_bounds_fail_closed(environment, field, value):
    with pytest.raises(load.LoadError):
        load.validate_config(**{**dict(run=True, base_url="http://127.0.0.1:8787", rooms=("a", "b", "c"),
                                     environment=environment), field: value})


def test_source_budget_and_fixture_mode_ownership_checked_before_sources(config):
    data = identity(config)
    load.validate_identity(config, data)
    for field, value in (("run_id", "other-run"), ("provider_mode", "live"), ("test_fixture", False),
                         ("isolation", "existing-sqlite"), ("room_ids", ["a", "b", "c"]),
                         ("max_active_source_seconds", config.source_budget_required - 1),
                         ("max_provider_calls", 10), ("tone_expectations_hz", {})):
        with pytest.raises(load.LoadError):
            load.validate_identity(config, {**data, field: value})
    full = replace(config, duration_seconds=1800, warmup_seconds=240, drain_seconds=60)
    full_identity = identity(full)
    load.validate_identity(full, full_identity)
    with pytest.raises(load.LoadError, match="insufficient_source"):
        load.validate_identity(full, {**full_identity, "max_active_source_seconds": 1800})


def test_live_fixture_requires_explicit_hash_cost_and_authorization(environment, tmp_path):
    path = tmp_path / "authorized.wav"
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(24000)
        audio.writeframes(sine_pcm(480))
    env = {**environment, "PARRO_LOAD_LIVE_AUTHORIZED": "1", "PARRO_LOAD_MAX_PROVIDER_CALLS": "65536",
           "PARRO_LOAD_AUTHORIZED_AUDIO_FIXTURE": str(path), "PARRO_LOAD_APPROVED_AUDIO_SHA256": hashlib.sha256(path.read_bytes()).hexdigest()}
    args = dict(run=True, base_url="http://127.0.0.1:8787", rooms=("a", "b", "c"), provider_mode="live", environment=env)
    result = load.validate_config(**args)
    assert result.provider_call_budget == 65536
    approved = load.validate_config(**{**args, "environment": {**env, "PARRO_LOAD_MAX_PROVIDER_CALLS": "6000"}})
    assert approved.provider_call_budget == 6000
    load.validate_identity(approved, identity(approved))
    with pytest.raises(load.LoadError, match="provider_request_budget_mismatch"):
        load.validate_identity(approved, {**identity(approved), "max_provider_calls": 6001})
    for field, value in (("PARRO_LOAD_LIVE_AUTHORIZED", "0"), ("PARRO_LOAD_MAX_PROVIDER_CALLS", "65537"),
                         ("PARRO_LOAD_APPROVED_AUDIO_SHA256", "wrong"), ("PARRO_LOAD_AUTHORIZED_AUDIO_FIXTURE", "")):
        with pytest.raises(load.LoadError):
            load.validate_config(**{**args, "environment": {**env, field: value}})


def caption(sequence=0, generation=1, room="room-a"):
    return {"type": "caption", "room_id": room, "generation": generation, "sequence": sequence,
            "text": "private-caption", "confirmed": True, "source_start": sequence * 24000, "source_end": sequence * 24000 + 12000}


def timeline(sequence=0):
    return {"type": "timeline", "state": "played", "generation": 1, "sequence": sequence,
            "output": {"start_sample": sequence * 12000, "end_sample": (sequence + 1) * 12000},
            "server_processing_seconds": .4}


def receipt():
    return load.Receipt(0, "room-a", "en", generation=1)


def test_caption_final_offsets_generation_sequence_and_redacted_receipts():
    result = receipt()
    for index in (0, 1):
        result.caption(caption(index), index)
        result.caption(timeline(index), index)
    result.positive_frames, result.pcm_bytes, result.identities, result.peak_selected_tracks = 1, 960, 1, 1
    result.validate_final(True)
    report = result.report(2)
    assert report["server_queue_prepare_playout_seconds"]["count"] == 2
    assert report["decoded_pcm_bps"] == 3840
    assert "private-caption" not in json.dumps(report)
    for payload in ({**caption(2), "room_id": "room-b"}, {**caption(2), "generation": 2},
                    {**caption(2), "confirmed": False}, {**caption(2), "source_end": -1},
                    {**timeline(2), "output": {"start_sample": 5, "end_sample": 6}},
                    {"type": "gap"}, {"type": "reset"}):
        with pytest.raises(load.LoadError):
            result.caption(payload, 2)


def test_prefetched_captions_allow_ordered_earlier_timelines():
    result = receipt()
    result.caption(caption(0), 0)
    result.caption(caption(1), 1)
    result.caption(timeline(0), 2)
    assert result.last_caption == 1 and result.last_timeline == 0
    result.caption(timeline(1), 3)
    assert result.timelines == result.captions == 2
    assert result.output_end == 24000
    result.positive_frames, result.pcm_bytes, result.identities, result.peak_selected_tracks = 1, 960, 1, 1
    result.validate_final(True)


@pytest.mark.parametrize("confirmed,timelines,next_sequence", [
    ((), (), 0),                 # unseen initial caption
    ((0,), (0,), 1),             # unseen later caption
    ((0, 1), (0,), 0),           # duplicate timeline
    ((0, 1), (), 1),             # missing timeline zero / out of order
    ((0, 1, 2), (0, 1), 0),      # older timeline after progress
    ((0, 1, 2), (0,), 2),        # skipped timeline one
])
def test_unseen_duplicate_and_out_of_order_timelines_rejected(confirmed, timelines, next_sequence):
    result = receipt()
    for sequence in confirmed:
        result.caption(caption(sequence), sequence)
    for sequence in timelines:
        result.caption(timeline(sequence), sequence)
    prior = result.timelines, result.last_timeline, result.output_end
    with pytest.raises(load.LoadError, match="timeline_sequence_mismatch"):
        result.caption(timeline(next_sequence), 10)
    assert (result.timelines, result.last_timeline, result.output_end) == prior


def test_prefetch_preserves_timeline_generation_room_and_offset_checks():
    for payload, code in (({**timeline(0), "generation": 2}, "wrong_source_generation"),
                          ({**timeline(0), "room_id": "room-b"}, "wrong_room_caption"),
                          ({**timeline(0), "output": {"start_sample": 1, "end_sample": 12000}}, "invalid_timeline_offsets")):
        result = receipt()
        result.caption(caption(0), 0)
        result.caption(caption(1), 1)
        with pytest.raises(load.LoadError, match=code):
            result.caption(payload, 2)
        assert result.timelines == 0


@pytest.mark.parametrize("sequence,field", [(0, "duplicates"), (3, "gaps")])
def test_caption_duplicate_and_gap_counters_are_failures(sequence, field):
    result = receipt()
    result.caption(caption(), 0)
    with pytest.raises(load.LoadError, match="noncontiguous"):
        result.caption(caption(sequence), 1)
    assert getattr(result, field) == 1


def test_caption_out_of_order_and_missing_final_media_fail():
    result = receipt()
    result.caption(caption(0), 0)
    result.caption(caption(1), 1)
    with pytest.raises(load.LoadError):
        result.caption(caption(0), 2)
    assert result.out_of_order == 1
    for mock in (True, False):
        with pytest.raises(load.LoadError, match="missing_or_zero"):
            receipt().validate_final(mock)
    result = receipt()
    result.pcm_bytes, result.positive_frames, result.identities, result.peak_selected_tracks = 960, 1, 1, 1
    result.caption(caption(), 0)
    with pytest.raises(load.LoadError, match="final_caption"):
        result.validate_final(True)


def test_mock_caption_lossless_language_room_and_sequence_context(config):
    r = receipt()
    context = {"run_id": config.run_id, "room_id": r.room_id, "language": r.language,
               "source_language": "en", "sequence": 0}
    message = {**caption(), "text": json.dumps(context), "source_language": "en"}
    load.validate_mock_caption(message, r, config.run_id)
    for field, value in (("room_id", "room-b"), ("language", "ko"), ("sequence", 1),
                         ("run_id", "foreign-run"), ("source_language", "ko")):
        with pytest.raises(load.LoadError, match="wrong_mock_caption_identity"):
            load.validate_mock_caption({**message, "text": json.dumps({**context, field: value})}, r, config.run_id)


class FakeRoom:
    def __init__(self):
        self.handlers = {}
        self.disconnected = False
        self.remote_participants = {}
        self.name = "parro-room-a"

    def on(self, name, callback):
        self.handlers[name] = callback

    def off(self, name, callback):
        assert self.handlers.pop(name) == callback

    async def disconnect(self):
        self.disconnected = True

    async def connect(self, url, token, options):
        self.options = options


class Publication:
    def __init__(self, name, sid="track-1"):
        self.name, self.sid, self.kind = name, sid, rtc.TrackKind.KIND_AUDIO
        self.requests = []

    def set_subscribed(self, selected):
        self.requests.append(selected)


class Stream:
    def __init__(self, pcm, **kwargs):
        self.pcm, self.closed = pcm, False

    def __aiter__(self):
        return self.iterate()

    async def iterate(self):
        yield SimpleNamespace(frame=SimpleNamespace(data=self.pcm, sample_rate=24000,
                                                    num_channels=1, samples_per_channel=len(self.pcm) // 2))

    async def aclose(self):
        self.closed = True


@pytest.mark.asyncio
async def test_only_one_selected_language_subscription_and_all_native_resources_closed(config):
    result = receipt()
    participant = SimpleNamespace(identity="parro-server-room-a")
    listener = load.Listener(config, result, None, tone_expectations(config.rooms), room_factory=FakeRoom,
                             stream_factory=Stream)
    en, ko = Publication("parro-en"), Publication("parro-ko", "track-2")
    listener.publication(en, participant)
    listener.publication(ko, participant)
    assert en.requests == [True] and ko.requests == [False]
    listener.subscribed(sine_pcm(480), en, participant)
    await asyncio.gather(*listener.tasks)
    assert result.identities > 0 and result.selected_tracks == 1
    assert result.failure == "decoded_stream_ended"
    wrong = load.Listener(config, receipt(), None, tone_expectations(config.rooms), room_factory=FakeRoom)
    wrong.subscribed(sine_pcm(720), ko, participant)
    assert wrong.receipt.failure == "wrong_selected_subscription"
    room, streams = listener.room, list(listener.streams)
    assert await listener.close() == []
    assert room.disconnected and all(stream.closed for stream in streams)
    assert listener.room is None and not listener.streams and not listener.tasks and not listener.handlers
    assert result.selected_tracks == 0 and result.closed


@pytest.mark.asyncio
async def test_wrong_publisher_track_and_decoded_room_language_are_not_receipts(config):
    participant = SimpleNamespace(identity="parro-server-room-b")
    listener = load.Listener(config, receipt(), None, tone_expectations(config.rooms), room_factory=FakeRoom)
    publication = Publication("parro-en")
    listener.publication(publication, participant)
    assert publication.requests == [False] and listener.receipt.failure == "wrong_room_publisher"
    for frequency in (720, 960):
        listener = load.Listener(config, receipt(), None, tone_expectations(config.rooms), room_factory=FakeRoom)
        await listener.consume_audio(Stream(sine_pcm(frequency)))
        assert listener.receipt.failure == "wrong_decoded_room_language"
    listener = load.Listener(config, receipt(), None, tone_expectations(config.rooms), room_factory=FakeRoom)
    await listener.consume_audio(Stream(b"\0\0" * 12000))
    assert listener.receipt.positive_frames == 0
    with pytest.raises(load.LoadError):
        listener.receipt.validate_final(True)


@pytest.mark.asyncio
async def test_real_http_wrapper_requires_cookie_role_csrf_and_does_not_report_body(config):
    seen = []

    async def respond(request):
        seen.append(request)
        if request.url.path == "/api/admin/login":
            return httpx.Response(200, json={"authenticated": True, "role": "admin", "csrf_token": "private-csrf"},
                                  headers={"set-cookie": "parro_admin_session=private-session; Path=/api"})
        if request.headers.get("x-csrf-token") != "private-csrf":
            return httpx.Response(403, json={"private": "must not escape"})
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url=config.base_url,
                                headers={"Origin": config.base_url}) as http:
        client = load.ApiClient(http)
        with pytest.raises(load.LoadError) as error:
            await client.post("/api/load-test/cleanup", {})
        assert str(error.value) == "application_http_403"
        view = await client.post("/api/admin/login", {"username": config.username, "password": config.password})
        client.role, client.csrf = "admin", view["csrf_token"]
        assert await client.post("/api/load-test/cleanup", {}) == {"ok": True}
        assert seen[-1].headers["origin"] == config.base_url
        assert seen[-1].headers["cookie"] == "parro_admin_session=private-session"
        assert seen[-1].headers["x-parro-role"] == "admin"


@pytest.mark.asyncio
async def test_native_start_uses_actual_join_stream_token_contract_and_no_autosubscribe(config, monkeypatch):
    captured = []

    class Socket:
        closed = False

        async def recv(self):
            return json.dumps({"type": "state", "snapshot": {"room_id": "room-a"}})

        def __aiter__(self):
            return self

        async def __anext__(self):
            await asyncio.Future()

        async def close(self):
            self.closed = True

    socket = Socket()

    async def fake_connect(url, **kwargs):
        captured.append((url, kwargs))
        return socket

    async def respond(request):
        if request.url.path.endswith("/join"):
            assert json.loads(request.content) == {"join_token": "private-join", "chosen_language": "en"}
            return httpx.Response(200, json={"participant_id": "owned-participant", "chosen_language": "en", "csrf_token": "private-csrf"},
                                  headers={"set-cookie": "parro_audience_session=private-session; Path=/api"})
        assert request.headers["x-parro-role"] == "audience"
        assert request.headers["x-csrf-token"] == "private-csrf"
        return httpx.Response(200, json={"room_id": "room-a", "url": config.media_url, "token": "private-rtc-token"})

    monkeypatch.setattr(load, "connect", fake_connect)
    transport = load.Transport(config)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url=config.base_url,
                                headers={"Origin": config.base_url}) as http:
        client = load.ApiClient(http)
        listener = load.Listener(config, receipt(), client, tone_expectations(config.rooms), room_factory=FakeRoom)
        assert await listener.start("fixture-event", "private-join", transport) == "owned-participant"
        assert listener.room.options.auto_subscribe is False
        assert listener.room.options.rtc_config.continual_gathering_policy == rtc.ContinualGatheringPolicy.GATHER_ONCE
        assert captured[0][0].endswith("/api/rooms/room-a/stream?role=audience&language=en")
        assert captured[0][1]["origin"] == config.base_url
        assert captured[0][1]["additional_headers"]["Cookie"] == "parro_audience_session=private-session"
        assert captured[0][1]["max_queue"] == 16 and captured[0][1]["max_size"] == 32768
        room = listener.room
        assert await listener.close() == []
        assert socket.closed and not room.handlers and listener.room is None
    await transport.close()


class Clock:
    def __init__(self):
        self.value = 0.

    def __call__(self):
        return self.value

    async def sleep(self, seconds):
        self.value += seconds


class FakeApi:
    def __init__(self, owner):
        self.owner, self.role, self.csrf = owner, "", ""

    async def post(self, path, body):
        self.owner.requests.append((path, body))
        if path == "/api/admin/login":
            return {"authenticated": True, "role": "admin", "csrf_token": "not-reported"}
        return {}

    async def get(self, path):
        if path == "/api/load-test/identity":
            return self.owner.identity
        if path == "/api/load-test/telemetry":
            return {"provider": {"provider_upstream_requests": self.owner.upstream,
                                 "provider_upstream_rejected": 0, "provider_stages": {"transcribe": {"calls": 0}}},
                    "source": {"opened": 0, "active": len(self.owner.sources), "cleanup_errors_by_type": {}, "source_timeouts": 0},
                    "source_input_queue": {"queued_chunks": 0}, "prepared_playout": {"per_room": {}}}
        if path.endswith("speaker-invites"):
            return []
        if path.endswith("/state"):
            return {"running": False, "source_ready": False, "input_connected": False}
        return {"id": "fixture-event", "join_token": "private-join-token"}


class FakeTransport:
    def __init__(self, config):
        self.identity = identity(config)
        self.requests, self.sources, self.listeners = [], [], []
        self.closed = False
        self.upstream = 0
        self.start_error = None

    def client(self):
        return FakeApi(self)

    async def close(self):
        self.closed = True
        return []


class FakeListener:
    def __init__(self, config, result, client, tones, clock):
        self.config, self.receipt, self.client, self.clock = config, result, client, clock
        self.participant_id = None
        self.closing = False
        client.owner.listeners.append(self)

    async def start(self, event, token, transport):
        self.participant_id = f"participant-{self.receipt.client_id}"
        if transport.start_error:
            raise transport.start_error
        r = self.receipt
        r.pcm_bytes, r.positive_frames, r.identities = 960, 1, 1
        r.captions, r.timelines = 1, 1
        r.last_caption, r.last_timeline = 0, 0
        r.selected_tracks, r.peak_selected_tracks = 1, 1
        r.last_media_at = r.last_caption_at = r.last_identity_at = self.clock()
        return self.participant_id

    async def sample_wire(self):
        self.receipt.wire = {"available": False, "reason": "offline"}

    async def close(self):
        self.receipt.selected_tracks, self.receipt.closed = 0, True
        return []


class FakeSource:
    def __init__(self, config, room, admin, transport, data, clock):
        self.room_id, self.admin, self.owner, self.clock = room, admin, transport, clock
        self.failure, self.quiet, self.claim = None, False, None
        self.sent_frames, self.sent_utterances = 50, 1
        self.started_at = None
        self.closed_at = None
        self.closed = False

    @property
    def quiet_ready(self):
        return self.quiet

    async def prepare(self):
        assert not self.owner.listeners  # reset-causing invitation before audience sockets

    async def start(self, on_claim):
        assert len(self.owner.listeners) == 6
        self.claim = {"source_generation": 1}
        await on_claim(self.room_id, 1)
        assert all(listener.receipt.generation == 1 for listener in self.owner.listeners
                   if listener.receipt.room_id == self.room_id)
        self.started_at = self.clock()
        self.owner.sources.append(self)

    async def close(self):
        if self in self.owner.sources:
            self.owner.sources.remove(self)
        self.closed = True
        self.closed_at = self.clock()
        return []


@pytest.mark.asyncio
async def test_offline_orchestration_reports_actual_receipts_and_owns_cleanup(config, monkeypatch):
    clock, transport = Clock(), FakeTransport(config)
    monkeypatch.setattr(load.asyncio, "sleep", clock.sleep)
    report, code = await load.run_load(config, transport=transport, listener_factory=FakeListener,
                                     source_factory=FakeSource, clock=clock, rss=lambda: 1024)
    assert code == 0 and report["success"]
    assert report["validated_steady_seconds"] >= 3
    assert report["peak_validated_receivers"] == report["peak_selected_tracks"] == 6
    assert {(row["room_id"], row["language"]) for row in report["receipts"]} == {
        (room, language) for room in config.rooms for language in ("en", "ko")}
    assert all(row["closed"] and row["current_selected_tracks"] == 0 for row in report["receipts"])
    assert transport.closed and not transport.sources
    cleanup = next(body for path, body in transport.requests if path == "/api/load-test/cleanup")
    assert len(cleanup["participant_ids"]) == 6
    assert transport.requests[-1][0] == "/api/admin/logout"
    serialized = json.dumps(report)
    for secret in ("private-password", "not-reported", "private-join-token"):
        assert secret not in serialized


@pytest.mark.asyncio
async def test_failed_or_cancelled_partial_listener_reclaims_session_and_preserves_evidence(config, monkeypatch):
    for failure in (load.LoadError("partial_join_failed"), asyncio.CancelledError()):
        clock, transport = Clock(), FakeTransport(config)
        transport.start_error = failure
        monkeypatch.setattr(load.asyncio, "sleep", clock.sleep)
        report, code = await load.run_load(config, transport=transport, listener_factory=FakeListener,
                                         source_factory=FakeSource, clock=clock, rss=lambda: 1024)
        assert code == 1 and report["failures"] == ["partial_join_failed" if isinstance(failure, load.LoadError) else "cancelled"]
        # A ramp stage starts concurrently; every created client stays owned.
        assert len(report["receipts"]) == 6 and all(row["closed"] for row in report["receipts"])
        assert transport.closed and not transport.sources
        cleanup = next(body for path, body in transport.requests if path == "/api/load-test/cleanup")
        assert cleanup["participant_ids"] == sorted(f"participant-{index}" for index in range(6))


@pytest.mark.asyncio
async def test_insufficient_server_source_budget_stops_before_join_or_source_claim(config):
    transport = FakeTransport(config)
    transport.identity["max_active_source_seconds"] = config.duration_seconds
    report, code = await load.run_load(config, transport=transport, listener_factory=FakeListener,
                                     source_factory=FakeSource, rss=lambda: 1024)
    assert code == 1 and report["failures"] == ["insufficient_source_lifetime_budget"]
    assert not transport.listeners and not transport.sources and transport.closed


@pytest.mark.asyncio
async def test_cleanup_failure_fails_an_otherwise_valid_run(config, monkeypatch):
    class FailingListener(FakeListener):
        async def close(self):
            await super().close()
            self.receipt.closed = False
            return ["rtc_disconnect"]

    clock, transport = Clock(), FakeTransport(config)
    monkeypatch.setattr(load.asyncio, "sleep", clock.sleep)
    report, code = await load.run_load(config, transport=transport, listener_factory=FailingListener,
                                     source_factory=FakeSource, clock=clock, rss=lambda: 1024)
    assert code == 1 and report["cleanup_failures"] == ["rtc_disconnect"] * 6
    assert transport.closed and not transport.sources


def test_resource_watchdog_ramp_and_bounded_same_clock_intervals(config):
    assert load.ramp_stages(150) == [30, 75, 150]
    assert load.ramp_stages(2) == [2]
    with pytest.raises(load.LoadError, match="rss"):
        load.resource_guard(config, (config.rss_limit_mb + 1) * 1024 * 1024, 0)
    with pytest.raises(load.LoadError, match="watchdog"):
        load.resource_guard(config, 100, 6)
    intervals = load.Intervals()
    for value in range(5000):
        intervals.add(value / 1000)
    report = intervals.report()
    assert report["count"] == 5000 and report["retained_samples"] == 4096 and report["max"] == 4.999
    for bad in (float("nan"), -1, None, True):
        with pytest.raises(load.LoadError):
            intervals.add(bad)


@pytest.mark.asyncio
async def test_source_real_frame_metadata_pacing_and_flush_silence(config, monkeypatch):
    clock, transport = Clock(), FakeTransport(config)
    source = load.Source(config, "room-a", FakeApi(transport), transport, identity(config), clock=clock)
    source.claim, source.started_at = {"source_generation": 4}, 0
    sent = []

    class Socket:
        async def send(self, raw):
            message = json.loads(raw)
            pcm = base64.b64decode(message.pop("pcm"), validate=True)
            sent.append((message, len(pcm), any(pcm), clock()))
            if len(sent) == 100:
                raise asyncio.CancelledError

    source.ws = Socket()
    monkeypatch.setattr(load.asyncio, "sleep", clock.sleep)
    with pytest.raises(asyncio.CancelledError):
        await source.feed()
    assert len(sent) == 100
    for index, (metadata, size, positive, received_at) in enumerate(sent):
        assert metadata["sequence"] == index and metadata["start_sample"] == index * 480
        assert metadata["generation"] == 4 and metadata["sample_count"] == 480 and size == 960
        assert abs(received_at - index * .02) < 1e-6
    assert any(not positive for _, _, positive, _ in sent[26:])  # actual flush/pad silence


def test_wire_stats_only_exposes_observable_counts_and_not_ice_addresses():
    from livekit.rtc._proto import stats_pb2 as stats

    inbound = stats.RtcStats(inbound_rtp=stats.RtcStats.InboundRtp(
        received=stats.ReceivedRtpStreamStats(packets_received=10, packets_lost=2, jitter=.03),
        inbound=stats.InboundRtpStreamStats(bytes_received=640)))
    candidate = stats.RtcStats(local_candidate=stats.RtcStats.LocalCandidate(
        candidate=stats.IceCandidateStats(address="private-ice-address", protocol="udp", candidate_type=0)))
    report = load.wire_stats([inbound, candidate])
    assert report["available"] and report["inbound_rtp"][0]["packets_lost"] == 2
    assert report["inbound_rtp"][0]["bytes"] == 640
    assert "private-ice-address" not in json.dumps(report)


@pytest.mark.asyncio
async def test_source_cleanup_cancels_feed_and_continues_revoke_after_stop_failure(config):
    calls = []

    class Admin:
        async def post(self, path, body):
            calls.append(path)
            if path.endswith("commands"):
                raise load.LoadError("application_http_409")
            return {}

        async def get(self, path):
            calls.append(path)
            return {"running": False, "source_ready": False, "input_connected": False}

    class Socket:
        closed = False

        async def close(self):
            self.closed = True

    transport = FakeTransport(config)
    source = load.Source(config, "room-a", Admin(), transport, identity(config))
    source.claim = {"control_epoch": 1}
    source.invite_id = "owned-invite"
    source.ws = Socket()
    started = asyncio.Event()

    async def feed():
        started.set()
        await asyncio.Future()

    source.task = asyncio.create_task(feed())
    await started.wait()
    errors = await source.close()
    assert errors == ["source_stop"]
    assert source.task.cancelled() and source.ws.closed
    assert calls == ["/api/rooms/room-a/commands", "/api/speaker-invites/owned-invite/revoke", "/api/rooms/room-a/state"]


@pytest.mark.asyncio
async def test_missing_zero_stale_and_upstream_over_budget_receipts_fail_orchestration(config, monkeypatch):
    class ZeroListener(FakeListener):
        async def start(self, *args):
            participant = await super().start(*args)
            self.receipt.pcm_bytes = self.receipt.positive_frames = self.receipt.identities = 0
            self.receipt.last_media_at = self.receipt.last_identity_at = None
            return participant

    clock, transport = Clock(), FakeTransport(config)
    monkeypatch.setattr(load.asyncio, "sleep", clock.sleep)
    report, code = await load.run_load(config, transport=transport, listener_factory=ZeroListener,
                                     source_factory=FakeSource, clock=clock, rss=lambda: 1024)
    assert code == 1 and report["failures"] == ["warmup_media_receipts_missing"]
    assert report["peak_validated_receivers"] == 0 and transport.closed
    clock, transport = Clock(), FakeTransport(config)
    transport.upstream = 1
    monkeypatch.setattr(load.asyncio, "sleep", clock.sleep)
    report, code = await load.run_load(config, transport=transport, listener_factory=FakeListener,
                                     source_factory=FakeSource, clock=clock, rss=lambda: 1024)
    assert code == 1 and report["failures"] == ["upstream_request_budget_exceeded"]
    assert transport.closed and not transport.sources
    r = receipt()
    r.positive_frames, r.identities, r.selected_tracks = 1, 1, 1
    r.last_media_at = r.last_caption_at = r.last_identity_at = 0
    assert not r.receiving(21, 20, True)


@pytest.mark.asyncio
async def test_listener_close_releases_owned_native_like_objects_and_cancelled_frame(config):
    listener = load.Listener(config, receipt(), None, tone_expectations(config.rooms), room_factory=FakeRoom)

    class Frame:
        pass

    class WaitingStream:
        def __init__(self):
            self.frame = Frame()
            self.ready = asyncio.Event()
            self.closed = False

        async def consume(self):
            frame = self.frame  # emulate last AudioFrame in a suspended coroutine
            self.ready.set()
            await asyncio.Future()
            return frame

        async def aclose(self):
            self.closed = True

    stream = WaitingStream()
    listener.selected_track = Frame()
    track_ref = weakref.ref(listener.selected_track)
    room_ref, stream_ref, frame_ref = weakref.ref(listener.room), weakref.ref(stream), weakref.ref(stream.frame)
    task = asyncio.create_task(stream.consume())
    task_ref = weakref.ref(task)
    listener.streams.append(stream)
    listener.tasks.append(task)
    listener.room.on("track_published", listener.publication)
    listener.handlers.append(("track_published", listener.publication))
    await stream.ready.wait()
    del stream, task
    assert await listener.close() == []
    await asyncio.sleep(0)
    gc.collect()
    assert all(reference() is None for reference in (room_ref, stream_ref, frame_ref, task_ref, track_ref))
    assert listener.room is None and listener.ws is None and listener.selected_sid is None
    assert not listener.tasks and not listener.streams and not listener.handlers


@pytest.mark.asyncio
async def test_pre_report_collection_observes_unraisable_and_fails_cleanup(config, monkeypatch):
    forwarded = []
    hook = lambda event: forwarded.append(type(event.exc_value).__name__)
    monkeypatch.setattr(sys, "unraisablehook", hook)

    class BadFinalizer:
        def __init__(self):
            self.cycle = self

        def __del__(self):
            raise AssertionError("native-like finalization failure")

    async def fake_run(config, **kwargs):
        BadFinalizer()  # cycle only collectible after the coroutine returns
        return {"success": True, "cleanup_failures": []}, 0

    monkeypatch.setattr(load, "_run_load", fake_run)
    report, code = await load.run_load(config)
    assert code == 1 and not report["success"]
    assert report["cleanup_failures"] == ["native_unraisable_finalization"]
    assert report["native_finalization"]["unraisable_exception_types"] == ["AssertionError"]
    assert forwarded == ["AssertionError"]  # original diagnostics hook is not suppressed
    assert sys.unraisablehook is hook


@pytest.mark.asyncio
async def test_unraisable_hook_restored_when_driver_unexpectedly_raises(config, monkeypatch):
    original = sys.unraisablehook

    async def broken(config, **kwargs):
        raise RuntimeError("offline unexpected setup failure")

    monkeypatch.setattr(load, "_run_load", broken)
    with pytest.raises(RuntimeError):
        await load.run_load(config)
    assert sys.unraisablehook is original


@pytest.mark.asyncio
async def test_wire_uses_selected_track_rtp_and_both_room_channels_without_double_count(config):
    from livekit.rtc._proto import stats_pb2 as stats

    def inbound(byte_count):
        return stats.RtcStats(inbound_rtp=stats.RtcStats.InboundRtp(
            received=stats.ReceivedRtpStreamStats(packets_received=20, packets_lost=3, jitter=.02),
            inbound=stats.InboundRtpStreamStats(bytes_received=byte_count)))

    candidate = stats.RtcStats(local_candidate=stats.RtcStats.LocalCandidate(
        candidate=stats.IceCandidateStats(address="secret-address", username_fragment="secret-ice",
                                           protocol="udp", candidate_type=0)))

    class Room(FakeRoom):
        async def get_rtc_stats(self):
            return SimpleNamespace(publisher_stats=[inbound(9999), candidate], subscriber_stats=[])

    class Track:
        async def get_stats(self):
            return [inbound(640)]

    listener = load.Listener(config, receipt(), None, tone_expectations(config.rooms), room_factory=Room)
    listener.selected_track = Track()
    listener.connected_at = listener.clock() - 2
    await listener.sample_wire()
    wire = listener.receipt.wire
    assert wire["available"] and wire["inbound_rtp"][0]["bytes"] == 640
    assert wire["inbound_rtp"][0]["packets_lost"] == 3
    assert wire["selected_track"]["provenance"] == "RemoteAudioTrack.get_stats"
    assert wire["room_channels"]["publisher_stats"]["record_count"] == 2
    assert wire["room_channels"]["subscriber_stats"]["status"] == "empty_records"
    assert wire["candidate_types"][0]["provenance"] == "publisher_stats"
    rate = listener.receipt.report(2)["wire_average_bps"]
    assert rate == 640 * 8 / listener.receipt.connected_seconds  # never 640+9999
    assert "secret-address" not in json.dumps(wire) and "secret-ice" not in json.dumps(wire)
    assert await listener.close() == [] and listener.selected_track is None


@pytest.mark.asyncio
async def test_wire_publisher_only_diagnostics_do_not_invent_selected_rtp_rate(config):
    from livekit.rtc._proto import stats_pb2 as stats

    class Room(FakeRoom):
        async def get_rtc_stats(self):
            candidate = stats.RtcStats(remote_candidate=stats.RtcStats.RemoteCandidate(
                candidate=stats.IceCandidateStats(protocol="udp", candidate_type=0)))
            return SimpleNamespace(publisher_stats=[candidate], subscriber_stats=[])

    listener = load.Listener(config, receipt(), None, tone_expectations(config.rooms), room_factory=Room)
    await listener.sample_wire()
    assert listener.receipt.wire["available"]
    assert listener.receipt.wire["selected_track"]["status"] == "missing_selected_track"
    assert listener.receipt.wire["inbound_rtp"] == []
    assert listener.receipt.report(2)["wire_average_bps"] is None
    await listener.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [False, True])
async def test_empty_stats_and_failed_apis_have_distinct_evidence(config, failed):
    class Room(FakeRoom):
        async def get_rtc_stats(self):
            if failed:
                raise RuntimeError("private room failure")
            return SimpleNamespace(publisher_stats=[], subscriber_stats=[])

    class Track:
        async def get_stats(self):
            if failed:
                raise ValueError("private track failure")
            return []

    listener = load.Listener(config, receipt(), None, tone_expectations(config.rooms), room_factory=Room)
    listener.selected_track = Track()
    await listener.sample_wire()
    wire = listener.receipt.wire
    assert not wire["available"]
    expected = "api_failed" if failed else "empty_records"
    assert wire["selected_track"]["status"] == expected
    assert all(channel["status"] == expected for channel in wire["room_channels"].values())
    if not failed:
        assert wire["selected_track"]["record_count"] == 0
    assert listener.receipt.report(2)["wire_average_bps"] is None
    assert "private" not in json.dumps(wire)
    await listener.close()


def test_missing_optional_wire_counters_remain_null():
    from livekit.rtc._proto import stats_pb2 as stats

    record = stats.RtcStats(inbound_rtp=stats.RtcStats.InboundRtp(
        received=stats.ReceivedRtpStreamStats(packets_received=10)))
    result = load.wire_stats([record])
    assert result["inbound_rtp"] == [{"bytes": None, "packets_received": 10, "packets_lost": None, "jitter_seconds": None}]


@pytest.mark.asyncio
@pytest.mark.parametrize("message,reason", [
    ("Invalid decoded PCM format.", "invalid_pcm_format"),
    ("Decoded identity window must be 100 ms to 8 seconds.", "invalid_window_length"),
    ("Decoded audio has no positive tone energy.", "insufficient_centered_energy"),
    ("Decoded tone identity is missing or ambiguous.", "missing_or_ambiguous_spectral_identity"),
    ("private unexpected classifier detail", "unrecognized_marker_error"),
])
async def test_marker_errors_retain_safe_bounded_reason_without_payload(config, monkeypatch, message, reason):
    from tests.load import MarkerError

    def reject(*args):
        raise MarkerError(message)

    monkeypatch.setattr(load, "classify_tone", reject)
    listener = load.Listener(config, receipt(), None, tone_expectations(config.rooms), room_factory=FakeRoom)
    await listener.consume_audio(Stream(sine_pcm(480)))
    assert listener.receipt.failure == f"decoded_identity_{reason}"
    diagnostic = listener.receipt.identity_failure
    assert diagnostic["reason"] == reason and diagnostic["exception_type"] == "MarkerError"
    assert 2400 <= diagnostic["window"]["trimmed_samples"] <= 4800
    assert diagnostic["window"]["window_samples"] == 4800
    assert listener.receipt.identities == 0
    assert "private" not in json.dumps(listener.receipt.report(1))
    await listener.close()


@pytest.mark.asyncio
async def test_voiced_nonmatching_boundary_window_still_fails_identity(config):
    import numpy as np

    # A tone fragment followed by a strongly voiced broadband tail remains an
    # eligible contiguous envelope but lacks dominant expected spectral energy.
    # Reject it; segmentation must not hide continuously energized noise.
    rng = np.random.default_rng(9)
    fragment = np.frombuffer(sine_pcm(480, 1200), dtype="<i2")
    tail = rng.normal(0, 6000, 3600).clip(-32768, 32767).astype("<i2")
    pcm = np.concatenate((fragment, tail)).astype("<i2").tobytes()
    listener = load.Listener(config, receipt(), None, tone_expectations(config.rooms), room_factory=FakeRoom)
    await listener.consume_audio(Stream(pcm))
    assert listener.receipt.failure == "decoded_identity_missing_or_ambiguous_spectral_identity"
    diagnostic = listener.receipt.identity_failure["window"]
    assert diagnostic["above_180_sample_count"] > 2400
    assert diagnostic["trimmed_centered_rms"] > 100
    assert listener.receipt.identities == 0
    await listener.close()


@pytest.mark.asyncio
async def test_generic_decoded_stream_error_records_type_not_exception_message(config):
    class BrokenStream:
        def __aiter__(self):
            return self

        async def __anext__(self):
            raise RuntimeError("private stream payload")

    listener = load.Listener(config, receipt(), None, tone_expectations(config.rooms), room_factory=FakeRoom)
    await listener.consume_audio(BrokenStream())
    assert listener.receipt.identity_failure == {"reason": "stream_or_classifier_exception", "exception_type": "RuntimeError", "window": None}
    assert "private" not in json.dumps(listener.receipt.report(1))
    await listener.close()


@pytest.mark.asyncio
async def test_short_strong_boundary_cannot_borrow_low_noise_tail_duration(config):
    import numpy as np

    rng = np.random.default_rng(11)
    tone = np.frombuffer(sine_pcm(480, 1032), dtype="<i2")  # 43 ms
    tail = rng.normal(0, 120, 1920).astype("<i2")  # 80 ms, some samples exceed 180
    signal = np.concatenate((tone, tail, np.zeros(4800 - 2952, dtype="<i2")))
    above = np.flatnonzero(np.abs(signal.astype(float)) >= 180)
    assert above[-1] - above[0] + 1 > 2400  # old span admitted this false window
    assert load.energized_identity_regions(signal.astype(float)) == []
    listener = load.Listener(config, receipt(), None, tone_expectations(config.rooms), room_factory=FakeRoom)
    listener.receipt.selected_tracks = 1
    listener.receipt.last_caption_at = listener.clock()
    await listener.consume_audio(Stream(signal.astype("<i2").tobytes()))
    assert listener.receipt.failure == "decoded_stream_ended"  # no classifier failure
    assert listener.receipt.identities == 0 and listener.receipt.last_identity_at is None
    assert listener.receipt.identity_failure is None
    assert not listener.receipt.receiving(listener.clock(), 20, True)
    await listener.close()


@pytest.mark.asyncio
async def test_contiguous_low_gain_correct_tone_passes_without_sample_density_gate(config):
    import numpy as np

    # Exactly 100 ms at amplitude 200 (RMS ~141), followed by silence.
    tone = (np.sin(np.arange(2400) * 2 * np.pi * 480 / 24000) * 200).astype("<i2")
    signal = np.concatenate((tone, np.zeros(2400, dtype="<i2")))
    assert load.energized_identity_regions(signal.astype(float)) == [(0, 2400)]
    listener = load.Listener(config, receipt(), None, tone_expectations(config.rooms), room_factory=FakeRoom)
    await listener.consume_audio(Stream(signal.tobytes()))
    assert listener.receipt.identities == 1 and listener.receipt.last_identity_at is not None
    assert listener.receipt.identity_failure is None
    await listener.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("frequency", [720, 960])
async def test_contiguous_wrong_language_or_room_still_rejected(config, frequency):
    listener = load.Listener(config, receipt(), None, tone_expectations(config.rooms), room_factory=FakeRoom)
    await listener.consume_audio(Stream(sine_pcm(frequency, 4800)))
    assert listener.receipt.failure == "wrong_decoded_room_language"
    assert listener.receipt.identities == 0 and listener.receipt.last_identity_at is None
    await listener.close()


@pytest.mark.asyncio
async def test_continuous_voiced_noise_still_faces_unchanged_spectral_gate(config):
    import numpy as np

    signal = np.random.default_rng(17).normal(0, 3000, 4800).astype("<i2")
    assert load.energized_identity_regions(signal.astype(float)) == [(0, 4800)]
    listener = load.Listener(config, receipt(), None, tone_expectations(config.rooms), room_factory=FakeRoom)
    await listener.consume_audio(Stream(signal.tobytes()))
    assert listener.receipt.failure == "decoded_identity_missing_or_ambiguous_spectral_identity"
    assert listener.receipt.identities == 0
    await listener.close()


def test_envelope_requires_twenty_contiguous_blocks_not_combined_fragments():
    import numpy as np

    signal = np.zeros(4800)
    signal[:1200] = 1000
    signal[1320:2520] = 1000
    assert load.energized_identity_regions(signal) == []


def wav_bytes(frequency=480, pcm=None):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(24000)
        audio.writeframes(sine_pcm(frequency) if pcm is None else pcm)
    return buffer.getvalue()


def live_config(environment, path, raw):
    env = {**environment, "PARRO_LOAD_LIVE_AUTHORIZED": "1", "PARRO_LOAD_MAX_PROVIDER_CALLS": "6000",
           "PARRO_LOAD_AUTHORIZED_AUDIO_FIXTURE": str(path),
           "PARRO_LOAD_APPROVED_AUDIO_SHA256": hashlib.sha256(raw).hexdigest()}
    return load.validate_config(run=True, base_url=env["PARRO_LOAD_APPROVED_TARGET"],
                                rooms=("room-a", "room-b", "room-c"), provider_mode="live", environment=env)


@pytest.mark.asyncio
@pytest.mark.parametrize("retarget", [False, True])
async def test_approved_snapshot_survives_overwrite_or_symlink_retarget_for_three_sources(environment, tmp_path, monkeypatch, retarget):
    raw_a, raw_b = wav_bytes(480), wav_bytes(720)
    path_a, path_b = tmp_path / "a.wav", tmp_path / "b.wav"
    path_a.write_bytes(raw_a)
    path_b.write_bytes(raw_b)
    selected = tmp_path / "approved.wav"
    if retarget:
        selected.symlink_to(path_a)
    else:
        selected.write_bytes(raw_a)
    config = live_config(environment, selected, raw_a)
    if retarget:
        selected.unlink()
        selected.symlink_to(path_b)
    else:
        selected.write_bytes(raw_b)
    assert config.fixture.pcm == sine_pcm(480)
    assert config.fixture.sha256 == hashlib.sha256(raw_a).hexdigest()
    assert "pcm" not in repr(config) and "private-password" not in repr(config)
    assert repr(config.fixture).find("pcm=") == -1
    transport = FakeTransport(config)
    sources = [load.Source(config, room, FakeApi(transport), transport, identity(config)) for room in config.rooms]
    assert all(source.config.fixture is config.fixture for source in sources)
    clock = Clock()
    monkeypatch.setattr(load.asyncio, "sleep", clock.sleep)
    captured = []

    class Socket:
        async def send(self, raw):
            captured.append(base64.b64decode(json.loads(raw)["pcm"]))
            raise asyncio.CancelledError

    def forbid_open(*args, **kwargs):
        raise AssertionError("source must not reopen fixture")

    monkeypatch.setattr(load.Path, "open", forbid_open)
    for source in sources:
        source.claim, source.started_at, source.ws, source.clock = {"source_generation": 1}, clock(), Socket(), clock
        with pytest.raises(asyncio.CancelledError):
            await source.feed()
    assert captured == [sine_pcm(480)[:960]] * 3


def test_snapshot_one_bounded_read_hash_and_decode_same_bytes(environment, tmp_path, monkeypatch):
    raw = wav_bytes()
    calls = []

    class File(io.BytesIO):
        def read(self, size=-1):
            calls.append(size)
            return super().read(size)

    monkeypatch.setattr(load.Path, "open", lambda *args, **kwargs: File(raw))
    config = live_config(environment, tmp_path / "not-reopened.wav", raw)
    assert calls == [1024 * 1024 + 1]
    assert config.fixture.pcm == sine_pcm(480)
    assert config.fixture.samples == 12000 and config.fixture.file_bytes == len(raw)
    with pytest.raises(FrozenInstanceError):
        config.fixture.pcm = b"replacement"


@pytest.mark.parametrize("case", ["oversize", "truncated", "partial", "format", "silence", "dc", "sha"])
def test_invalid_snapshot_rejected_before_transport_activity(environment, tmp_path, monkeypatch, case):
    raw = wav_bytes()
    if case == "oversize":
        raw = b"x" * (1024 * 1024 + 1)
    elif case == "truncated":
        raw = raw[:-2]
    elif case == "partial":
        raw = wav_bytes(pcm=b"\x01" * 2401)
    elif case == "format":
        raw = b"not a wave"
    elif case == "silence":
        raw = wav_bytes(pcm=b"\0\0" * 12000)
    elif case == "dc":
        raw = wav_bytes(pcm=b"\x20\x03" * 12000)
    path = tmp_path / "input.wav"
    path.write_bytes(raw)
    monkeypatch.setattr(load, "Transport", lambda *args: pytest.fail("network before fixture validation"))
    approved = wav_bytes(720) if case == "sha" else raw
    with pytest.raises(load.LoadError):
        live_config(environment, path, approved)


def test_snapshot_hash_failure_has_safe_code(tmp_path, monkeypatch):
    path = tmp_path / "audio.wav"
    path.write_bytes(wav_bytes())

    def fail(*args):
        raise RuntimeError("private hash detail")

    monkeypatch.setattr(load.hashlib, "sha256", fail)
    with pytest.raises(load.LoadError, match="live_fixture_sha_error"):
        load.snapshot_fixture(str(path), "approved")


@pytest.mark.asyncio
@pytest.mark.parametrize("late_error", [False, True])
@pytest.mark.parametrize("interruption", ["cancel", "timeout"])
async def test_listener_cancel_after_native_request_drains_late_result_and_public_cleanup(config, late_error, interruption, monkeypatch):
    requested, release = asyncio.Event(), asyncio.Event()

    class Room(FakeRoom):
        subscriptions = 0
        connected = False

        async def connect(self, url, token, options):
            self.subscriptions += 1
            requested.set()
            try:
                await release.wait()
                if late_error:
                    raise RuntimeError("safe fake connect failure")
                self.connected = True
            finally:
                self.subscriptions -= 1  # SDK consumes callback queue normally

        async def disconnect(self):
            self.connected = False
            await super().disconnect()

    class Client:
        async def post(self, path, body):
            if path.endswith("join"):
                return {"participant_id": "owned", "chosen_language": "en", "csrf_token": "secret"}
            return {"room_id": "room-a", "url": config.media_url, "token": "secret"}

    class Socket:
        async def recv(self):
            return json.dumps({"type": "state", "snapshot": {"room_id": "room-a"}})

        def __aiter__(self):
            return self

        async def __anext__(self):
            await asyncio.Future()

        async def close(self):
            pass

    class Transport:
        async def socket(self, *args):
            return Socket()

    listener = load.Listener(config, receipt(), Client(), tone_expectations(config.rooms), room_factory=Room)
    room = listener.room
    if interruption == "timeout":
        original_wait = asyncio.wait_for

        async def deadline(awaitable, timeout):
            if timeout == 20:
                await requested.wait()
                awaitable.cancel()  # cancel shield wrapper, never owned SDK task
                raise TimeoutError
            return await original_wait(awaitable, timeout)

        monkeypatch.setattr(load.asyncio, "wait_for", deadline)
    start = asyncio.create_task(listener.start("event", "join", Transport()))
    await requested.wait()
    native = listener.connect_task
    if interruption == "cancel":
        start.cancel()
    await asyncio.sleep(0)
    if interruption == "cancel":
        start.cancel()  # neither cancellation is forwarded into SDK connect
    await asyncio.sleep(0)
    assert not native.done() and room.subscriptions == 1
    release.set()
    with pytest.raises(asyncio.CancelledError if interruption == "cancel" else TimeoutError):
        await start
    assert native.done() and not native.cancelled()
    assert room.subscriptions == 0 and room.disconnected and not room.connected
    assert listener.room is None and listener.connect_task is None and not listener.handlers
    errors = await listener.close()
    assert errors == (["rtc_connect_failed"] if late_error else [])


@pytest.mark.asyncio
async def test_close_repeated_cancellation_drains_connect_and_disconnect(config):
    connect_ready, connect_release = asyncio.Event(), asyncio.Event()
    disconnect_ready, disconnect_release = asyncio.Event(), asyncio.Event()

    class Room(FakeRoom):
        async def connect(self, *args):
            connect_ready.set()
            await connect_release.wait()

        async def disconnect(self):
            disconnect_ready.set()
            await disconnect_release.wait()
            await super().disconnect()

    listener = load.Listener(config, receipt(), None, tone_expectations(config.rooms), room_factory=Room)
    room = listener.room
    listener.connect_task = asyncio.create_task(room.connect())
    await connect_ready.wait()
    closing = asyncio.create_task(listener.close())
    await asyncio.sleep(0)
    closing.cancel()
    await asyncio.sleep(0)
    closing.cancel()
    connect_release.set()
    await disconnect_ready.wait()
    closing.cancel()
    disconnect_release.set()
    with pytest.raises(asyncio.CancelledError):
        await closing
    assert room.disconnected and listener.room is None and listener.connect_task is None
    assert listener.receipt.closed


@pytest.mark.asyncio
async def test_public_disconnect_failure_remains_cleanup_failure(config):
    class Room(FakeRoom):
        async def disconnect(self):
            raise RuntimeError("private disconnect error")

    listener = load.Listener(config, receipt(), None, tone_expectations(config.rooms), room_factory=Room)
    assert await listener.close() == ["rtc_disconnect"]
    assert not listener.receipt.closed and listener.room is None


@pytest.mark.asyncio
async def test_direct_live_config_without_snapshot_rejected_before_client(config, monkeypatch):
    monkeypatch.setattr(load, "Transport", lambda *args: pytest.fail("no activity without pinned fixture"))
    with pytest.raises(load.LoadError, match="approved_live_snapshot_required"):
        await load.run_load(replace(config, provider_mode="live", provider_call_budget=6000))


def test_worker_fleet_protocol_handshake_generation_closing_and_bounded_exit(config):
    async def scenario():
        fleet = load.WorkerFleet(replace(config, listeners_per_worker=1))
        await fleet.spawn()
        await fleet.set_generation("room", 2)
        assert await fleet.closing([]) == []
        telemetry = fleet.telemetry()
        errors, unraisable = await load.close_fleet(fleet)
        return telemetry, errors, unraisable, fleet.workers[0]

    telemetry, errors, unraisable, worker = asyncio.run(scenario())
    assert telemetry["workers"] == 1 and telemetry["lost_before_exit"] == 0
    assert errors == [] and unraisable == []
    assert worker.process.returncode == 0 and worker.lost_before_exit is False


def test_lost_worker_fails_its_listeners_with_explicit_code(config):
    async def scenario():
        fleet = load.WorkerFleet(replace(config, listeners_per_worker=1))
        await fleet.spawn()
        receipt = load.Receipt(0, "room", "ko")
        proxy = load.RemoteListener(fleet, receipt)
        fleet.workers[0].proxies[0] = proxy
        fleet.workers[0].process.kill()
        await fleet.workers[0].reader
        with pytest.raises(load.LoadError, match="listener_worker_exited"):
            await fleet.workers[0].request({"op": "closing"}, 1)
        errors, _ = await load.close_fleet(fleet)
        return receipt, errors

    receipt, errors = asyncio.run(scenario())
    assert receipt.failure == "listener_worker_exited"
    assert errors == ["listener_worker_exit_nonzero"]


def test_reparented_worker_exits_even_while_its_stdin_stays_open():
    stdin_read, stdin_write = os.pipe()  # This test keeps the write end open: no stdin EOF.
    stdout_read, stdout_write = os.pipe()  # EOF here means the worker process is gone.
    launcher = (
        "import os, subprocess, sys; stdin, stdout = map(int, sys.argv[1:]); "
        "p = subprocess.Popen([sys.executable, '-m', 'tests.load.room_load', '--worker'], stdin=stdin, "
        "stdout=stdout, stderr=subprocess.DEVNULL, pass_fds=(stdin, stdout), "
        "env={**os.environ, 'PARRO_LOAD_WORKER_PARENT': str(os.getpid())}); print(p.pid)"
    )
    try:
        launched = subprocess.run(
            [sys.executable, "-c", launcher, str(stdin_read), str(stdout_write)],
            cwd=Path(load.__file__).resolve().parents[2], pass_fds=(stdin_read, stdout_write),
            capture_output=True, text=True, timeout=30, check=True,
        )
        pid = int(launched.stdout)
        os.close(stdout_write)
        stdout_write = None
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            ready, _, _ = select.select([stdout_read], [], [], max(0., deadline - time.monotonic()))
            if ready and os.read(stdout_read, 65536) == b"":
                break
        else:
            os.kill(pid, signal.SIGKILL)
            pytest.fail("reparented worker kept running")
    finally:
        for fd in (stdin_read, stdin_write, stdout_read, stdout_write):
            if fd is not None:
                os.close(fd)
