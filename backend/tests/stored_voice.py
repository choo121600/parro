"""Opt-in stored-voice harness: three fixtures through the real local three-room app.

Runs the real FastAPI application in-process (uvicorn, 127.0.0.1 ephemeral
port, temporary SQLite), drives it only through its HTTP/WebSocket API the way
the browser does, and records audience captions, timelines and native LiveKit
decoded audio for both listener languages in every room.

Live mode keeps the app's real ``OpenAITimedInterpreter``. Its SDK clients are
replaced before serving by equivalent clients whose single transport admits
every outbound attempt (SDK retries included) against one shared hard budget
and refuses before sending once the budget is spent. Mock mode installs a
deterministic transcript-driven interpreter and performs no provider network I/O.

Run from ``backend/``::

    uv run --extra dev python -m tests.stored_voice --fixtures A.wav B.wav C.wav \
        --approved-sha256 SHA_A SHA_B SHA_C --livekit-url ws://127.0.0.1:PORT --report out.json [--run]

Without ``--run`` only the validated plan is printed.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import secrets
import shutil
import socket
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping

import httpx2
import numpy as np
from livekit import rtc
from websockets.exceptions import ConnectionClosed

from app.reliability import await_finalization, finalize_resources
from app.rooms.runtime import MAX_CHUNK_SAMPLES, VOICED_RMS, utterance_ends
from app.translation.timed import SAMPLE_RATE, TimedAudioError, TimedSpan
from tests.load import sine_pcm
from tests.load.room_load import (
    AudioFixture,
    Intervals,
    Listener,
    LoadError,
    Receipt,
    Source,
    Transport,
    loopback,
    origin,
    snapshot_fixture,
)

MAX_PROVIDER_CALLS = 200
FORBIDDEN_PORTS = frozenset({43173, 43800, 43780, 43781, 43782})
FRAME_SAMPLES = 2048  # frontend/shared/audio.ts PCM_CHUNK_SAMPLES
LEAD_SILENCE_FRAMES = 6
ENERGIZED_RMS = 50.0
FLUSH_GRACE_SECONDS = 0.6
SETTLE_SECONDS = 1.5
CLOSE_TIMEOUT_SECONDS = 30
SDK_MAX_ATTEMPTS_PER_CALL = 3  # AsyncOpenAI default max_retries=2
MAX_RECOVERY_STT_CALLS_PER_CHUNK = 3  # openai_timed gap re-transcription cap
LIVE_AUTHORIZATION_ENV = "PARRO_STORED_VOICE_LIVE_AUTHORIZED"
LIMITATIONS = [
    "Fixtures are synthetic macOS TTS voices played as stored PCM, not a human speaker or physical microphone.",
    "Receivers are native Python LiveKit decoders and WebSocket clients on loopback, not browsers, mobile devices, "
    "speakers or a public network; audibility and mouth-to-ear latency are not measured.",
    "Latency is measured in one harness process clock from end-of-send of the last fixture frame; it includes the "
    "runtime's utterance-end silence window (0.75 s, or 1.5 s after a short fragment).",
    "Translated-audio start is estimated from timeline completion minus its PCM duration and correlated with decoded "
    "RTC energy by time only; there is no per-sample identity of original versus translated audio.",
    "Content isolation is a lexical similarity check against the supplied transcripts; it is not semantic proof.",
]


class HarnessError(LoadError):
    """Safe fixed-code failure. Never contains provider payloads or secrets."""


class ProviderBudgetExceeded(RuntimeError):
    """The shared hard provider-attempt budget is spent; the request was not sent."""


class ProviderTargetRejected(RuntimeError):
    """A provider request would leave https://api.openai.com; it was not sent."""


@dataclass(frozen=True)
class Fixture:
    name: str
    audio: AudioFixture = field(repr=False)
    expected: tuple[tuple[str, str], ...] | None = field(default=None, repr=False)

    @property
    def seconds(self) -> float:
        return self.audio.samples / SAMPLE_RATE

    @property
    def expected_languages(self) -> list[str] | None:
        return _collapse([language for language, _ in self.expected]) if self.expected else None


@dataclass(frozen=True)
class Plan:
    run: bool
    fixtures: tuple[Fixture, Fixture, Fixture]
    provider_mode: str
    max_provider_calls: int
    livekit_url: str
    livekit_api_key: str = field(repr=False)
    livekit_api_secret: str = field(repr=False)
    report_path: Path
    timeout_seconds: int = 120
    rtc_enabled: bool = True

    def describe(self) -> dict:
        rooms = []
        for fixture in self.fixtures:
            chunks = predict_chunks(build_frames(fixture.audio.pcm)[0])
            languages = fixture.expected_languages
            rooms.append({
                "fixture": fixture.name, "sha256": fixture.audio.sha256, "seconds": round(fixture.seconds, 3),
                "file_bytes": fixture.audio.file_bytes, "predicted_utterance_chunks": chunks,
                "expected_languages": languages,
                "expected_provider_calls": None if languages is None else chunks * (3 + 2 * len(languages)),
                "max_recovery_stt_calls": chunks * MAX_RECOVERY_STT_CALLS_PER_CHUNK,
            })
        known = [room["expected_provider_calls"] for room in rooms]
        minimum = None if None in known else sum(known)
        recovery = sum(room["max_recovery_stt_calls"] for room in rooms)
        maximum = None if minimum is None else minimum + recovery
        return {
            "mode": "plan", "run_requested": self.run, "provider_mode": self.provider_mode,
            "max_provider_calls": self.max_provider_calls, "livekit_url": self.livekit_url,
            "rtc_receivers": self.rtc_enabled, "timeout_seconds": self.timeout_seconds,
            "report_path": str(self.report_path), "rooms": rooms,
            "provider_calls": {
                "per_chunk_formula": ("1 whisper-1 STT + 1 gpt-4o-transcribe STT + up to 3 gap-recovery whisper-1 STT"
                                      " + 1 gpt-4o-mini labeling"
                                      " + per language span (1 translation + 1 TTS)"),
                "expected_total_without_retries": minimum,
                "max_total_without_retries": maximum,
                "upper_bound_with_sdk_retries": None if maximum is None else maximum * SDK_MAX_ATTEMPTS_PER_CALL,
            },
            "frame_protocol": {"frame_samples": FRAME_SAMPLES, "sample_rate": SAMPLE_RATE,
                               "lead_silence_frames": LEAD_SILENCE_FRAMES,
                               "flush": "silent frames continue until all rooms settle (utterance_ends: 0.75 s silence after 1.5 s of speech, else 1.5 s)"},
            "limitations": LIMITATIONS,
        }


