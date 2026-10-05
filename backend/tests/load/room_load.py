"""Opt-in isolated-app load driver: native decoded RTC + captions, not browsers.

Credentials, approval identity and live fixture authorization come from the
environment. No application/SFU provisioning, direct publishing or audio files
are produced. JSON stdout retains bounded receipts even when the run fails.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import gc
import hashlib
import io
import ipaddress
import json
import math
import os
import resource
import ssl
import sys
import time
import wave
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping
from urllib.parse import urlsplit

import httpx
import numpy as np
from livekit import rtc
from websockets.asyncio.client import connect

from tests.load import MarkerError, classify_tone, mock_source_pcm, tone_expectations, valid_room_id, valid_run_id


class LoadError(ValueError):
    """Safe fixed-code failure. Never include HTTP/provider payloads or secrets."""


def marker_failure_reason(error):
    return {
        "Invalid decoded PCM format.": "invalid_pcm_format",
        "Decoded identity window must be 100 ms to 8 seconds.": "invalid_window_length",
        "Decoded audio has no positive tone energy.": "insufficient_centered_energy",
        "Decoded tone identity is missing or ambiguous.": "missing_or_ambiguous_spectral_identity",
    }.get(str(error), "unrecognized_marker_error")


def identity_window_metrics(signal, first, last):
    """Bounded scalar diagnostics only: no PCM, captions or spectral history."""
    trimmed = signal[first:last + 1]
    centered = trimmed - trimmed.mean()
    return {"window_samples": len(signal), "trimmed_samples": len(trimmed),
            "trim_start_sample": int(first), "trim_end_sample_exclusive": int(last + 1),
            "window_rms": float(np.sqrt(np.mean(signal * signal))),
            "trimmed_centered_rms": float(np.sqrt(np.mean(centered * centered))),
            "above_180_sample_count": int(np.count_nonzero(np.abs(trimmed) >= 180)),
            "scope": "last attempted 200 ms decoded spectral window; scalar diagnostics, not acoustic sequence"}


def energized_identity_regions(signal):
    """Maximal contiguous >=100 ms runs of energized 5 ms RMS blocks.

    A boundary's short strong tone must not borrow duration from its low-energy
    decoder tail. The relative threshold preserves gain scaling; the absolute
    floor matches the classifier's existing minimum energy, not a density gate.
    Only complete blocks are eligible, within the bounded 200 ms input window.
    """
    blocks = signal[:len(signal) // 120 * 120].reshape(-1, 120)
    if not len(blocks):
        return []
    rms = np.sqrt(np.mean(blocks * blocks, axis=1))
    threshold = max(100., float(rms.max()) * .25)
    regions = []
    start = None
    for index in range(len(rms) + 1):
        active = index < len(rms) and rms[index] >= threshold
        if active and start is None:
            start = index
        elif not active and start is not None:
            if index - start >= 20:
                regions.append((start * 120, index * 120))
            start = None
    return regions


def origin(value: str, schemes=("http", "https")) -> str:
    try:
        parsed = urlsplit(value)
        if (parsed.scheme not in schemes or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.path not in ("", "/")
                or parsed.query or parsed.fragment or (parsed.port is not None and not 1 <= parsed.port <= 65535)):
            raise ValueError
        return f"{parsed.scheme}://{parsed.netloc}"
    except (TypeError, ValueError):
        raise LoadError("invalid_target_origin") from None


def loopback(value: str) -> bool:
    host = urlsplit(value).hostname
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host or "").is_loopback
    except ValueError:
        return False


@dataclass(frozen=True, slots=True)
class AudioFixture:
    pcm: bytes = field(repr=False)
    sha256: str
    file_bytes: int
    samples: int
    sample_rate: int = 24000
    channels: int = 1
    sample_width: int = 2


@dataclass(frozen=True)
class Config:
    base_url: str
    rooms: tuple[str, ...]
    listeners_per_room: int
    duration_seconds: int
    provider_mode: str
    run_id: str
    media_url: str
    username: str = field(repr=False)
    password: str = field(repr=False)
    warmup_seconds: int = 30
    drain_seconds: int = 30
    rss_limit_mb: int = 2048
    receipt_window_seconds: int = 20
    provider_call_budget: int = 0
    fixture: AudioFixture | None = field(default=None, repr=False)
    ca_file: str | None = None
    listeners_per_worker: int = 25

    @property
    def source_budget_required(self):
        return self.warmup_seconds + self.duration_seconds + self.drain_seconds

    @property
    def fixture_sha256(self):
        return self.fixture.sha256 if self.fixture is not None else None


def validate_config(*, run: bool, base_url: str, rooms, listeners_per_room=150,
                    duration_seconds=1800, provider_mode="mock", warmup_seconds=30,
                    drain_seconds=30, rss_limit_mb=2048, receipt_window_seconds=20, listeners_per_worker=25,
                    environment: Mapping[str, str] | None = None) -> Config:
    env = os.environ if environment is None else environment
    if not run:
        raise LoadError("explicit_run_required")
    target = origin(base_url)
    if env.get("PARRO_LOAD_APPROVED_TARGET") != target:
        raise LoadError("exact_target_approval_required")
    if loopback(target):
        if env.get("PARRO_LOAD_ALLOW_LOOPBACK") != "1":
            raise LoadError("loopback_authorization_required")
    elif not target.startswith("https://") or env.get("PARRO_LOAD_REMOTE_AUTHORIZED") != "1":
        raise LoadError("remote_https_authorization_required")
    values = {"listeners": (listeners_per_room, 1, 150), "duration": (duration_seconds, 1, 1800),
              "warmup": (warmup_seconds, 1, 240), "drain": (drain_seconds, 1, 120),
              "rss": (rss_limit_mb, 64, 8192), "receipt_window": (receipt_window_seconds, 5, 60),
              "listeners_per_worker": (listeners_per_worker, 1, 30)}
    for name, (value, minimum, maximum) in values.items():
        if type(value) is not int or not minimum <= value <= maximum:
            raise LoadError(f"invalid_{name}_bound")
    if warmup_seconds + drain_seconds > 300:
        raise LoadError("additional_source_time_exceeds_300")
    room_ids = tuple(rooms)
    if len(room_ids) != 3 or len(set(room_ids)) != 3 or not all(valid_room_id(room) for room in room_ids):
        raise LoadError("exactly_three_unique_rooms_required")
    run_id = env.get("PARRO_LOAD_RUN_ID", "")
    if not valid_run_id(run_id):
        raise LoadError("explicit_run_identity_required")
    if provider_mode not in ("mock", "live"):
        raise LoadError("invalid_provider_mode")
    media = origin(env.get("PARRO_LOAD_APPROVED_MEDIA_URL", ""), ("ws", "wss"))
    if not loopback(media) and (media.startswith("ws://") or env.get("PARRO_LOAD_REMOTE_AUTHORIZED") != "1"):
        raise LoadError("remote_media_authorization_required")
    username, password = env.get("PARRO_LOAD_ADMIN_USERNAME", ""), env.get("PARRO_LOAD_ADMIN_PASSWORD", "")
    if not username or not password:
        raise LoadError("admin_credentials_required")
    budget, fixture = 0, None
    if provider_mode == "live":
        if env.get("PARRO_LOAD_LIVE_AUTHORIZED") != "1":
            raise LoadError("live_authorization_required")
        try:
            budget = int(env.get("PARRO_LOAD_MAX_PROVIDER_CALLS", "0"))
        except ValueError:
            raise LoadError("invalid_provider_request_budget") from None
        if not 1 <= budget <= 65536:
            raise LoadError("invalid_provider_request_budget")
        path = env.get("PARRO_LOAD_AUTHORIZED_AUDIO_FIXTURE", "")
        fixture = snapshot_fixture(path, env.get("PARRO_LOAD_APPROVED_AUDIO_SHA256", ""))
    ca_file = env.get("PARRO_LOAD_CA_FILE")
    if ca_file and not Path(ca_file).is_file():
        raise LoadError("invalid_ca_file")
    return Config(target, room_ids, listeners_per_room, duration_seconds, provider_mode,
                  run_id, media, username, password, warmup_seconds, drain_seconds,
                  rss_limit_mb, receipt_window_seconds, budget, fixture, ca_file, listeners_per_worker)


def snapshot_fixture(path: str, approved_sha256: str) -> AudioFixture:
    """One bounded read; approval, WAV metadata and PCM share immutable bytes."""
    candidate = Path(path).expanduser()
    if not path or not candidate.is_absolute():
        raise LoadError("invalid_live_fixture_path")
    try:
        with candidate.open("rb") as file:
            raw = file.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise LoadError("oversize_live_fixture")
        try:
            digest = hashlib.sha256(raw).hexdigest()
        except Exception:
            raise LoadError("live_fixture_sha_error") from None
        if approved_sha256 != digest:
            raise LoadError("exact_audio_fixture_approval_required")
        if len(raw) < 12 or raw[:4] != b"RIFF" or raw[8:12] != b"WAVE":
            raise LoadError("invalid_live_fixture_format")
        riff_end = int.from_bytes(raw[4:8], "little") + 8
        if riff_end != len(raw):
            raise LoadError("truncated_or_partial_live_fixture")
        offset = 12
        while offset < riff_end:
            if offset + 8 > riff_end:
                raise LoadError("truncated_or_partial_live_fixture")
            size = int.from_bytes(raw[offset + 4:offset + 8], "little")
            end = offset + 8 + size
            if end > riff_end or (raw[offset:offset + 4] == b"data" and size % 2):
                raise LoadError("truncated_or_partial_live_fixture")
            offset = end + (size % 2)
        if offset != riff_end:
            raise LoadError("truncated_or_partial_live_fixture")
        with wave.open(io.BytesIO(raw), "rb") as source:
            if (source.getnchannels() != 1 or source.getsampwidth() != 2 or source.getframerate() != 24000
                    or source.getcomptype() != "NONE"
                    or not 0 < source.getnframes() <= 180000):
                raise LoadError("invalid_live_fixture_format")
            samples = source.getnframes()
            pcm = source.readframes(samples)
            if len(pcm) != samples * 2 or source.readframes(1):
                raise LoadError("truncated_or_partial_live_fixture")
        signal = np.frombuffer(pcm, dtype="<i2").astype(float)
        signal -= signal.mean()
        if not np.any(signal):
            raise LoadError("zero_live_fixture")
        return AudioFixture(pcm, digest, len(raw), samples)
    except (wave.Error, OSError, EOFError):
        raise LoadError("unreadable_live_fixture") from None


def validate_identity(config: Config, identity: dict):
    if (identity.get("test_fixture") is not True or identity.get("isolation") != "fresh-in-memory-disposable"
            or identity.get("run_id") != config.run_id or identity.get("provider_mode") != config.provider_mode
            or identity.get("api_origin") != config.base_url
            or identity.get("livekit_public_url") != config.media_url
            or set(identity.get("room_ids", [])) != set(config.rooms) or len(identity.get("room_ids", [])) != 3
            or identity.get("source_language") not in ("en", "ko")
            or identity.get("listener_languages") != ["en", "ko"]):
        raise LoadError("fixture_identity_mismatch")
    cap = identity.get("max_active_source_seconds")
    if type(cap) is not int or not config.source_budget_required <= cap <= 2100:
        raise LoadError("insufficient_source_lifetime_budget")
    if identity.get("max_provider_calls") != config.provider_call_budget:
        raise LoadError("provider_request_budget_mismatch")
    if identity.get("authorized_audio_fixture_sha256") != config.fixture_sha256:
        raise LoadError("live_fixture_hash_mismatch")
    if config.provider_mode == "mock" and identity.get("tone_expectations_hz") != tone_expectations(config.rooms):
        raise LoadError("mock_tone_contract_mismatch")


class Intervals:
    def __init__(self):
        self.values = deque(maxlen=4096)
        self.count = 0
        self.maximum = 0.0

    def add(self, value):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            raise LoadError("invalid_measured_interval")
        self.count += 1
        self.maximum = max(self.maximum, value)
        self.values.append(float(value))

    def report(self):
        ordered = sorted(self.values)
        return {"count": self.count, "retained_samples": len(ordered),
                "percentile_scope": "most recent at most 4096 measurements", "p50": ordered[len(ordered) // 2] if ordered else None,
                "p95": ordered[max(0, math.ceil(len(ordered) * .95) - 1)] if ordered else None,
                "max": self.maximum if ordered else None}


@dataclass
class Receipt:
    client_id: int
    room_id: str
    language: str
    generation: int | None = None
    pcm_bytes: int = 0
    positive_frames: int = 0
    identities: int = 0
    captions: int = 0
    timelines: int = 0
    last_caption: int | None = None
    last_timeline: int | None = None
    output_end: int | None = None
    source_end: int | None = None
    last_media_at: float | None = None
    last_identity_at: float | None = None
    last_caption_at: float | None = None
    selected_tracks: int = 0
    peak_selected_tracks: int = 0
    reconnects: int = 0
    gaps: int = 0
    duplicates: int = 0
    out_of_order: int = 0
    failure: str | None = None
    identity_failure: dict | None = None
    closed: bool = False
    wire: dict = field(default_factory=lambda: {"available": False})
    connected_seconds: float = 0.
    server_intervals: Intervals = field(default_factory=Intervals)

    def caption(self, message, now):
        kind = message.get("type")
        if kind == "state":
            snapshot = message.get("snapshot", {})
            if snapshot.get("room_id") != self.room_id:
                raise LoadError("wrong_room_state")
            if self.captions and (snapshot.get("source_generation") != self.generation
                                  or snapshot.get("running") is not True or snapshot.get("error")):
                raise LoadError("active_source_state_changed")
            return
        if kind in ("gap", "error", "reset"):
            self.gaps += kind == "gap"
            raise LoadError(f"caption_{kind}")
        if kind not in ("caption", "timeline"):
            raise LoadError("unknown_stream_message")
        if message.get("room_id", self.room_id if kind == "timeline" else None) != self.room_id:
            raise LoadError("wrong_room_caption")
        if message.get("generation") != self.generation:
            raise LoadError("wrong_source_generation")
        sequence = message.get("sequence")
        if type(sequence) is not int or sequence < 0:
            raise LoadError("invalid_caption_sequence")
        if kind == "caption":
            if self.last_caption is not None and sequence != self.last_caption + 1:
                self.duplicates += sequence == self.last_caption
                self.out_of_order += sequence < self.last_caption
                self.gaps += sequence > self.last_caption + 1
                raise LoadError("noncontiguous_caption_sequence")
            if self.last_caption is None and sequence != 0:
                raise LoadError("initial_caption_missing")
            if message.get("confirmed") is not True or not isinstance(message.get("text"), str) or not message["text"]:
                raise LoadError("invalid_final_caption")
            start, end = message.get("source_start"), message.get("source_end")
            if type(start) is not int or type(end) is not int or start < 0 or end <= start or (self.source_end is not None and start < self.source_end):
                raise LoadError("invalid_source_offsets")
            self.source_end, self.last_caption = end, sequence
            self.captions += 1
            self.last_caption_at = now
        else:
            if (message.get("state") != "played" or self.last_caption is None or sequence > self.last_caption
                    or sequence != (0 if self.last_timeline is None else self.last_timeline + 1)):
                raise LoadError("timeline_sequence_mismatch")
            output = message.get("output", {})
            start, end = output.get("start_sample"), output.get("end_sample")
            if type(start) is not int or type(end) is not int or start != (self.output_end or 0) or end <= start:
                raise LoadError("invalid_timeline_offsets")
            self.server_intervals.add(message.get("server_processing_seconds"))
            self.output_end, self.last_timeline = end, sequence
            self.timelines += 1

    def receiving(self, now, window, mock):
        return (self.failure is None and self.selected_tracks == 1 and self.positive_frames > 0
                and (not mock or (self.last_identity_at is not None and now - self.last_identity_at <= window)) and self.last_media_at is not None
                and now - self.last_media_at <= window and self.last_caption_at is not None
                and now - self.last_caption_at <= window)

    def validate_final(self, mock):
        if self.failure or self.positive_frames == 0 or self.pcm_bytes == 0 or (mock and self.identities == 0):
            raise LoadError("missing_or_zero_media_receipt")
        if self.captions == 0 or self.timelines != self.captions or self.last_timeline != self.last_caption:
            raise LoadError("final_caption_or_timeline_missing")
        if self.peak_selected_tracks != 1 or self.gaps or self.duplicates or self.out_of_order:
            raise LoadError("invalid_final_receipt")

    def report(self, seconds):
        seconds = self.connected_seconds or seconds
        return {"client_id": self.client_id, "room_id": self.room_id, "language": self.language,
                "decoded_pcm_bytes": self.pcm_bytes, "decoded_pcm_bps": self.pcm_bytes * 8 / seconds if seconds > 0 else None,
                "decoded_rate_scope": "local decoded PCM, NOT network bitrate", "positive_frames": self.positive_frames,
                "validated_mock_identity_windows": self.identities, "captions": self.captions, "timelines": self.timelines,
                "last_caption_sequence": self.last_caption, "last_timeline_sequence": self.last_timeline,
                "current_selected_tracks": self.selected_tracks, "peak_selected_tracks": self.peak_selected_tracks,
                "gaps": self.gaps, "duplicates": self.duplicates, "out_of_order": self.out_of_order,
                "reconnects": self.reconnects, "wire": self.wire, "failure": self.failure, "closed": self.closed,
                "identity_failure": self.identity_failure,
                "receipt_observation_seconds": seconds,
                "wire_average_bps": sum(row["bytes"] or 0 for row in self.wire.get("inbound_rtp", [])) * 8 / seconds
                if any(row["bytes"] is not None for row in self.wire.get("inbound_rtp", [])) and seconds > 0 else None,
                "server_queue_prepare_playout_seconds": self.server_intervals.report()}


def wire_stats(records) -> dict:
    inbound, transports, candidates = [], [], []
    def observed(message, name):
        return getattr(message, name) if message.HasField(name) else None
    for record in records:
        if record.HasField("inbound_rtp"):
            item = record.inbound_rtp
            inbound.append({"bytes": observed(item.inbound, "bytes_received"),
                            "packets_received": observed(item.received, "packets_received"),
                            "packets_lost": observed(item.received, "packets_lost"),
                            "jitter_seconds": observed(item.received, "jitter")})
        if record.HasField("transport"):
            transports.append({"ice_state": observed(record.transport.transport, "ice_state"),
                               "selected_pair_changes": observed(record.transport.transport, "selected_candidate_pair_changes")})
        for name in ("local_candidate", "remote_candidate"):
            if record.HasField(name):
                candidate = getattr(record, name).candidate
                candidates.append({"side": name, "protocol": observed(candidate, "protocol"),
                                   "candidate_type": observed(candidate, "candidate_type")})
    return {"available": any(value is not None for row in inbound + transports + candidates for key, value in row.items() if key != "side"), "inbound_rtp": inbound, "ice": transports,
            "candidate_types": candidates, "scope": "SDK final cumulative counters; addresses/credentials omitted"}


def validate_mock_caption(message, receipt, run_id):
    """Caption context is lossless JSON; RTC audio identity is spectral only."""
    if message.get("type") != "caption":
        return
    try:
        context = json.loads(message["text"])
        if (context.get("run_id") != run_id or context.get("room_id") != receipt.room_id
                or context.get("language") != receipt.language or context.get("sequence") != message.get("sequence")
                or context.get("source_language") != message.get("source_language")):
            raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError):
        raise LoadError("wrong_mock_caption_identity") from None


class Listener:
    def __init__(self, config, receipt, client, tones, clock=time.monotonic, room_factory=rtc.Room, stream_factory=rtc.AudioStream):
        self.config, self.receipt, self.client, self.tones, self.clock = config, receipt, client, tones, clock
        self.room = room_factory()
        self.stream_factory = stream_factory
        self.streams = []
        self.tasks = []
        self.handlers = []
        self.ws = None
        self.selected_sid = None
        self.selected_track = None
        self.closing = False
        self.participant_id = None
        self.connected_at = None
        self.connect_task = None
        self.close_task = None
        self.lifecycle_errors = []

    def fail(self, code):
        if not self.closing and self.receipt.failure is None:
            self.receipt.failure = code

    def publication(self, publication, participant):
        expected = participant.identity == f"parro-server-{self.receipt.room_id}"
        if not expected:
            self.fail("wrong_room_publisher")
            publication.set_subscribed(False)
            return
        selected = publication.name == f"parro-{self.receipt.language}"
        if publication.name not in ("parro-en", "parro-ko") or publication.kind != rtc.TrackKind.KIND_AUDIO:
            self.fail("unexpected_track")
        if selected and self.selected_sid not in (None, publication.sid):
            self.fail("multiple_selected_tracks")
            selected = False
        if selected:
            self.selected_sid = publication.sid
        publication.set_subscribed(selected)

    def subscribed(self, track, publication, participant):
        if (participant.identity != f"parro-server-{self.receipt.room_id}"
                or publication.name != f"parro-{self.receipt.language}" or publication.sid != self.selected_sid
                or publication.kind != rtc.TrackKind.KIND_AUDIO):
            self.fail("wrong_selected_subscription")
            publication.set_subscribed(False)
            return
        self.receipt.selected_tracks += 1
        self.receipt.peak_selected_tracks = max(self.receipt.peak_selected_tracks, self.receipt.selected_tracks)
        if self.receipt.selected_tracks != 1:
            self.fail("multiple_selected_subscriptions")
            return
        self.selected_track = track
        stream = self.stream_factory(track, capacity=50, sample_rate=24000, num_channels=1, frame_size_ms=20)
        if len(self.streams) >= 8:
            self.fail("rtc_reconnection_resource_bound")
            self.tasks.append(asyncio.create_task(stream.aclose()))
            return
        self.streams.append(stream)
        self.tasks.append(asyncio.create_task(self.consume_audio(stream)))

    async def consume_audio(self, stream):
        window = bytearray()
        attempted_window = None
        try:
            async for event in stream:
                frame = event.frame
                if frame.sample_rate != 24000 or frame.num_channels != 1 or not 0 < frame.samples_per_channel <= 24000:
                    raise LoadError("invalid_decoded_audio_format")
                pcm = bytes(frame.data)
                if len(pcm) != frame.samples_per_channel * 2:
                    raise LoadError("invalid_decoded_pcm_length")
                self.receipt.pcm_bytes += len(pcm)
                frame_signal = np.frombuffer(pcm, dtype="<i2").astype(float)
                frame_signal -= frame_signal.mean()
                if (frame_signal * frame_signal).mean() ** .5 >= 1:
                    self.receipt.positive_frames += 1
                    self.receipt.last_media_at = self.clock()
                if self.config.provider_mode == "mock":
                    window.extend(pcm)
                    while len(window) >= 9600:
                        chunk = bytes(window[:9600])
                        del window[:9600]
                        signal = np.frombuffer(chunk, dtype="<i2").astype(float)
                        # Short boundaries supply no identity receipt or freshness.
                        # Every eligible contiguous region still faces the frozen
                        # dominant-spectrum check; errors are never skipped/retried.
                        for first, end in energized_identity_regions(signal):
                            attempted_window = identity_window_metrics(signal, first, end - 1)
                            identity = classify_tone(chunk[first * 2:end * 2], self.tones)
                            if identity != (self.receipt.room_id, self.receipt.language):
                                raise LoadError("wrong_decoded_room_language")
                            self.receipt.identities += 1
                            self.receipt.last_identity_at = self.clock()
            if not self.closing:
                self.fail("decoded_stream_ended")
        except asyncio.CancelledError:
            raise
        except MarkerError as error:
            reason = marker_failure_reason(error)
            self.receipt.identity_failure = {"reason": reason, "exception_type": "MarkerError",
                                             "window": attempted_window}
            self.fail(f"decoded_identity_{reason}")
        except Exception as error:
            if not isinstance(error, LoadError):
                self.receipt.identity_failure = {"reason": "stream_or_classifier_exception",
                                                 "exception_type": type(error).__name__, "window": attempted_window}
            self.fail(str(error) if isinstance(error, LoadError) else "decoded_identity_or_stream_failed")

    async def captions(self):
        try:
            async for raw in self.ws:
                message = json.loads(raw)
                if self.config.provider_mode == "mock":
                    validate_mock_caption(message, self.receipt, self.config.run_id)
                self.receipt.caption(message, self.clock())
            if not self.closing:
                self.fail("caption_stream_ended")
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self.fail(str(error) if isinstance(error, LoadError) else "caption_stream_failed")

    async def start(self, event, join_token, transport):
        view = await self.client.post(f"/api/events/{event}/join", {"join_token": join_token, "chosen_language": self.receipt.language})
        participant = view.get("participant_id")
        self.participant_id = participant if isinstance(participant, str) and participant else None
        if not participant or view.get("chosen_language") != self.receipt.language:
            raise LoadError("invalid_audience_join")
        self.client.role, self.client.csrf = "audience", view["csrf_token"]
        self.ws = await transport.socket(self.client, f"/api/rooms/{self.receipt.room_id}/stream?role=audience&language={self.receipt.language}")
        initial = json.loads(await asyncio.wait_for(self.ws.recv(), timeout=10))
        if initial.get("type") != "state":
            raise LoadError("stream_state_handshake_missing")
        self.receipt.caption(initial, self.clock())
        self.tasks.append(asyncio.create_task(self.captions()))
        token = await self.client.post(f"/api/rooms/{self.receipt.room_id}/media-token", {})
        if token.get("room_id") != self.receipt.room_id or token.get("url") != self.config.media_url or not token.get("token"):
            raise LoadError("listener_token_contract_mismatch")
        def unsubscribed(track, publication, participant):
            self.receipt.selected_tracks = max(0, self.receipt.selected_tracks - 1)
            self.selected_sid = None
            self.selected_track = None
            self.fail("selected_track_unsubscribed")
        def reconnected(*args):
            self.receipt.reconnects += 1
            if self.receipt.reconnects > 8:
                self.fail("rtc_reconnection_resource_bound")
        def failed(*args):
            self.fail("rtc_subscription_or_connection_failed")
        for name, callback in (("track_published", self.publication), ("track_subscribed", self.subscribed),
                               ("track_unsubscribed", unsubscribed), ("reconnected", reconnected),
                               ("track_subscription_failed", failed), ("disconnected", failed)):
            self.room.on(name, callback)
            self.handlers.append((name, callback))
        # The SDK default (GATHER_CONTINUALLY) keeps re-gathering ICE candidates
        # on every host interface for each Room; on multi-interface hosts this
        # grows ~200 sockets per receiver until the process stalls at OPEN_MAX.
        self.connect_task = asyncio.create_task(self.room.connect(
            token["url"], token["token"], rtc.RoomOptions(
                auto_subscribe=False, connect_timeout=15,
                rtc_config=rtc.RtcConfiguration(continual_gathering_policy=rtc.ContinualGatheringPolicy.GATHER_ONCE))))
        try:
            await asyncio.wait_for(asyncio.shield(self.connect_task), timeout=20)
        except (asyncio.CancelledError, TimeoutError):
            # Never cancel the SDK coroutine after its native request: it owns
            # callback subscriptions and must consume the late result itself.
            await drain_owned_task(self.connect_task)
            await self.close()
            raise
        self.connected_at = self.clock()
        if self.room.name != f"parro-{self.receipt.room_id}":
            raise LoadError("wrong_rtc_room")
        for remote in self.room.remote_participants.values():
            for publication in remote.track_publications.values():
                self.publication(publication, remote)
        return participant

    async def sample_wire(self):
        if self.connected_at is not None:
            self.receipt.connected_seconds = max(.001, self.clock() - self.connected_at)
        channels = {}

        def summarize(records, provenance):
            report = wire_stats(records[:512])
            report.update(provenance=provenance, record_count=len(records), retained_record_count=min(512, len(records)),
                          status="observed" if report["available"] else "empty_records" if not records else "no_supported_fields")
            return report

        async def track_stats():
            if self.selected_track is None:
                return {"available": False, "status": "missing_selected_track", "provenance": "RemoteAudioTrack.get_stats"}
            try:
                records = await asyncio.wait_for(self.selected_track.get_stats(), timeout=3)
                return summarize(records, "RemoteAudioTrack.get_stats")
            except Exception as error:
                return {"available": False, "status": "api_failed", "exception_type": type(error).__name__,
                        "provenance": "RemoteAudioTrack.get_stats"}

        selected_task = asyncio.create_task(track_stats())
        try:
            stats = await asyncio.wait_for(self.room.get_rtc_stats(), timeout=3)
            channels = {name: summarize(getattr(stats, name), f"Room.get_rtc_stats.{name}")
                        for name in ("publisher_stats", "subscriber_stats")}
        except asyncio.CancelledError:
            selected_task.cancel()
            await asyncio.gather(selected_task, return_exceptions=True)
            raise
        except Exception as error:
            channels = {name: {"available": False, "status": "api_failed", "exception_type": type(error).__name__,
                               "provenance": f"Room.get_rtc_stats.{name}"}
                        for name in ("publisher_stats", "subscriber_stats")}
        finally:
            if not selected_task.cancelled():
                selected = await selected_task
        inbound = selected.get("inbound_rtp", [])
        self.receipt.wire = {
            "available": selected.get("available", False) or any(channel["available"] for channel in channels.values()),
            "inbound_rtp": inbound,
            "rtp_provenance": "selected RemoteAudioTrack.get_stats only; room RTP never added to avoid double counting",
            "selected_track": selected, "room_channels": channels,
            "ice": [{**row, "provenance": name} for name, channel in channels.items() for row in channel.get("ice", [])],
            "candidate_types": [{**row, "provenance": name} for name, channel in channels.items() for row in channel.get("candidate_types", [])],
            "scope": "final cumulative selected-track RTP and separate peer-connection diagnostics; absent fields are null, not zero",
        }

    async def close(self):
        if self.close_task is None:
            self.close_task = asyncio.create_task(self._close())
        task = self.close_task
        result, cancelled = await drain_owned_task(task)
        self.close_task = None
        if isinstance(result, BaseException):
            raise result
        if cancelled:
            raise asyncio.CancelledError
        return result

    async def _close(self):
        self.closing = True
        errors = self.lifecycle_errors
        if self.connect_task is not None:
            result, _ = await drain_owned_task(self.connect_task)
            if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
                if "rtc_connect_failed" not in errors:
                    errors.append("rtc_connect_failed")
            self.connect_task = None
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await asyncio.gather(*(safe_close(stream.aclose, errors, "audio_stream_close") for stream in self.streams))
        if self.ws is not None:
            await safe_close(self.ws.close, errors, "caption_socket_close")
        if self.room is not None:
            for name, callback in self.handlers:
                try:
                    self.room.off(name, callback)
                except Exception:
                    errors.append("rtc_handler_remove")
            # Public disconnect owns another native callback. Do not abandon it
            # through safe_close's cancellation timeout either.
            disconnect = asyncio.create_task(self.room.disconnect())
            result, _ = await drain_owned_task(disconnect)
            if isinstance(result, BaseException):
                errors.append("rtc_disconnect")
        # Completed/cancelled tasks can retain coroutine tracebacks and the last
        # native AudioFrame. Release every owned reference while FFI is alive.
        self.tasks.clear()
        self.streams.clear()
        self.handlers.clear()
        self.room = None
        self.ws = None
        self.selected_sid = None
        self.selected_track = None
        self.receipt.selected_tracks = 0
        self.receipt.closed = not errors
        return errors


async def safe_close(operation, errors, code, timeout=10):
    try:
        await asyncio.wait_for(operation(), timeout=timeout)
    except Exception:
        errors.append(code)


async def drain_owned_task(task):
    """Consume a native operation's terminal result despite repeated cancellation.

    SDK signal attempt timeout bounds its connection attempts, not total wall
    time. An outer startup deadline reports failure but cannot safely abandon
    native ownership; draining may extend beyond that deadline.
    """
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            break
    try:
        return task.result(), cancelled
    except BaseException as error:
        return error, cancelled


class ApiClient:
    def __init__(self, http):
        self.http = http
        self.role, self.csrf = "", ""

    async def request(self, method, path, body=None):
        headers = {"X-Parro-Role": self.role, "X-CSRF-Token": self.csrf}
        response = await self.http.request(method, path, headers=headers, json=body)
        if response.status_code != 200:
            raise LoadError(f"application_http_{response.status_code}")
        try:
            return response.json()
        except ValueError:
            raise LoadError("invalid_application_json") from None

    async def get(self, path):
        return await self.request("GET", path)

    async def post(self, path, body):
        return await self.request("POST", path, body)


class Transport:
    def __init__(self, config):
        self.config = config
        self.ssl = ssl.create_default_context(cafile=config.ca_file)
        self.clients = []

    def client(self):
        http = httpx.AsyncClient(base_url=self.config.base_url, headers={"Origin": self.config.base_url},
                                 verify=self.ssl, trust_env=False, follow_redirects=False, timeout=20)
        client = ApiClient(http)
        self.clients.append(client)
        return client

    async def socket(self, client, path):
        scheme = "wss" if self.config.base_url.startswith("https:") else "ws"
        target = scheme + self.config.base_url[self.config.base_url.index(":"):] + path
        cookie = "; ".join(f"{item.name}={item.value}" for item in client.http.cookies.jar)
        kwargs = {"origin": self.config.base_url, "additional_headers": {"Cookie": cookie},
                  "proxy": None, "max_size": 32768, "max_queue": 16, "compression": None,
                  "open_timeout": 10, "close_timeout": 5}
        if scheme == "wss":
            kwargs["ssl"] = self.ssl
        return await connect(target, **kwargs)

    async def close(self):
        errors = []
        for client in self.clients:
            await safe_close(client.http.aclose, errors, "http_client_close")
        return errors


class Source:
    def __init__(self, config, room_id, admin, transport, identity, clock=time.monotonic):
        self.config, self.room_id, self.admin, self.transport, self.identity, self.clock = config, room_id, admin, transport, identity, clock
        self.client = transport.client()
        self.invite_id = None
        self.claim = None
        self.ws = None
        self.task = None
        self.failure = None
        self.quiet = False
        self.quiet_ready = False
        self.sent_utterances = 0
        self.sent_frames = 0
        self.started_at = None
        self.closed_at = None

    async def prepare(self):
        invitation = await self.admin.post(f"/api/rooms/{self.room_id}/speaker-invites", {})
        self.invite_id = invitation["invite_id"]
        view = await self.client.post("/api/speaker/exchange", {"secret": invitation["secret"]})
        self.client.role, self.client.csrf = "speaker", view["csrf_token"]

    async def start(self, on_claim):
        """Publish the claimed generation to every receiver before any audio exists."""
        if self.invite_id is None:
            await self.prepare()
        self.claim = await self.client.post(f"/api/rooms/{self.room_id}/source/claim", {})
        await on_claim(self.room_id, self.claim["source_generation"])
        self.started_at = self.clock()
        self.ws = await self.transport.socket(self.client, f"/api/rooms/{self.room_id}/audio-input")
        await self.ws.send(json.dumps({"type": "hello", "csrf_token": self.client.csrf,
                                       "generation": self.claim["source_generation"], "sample_rate": 24000}))
        ready = json.loads(await asyncio.wait_for(self.ws.recv(), timeout=10))
        if ready != {"type": "ready", "generation": self.claim["source_generation"]}:
            raise LoadError("source_handshake_failed")
        state = await self.admin.post(f"/api/rooms/{self.room_id}/commands", {
            "expected_epoch": self.claim["control_epoch"], "command_id": f"{self.config.run_id}-start", "action": "start"})
        if not state.get("running") or state.get("source_generation") != self.claim["source_generation"]:
            raise LoadError("source_start_contract_failed")
        self.task = asyncio.create_task(self.feed())

    async def feed(self):
        sequence, start_sample, utterance = 0, 0, 0
        live_pcm = self.config.fixture.pcm if self.config.provider_mode == "live" else None
        try:
            while True:
                if self.quiet:
                    self.quiet_ready = True
                    pcm = b"\0\0" * 4800
                else:
                    pcm = (mock_source_pcm(self.config.run_id, self.room_id, self.identity["source_language"], utterance,
                                           self.identity["tone_expectations_hz"]) if live_pcm is None else live_pcm)
                    # 500 ms flush silence, then quiet pad to >=2 s (mock) or >=8 s (live).
                    pcm += b"\0\0" * 12000
                    cycle_samples = 48000 if live_pcm is None else 192000
                    pcm += b"\0\0" * max(0, cycle_samples - len(pcm) // 2)
                    utterance += 1
                for offset in range(0, len(pcm), 960):
                    frame = pcm[offset:offset + 960]
                    deadline = self.started_at + start_sample / 24000
                    await asyncio.sleep(max(0, deadline - self.clock()))
                    if self.clock() - self.started_at > self.config.source_budget_required:
                        raise LoadError("source_driver_time_limit")
                    await self.ws.send(json.dumps({"type": "frame", "generation": self.claim["source_generation"],
                                                   "sample_rate": 24000, "sequence": sequence, "start_sample": start_sample,
                                                   "sample_count": len(frame) // 2, "pcm": base64.b64encode(frame).decode()}))
                    start_sample += len(frame) // 2
                    sequence += 1
                    self.sent_frames += 1
                self.sent_utterances = utterance
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self.failure = str(error) if isinstance(error, LoadError) else "source_feed_failed"

    async def close(self):
        errors = []
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        if self.claim:
            async def stop():
                return await self.admin.post(f"/api/rooms/{self.room_id}/commands", {
                    "expected_epoch": self.claim["control_epoch"], "command_id": f"{self.config.run_id}-stop", "action": "stop"})
            await safe_close(stop, errors, "source_stop")
        if self.ws:
            await safe_close(self.ws.close, errors, "source_socket_close")
        if self.invite_id:
            async def revoke():
                await self.admin.post(f"/api/speaker-invites/{self.invite_id}/revoke", {})
            await safe_close(revoke, errors, "speaker_invite_revoke")
        async def confirm():
            state = await self.admin.get(f"/api/rooms/{self.room_id}/state")
            if state.get("running") or state.get("source_ready") or state.get("input_connected"):
                raise LoadError("owned_source_cleanup_unresolved")
        await safe_close(confirm, errors, "source_cleanup_unresolved")
        self.closed_at = self.clock()
        return errors


def rss_bytes():
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(peak if sys.platform == "darwin" else peak * 1024)


def resource_guard(config, peak_rss, lag):
    if peak_rss > config.rss_limit_mb * 1024 * 1024:
        raise LoadError("generator_rss_limit_exceeded")
    if lag > 5:
        raise LoadError("generator_event_loop_watchdog_exceeded")


def ramp_stages(count):
    return sorted(set(min(count, stage) for stage in (30, 75, 150)))


class LocalFleet:
    """In-process listeners (offline contracts only)."""

    def __init__(self, factory):
        self.factory = factory

    def listener(self, config, receipt, transport, tones, clock):
        return self.factory(config, receipt, transport.client(), tones, clock=clock)

    async def set_generation(self, room, generation):
        return None

    async def closing(self, listeners):
        for listener in listeners:
            listener.closing = True
        return []

    def telemetry(self):
        return None


# The SDK fans every decoded audio frame out to every AudioStream subscriber in
# the process under the GIL; one process holds only ~30 receivers before native
# callbacks starve. Shard receivers across bounded worker processes instead.
WORKER_LINE_LIMIT = 16 * 1024 * 1024
WORKER_SNAPSHOT_SECONDS = .5
WORKER_REQUEST_SECONDS = 30
WORKER_CLOSE_SECONDS = 150
WORKER_EXIT_SECONDS = 60
MIRRORED_RECEIPT_FIELDS = ("pcm_bytes", "positive_frames", "identities", "captions", "timelines", "last_caption",
                           "last_timeline", "output_end", "source_end", "last_media_at", "last_identity_at",
                           "last_caption_at", "selected_tracks", "peak_selected_tracks", "reconnects", "gaps",
                           "duplicates", "out_of_order", "failure", "identity_failure", "closed", "connected_seconds")


def receipt_snapshot(receipt, final=False):
    snapshot = {name: getattr(receipt, name) for name in MIRRORED_RECEIPT_FIELDS}
    if final:
        snapshot.update(wire=receipt.wire, server_intervals=receipt.server_intervals.report())
    return snapshot


class ReportedIntervals:
    def __init__(self, report):
        self.value = report

    def report(self):
        return self.value


class RemoteListener:
    """Coordinator mirror of one worker-owned native receiver + caption socket.

    Worker receipts are pushed every WORKER_SNAPSHOT_SECONDS; time fields share
    the host-wide monotonic clock. A recorded failure is sticky.
    """

    def __init__(self, fleet, receipt):
        self.fleet, self.receipt = fleet, receipt
        self.worker = None
        self.participant_id = None
        self.closing = False

    def fail(self, code):
        if not self.closing and self.receipt.failure is None:
            self.receipt.failure = code

    def apply(self, snapshot):
        for name, value in snapshot.items():
            if name == "server_intervals":
                self.receipt.server_intervals = ReportedIntervals(value)
            elif name != "failure" or self.receipt.failure is None:
                setattr(self.receipt, name, value)

    async def start(self, event, token, transport):
        self.worker = await self.fleet.assign(self)
        reply = await self.worker.request({"op": "start", "id": self.receipt.client_id, "room_id": self.receipt.room_id,
                                           "language": self.receipt.language, "event_id": event, "join_token": token}, None)
        participant = reply.get("participant_id")
        self.participant_id = participant if isinstance(participant, str) and participant else None
        if reply.get("error"):
            raise LoadError(reply["error"])
        return self.participant_id

    async def sample_wire(self):
        if self.worker is not None:
            self.apply((await self.worker.request({"op": "wire", "id": self.receipt.client_id}, WORKER_REQUEST_SECONDS))["receipt"])

    async def close(self):
        self.closing = True
        if self.worker is None:
            self.receipt.closed = True
            return []
        try:
            reply = await self.worker.request({"op": "close", "id": self.receipt.client_id}, WORKER_CLOSE_SECONDS)
        except LoadError as error:
            return [str(error)]
        self.participant_id = self.participant_id or reply["participant_id"]
        self.apply(reply["receipt"])
        return reply["errors"]


class Worker:
    def __init__(self, process):
        self.process = process
        self.pending = {}
        self.proxies = {}
        self.requests = 0
        self.rss = 0
        self.max_lag = 0.
        self.lost = None
        self.exit_requested = False
        self.lost_before_exit = False
        self.reader = asyncio.create_task(self.read())

    async def read(self):
        code = "listener_worker_exited"
        try:
            while line := await self.process.stdout.readline():
                message = json.loads(line)
                if message["op"] == "snapshot":
                    self.rss, self.max_lag = message["rss"], max(self.max_lag, message["lag"])
                    for client_id, snapshot in message["receipts"].items():
                        self.proxies[int(client_id)].apply(snapshot)
                elif message["op"] == "fatal":
                    for proxy in self.proxies.values():
                        proxy.fail(message["error"])
                else:
                    future = self.pending.pop(message["request"], None)
                    if future is not None and not future.done():
                        future.set_result(message)
        except Exception:
            code = "listener_worker_protocol_failed"
        self.lost = code
        self.lost_before_exit = not self.exit_requested
        for proxy in self.proxies.values():
            proxy.fail(code)
        for future in self.pending.values():
            if not future.done():
                future.set_exception(LoadError(code))
        self.pending.clear()

    async def request(self, message, timeout):
        if self.lost:
            raise LoadError(self.lost)
        self.requests += 1
        request = self.requests
        future = asyncio.get_running_loop().create_future()
        self.pending[request] = future
        try:
            self.process.stdin.write(json.dumps({**message, "request": request}).encode() + b"\n")
            await self.process.stdin.drain()
            return await asyncio.wait_for(future, timeout)
        except TimeoutError:
            raise LoadError(f"listener_worker_{message['op']}_timeout") from None
        except (ConnectionError, BrokenPipeError):
            raise LoadError("listener_worker_exited") from None
        finally:
            self.pending.pop(request, None)


class WorkerFleet:
    def __init__(self, config):
        self.config = config
        self.per_worker = config.listeners_per_worker
        self.workers = []
        self.assigned = 0
        self.lock = asyncio.Lock()
        self.tones = None

    def listener(self, config, receipt, transport, tones, clock):
        self.tones = tones
        return RemoteListener(self, receipt)

    async def assign(self, proxy):
        async with self.lock:
            index = self.assigned // self.per_worker
            self.assigned += 1
            while len(self.workers) <= index:
                await self.spawn()
        worker = self.workers[index]
        worker.proxies[proxy.receipt.client_id] = proxy
        return worker

    async def spawn(self):
        environment = {key: value for key, value in os.environ.items() if not key.startswith("PARRO_LOAD_ADMIN_")}
        environment["PARRO_LOAD_WORKER_PARENT"] = str(os.getpid())
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "tests.load.room_load", "--worker", cwd=Path(__file__).resolve().parents[2],
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, env=environment, limit=WORKER_LINE_LIMIT)
        worker = Worker(process)
        self.workers.append(worker)  # owned before the handshake can fail
        settings = {name: getattr(self.config, name) for name in (
            "base_url", "rooms", "listeners_per_room", "duration_seconds", "provider_mode", "run_id", "media_url",
            "warmup_seconds", "drain_seconds", "rss_limit_mb", "receipt_window_seconds", "provider_call_budget",
            "ca_file", "listeners_per_worker")}
        await worker.request({"op": "init", "config": settings, "tones": self.tones}, WORKER_REQUEST_SECONDS)

    async def set_generation(self, room, generation):
        await asyncio.gather(*(worker.request({"op": "generation", "room_id": room, "generation": generation},
                                              WORKER_REQUEST_SECONDS) for worker in self.workers))

    async def closing(self, listeners):
        for listener in listeners:
            listener.closing = True
        results = await asyncio.gather(*(worker.request({"op": "closing"}, WORKER_REQUEST_SECONDS)
                                         for worker in self.workers), return_exceptions=True)
        return [str(result) if isinstance(result, LoadError) else "listener_worker_closing_failed"
                for result in results if isinstance(result, BaseException)]

    def max_rss(self):
        return max((worker.rss for worker in self.workers), default=0)

    def telemetry(self):
        return {"workers": len(self.workers), "listeners_per_worker": self.per_worker,
                "rss_bytes_total": sum(worker.rss for worker in self.workers), "rss_bytes_max": self.max_rss(),
                "max_event_loop_lag_seconds": max((worker.max_lag for worker in self.workers), default=0.),
                "lost_before_exit": sum(worker.lost_before_exit for worker in self.workers)}

    async def close(self):
        """Stop every worker within a bound; a stuck worker is killed and reported."""
        async def stop(worker):
            errors, unraisable = [], []
            worker.exit_requested = True
            try:
                reply = await worker.request({"op": "exit"}, WORKER_EXIT_SECONDS)
                errors.extend(reply["errors"])
                unraisable.extend(reply["unraisable"])
            except LoadError as error:
                if worker.lost is None:
                    errors.append(str(error))
            try:
                worker.process.stdin.close()
            except Exception:
                errors.append("listener_worker_stdin_close")
            try:
                await asyncio.wait_for(worker.process.wait(), WORKER_EXIT_SECONDS)
                if worker.process.returncode != 0:
                    errors.append("listener_worker_exit_nonzero")
            except TimeoutError:
                errors.append("listener_worker_killed")
                worker.process.kill()
                await worker.process.wait()
            await worker.reader
            return errors, unraisable
        results = await asyncio.gather(*(stop(worker) for worker in self.workers))
        return [error for errors, _ in results for error in errors], [kind for _, kinds in results for kind in kinds]


async def close_fleet(fleet):
    result, cancelled = await drain_owned_task(asyncio.create_task(fleet.close()))
    if cancelled:
        raise asyncio.CancelledError
    if isinstance(result, BaseException):
        return ["listener_fleet_close_unexpected_failure"], []
    return result


async def worker_main_async():
    """One worker: line-delimited JSON requests on stdin, replies/snapshots on stdout.

    stdout is reserved for the protocol (stray prints go to stderr). EOF on
    stdin, a broken stdout pipe or a changed parent PID (coordinator gone)
    closes every owned receiver before exiting.
    """
    original_hook = sys.unraisablehook
    observed = []

    def observe(event):
        if len(observed) < 64:
            observed.append(type(event.exc_value).__name__)
        original_hook(event)

    sys.unraisablehook = observe
    output = os.fdopen(os.dup(1), "wb", buffering=0)
    os.dup2(2, 1)

    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=WORKER_LINE_LIMIT)
    # Passed by the spawning coordinator: os.getppid() at startup would race a
    # coordinator that already died.
    parent = int(os.environ["PARRO_LOAD_WORKER_PARENT"])

    def send(message):
        if reader.at_eof():
            return
        try:
            output.write(json.dumps(message, ensure_ascii=False).encode() + b"\n")
        except BrokenPipeError:
            reader.feed_eof()  # Coordinator gone: stop reading and clean up.
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    config = transport = tones = None
    listeners, starts, tasks = {}, {}, set()
    start_lock = asyncio.Lock()

    async def start(message):
        receipt = Receipt(message["id"], message["room_id"], message["language"])
        listener = listeners[receipt.client_id] = Listener(config, receipt, transport.client(), tones)
        try:
            async with start_lock:  # one native connect at a time per worker
                await listener.start(message["event_id"], message["join_token"], transport)
            return {"participant_id": listener.participant_id}
        except Exception as error:
            return {"participant_id": listener.participant_id,
                    "error": str(error) if isinstance(error, LoadError) else f"listener_start_{type(error).__name__}"}

    async def close(message):
        await asyncio.gather(starts[message["id"]], return_exceptions=True)
        listener = listeners[message["id"]]
        listener.closing = True
        errors = await listener.close()
        return {"errors": errors, "participant_id": listener.participant_id,
                "receipt": receipt_snapshot(listener.receipt, final=True)}

    async def wire(message):
        listener = listeners[message["id"]]
        await listener.sample_wire()
        return {"receipt": receipt_snapshot(listener.receipt, final=True)}

    async def handle(message, operation):
        reply = await operation(message)
        send({"op": "reply", "request": message["request"], **reply})

    async def publish():
        while True:
            before = loop.time()
            await asyncio.sleep(WORKER_SNAPSHOT_SECONDS)
            if os.getppid() != parent:
                reader.feed_eof()  # Reparented: the coordinator died without closing stdin.
                return
            lag = max(0., loop.time() - before - WORKER_SNAPSHOT_SECONDS)
            if lag > 5:
                send({"op": "fatal", "error": "generator_event_loop_watchdog_exceeded"})
            send({"op": "snapshot", "rss": rss_bytes(), "lag": lag,
                  "receipts": {listener.receipt.client_id: receipt_snapshot(listener.receipt) for listener in listeners.values()}})

    publisher = asyncio.create_task(publish())
    exit_request = None
    try:
        while line := await reader.readline():
            message = json.loads(line)
            operation = message["op"]
            if operation == "init":
                config = Config(**{**message["config"], "rooms": tuple(message["config"]["rooms"])}, username="", password="")
                transport, tones = Transport(config), message["tones"]
                send({"op": "reply", "request": message["request"]})
            elif operation == "generation":
                for listener in listeners.values():
                    if listener.receipt.room_id == message["room_id"]:
                        listener.receipt.generation = message["generation"]
                send({"op": "reply", "request": message["request"]})
            elif operation == "closing":
                for listener in listeners.values():
                    listener.closing = True
                send({"op": "reply", "request": message["request"]})
            elif operation == "exit":
                exit_request = message["request"]
                break
            else:
                task = asyncio.create_task(handle(message, {"start": start, "close": close, "wire": wire}[operation]))
                if operation == "start":
                    starts[message["id"]] = task
                tasks.add(task)
                task.add_done_callback(tasks.discard)
    finally:
        errors = []
        await asyncio.gather(*tasks, return_exceptions=True)
        for listener in listeners.values():
            if listener.room is not None or listener.ws is not None:
                listener.closing = True
                errors.append("listener_unclosed_at_worker_exit")
                errors.extend(await listener.close())
        if transport is not None:
            errors.extend(await transport.close())
        publisher.cancel()
        await asyncio.gather(publisher, return_exceptions=True)
        listeners.clear()
        starts.clear()
        await asyncio.sleep(0)
        gc.collect()
        await asyncio.sleep(0)
        gc.collect()
        sys.unraisablehook = original_hook
        if exit_request is not None:
            send({"op": "reply", "request": exit_request, "errors": errors, "unraisable": observed})
        output.close()


def worker_main():
    asyncio.run(worker_main_async())
    return 0


LISTENER_SETUP_SECONDS = 300


async def _run_load(config: Config, *, transport=None, listener_factory=None, fleet=None, source_factory=Source,
                   clock=time.monotonic, rss=rss_bytes):
    if config.provider_mode == "live" and not isinstance(config.fixture, AudioFixture):
        raise LoadError("approved_live_snapshot_required")
    if (fleet is None) == (listener_factory is None):
        raise LoadError("exactly_one_listener_fleet_required")
    fleet = fleet or LocalFleet(listener_factory)
    transport = transport or Transport(config)
    admin = transport.client()
    listeners, sources, participants = [], [], []
    failures, cleanup_errors = [], []
    samples = deque(maxlen=4096)
    connection_intervals = Intervals()
    peak_receivers, peak_tracks, current_receivers = 0, 0, 0
    steady_elapsed = 0.0
    started = clock()
    authenticated = False
    identity = None
    async def sample(require_full=False):
        nonlocal peak_receivers, peak_tracks, current_receivers
        now = clock()
        resource_guard(config, rss(), 0)
        for source in sources:
            if source.failure:
                raise LoadError(source.failure)
        for listener in listeners:
            if listener.receipt.failure:
                raise LoadError(listener.receipt.failure)
        current_receivers = sum(listener.receipt.receiving(now, config.receipt_window_seconds,
                                                         config.provider_mode == "mock") for listener in listeners)
        tracks = sum(listener.receipt.selected_tracks for listener in listeners)
        peak_receivers, peak_tracks = max(peak_receivers, current_receivers), max(peak_tracks, tracks)
        telemetry = await admin.get("/api/load-test/telemetry")
        samples.append({"elapsed_seconds": now - started, "validated_receivers": current_receivers,
                        "selected_tracks": tracks, "generator_peak_rss_bytes": rss(),
                        "generator_workers": fleet.telemetry(), "server": telemetry})
        provider = telemetry.get("provider", {})
        if provider.get("provider_upstream_requests", 0) > config.provider_call_budget or provider.get("provider_upstream_rejected", 0):
            raise LoadError("upstream_request_budget_exceeded")
        if telemetry.get("source", {}).get("cleanup_errors_by_type") or telemetry.get("source", {}).get("source_timeouts"):
            raise LoadError("server_source_lifecycle_failure")
        if require_full and current_receivers != 3 * config.listeners_per_room:
            raise LoadError("steady_receiver_receipts_missing")
        return telemetry

    try:
        view = await admin.post("/api/admin/login", {"username": config.username, "password": config.password})
        if view.get("authenticated") is not True or view.get("role") != "admin":
            raise LoadError("admin_authentication_failed")
        admin.role, admin.csrf, authenticated = "admin", view["csrf_token"], True
        identity = await admin.get("/api/load-test/identity")
        validate_identity(config, identity)
        for room in config.rooms:
            state = await admin.get(f"/api/rooms/{room}/state")
            invites = await admin.get(f"/api/rooms/{room}/speaker-invites")
            if (state.get("source_ready") or state.get("running") or state.get("input_connected") or invites
                    or state.get("control_holder", "admin") != "admin"):
                raise LoadError("preexisting_nonowned_room_state")
        baseline = await admin.get("/api/load-test/telemetry")
        if baseline["source"]["opened"] or any(stage["calls"] for stage in baseline["provider"]["provider_stages"].values()):
            raise LoadError("fixture_previously_used")
        event = await admin.get(f"/api/events/{identity['event_id']}")
        token = event["join_token"]  # memory only; never included in report
        # Invitation issuance intentionally resets caption channels. Prepare
        # invitations before audience sockets, but claim no source until all join.
        for room in config.rooms:
            source = source_factory(config, room, admin, transport, identity, clock=clock)
            sources.append(source)
            await source.prepare()
        async def start_listener(listener):
            before = clock()
            participant = await listener.start(event["id"], token, transport)
            connection_intervals.add(clock() - before)
            return participant

        # Setup is one hard wall-clock budget: a stalled native connect fails the
        # run explicitly instead of blocking the ramp; the fleet still owns and
        # later reclaims every client created so far.
        setup_deadline = asyncio.get_running_loop().time() + LISTENER_SETUP_SECONDS
        previous = 0
        for stage in ramp_stages(config.listeners_per_room):
            batch = []
            for index in range(previous, stage):
                for room in config.rooms:
                    receipt = Receipt(len(listeners), room, "en" if index % 2 == 0 else "ko")
                    listener = fleet.listener(config, receipt, transport, identity.get("tone_expectations_hz"), clock)
                    listeners.append(listener)  # own even a partially started client
                    batch.append(listener)
            if clock() - started >= LISTENER_SETUP_SECONDS:
                raise LoadError("listener_setup_watchdog_exceeded")
            try:
                async with asyncio.timeout_at(setup_deadline):
                    results = await asyncio.gather(*(start_listener(listener) for listener in batch),
                                                   return_exceptions=True)
            except TimeoutError:
                raise LoadError("listener_setup_watchdog_exceeded") from None
            participants.extend(result for result in results if isinstance(result, str))
            for result in results:
                if isinstance(result, BaseException):
                    raise result
            resource_guard(config, rss(), 0)
            previous = stage
            samples.append({"elapsed_seconds": clock() - started, "phase": "listener_join_ramp",
                            "joined_native_clients": len(listeners), "listeners_per_room": stage,
                            "media_receipts_validated": False})
        async def claimed(room, generation):
            for listener in listeners:
                if listener.receipt.room_id == room:
                    listener.receipt.generation = generation
            await fleet.set_generation(room, generation)

        # Sources are claimed only after every listener's RTC + caption join.
        for source in sources:
            if sources[0].started_at is not None and clock() - sources[0].started_at >= config.warmup_seconds:
                raise LoadError("source_setup_exceeds_warmup_budget")
            await source.start(claimed)
        warmup_end = sources[0].started_at + config.warmup_seconds
        while True:
            await sample()
            if clock() > warmup_end:
                raise LoadError("warmup_time_budget_exceeded")
            if current_receivers == len(listeners):
                break
            if clock() >= warmup_end:
                raise LoadError("warmup_media_receipts_missing")
            await asyncio.sleep(.25)
        steady_start = clock()
        while clock() - steady_start < config.duration_seconds:
            await sample(require_full=True)
            steady_elapsed = min(config.duration_seconds, clock() - steady_start)
            before = clock()
            await asyncio.sleep(min(1, max(0, config.duration_seconds - (clock() - steady_start))))
            resource_guard(config, rss(), max(0, clock() - before - 1))
        await sample(require_full=True)
        steady_elapsed = config.duration_seconds
        for source in sources:
            source.quiet = True
        drain_end = clock() + config.drain_seconds
        while True:
            telemetry = await sample()
            drained = (telemetry["source_input_queue"]["queued_chunks"] == 0
                       and all(room["outstanding_chunks"] == 0 and room["active_publish_tasks"] == 0
                               and all(queue["depth"] == 0 for queue in room["language_queues"].values())
                               for room in telemetry["prepared_playout"]["per_room"].values()))
            finals = all(listener.receipt.captions > 0 and listener.receipt.captions == listener.receipt.timelines for listener in listeners)
            final_sequences = True
            for source in sources:
                room_receipts = [listener.receipt for listener in listeners if listener.receipt.room_id == source.room_id]
                final_sequences &= len({receipt.last_caption for receipt in room_receipts}) == 1
                if config.provider_mode == "mock":
                    final_sequences &= all(receipt.captions == source.sent_utterances for receipt in room_receipts)
            if drained and finals and final_sequences and all(source.quiet_ready and source.sent_utterances > 0 for source in sources):
                break
            if clock() >= drain_end:
                raise LoadError("final_receipt_drain_timeout")
            await asyncio.sleep(.25)
        for listener in listeners:
            listener.receipt.validate_final(config.provider_mode == "mock")
        await asyncio.gather(*(listener.sample_wire() for listener in listeners))
    except asyncio.CancelledError:
        failures.append("cancelled")
    except Exception as error:
        failures.append(str(error) if isinstance(error, LoadError) else f"driver_{type(error).__name__}")
    finally:
        async def cleanup():
            if failures:
                await asyncio.gather(*(listener.sample_wire() for listener in listeners), return_exceptions=True)
            # Stop receiving before generation reset; preserve any earlier failure.
            cleanup_errors.extend(await fleet.closing(listeners))
            for category, resources in (("source", sources), ("listener", listeners)):
                results = await asyncio.gather(*(item.close() for item in resources), return_exceptions=True)
                for result in results:
                    if isinstance(result, BaseException):
                        cleanup_errors.append(f"{category}_close_unexpected_failure")
                    else:
                        cleanup_errors.extend(result)
            if authenticated and identity is not None:
                async def revoke_audience():
                    owned = set(participants)
                    owned.update(listener.participant_id for listener in listeners if listener.participant_id)
                    await admin.post("/api/load-test/cleanup", {"participant_ids": sorted(owned)})
                await safe_close(revoke_audience, cleanup_errors, "audience_session_revoke")
                async def confirm():
                    telemetry = await admin.get("/api/load-test/telemetry")
                    if telemetry["source"]["active"] or telemetry["source"]["cleanup_errors_by_type"]:
                        raise LoadError("server_cleanup_unresolved")
                    samples.append({"elapsed_seconds": clock() - started, "phase": "cleanup", "server": telemetry})
                await safe_close(confirm, cleanup_errors, "server_cleanup_unresolved")
            if authenticated:
                async def logout():
                    await admin.post("/api/admin/logout", {})
                await safe_close(logout, cleanup_errors, "admin_logout")
            try:
                cleanup_errors.extend(await transport.close())
            except Exception:
                cleanup_errors.append("http_transport_close_unexpected_failure")
        task = asyncio.create_task(cleanup())
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            failures.append("cleanup_cancelled_wait")
            await asyncio.shield(task)
    report = {"success": not failures and not cleanup_errors, "client_kind": "native Python decoded RTC + captions; not browsers/devices",
              "ordering_scope": "caption/server-timeline metadata; spectral room/language identity, not per-utterance acoustic sequence or physical word-order",
              "provider_mode": config.provider_mode, "run_id": config.run_id, "rooms": list(config.rooms),
              "requested_listeners": 3 * config.listeners_per_room, "requested_steady_seconds": config.duration_seconds,
              "validated_steady_seconds": steady_elapsed, "current_validated_receivers_before_cleanup": current_receivers,
              "peak_validated_receivers": peak_receivers, "peak_selected_tracks": peak_tracks,
              "source_lifetime_budget_required_seconds": config.source_budget_required,
              "source_language": identity.get("source_language") if identity else None,
              "configured_warmup_seconds": config.warmup_seconds, "configured_drain_seconds": config.drain_seconds,
              "generator_rss_limit_mb": config.rss_limit_mb, "receipt_freshness_window_seconds": config.receipt_window_seconds,
              "max_provider_requests": config.provider_call_budget,
              "server_source_lifetime_cap_seconds": identity.get("max_active_source_seconds") if identity else None,
              "connection_setup_seconds": connection_intervals.report(),
              "physical_mouth_to_ear": {"available": False}, "send_to_receipt": {"available": False, "reason": "no lossless RTC sequence/clock correlation"},
              "failures": failures, "cleanup_failures": cleanup_errors, "samples": list(samples),
              "sample_limit": 4096, "sources": [{"room_id": source.room_id, "sent_frames": source.sent_frames,
                                                 "sent_utterances": source.sent_utterances, "failure": source.failure,
                                                 "driver_source_lifecycle_seconds": (source.closed_at - source.started_at)
                                                 if source.started_at is not None and source.closed_at is not None else None} for source in sources],
              "receipts": [listener.receipt.report(max(.001, clock() - started)) for listener in listeners],
              "limitations": ["Synthetic spectral identity is not physical playback or transcription quality.",
                              "Wire counters are SDK observations; decoded PCM rate is not network bitrate.",
                              "Disposable fixture data must be removed by instance teardown, not SQL deletion."]}
    return report, 0 if report["success"] else 1


async def run_load(config: Config, **kwargs):
    """Finalize owned native objects before reporting, retaining unraisables.

    The original hook still prints diagnostics; nothing is suppressed. Only
    fixed exception-type evidence is recorded, never object reprs or payloads.
    This standalone driver must not overlap another run in the same process.
    """
    original_hook = sys.unraisablehook
    observed = []

    def observe(event):
        if len(observed) < 64:
            observed.append(type(event.exc_value).__name__)
        original_hook(event)

    sys.unraisablehook = observe
    fleet = None
    if "listener_factory" not in kwargs and "fleet" not in kwargs:
        # Native receivers live in worker processes; this process owns no RTC.
        fleet = kwargs["fleet"] = WorkerFleet(config)
        kwargs.setdefault("rss", lambda: max(rss_bytes(), fleet.max_rss()))
    try:
        try:
            report, code = await _run_load(config, **kwargs)
        except BaseException as primary:
            if fleet is not None:
                errors, _ = await close_fleet(fleet)
                if errors:
                    primary.add_note("listener fleet cleanup failures: " + ", ".join(errors))
            raise
        fleet_errors, worker_unraisable = await close_fleet(fleet) if fleet is not None else ([], [])
        # Let completed SDK callbacks/tasks release their frames, then collect
        # cycles before the SDK's interpreter-shutdown global finalizer runs.
        await asyncio.sleep(0)
        gc.collect()
        await asyncio.sleep(0)
        gc.collect()
        report["native_finalization"] = {"explicit_collection": True, "unraisable_exception_types": observed,
                                          "worker_unraisable_exception_types": worker_unraisable,
                                          "scope": "observed during run and pre-report collection, not future interpreter shutdown"}
        if fleet is not None:
            report["listener_workers"] = fleet.telemetry()
        if fleet_errors:
            report["cleanup_failures"].extend(fleet_errors)
            report["success"], code = False, 1
        if worker_unraisable:
            report["cleanup_failures"].append("worker_native_unraisable_finalization")
            report["success"], code = False, 1
        if observed:
            report["cleanup_failures"].append("native_unraisable_finalization")
            report["success"], code = False, 1
        return report, code
    finally:
        sys.unraisablehook = original_hook


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("--run", action="store_true")
    result.add_argument("--base-url", required=True)
    result.add_argument("--rooms", nargs=3, required=True)
    result.add_argument("--listeners-per-room", type=int, default=150)
    result.add_argument("--duration-seconds", type=int, default=1800)
    result.add_argument("--provider-mode", choices=("mock", "live"), default="mock")
    result.add_argument("--warmup-seconds", type=int, default=30)
    result.add_argument("--drain-seconds", type=int, default=30)
    result.add_argument("--rss-limit-mb", type=int, default=2048)
    result.add_argument("--receipt-window-seconds", type=int, default=20)
    result.add_argument("--listeners-per-worker", type=int, default=25)
    return result


def main(argv=None):
    arguments = vars(parser().parse_args(argv))
    try:
        config = validate_config(**arguments)
        report, code = asyncio.run(run_load(config))
    except LoadError as error:
        report, code = {"success": False, "failures": [str(error)]}, 2
    except KeyboardInterrupt:
        report, code = {"success": False, "failures": ["interrupted_before_report"]}, 130
    except Exception as error:
        report, code = {"success": False, "failures": [f"driver_setup_{type(error).__name__}"]}, 2
    print(json.dumps(report, ensure_ascii=False))
    return code


if __name__ == "__main__":
    raise SystemExit(worker_main() if sys.argv[1:] == ["--worker"] else main())