def _collapse(languages):
    collapsed = []
    for language in languages:
        if not collapsed or collapsed[-1] != language:
            collapsed.append(language)
    return collapsed


def build_frames(pcm: bytes) -> tuple[list[bytes], int]:
    """Lead silence plus 2048-sample browser frames; the last speech frame is zero padded."""
    silence = b"\0\0" * FRAME_SAMPLES
    frames = [silence] * LEAD_SILENCE_FRAMES
    size = FRAME_SAMPLES * 2
    for offset in range(0, len(pcm), size):
        frames.append(pcm[offset:offset + size].ljust(size, b"\0"))
    return frames, len(frames)


def predict_chunks(frames: list[bytes], trailing_silence_frames: int = 24) -> int:
    """Plan estimate of AudioRuntime utterance chunks for 24 kHz frames (no resampling)."""
    buffered = silence = speech = chunks = 0
    for frame in [*frames, *([b"\0\0" * FRAME_SAMPLES] * trailing_silence_frames)]:
        signal = np.frombuffer(frame, dtype="<i2").astype(np.float32)
        samples = len(signal)
        voiced = float(np.sqrt(np.mean(signal * signal))) >= VOICED_RMS
        if not buffered and not voiced:
            continue
        buffered += samples
        silence = 0 if voiced else silence + samples
        speech += samples if voiced else 0
        if utterance_ends(silence, speech, buffered):
            chunks += 1
            buffered = max(0, buffered - MAX_CHUNK_SAMPLES) if buffered > MAX_CHUNK_SAMPLES else 0
            silence = speech = 0
    return chunks


def _load_transcript(path: str | None, names: list[str]) -> dict[str, tuple[tuple[str, str], ...]] | None:
    if not path:
        return None
    try:
        raw = Path(path).expanduser().read_bytes()
        if len(raw) > 65536:
            raise HarnessError("oversize_transcript")
        files = json.loads(raw.decode("utf-8"))["files"]
        result = {}
        for name in names:
            segments = []
            for entry in files[name]:
                language, text = entry.split(":", 1)
                if language not in ("en", "ko") or not text.strip():
                    raise ValueError
                segments.append((language, text.strip()))
            if not segments:
                raise ValueError
            result[name] = tuple(segments)
        return result
    except HarnessError:
        raise
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise HarnessError("invalid_transcript") from None


def validate_plan(*, run: bool, fixtures, approved_sha256, provider_mode: str = "mock",
                  max_provider_calls: int = 0, livekit_url: str = "", report: str = "",
                  transcript: str | None = None, timeout_seconds: int = 120, no_rtc: bool = False,
                  environment: Mapping[str, str] | None = None) -> Plan:
    env = os.environ if environment is None else environment
    paths, hashes = list(fixtures or []), list(approved_sha256 or [])
    if len(paths) != 3 or len(hashes) != 3:
        raise HarnessError("exactly_three_fixtures_and_hashes_required")
    if provider_mode not in ("mock", "live"):
        raise HarnessError("invalid_provider_mode")
    if type(max_provider_calls) is not int:
        raise HarnessError("invalid_provider_call_budget")
    if provider_mode == "live":
        if env.get(LIVE_AUTHORIZATION_ENV) != "1":
            raise HarnessError("live_authorization_required")
        if not env.get("OPENAI_API_KEY", "").strip():
            raise HarnessError("openai_key_required")
        if not 1 <= max_provider_calls <= MAX_PROVIDER_CALLS:
            raise HarnessError("invalid_provider_call_budget")
    elif max_provider_calls:
        raise HarnessError("mock_mode_forbids_provider_budget")
    try:
        media = origin(livekit_url, ("ws",))
    except LoadError:
        raise HarnessError("loopback_ws_livekit_url_required") from None
    if not loopback(media):
        raise HarnessError("loopback_ws_livekit_url_required")
    key, secret = env.get("LIVEKIT_API_KEY", ""), env.get("LIVEKIT_API_SECRET", "")
    if not key.strip() or not secret.strip():
        raise HarnessError("livekit_credentials_required")
    if not report:
        raise HarnessError("report_path_required")
    report_path = Path(report).expanduser().resolve()
    if not report_path.parent.is_dir() or report_path.is_dir():
        raise HarnessError("invalid_report_path")
    if type(timeout_seconds) is not int or not 15 <= timeout_seconds <= 600:
        raise HarnessError("invalid_timeout_bound")
    names = [Path(path).name for path in paths]
    expected = _load_transcript(transcript, names)
    loaded = []
    for path, digest, name in zip(paths, hashes, names, strict=True):
        try:
            audio = snapshot_fixture(str(Path(path).expanduser().resolve()), digest)
        except LoadError as error:
            raise HarnessError(str(error)) from None
        loaded.append(Fixture(name, audio, expected[name] if expected else None))
    if len({fixture.audio.sha256 for fixture in loaded}) != 3:
        raise HarnessError("distinct_fixtures_required")
    return Plan(bool(run), tuple(loaded), provider_mode, max_provider_calls, media, key, secret,
                report_path, timeout_seconds, not no_rtc)


# --------------------------------------------------------------------------- provider budget


def _endpoint_name(request: httpx2.Request, owner: str) -> str:
    path = request.url.path
    if path.endswith("/audio/transcriptions"):
        name = "stt_whisper"
    elif path.endswith("/audio/speech"):
        name = "tts"
    elif path.endswith("/chat/completions"):
        try:
            body = json.loads(request.content)
            name = "translation" if body.get("stream") is True else "language_labeling"
        except (httpx2.RequestNotRead, ValueError, AttributeError, TypeError):
            name = "chat_unclassified"
    else:
        name = "other"
    return name if owner == "interpreter" else f"{owner}_{name}"


class ProviderBudget:
    """One shared counter; admission is synchronous, so it is atomic in asyncio."""

    def __init__(self, limit: int) -> None:
        if type(limit) is not int or not 1 <= limit <= MAX_PROVIDER_CALLS:
            raise HarnessError("invalid_provider_call_budget")
        self.limit = limit
        self.sent = 0
        self.endpoints: dict[str, dict] = {}

    def _record(self, name: str) -> dict:
        return self.endpoints.setdefault(name, {"attempted": 0, "sent": 0, "refused": 0,
                                                "responses": Counter(), "transport_errors": Counter()})

    def admit(self, request: httpx2.Request, owner: str) -> str:
        url = request.url
        if url.scheme != "https" or url.host != "api.openai.com" or url.port not in (None, 443) or url.userinfo:
            record = self._record("rejected_target")
            record["attempted"] += 1
            record["refused"] += 1
            raise ProviderTargetRejected("provider_target_rejected")
        name = _endpoint_name(request, owner)
        record = self._record(name)
        record["attempted"] += 1
        if self.sent >= self.limit:
            record["refused"] += 1
            raise ProviderBudgetExceeded("provider_call_budget_exhausted")
        self.sent += 1
        record["sent"] += 1
        return name

    def report(self) -> dict:
        endpoints = {name: {**record, "responses": {str(key): value for key, value in sorted(record["responses"].items())},
                            "transport_errors": dict(record["transport_errors"])}
                     for name, record in sorted(self.endpoints.items())}
        return {"mode": "live", "limit": self.limit, "sent": self.sent,
                "attempted": sum(record["attempted"] for record in self.endpoints.values()),
                "refused": sum(record["refused"] for record in self.endpoints.values()),
                "endpoints": endpoints,
                "scope": "every HTTP attempt through the replaced SDK transports, SDK retries included"}


class BudgetedTransport(httpx2.AsyncBaseTransport):
    def __init__(self, inner: httpx2.AsyncBaseTransport, budget: ProviderBudget, owner: str) -> None:
        self._inner = inner
        self._budget = budget
        self._owner = owner

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        name = self._budget.admit(request, self._owner)
        try:
            response = await self._inner.handle_async_request(request)
        except BaseException as error:
            self._budget.endpoints[name]["transport_errors"][type(error).__name__] += 1
            raise
        self._budget.endpoints[name]["responses"][response.status_code] += 1
        return response

    async def aclose(self) -> None:
        await self._inner.aclose()


async def install_provider_budget(interpreter, budget: ProviderBudget, *, question_translator=None,
                                  transport_factory: Callable[[], httpx2.AsyncBaseTransport] = httpx2.AsyncHTTPTransport):
    """Swap every SDK client of the real interpreter for a budgeted equivalent.

    Retry count, timeout, key, organization, project and base URL are copied
    from the original clients. Proxy environment and redirects are disabled so
    no request can reach another transport. Returns the owned HTTP clients.
    """
    from openai import AsyncOpenAI, DefaultAsyncHttpxClient

    owners = [("interpreter", interpreter, "_client"), ("interpreter", interpreter._translator, "_client")]
    if question_translator is not None:
        owners.append(("question", question_translator, "_client"))
    created = []
    try:
        for owner, holder, attribute in owners:
            original = getattr(holder, attribute)
            http_client = DefaultAsyncHttpxClient(
                transport=BudgetedTransport(transport_factory(), budget, owner), trust_env=False, follow_redirects=False)
            created.append((http_client, holder, attribute, original, AsyncOpenAI(
                api_key=original.api_key, organization=original.organization, project=original.project,
                base_url=original.base_url, timeout=original.timeout, max_retries=original.max_retries,
                http_client=http_client)))
    except BaseException as error:
        await finalize_resources([(f"replacement HTTP client {index}", item[0].aclose)
                                  for index, item in enumerate(created)], original=error)
        raise
    await finalize_resources([(f"original SDK client {index}", item[3].close) for index, item in enumerate(created)])
    for _, holder, attribute, _, replacement in created:
        setattr(holder, attribute, replacement)
    return [item[0] for item in created]


# --------------------------------------------------------------------------- providers


class TranscriptMockInterpreter:
    """Deterministic, network-free timed provider for the stored fixtures.

    The utterance is attributed to a fixture by exact PCM content, so an audio
    chunk routed to the wrong room yields that other room's transcript.
    """

    def __init__(self, fixtures: tuple[Fixture, ...]) -> None:
        self.fixtures = fixtures
        self.closed = False

    async def transcribe(self, pcm: bytes, sample_rate: int = SAMPLE_RATE) -> list[TimedSpan]:
        if self.closed or sample_rate != SAMPLE_RATE:
            raise TimedAudioError("transcription_failed")
        matches = []
        for index, fixture in enumerate(self.fixtures):
            middle = (fixture.audio.samples // 2) * 2
            probe = fixture.audio.pcm[middle:middle + 4800]
            position = pcm.find(probe)
            if position >= 0 and position % 2 == 0:
                matches.append((index, position // 2 - middle // 2))
        if len(matches) != 1:
            raise TimedAudioError("transcription_failed")
        index, start = matches[0]
        fixture = self.fixtures[index]
        segments = fixture.expected or (("en", f"stored fixture {fixture.name}"),)
        samples = len(pcm) // 2
        bounds = [0] + [min(samples - len(segments) + step, max(step, start + fixture.audio.samples * step // len(segments)))
                        for step in range(1, len(segments))] + [samples]
        return [TimedSpan(bounds[i], bounds[i + 1], language, text)
                for i, (language, text) in enumerate(segments)]

    async def translate(self, text: str, language: str, context=()) -> str:
        return f"[{language}] {text}"

    async def synthesize(self, text: str, language: str) -> bytes:
        return sine_pcm(440 if language == "en" else 660, SAMPLE_RATE // 2)

    async def close(self) -> None:
        self.closed = True


class RecordingProvider:
    """Observing proxy: delegates to the installed interpreter, records stage outcome codes."""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.stages = {stage: {"calls": 0, "succeeded": 0, "cancelled": 0, "errors": Counter(), "seconds": []}
                       for stage in ("transcribe", "translate", "synthesize")}
        self.transcriptions: list[dict] = []

    async def _call(self, stage, operation, *args):
        record = self.stages[stage]
        record["calls"] += 1
        started = time.monotonic()
        try:
            result = await operation(*args)
        except asyncio.CancelledError:
            record["cancelled"] += 1
            raise
        except Exception as error:
            record["errors"][getattr(error, "code", type(error).__name__)] += 1
            raise
        finally:
            if len(record["seconds"]) < 256:
                record["seconds"].append(round(time.monotonic() - started, 4))
        record["succeeded"] += 1
        return result

    async def transcribe(self, pcm: bytes, sample_rate: int = SAMPLE_RATE):
        spans = await self._call("transcribe", self.inner.transcribe, pcm, sample_rate)
        if len(self.transcriptions) < 64:
            self.transcriptions.append({"input_seconds": round(len(pcm) / 2 / SAMPLE_RATE, 3),
                                        "span_languages": [span.language for span in spans]})
        return spans

    async def translate(self, text: str, language: str, context=()) -> str:
        return await self._call("translate", self.inner.translate, text, language, context)

    async def synthesize(self, text: str, language: str) -> bytes:
        return await self._call("synthesize", self.inner.synthesize, text, language)

    async def close(self) -> None:
        await self.inner.close()

    def report(self) -> dict:
        return {"interpreter": type(self.inner).__name__, "transcriptions": self.transcriptions,
                "stages": {stage: {**record, "errors": dict(record["errors"])} for stage, record in self.stages.items()}}


# --------------------------------------------------------------------------- receivers and sources


@dataclass
class DriverConfig:
    base_url: str
    media_url: str
    run_id: str
    provider_mode: str = "stored-voice"
    ca_file: str | None = None


class DecodedAudio:
    def __init__(self) -> None:
        self.frames = self.samples = self.energized_samples = 0
        self.first_energized_at = None
        self.peak_rms = 0.0
        self.runs: list[list[float]] = []

    def add(self, now: float, samples: int, rms: float) -> None:
        self.frames += 1
        self.samples += samples
        self.peak_rms = max(self.peak_rms, rms)
        if rms < ENERGIZED_RMS:
            return
        self.energized_samples += samples
        self.first_energized_at = now if self.first_energized_at is None else self.first_energized_at
        if self.runs and now - self.runs[-1][1] <= 0.12:
            self.runs[-1][1] = now
            self.runs[-1][2] = max(self.runs[-1][2], rms)
        elif len(self.runs) < 512:
            self.runs.append([now, now, rms])


class VoiceListener(Listener):
    """Audience caption stream plus (optionally) one native LiveKit subscriber.

    Reuses room_load's join, publication/subscription identity checks and
    native close draining; records every stream message instead of failing on
    the first gap so live evidence is complete.
    """

    def __init__(self, config, receipt, client, *, rtc_enabled: bool, clock=time.monotonic):
        super().__init__(config, receipt, client, None, clock=clock,
                         room_factory=rtc.Room if rtc_enabled else (lambda: None))
        self.rtc_enabled = rtc_enabled
        self.events = {"caption": [], "timeline": [], "gap": [], "error": [], "reset": [], "state": []}
        self.foreign: list[dict] = []
        self.unknown = 0
        self.socket_close_code = None
        self.audio = DecodedAudio()
        self.window_closed_at: float | None = None
        self.failure_events: list[dict] = []

    def close_window(self, now: float) -> None:
        """The room settled: later listener failures are teardown evidence, not run failures."""
        if self.window_closed_at is None:
            self.window_closed_at = now

    def fail(self, code):
        if self.closing:
            return
        after = self.window_closed_at is not None
        if len(self.failure_events) < 32:
            self.failure_events.append({"t": self.clock(), "code": code, "after_completion": after})
        if not after and self.receipt.failure is None:
            self.receipt.failure = code

    def record(self, message: dict, now: float) -> None:
        kind = message.get("type")
        own = self.receipt.room_id
        room = message.get("room_id")
        if room is not None and room != own:
            self.foreign.append({"type": kind, "reason": "room_id_mismatch"})
        if kind == "state":
            snapshot = message.get("snapshot") or {}
            if snapshot.get("room_id") != own:
                self.foreign.append({"type": kind, "reason": "state_room_mismatch"})
            item = {"t": now, **{key: snapshot.get(key) for key in (
                "provider_state", "media_state", "error", "running", "input_connected", "source_generation")}}
        elif kind == "caption":
            item = {"t": now, **{key: message.get(key) for key in (
                "sequence", "text", "source_language", "generation", "confirmed", "source_start", "source_end")}}
        elif kind == "timeline":
            output = message.get("output") or {}
            item = {"t": now, "sequence": message.get("sequence"), "state": message.get("state"),
                    "generation": message.get("generation"), "start_sample": output.get("start_sample"),
                    "end_sample": output.get("end_sample"),
                    "server_processing_seconds": message.get("server_processing_seconds")}
        elif kind == "gap":
            item = {"t": now, "sequence": message.get("sequence"), "reason": message.get("reason")}
        elif kind == "error":
            item = {"t": now, "code": message.get("code")}
        elif kind == "reset":
            item = {"t": now, "reason": message.get("reason")}
        else:
            self.unknown += 1
            return
        bucket = self.events[kind]
        if kind == "state" and len(bucket) >= 256:
            del bucket[:128]
        if len(bucket) < 1024:
            bucket.append(item)

    async def captions(self):
        try:
            async for raw in self.ws:
                self.record(json.loads(raw), self.clock())
            if not self.closing:
                self.fail("caption_stream_ended")
        except asyncio.CancelledError:
            raise
        except ConnectionClosed as error:
            self.socket_close_code = error.rcvd.code if error.rcvd else None
            if not self.closing:
                self.fail(f"caption_socket_closed_{self.socket_close_code}")
        except Exception as error:
            self.fail(f"caption_stream_{type(error).__name__}")

    async def consume_audio(self, stream):
        try:
            async for event in stream:
                frame = event.frame
                if frame.sample_rate != SAMPLE_RATE or frame.num_channels != 1 or not 0 < frame.samples_per_channel <= SAMPLE_RATE:
                    raise LoadError("invalid_decoded_audio_format")
                pcm = bytes(frame.data)
                if len(pcm) != frame.samples_per_channel * 2:
                    raise LoadError("invalid_decoded_pcm_length")
                signal = np.frombuffer(pcm, dtype="<i2").astype(np.float64)
                signal -= signal.mean()
                self.audio.add(self.clock(), frame.samples_per_channel, float(np.sqrt(np.mean(signal * signal))))
                self.receipt.pcm_bytes += len(pcm)
            if not self.closing:
                self.fail("decoded_stream_ended")
        except asyncio.CancelledError:
            raise
        except LoadError as error:
            self.fail(str(error))
        except Exception as error:
            self.fail(f"decoded_stream_{type(error).__name__}")

    async def start(self, event, join_token, transport):
        if self.rtc_enabled:
            return await super().start(event, join_token, transport)
        view = await self.client.post(f"/api/events/{event}/join", {"join_token": join_token, "chosen_language": self.receipt.language})
        participant = view.get("participant_id")
        if not participant or view.get("chosen_language") != self.receipt.language:
            raise HarnessError("invalid_audience_join")
        self.participant_id = participant
        self.client.role, self.client.csrf = "audience", view["csrf_token"]
        self.ws = await transport.socket(self.client, f"/api/rooms/{self.receipt.room_id}/stream?role=audience&language={self.receipt.language}")
        initial = json.loads(await asyncio.wait_for(self.ws.recv(), timeout=10))
        if initial.get("type") != "state":
            raise HarnessError("stream_state_handshake_missing")
        self.receipt.caption(initial, self.clock())
        self.tasks.append(asyncio.create_task(self.captions()))
        return participant


class VoiceSource(Source):
    """Speaker invitation/claim/start from room_load, fed with one stored fixture."""

    def __init__(self, config, room_id, admin, transport, fixture: Fixture, go: asyncio.Event, clock=time.monotonic):
        super().__init__(config, room_id, admin, transport, None, clock=clock)
        self.fixture = fixture
        self.go = go
        self.frames, self.speech_frames = build_frames(fixture.audio.pcm)
        self.speech_end_at = None
        self.socket_close_code = None

    async def feed(self):
        silence = b"\0\0" * FRAME_SAMPLES
        generation = self.claim["source_generation"]
        try:
            await self.go.wait()
            started = self.clock()
            index = 0
            while True:
                pcm = self.frames[index] if index < len(self.frames) else silence
                await asyncio.sleep(max(0.0, started + (index + 1) * FRAME_SAMPLES / SAMPLE_RATE - self.clock()))
                await self.ws.send(json.dumps({
                    "type": "frame", "generation": generation, "sequence": index,
                    "start_sample": index * FRAME_SAMPLES, "sample_count": FRAME_SAMPLES,
                    "sample_rate": SAMPLE_RATE, "pcm": base64.b64encode(pcm).decode()}))
                index += 1
                self.sent_frames = index
                if index == self.speech_frames:
                    self.speech_end_at = self.clock()
                    self.sent_utterances = 1
        except asyncio.CancelledError:
            raise
        except ConnectionClosed as error:
            self.socket_close_code = error.rcvd.code if error.rcvd else None
            self.failure = f"source_socket_closed_{self.socket_close_code}"
        except Exception as error:
            self.failure = str(error) if isinstance(error, LoadError) else f"source_feed_{type(error).__name__}"


# --------------------------------------------------------------------------- run


@dataclass
class RunState:
    plan: Plan
    run_id: str
    stream_started_at: float | None = None
    port: int | None = None
    recorder: RecordingProvider | None = None
    budget: ProviderBudget | None = None
    rooms: list[str] = field(default_factory=list)
    sources: list[VoiceSource] = field(default_factory=list)
    listeners: dict[tuple[int, str], VoiceListener] = field(default_factory=dict)
    completion: dict[int, str] = field(default_factory=dict)
    completed_at: dict[int, float] = field(default_factory=dict)
    cleanup_errors: list[str] = field(default_factory=list)


def _bind_environment(values: dict[str, str]) -> Callable:
    previous = {key: os.environ.get(key) for key in values}
    os.environ.update(values)

    async def restore():
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    return restore


def _terminal(listener: VoiceListener) -> bool:
    finished = {item["sequence"] for item in listener.events["timeline"]} | {item["sequence"] for item in listener.events["gap"]}
    return all(item["sequence"] in finished for item in listener.events["caption"])


def _room_status(state: RunState, index: int) -> str | None:
    source = state.sources[index]
    listeners = [state.listeners[(index, language)] for language in ("en", "ko")]
    if source.failure:
        return "source_failed"
    if any(listener.receipt.failure or listener.events["error"] for listener in listeners):
        return "error"
    if source.speech_end_at is None:
        return None
    for listener in listeners:
        # Snapshots are sent only after ~2 s without room messages, so the
        # newest one postdating every caption/timeline/gap describes a quiet room.
        latest = listener.events["state"][-1] if listener.events["state"] else None
        last_activity = max([item["t"] for kind in ("caption", "timeline", "gap") for item in listener.events[kind]],
                            default=0.0)
        if (latest is None or latest["t"] < source.speech_end_at + FLUSH_GRACE_SECONDS or latest["t"] <= last_activity
                or latest["provider_state"] != "ready" or latest["media_state"] == "publishing"
                or not _terminal(listener)):
            return None
    return "settled" if all(listener.events["caption"] for listener in listeners) else "no_captions"


async def _close_codes(name: str, operation, errors: list[str]) -> None:
    try:
        result = await asyncio.wait_for(operation(), timeout=CLOSE_TIMEOUT_SECONDS)
    except BaseException as error:
        errors.append(f"{name}:{type(error).__name__}")
        if not isinstance(error, Exception):
            raise
        return
    if isinstance(result, list):
        errors.extend(f"{name}:{code}" for code in result)


async def _cleanup(actions: list[tuple[str, Callable]], errors: list[str]) -> None:
    for name, operation in reversed(actions):
        try:
            await _close_codes(name, operation, errors)
        except BaseException:
            continue  # recorded; keep closing every owned resource


async def _drive(plan: Plan, state: RunState, actions: list, clock) -> None:
    import uvicorn
    from argon2 import PasswordHasher

    import app.main as main
    from app.translation.providers.openai_timed import OpenAITimedInterpreter

    directory = tempfile.mkdtemp(prefix="parro-stored-voice-")
    actions.append(("temporary directory", lambda: asyncio.to_thread(shutil.rmtree, directory, True)))
    database = os.path.join(directory, "stored-voice.db")
    username, password = f"stored-voice-{secrets.token_hex(4)}", secrets.token_urlsafe(24)

    listener_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)

    async def close_socket():
        listener_socket.close()
    actions.append(("server socket", close_socket))
    listener_socket.bind(("127.0.0.1", 0))
    state.port = listener_socket.getsockname()[1]
    if state.port in FORBIDDEN_PORTS:
        raise HarnessError("forbidden_server_port")
    base_url = f"http://127.0.0.1:{state.port}"

    environment = {
        "PARRO_DB_PATH": database, "DATABASE_URL": f"sqlite+aiosqlite:///{database}",
        "PARRO_ADMIN_USERNAME": username, "PARRO_ADMIN_PASSWORD_HASH": PasswordHasher().hash(password),
        "PARRO_PUBLIC_URL": base_url, "PARRO_LIVEKIT_PUBLIC_URL": plan.livekit_url,
        "LIVEKIT_URL": plan.livekit_url, "LIVEKIT_API_KEY": plan.livekit_api_key,
        "LIVEKIT_API_SECRET": plan.livekit_api_secret,
    }
    if plan.provider_mode == "mock":
        environment.update(OPENAI_API_KEY="", GEMINI_API_KEY="")
    actions.append(("environment", _bind_environment(environment)))

    lifespan = main.lifespan(main.app)
    await lifespan.__aenter__()
    actions.append(("application lifespan", lambda: lifespan.__aexit__(None, None, None)))
    audio = main.app.state.audio
    if plan.provider_mode == "live":
        if not isinstance(audio.provider, OpenAITimedInterpreter):
            raise HarnessError("live_interpreter_missing")
        state.budget = ProviderBudget(plan.max_provider_calls)
        translate = main.app.state.qna._translate
        http_clients = await install_provider_budget(
            audio.provider, state.budget, question_translator=getattr(translate, "__self__", None))

        async def close_http_clients():
            await finalize_resources([(f"budgeted HTTP client {index}", client.aclose)
                                      for index, client in enumerate(http_clients)])
        actions.append(("budgeted HTTP clients", close_http_clients))
        state.recorder = RecordingProvider(audio.provider)
    else:
        if audio.provider is not None or main.app.state.qna._translate is not None:
            raise HarnessError("mock_mode_found_live_provider")
        state.recorder = RecordingProvider(TranscriptMockInterpreter(plan.fixtures))
    audio.provider = state.recorder

    server = uvicorn.Server(uvicorn.Config(main.app, lifespan="off", log_level="warning", access_log=False,
                                           timeout_graceful_shutdown=5))
    server_task = asyncio.create_task(server.serve(sockets=[listener_socket]), name="stored-voice-uvicorn")

    async def stop_server():
        server.should_exit = True
        await server_task
    actions.append(("uvicorn server", stop_server))
    deadline = clock() + 15
    while not server.started:
        if server_task.done() or clock() > deadline:
            raise HarnessError("server_start_failed")
        await asyncio.sleep(0.05)

    config = DriverConfig(base_url, plan.livekit_url, state.run_id)
    transport = Transport(config)
    actions.append(("http transport", transport.close))

    async def close_listeners():
        errors = []
        for (index, language), listener in state.listeners.items():
            await _close_codes(f"listener_{index}_{language}", listener.close, errors)
        return errors

    async def close_sources():
        errors = []
        for index, source in enumerate(state.sources):
            await _close_codes(f"source_{index}", source.close, errors)
        return errors
    actions.append(("listeners", close_listeners))
    actions.append(("sources", close_sources))

    admin = transport.client()
    view = await admin.post("/api/admin/login", {"username": username, "password": password})
    if view.get("authenticated") is not True or view.get("role") != "admin":
        raise HarnessError("admin_authentication_failed")
    admin.role, admin.csrf = "admin", view["csrf_token"]
    event = await admin.post("/api/events", {"name": f"Stored voice {state.run_id}",
                                             "rooms": [{"title": f"Stored voice room {i + 1}"} for i in range(3)]})
    state.rooms = [room["id"] for room in event.get("rooms", [])]
    if len(state.rooms) != 3 or len(set(state.rooms)) != 3:
        raise HarnessError("three_rooms_not_created")
    go = asyncio.Event()
    # Invitation issuance resets caption channels: prepare speakers before listeners join.
    for index, room in enumerate(state.rooms):
        source = VoiceSource(config, room, admin, transport, plan.fixtures[index], go, clock=clock)
        state.sources.append(source)
        await source.prepare()
    for index, room in enumerate(state.rooms):
        for language in ("en", "ko"):
            listener = VoiceListener(config, Receipt(index * 2 + (language == "ko"), room, language),
                                     transport.client(), rtc_enabled=plan.rtc_enabled, clock=clock)
            state.listeners[(index, language)] = listener
            await listener.start(event["id"], event["join_token"], transport)
    async def claimed(room_id, generation):
        # Voice listeners read the generation from server timelines; nothing to pre-publish.
        return None

    for source in state.sources:
        await source.start(claimed)
    state.stream_started_at = clock()
    go.set()

    deadline = state.stream_started_at + plan.timeout_seconds
    while len(state.completion) < 3:
        if server_task.done():
            raise HarnessError("server_stopped_during_run")
        now = clock()
        for index in range(3):
            if index in state.completion:
                continue
            status = _room_status(state, index)
            if status is None and now > deadline:
                status = "timeout"
            if status is not None:
                state.completion[index], state.completed_at[index] = status, now
                for language in ("en", "ko"):
                    state.listeners[(index, language)].close_window(now)
        await asyncio.sleep(0.2)
    await asyncio.sleep(SETTLE_SECONDS)


async def run_harness(plan: Plan, *, clock=time.monotonic) -> dict:
    """Run, then always clean up and write the report.

    Expected fixed-code failures are reported; any other primary exception is
    re-raised unchanged after cleanup with secondary errors attached as notes.
    """
    baseline = set(asyncio.all_tasks())
    state = RunState(plan, f"sv-{secrets.token_hex(6)}")
    actions: list[tuple[str, Callable]] = []
    primary: BaseException | None = None
    try:
        await _drive(plan, state, actions, clock)
    except BaseException as error:
        primary = error
    cleanup = asyncio.create_task(_cleanup(actions, state.cleanup_errors))
    try:
        await await_finalization(cleanup)
    except asyncio.CancelledError as error:
        if primary is None:
            primary = error
    await asyncio.sleep(0.2)
    current = asyncio.current_task()
    orphans = sorted(task.get_name() for task in asyncio.all_tasks()
                     if task not in baseline and task is not current and not task.done())
    report = build_report(state, primary, orphans)
    plan.report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if primary is not None and not isinstance(primary, LoadError):
        for code in state.cleanup_errors:
            primary.add_note(f"Secondary cleanup failure: {code}")
        raise primary
    return report


# --------------------------------------------------------------------------- report


def _bigrams(text: str) -> set[str]:
    normalized = "".join(character.lower() for character in text if character.isalnum())
    return {normalized[i:i + 2] for i in range(len(normalized) - 1)} or ({normalized} if normalized else set())


def _similarity(left: str, right: str) -> float:
    a, b = _bigrams(left), _bigrams(right)
    return len(a & b) / len(a | b) if a and b else 0.0


def _offset(value, origin_time):
    return None if value is None or origin_time is None else round(value - origin_time, 4)


def _listener_report(listener: VoiceListener, origin_time: float | None, speech_end: float | None) -> dict:
    sources = {item["sequence"]: item["source_language"] for item in listener.events["caption"]}
    order = []
    seconds = {"original": 0.0, "translated": 0.0}
    for item in listener.events["timeline"]:
        language = sources.get(item["sequence"])
        kind = None if language is None else "original" if language == listener.receipt.language else "translated"
        duration = ((item["end_sample"] - item["start_sample"]) / SAMPLE_RATE
                    if type(item["start_sample"]) is int and type(item["end_sample"]) is int else None)
        if kind and duration is not None:
            seconds[kind] += duration
        order.append({"sequence": item["sequence"], "kind": kind, "source_language": language,
                      "output_start_sample": item["start_sample"], "output_end_sample": item["end_sample"],
                      "output_seconds": None if duration is None else round(duration, 4),
                      "server_processing_seconds": item["server_processing_seconds"],
                      "received_offset_seconds": _offset(item["t"], origin_time)})
    sequences = [item["sequence"] for item in order]
    contiguous = all(order[i]["output_start_sample"] == order[i - 1]["output_end_sample"] for i in range(1, len(order)))
    translated = [item for item in listener.events["timeline"]
                  if sources.get(item["sequence"]) not in (None, listener.receipt.language)]
    first_translated = None
    if translated and speech_end is not None:
        item = translated[0]
        duration = (item["end_sample"] - item["start_sample"]) / SAMPLE_RATE
        estimate = item["t"] - duration
        rtc_start = next((run[0] for run in listener.audio.runs if run[0] >= estimate - 0.3), None)
        first_translated = {
            "sequence": item["sequence"],
            "playout_completed_seconds": round(item["t"] - speech_end, 4),
            "playout_start_estimate_seconds": round(estimate - speech_end, 4),
            "rtc_energy_onset_seconds": None if rtc_start is None else round(rtc_start - speech_end, 4),
        }
    audio = listener.audio
    return {
        "language": listener.receipt.language,
        "captions": [{"sequence": item["sequence"], "language": listener.receipt.language, "text": item["text"],
                      "source_language": item["source_language"], "confirmed": item["confirmed"],
                      "received_offset_seconds": _offset(item["t"], origin_time)} for item in listener.events["caption"]],
        "timeline_order": order,
        "timeline_ordered": sequences == sorted(set(sequences)) and contiguous,
        "all_captions_played": bool(listener.events["caption"]) and {item["sequence"] for item in listener.events["caption"]} <= set(sequences),
        "gaps": [{"sequence": item["sequence"], "reason": item["reason"]} for item in listener.events["gap"]],
        "stream_errors": [item["code"] for item in listener.events["error"]],
        # Claim/start resets channels before the stream origin; teardown resets them after completion.
        "resets": [{"reason": item["reason"], "received_offset_seconds": _offset(item["t"], origin_time)}
                   for item in listener.events["reset"]],
        "final_state": ({key: value for key, value in listener.events["state"][-1].items() if key != "t"}
                        if listener.events["state"] else None),
        "first_caption_seconds": (round(listener.events["caption"][0]["t"] - speech_end, 4)
                                  if listener.events["caption"] and speech_end is not None else None),
        "first_translated_audio": first_translated,
        "timeline_audio_seconds": {key: round(value, 4) for key, value in seconds.items()},
        "rtc": None if not listener.rtc_enabled else {
            "peak_selected_tracks": listener.receipt.peak_selected_tracks, "reconnects": listener.receipt.reconnects,
            "decoded_frames": audio.frames, "decoded_seconds": round(audio.samples / SAMPLE_RATE, 4),
            "energized_seconds": round(audio.energized_samples / SAMPLE_RATE, 4),
            "energized_rms_threshold": ENERGIZED_RMS, "peak_rms": round(audio.peak_rms, 2),
            "first_energized_offset_seconds": _offset(audio.first_energized_at, origin_time),
            "energized_runs": [[_offset(run[0], origin_time), _offset(run[1], origin_time), round(run[2], 1)]
                               for run in audio.runs[:64]],
        },
        "failure": listener.receipt.failure,
        "failure_events": [{"code": item["code"], "received_offset_seconds": _offset(item["t"], origin_time),
                            "after_completion": item["after_completion"]} for item in listener.failure_events],
        "caption_count": len(listener.events["caption"]),
        "timeline_count": len(listener.events["timeline"]),
        "gap_count": len(listener.events["gap"]),
        "error_count": len(listener.events["error"]),
        "state_snapshot_count": len(listener.events["state"]),
        "socket_close_code": listener.socket_close_code,
        "unknown_messages": listener.unknown,
    }


def _content_isolation(state: RunState, index: int, reports: dict) -> dict:
    fixtures = state.plan.fixtures
    if any(fixture.expected is None for fixture in fixtures):
        return {"checked": False, "reason": "transcript_not_supplied", "violations": []}
    violations, attributed, unattributed = [], 0, 0
    for language, report in reports.items():
        for caption in report["captions"]:
            if caption["source_language"] != language or not isinstance(caption["text"], str):
                continue
            scores = [_similarity(caption["text"], " ".join(text for lang, text in fixture.expected if lang == language))
                      for fixture in fixtures]
            best = max(range(3), key=lambda i: scores[i])
            if scores[best] < 0.15:
                unattributed += 1
            elif best != index:
                violations.append({"language": language, "sequence": caption["sequence"], "matched_room": best,
                                   "own_score": round(scores[index], 3), "matched_score": round(scores[best], 3)})
            else:
                attributed += 1
    return {"checked": True, "method": "character-bigram Jaccard of original-language captions vs supplied transcripts",
            "attributed_to_own_room": attributed, "unattributed": unattributed, "violations": violations}


def build_report(state: RunState, primary: BaseException | None, orphans: list[str]) -> dict:
    plan = state.plan
    origin_time = state.stream_started_at
    rooms = []
    caption_latency, playout_completed, playout_start, rtc_onset = Intervals(), Intervals(), Intervals(), Intervals()
    anomalies = []

    def add(intervals, value, label):
        if value is None:
            return
        if value < 0:
            anomalies.append(label)
            return
        intervals.add(value)

    for index, fixture in enumerate(plan.fixtures):
        source = state.sources[index] if index < len(state.sources) else None
        speech_end = source.speech_end_at if source else None
        listener_reports = {language: _listener_report(state.listeners[(index, language)], origin_time, speech_end)
                            for language in ("en", "ko") if (index, language) in state.listeners}
        firsts = [report["first_caption_seconds"] for report in listener_reports.values()
                  if report["first_caption_seconds"] is not None]
        first_caption = min(firsts) if firsts else None
        add(caption_latency, first_caption, f"room_{index}_first_caption")
        for language, report in listener_reports.items():
            translated = report["first_translated_audio"]
            if translated:
                add(playout_completed, translated["playout_completed_seconds"], f"room_{index}_{language}_completed")
                add(playout_start, translated["playout_start_estimate_seconds"], f"room_{index}_{language}_start")
                add(rtc_onset, translated["rtc_energy_onset_seconds"], f"room_{index}_{language}_rtc")
        structural = [{"language": language, **item}
                      for language in ("en", "ko") if (index, language) in state.listeners
                      for item in state.listeners[(index, language)].foreign]
        # Identity violations count whenever they happen, including after the room settled.
        structural += [{"language": language, "reason": event["code"], "received_offset_seconds": event["received_offset_seconds"]}
                       for language, report in listener_reports.items() for event in report["failure_events"]
                       if event["code"] in ("wrong_room_publisher", "wrong_selected_subscription", "wrong_rtc_room")]
        content = _content_isolation(state, index, listener_reports)
        received_languages = _collapse([caption["source_language"] for caption in listener_reports.get("en", {}).get("captions", [])])
        errors = []
        if source and source.failure:
            errors.append(source.failure)
        for language, report in listener_reports.items():
            errors += [f"{language}:failure:{report['failure']}"] if report["failure"] else []
            errors += [f"{language}:error:{code}" for code in report["stream_errors"]]
            errors += [f"{language}:gap:{gap['reason']}" for gap in report["gaps"]]
            # Only resets inside the measured window count; teardown's stop command resets every channel.
            completed = _offset(state.completed_at.get(index), origin_time)
            errors += [f"{language}:reset:{reset['reason']}" for reset in report["resets"]
                       if reset["received_offset_seconds"] is None or completed is None
                       or 0 <= reset["received_offset_seconds"] <= completed]
            if report["final_state"] and report["final_state"].get("error"):
                errors.append(f"{language}:health:{report['final_state']['error']}")
        completion = state.completion.get(index, "not_started")
        isolated = not structural and not content["violations"]
        rtc_ok = (not plan.rtc_enabled) or all(
            report["rtc"] and report["rtc"]["peak_selected_tracks"] == 1 and report["rtc"]["energized_seconds"] > 0
            for report in listener_reports.values())
        room_success = (completion == "settled" and not errors and len(listener_reports) == 2 and isolated and rtc_ok
                        and all(report["all_captions_played"] and report["timeline_ordered"]
                                for report in listener_reports.values()))
        rooms.append({
            "room_index": index, "room_id": state.rooms[index] if index < len(state.rooms) else None,
            "fixture": {"name": fixture.name, "sha256": fixture.audio.sha256, "seconds": round(fixture.seconds, 3),
                        "file_bytes": fixture.audio.file_bytes},
            "expected_segments": [{"language": language, "text": text} for language, text in fixture.expected or ()] or None,
            "expected_languages": fixture.expected_languages,
            "received_source_languages": received_languages,
            "language_sequence_match": None if fixture.expected is None else received_languages == fixture.expected_languages,
            "sent": None if source is None else {
                "frames": source.sent_frames, "speech_frames_including_lead_silence": source.speech_frames,
                "lead_silence_frames": LEAD_SILENCE_FRAMES,
                "speech_end_offset_seconds": _offset(speech_end, origin_time),
                "socket_close_code": source.socket_close_code},
            "completion": completion,
            "completed_offset_seconds": _offset(state.completed_at.get(index), origin_time),
            "first_caption_seconds": first_caption,
            "listeners": listener_reports,
            "isolation": {"isolated": isolated, "structural_violations": structural, "content": content},
            "rtc_receipt_ok": rtc_ok,
            "errors": errors,
            "success": room_success,
        })
    budget = state.budget.report() if state.budget else {
        "mode": plan.provider_mode, "network_attempts": 0,
        "scope": "mock interpreter performs no provider network I/O; OpenAI key cleared for the app lifespan"}
    failures = []
    if primary is not None:
        failures.append(str(primary) if isinstance(primary, LoadError) else f"unexpected_{type(primary).__name__}")
    failures += [f"room_{room['room_index']}_not_successful" for room in rooms if not room["success"]]
    if state.budget and budget["refused"]:
        failures.append("provider_budget_refused_attempts")
    if orphans:
        failures.append("orphan_tasks")
    pipeline_success = not failures and not state.cleanup_errors
    return {
        "success": pipeline_success,
        "expectations_met": pipeline_success and all(room["language_sequence_match"] for room in rooms),
        "harness": "tests.stored_voice", "run_id": state.run_id, "provider_mode": plan.provider_mode,
        "app": {"implementation": "app.main:app (real lifespan, routers, AudioRuntime)", "host": "127.0.0.1",
                "port": state.port, "database": "temporary SQLite file, removed at teardown"},
        "livekit_url": plan.livekit_url, "rtc_receivers": plan.rtc_enabled,
        "frame_protocol": {"frame_samples": FRAME_SAMPLES, "sample_rate": SAMPLE_RATE, "encoding": "JSON text frames, base64 S16LE",
                           "pacing": "real time, frame i sent at stream start + (i+1)*2048/24000 s",
                           "lead_silence_frames": LEAD_SILENCE_FRAMES,
                           "flush": "continuous silent frames after speech until every room settles"},
        "rooms": rooms,
        "latency_seconds": {
            "scope": "harness clock; from end-of-send of each room's last fixture frame",
            "first_caption": caption_latency.report(),
            "first_translated_audio_playout_completed": playout_completed.report(),
            "first_translated_audio_playout_start_estimate": playout_start.report(),
            "first_translated_audio_rtc_energy_onset": rtc_onset.report(),
            "negative_value_anomalies": anomalies,
        },
        "cross_room_isolation": all(room["isolation"]["isolated"] for room in rooms),
        "provider_budget": budget,
        "provider_stages": state.recorder.report() if state.recorder else None,
        "primary_error": None if primary is None else {
            "type": type(primary).__name__, "code": str(primary) if isinstance(primary, LoadError) else None},
        "cleanup_failures": state.cleanup_errors,
        "orphan_tasks": orphans,
        "failures": failures,
        "limitations": LIMITATIONS,
    }


# --------------------------------------------------------------------------- CLI


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    result.add_argument("--run", action="store_true", help="Required opt-in; otherwise only validate and print the plan")
    result.add_argument("--fixtures", nargs=3, required=True, metavar="WAV")
    result.add_argument("--approved-sha256", nargs=3, required=True, metavar="SHA256")
    result.add_argument("--transcript", help="corpus transcript.json: {files: {name: ['en:text', 'ko:text', ...]}}")
    result.add_argument("--provider-mode", choices=("mock", "live"), default="mock")
    result.add_argument("--max-provider-calls", type=int, default=0)
    result.add_argument("--livekit-url", required=True)
    result.add_argument("--report", required=True)
    result.add_argument("--timeout-seconds", type=int, default=120)
    result.add_argument("--no-rtc", action="store_true", help="Offline tests only: skip native LiveKit receivers")
    return result


def main(argv=None) -> int:
    arguments = parser().parse_args(argv)
    try:
        plan = validate_plan(run=arguments.run, fixtures=arguments.fixtures, approved_sha256=arguments.approved_sha256,
                             provider_mode=arguments.provider_mode, max_provider_calls=arguments.max_provider_calls,
                             livekit_url=arguments.livekit_url, report=arguments.report,
                             transcript=arguments.transcript, timeout_seconds=arguments.timeout_seconds,
                             no_rtc=arguments.no_rtc)
    except LoadError as error:
        print(json.dumps({"success": False, "failures": [str(error)]}))
        return 2
    if not plan.run:
        print(json.dumps(plan.describe(), ensure_ascii=False, indent=2))
        return 0
    report = asyncio.run(run_harness(plan))
    print(json.dumps({"success": report["success"], "expectations_met": report["expectations_met"],
                      "failures": report["failures"], "cleanup_failures": report["cleanup_failures"],
                      "report": str(plan.report_path)}))
    return 0 if report["success"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
