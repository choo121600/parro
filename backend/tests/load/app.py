"""Isolated application factory for the application-integrated room load run.

Run this only as a disposable test instance. It always uses a fresh in-memory
SQLite database, the real Parro HTTP/WS routers, and the real AudioRuntime.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import threading
import time
import wave
from collections import Counter, defaultdict, deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from statistics import median
from typing import Mapping
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from app import db
from app.api.audio_routes import router as audio_router
from app.api.routes import _actor, router as api_router
from app.events import repo
from app.qna.service import QnAService
from app.reliability import await_finalization, finalize_resources
from app.rooms.runtime import AudioRuntime
from app.rooms.service import RoomService
from app.auth import SessionService
from app.translation.timed import SAMPLE_RATE, TimedSpan
from tests.load import MOCK_MARKER_BYTES, MOCK_MARKER_MAGIC, decode_mock_marker, sine_pcm, tone_expectations, valid_run_id

ROOM_COUNT = 3
DEFAULT_SOURCE_SECONDS = 1800
MAX_SOURCE_SECONDS = 2100
MAX_PROVIDER_CALLS = 65536
MAX_FIXTURE_SECONDS = 7.5
_LOAD_API = APIRouter(prefix="/api/load-test")
_ENVIRONMENT_OWNER = threading.Lock()


class LoadAppConfigError(ValueError):
    """Test-instance settings do not satisfy the load fixture safety rules."""


class ProviderCallBudgetExceeded(RuntimeError):
    """The live provider's exact outbound request budget has been exhausted."""


class ProviderTargetRejected(RuntimeError):
    """A live provider request would leave the explicitly approved API host."""


@dataclass(frozen=True, slots=True)
class LoadAppSettings:
    provider_mode: str
    run_id: str
    source_language: str
    api_origin: str
    livekit_url: str
    livekit_public_url: str
    livekit_api_key: str = field(repr=False)
    livekit_api_secret: str = field(repr=False)
    admin_username: str
    admin_password_hash: str = field(repr=False)
    openai_api_key: str = field(default="", repr=False)
    live_provider_authorized: bool = False
    authorized_audio_fixture: str = ""
    provider_call_budget: int = 0
    max_active_source_seconds: int = DEFAULT_SOURCE_SECONDS


def _origin(value: str) -> str | None:
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
            or (parsed.port is not None and not 1 <= parsed.port <= 65535)
        ):
            return None
        return f"{parsed.scheme}://{parsed.netloc}".rstrip("/")
    except ValueError:
        return None


def _livekit_url(value: str) -> bool:
    try:
        parsed = urlsplit(value)
        return bool(
            parsed.scheme in ("ws", "wss")
            and parsed.hostname
            and parsed.username is None
            and parsed.password is None
            and parsed.path in ("", "/")
            and not parsed.query
            and not parsed.fragment
            and (parsed.port is None or 1 <= parsed.port <= 65535)
        )
    except ValueError:
        return False


def _fixture_sha256(path_value: str) -> str:
    if not path_value:
        raise LoadAppConfigError("live mode requires an explicitly authorized WAV fixture path")
    path = Path(path_value).expanduser()
    if not path.is_absolute() or not path.is_file():
        raise LoadAppConfigError("live WAV fixture must be an existing absolute file path")
    try:
        with path.open("rb") as file:
            file_bytes = file.read(1024 * 1024 + 1)
        if len(file_bytes) > 1024 * 1024:
            raise LoadAppConfigError("live WAV fixture file exceeds the bounded in-memory size")
        if len(file_bytes) < 12 or file_bytes[:4] != b"RIFF" or file_bytes[8:12] != b"WAVE":
            raise wave.Error("invalid RIFF header")
        riff_end = int.from_bytes(file_bytes[4:8], "little") + 8
        if riff_end != len(file_bytes):
            raise wave.Error("incomplete RIFF bytes")
        offset = 12
        while offset < riff_end:
            if offset + 8 > riff_end:
                raise wave.Error("partial chunk header")
            size = int.from_bytes(file_bytes[offset + 4:offset + 8], "little")
            end = offset + 8 + size
            if end > riff_end or (file_bytes[offset:offset + 4] == b"data" and size % 2):
                raise wave.Error("partial PCM chunk")
            offset = end + size % 2
        if offset != riff_end:
            raise wave.Error("partial chunk padding")
        with wave.open(io.BytesIO(file_bytes), "rb") as source:
            if (
                source.getnchannels() != 1
                or source.getsampwidth() != 2
                or source.getframerate() != SAMPLE_RATE
                or source.getcomptype() != "NONE"
                or not 0 < source.getnframes() <= int(SAMPLE_RATE * MAX_FIXTURE_SECONDS)
            ):
                raise LoadAppConfigError("live WAV fixture must be mono signed-16 PCM at 24 kHz and at most 7.5 seconds")
            samples = source.getnframes()
            pcm = source.readframes(samples)
            if len(pcm) != samples * 2 or source.readframes(1):
                raise wave.Error("truncated PCM")
            import numpy as np
            signal = np.frombuffer(pcm, dtype="<i2").astype(float)
            if not len(signal) or not np.any(signal - signal.mean()):
                raise LoadAppConfigError("live WAV fixture must contain positive non-silent PCM")
    except (OSError, wave.Error, EOFError) as error:
        raise LoadAppConfigError("live WAV fixture cannot be read as a supported PCM file") from error
    try:
        return hashlib.sha256(file_bytes).hexdigest()
    except Exception:
        raise LoadAppConfigError("live WAV fixture cannot be hashed") from None


def validate_app_settings(settings: LoadAppSettings) -> str | None:
    """Validate a test server's isolation, media, source-time, and live-cost bounds."""
    if settings.provider_mode not in ("mock", "live"):
        raise LoadAppConfigError("provider mode must be mock or live")
    if not valid_run_id(settings.run_id):
        raise LoadAppConfigError("load-test run identity must be an 8-64 character safe identifier")
    if settings.source_language not in ("en", "ko"):
        raise LoadAppConfigError("source language must be en or ko; listener selection is independent")
    if _origin(settings.api_origin) != settings.api_origin.rstrip("/"):
        raise LoadAppConfigError("an exact HTTP(S) API origin is required")
    if not _livekit_url(settings.livekit_url) or not _livekit_url(settings.livekit_public_url):
        raise LoadAppConfigError("internal and public LiveKit URLs must be explicit ws(s) origins")
    if not settings.livekit_api_key or not settings.livekit_api_secret:
        raise LoadAppConfigError("server-side LiveKit credentials are required")
    if not settings.admin_username or not settings.admin_password_hash:
        raise LoadAppConfigError("existing server-side admin authentication settings are required")
    if (
        isinstance(settings.max_active_source_seconds, bool)
        or not isinstance(settings.max_active_source_seconds, int)
        or not 1 <= settings.max_active_source_seconds <= MAX_SOURCE_SECONDS
    ):
        raise LoadAppConfigError("maximum cumulative room source-connection time must be between 1 and 2100 seconds")

    if settings.provider_mode == "mock":
        if settings.live_provider_authorized or settings.provider_call_budget:
            raise LoadAppConfigError("mock mode must not carry live-provider authorization or call budget")
        if settings.authorized_audio_fixture:
            raise LoadAppConfigError("mock mode must not load a live audio fixture")
        return None

    if not settings.live_provider_authorized:
        raise LoadAppConfigError("live mode requires explicit server-side provider authorization")
    if not settings.openai_api_key:
        raise LoadAppConfigError("live mode requires a server-side OpenAI key")
    if (
        isinstance(settings.provider_call_budget, bool)
        or not isinstance(settings.provider_call_budget, int)
        or not 1 <= settings.provider_call_budget <= MAX_PROVIDER_CALLS
    ):
        raise LoadAppConfigError(f"live provider-call budget must be between 1 and {MAX_PROVIDER_CALLS}")
    return _fixture_sha256(settings.authorized_audio_fixture)


def settings_from_environment(environ: Mapping[str, str] | None = None) -> LoadAppSettings:
    env = os.environ if environ is None else environ
    authorized = env.get("PARRO_LOAD_LIVE_PROVIDER_AUTHORIZED") == "1"
    try:
        budget = int(env.get("PARRO_LOAD_MAX_PROVIDER_CALLS", "0"))
        source_seconds = int(env.get("PARRO_LOAD_MAX_ACTIVE_SOURCE_SECONDS", str(DEFAULT_SOURCE_SECONDS)))
    except ValueError as error:
        raise LoadAppConfigError("load-test numeric bounds must be integers") from error
    return LoadAppSettings(
        provider_mode=env.get("PARRO_LOAD_PROVIDER_MODE", ""),
        run_id=env.get("PARRO_LOAD_RUN_ID", ""),
        source_language=env.get("PARRO_LOAD_SOURCE_LANGUAGE", "en"),
        api_origin=env.get("PARRO_PUBLIC_URL") or env.get("PARRO_WEB_ORIGIN", ""),
        livekit_url=env.get("LIVEKIT_URL", ""),
        livekit_public_url=env.get("PARRO_LIVEKIT_PUBLIC_URL", ""),
        livekit_api_key=env.get("LIVEKIT_API_KEY", ""),
        livekit_api_secret=env.get("LIVEKIT_API_SECRET", ""),
        admin_username=env.get("PARRO_ADMIN_USERNAME", ""),
        admin_password_hash=env.get("PARRO_ADMIN_PASSWORD_HASH", ""),
        openai_api_key=env.get("OPENAI_API_KEY", ""),
        live_provider_authorized=authorized,
        authorized_audio_fixture=env.get("PARRO_LOAD_AUTHORIZED_AUDIO_FIXTURE", ""),
        provider_call_budget=budget,
        max_active_source_seconds=source_seconds,
    )


class ProviderTelemetry:
    """Bounded aggregate stage timings and counts; never stores provider payloads."""

    def __init__(self) -> None:
        self.calls: Counter[str] = Counter()
        self.errors: Counter[str] = Counter()
        self.cancellations: Counter[str] = Counter()
        self.active: Counter[str] = Counter()
        self.peak_active: Counter[str] = Counter()
        self.elapsed: dict[str, deque[float]] = defaultdict(lambda: deque(maxlen=8192))
        self.upstream_requests = 0
        self.upstream_rejected = 0

    async def invoke(self, stage: str, operation, *args):
        self.calls[stage] += 1
        self.active[stage] += 1
        self.peak_active[stage] = max(self.peak_active[stage], self.active[stage])
        started = time.monotonic()
        try:
            return await operation(*args)
        except asyncio.CancelledError:
            self.cancellations[stage] += 1
            raise
        except Exception as error:
            self.errors[f"{stage}:{type(error).__name__}"] += 1
            raise
        finally:
            self.active[stage] -= 1
            self.elapsed[stage].append(max(0.0, time.monotonic() - started))

    def record_upstream(self) -> None:
        self.upstream_requests += 1

    def record_rejection(self) -> None:
        self.upstream_rejected += 1

    def snapshot(self, budget: int) -> dict[str, object]:
        stages: dict[str, object] = {}
        for name in ("transcribe", "translate", "synthesize"):
            durations = self.elapsed.get(name, [])
            stages[name] = {
                "calls": self.calls[name],
                "errors": sum(value for key, value in self.errors.items() if key.startswith(f"{name}:")),
                "cancellations": self.cancellations[name],
                "active": self.active[name],
                "peak_active": self.peak_active[name],
                "duration_seconds": _duration_summary(durations),
                "duration_scope": "server monotonic stage invocation; most recent at most 8192 completed samples",
            }
        return {
            "provider_stages": stages,
            "provider_errors_by_type": dict(self.errors),
            "provider_upstream_requests": self.upstream_requests,
            "provider_upstream_rejected": self.upstream_rejected,
            "provider_upstream_budget": budget,
        }


def _duration_summary(values) -> dict[str, float | int | None]:
    if not values:
        return {"count": 0, "p50": None, "p95": None, "max": None}
    ordered = sorted(values)
    return {
        "count": len(ordered),
        "p50": median(ordered),
        "p95": ordered[max(0, int(0.95 * len(ordered) + 0.999999) - 1)],
        "max": ordered[-1],
    }


@dataclass(frozen=True, slots=True)
class MockContext:
    run_id: str
    room_id: str
    source_language: str
    sequence: int


class MockTimedInterpreter:
    """Deterministic timed provider driven by a checked in-memory PCM marker."""

    def __init__(self, run_id: str, room_ids: set[str], source_language: str) -> None:
        self.run_id = run_id
        self.run_fingerprint = hashlib.sha256(run_id.encode("utf-8")).digest()[:8].hex()
        self.room_fingerprints = {
            hashlib.sha256(room_id.encode("utf-8")).digest()[:8].hex(): room_id
            for room_id in room_ids
        }
        self.source_language = source_language
        self.tones = tone_expectations(tuple(room_ids))
        self._last_sequence: dict[str, int] = {}
        self.closed = False

    def _context(self, text: str) -> tuple[MockContext, str]:
        try:
            raw = json.loads(text)
            if set(raw) != {"run_id", "room_id", "source_language", "sequence", "language"}:
                raise ValueError
            language = raw.pop("language")
            context = MockContext(**raw)
            if (context.run_id != self.run_id or context.room_id not in self.tones
                    or context.source_language != self.source_language
                    or type(context.sequence) is not int or context.sequence < 0
                    or language not in ("en", "ko")):
                raise ValueError
            return context, language
        except (TypeError, ValueError, KeyError):
            raise ValueError("Invalid immutable mock segment context.") from None

    @staticmethod
    def _text(context: MockContext, language: str) -> str:
        return json.dumps({"run_id": context.run_id, "room_id": context.room_id,
                           "source_language": context.source_language,
                           "sequence": context.sequence, "language": language})

    async def transcribe(self, pcm: bytes, sample_rate: int = SAMPLE_RATE) -> list[TimedSpan]:
        if self.closed or sample_rate != SAMPLE_RATE or not isinstance(pcm, bytes) or not 2 <= len(pcm) <= SAMPLE_RATE * 8 * 2 or len(pcm) % 2:
            raise ValueError("Invalid load-test input audio.")
        marker = decode_mock_marker(pcm)
        if marker.run_fingerprint != self.run_fingerprint or marker.room_fingerprint not in self.room_fingerprints:
            raise ValueError("Unowned load-test PCM marker.")
        if marker.language != self.source_language:
            raise ValueError("Load-test PCM language marker did not match the configured run.")
        marker_end = pcm.find(MOCK_MARKER_MAGIC) + MOCK_MARKER_BYTES
        if marker_end >= len(pcm):
            raise ValueError("Load-test marker must be followed by source audio.")
        room_id = self.room_fingerprints[marker.room_fingerprint]
        previous = self._last_sequence.get(room_id, -1)
        if marker.sequence != previous + 1:
            raise ValueError("Load-test PCM source marker sequence was not contiguous.")
        self._last_sequence[room_id] = marker.sequence
        return [
            TimedSpan(
                start_sample=marker_end // 2,
                end_sample=len(pcm) // 2,
                language=self.source_language,
                text=self._text(MockContext(self.run_id, room_id, self.source_language, marker.sequence), self.source_language),
            )
        ]

    async def translate(self, text: str, language: str, context=()) -> str:
        context, original_language = self._context(text)
        if language not in ("en", "ko") or language == original_language:
            raise ValueError("Invalid load-test translation target.")
        return self._text(context, language)

    async def synthesize(self, text: str, language: str) -> bytes:
        context, text_language = self._context(text)
        if language != text_language:
            raise ValueError("Invalid load-test synthesis request.")
        return sine_pcm(self.tones[context.room_id][language])

    async def close(self) -> None:
        self.closed = True


class InstrumentedTimedProvider:
    def __init__(self, provider, telemetry: ProviderTelemetry) -> None:
        self.provider = provider
        self.telemetry = telemetry

    async def transcribe(self, pcm: bytes, sample_rate: int = SAMPLE_RATE):
        return await self.telemetry.invoke("transcribe", self.provider.transcribe, pcm, sample_rate)

    async def translate(self, text: str, language: str, context=()) -> str:
        return await self.telemetry.invoke("translate", self.provider.translate, text, language, context)

    async def synthesize(self, text: str, language: str) -> bytes:
        return await self.telemetry.invoke("synthesize", self.provider.synthesize, text, language)

    async def close(self) -> None:
        await self.provider.close()


class _OutboundRequestBudget:
    def __init__(self, limit: int, telemetry: ProviderTelemetry) -> None:
        if type(limit) is not int or not 1 <= limit <= MAX_PROVIDER_CALLS:
            raise LoadAppConfigError("Invalid outbound-request budget.")
        self.limit = limit
        self.telemetry = telemetry
        self._lock = asyncio.Lock()

    async def authorize(self, request: httpx.Request) -> None:
        if (request.url.scheme != "https" or request.url.host != "api.openai.com"
                or request.url.port not in (None, 443) or request.url.userinfo):
            self.telemetry.record_rejection()
            raise ProviderTargetRejected("Live provider request target is not authorized.")
        async with self._lock:
            if self.telemetry.upstream_requests >= self.limit:
                self.telemetry.record_rejection()
                raise ProviderCallBudgetExceeded("Live provider-call budget exhausted.")
            self.telemetry.record_upstream()


class _BudgetedAsyncTransport(httpx.AsyncBaseTransport):
    def __init__(self, inner: httpx.AsyncBaseTransport, budget: _OutboundRequestBudget) -> None:
        self._inner = inner
        self._budget = budget

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        await self._budget.authorize(request)
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


async def _live_interpreter(settings: LoadAppSettings, telemetry: ProviderTelemetry):
    from app.translation.providers.openai_timed import OpenAITimedInterpreter
    from openai import AsyncOpenAI

    interpreter = OpenAITimedInterpreter(settings.openai_api_key)
    budget = _OutboundRequestBudget(settings.provider_call_budget, telemetry)
    # Both original clients are closed before installing explicit transports.
    # No proxy mounts, redirects or transport retries can bypass this budget.
    await finalize_resources([
        ("original audio SDK client", interpreter._client.close),
        ("original text SDK client", interpreter._translator.close),
    ])
    acquired = []

    def client(name):
        inner = httpx.AsyncHTTPTransport(retries=0)
        acquired.append((f"{name} transport", inner.aclose))
        transport = _BudgetedAsyncTransport(inner, budget)
        http_client = httpx.AsyncClient(
            transport=transport, trust_env=False, follow_redirects=False, timeout=30)
        acquired.append((f"{name} HTTP client", http_client.aclose))
        sdk = AsyncOpenAI(api_key=settings.openai_api_key, base_url="https://api.openai.com/v1",
                         max_retries=0, http_client=http_client)
        acquired.append((f"{name} SDK client", sdk.close))
        return sdk

    try:
        audio_client = client("replacement audio")
        text_client = client("replacement text")
    except BaseException as error:
        # SDK close may fail before closing HTTP, and HTTP construction can fail
        # after transport acquisition. Independently join every acquired owner.
        await finalize_resources(reversed(acquired), original=error)
        raise
    interpreter._client = audio_client
    interpreter._translator._client = text_client
    return interpreter


async def _tables_are_empty(conn) -> bool:
    for table in (
            "events", "sessions", "participants", "questions", "speaker_invites",
            "access_sessions", "question_details", "question_translations",
            "room_control", "room_sources", "room_command_history",
    ):
        cursor = await conn.execute(f"SELECT COUNT(*) FROM {table}")
        if (await cursor.fetchone())[0] != 0:
            return False
    return True


async def _fixture_is_owned(app) -> bool:
    fixture = app.state.load_fixture
    room_ids = set(fixture["room_ids"])
    conn = app.state.db

    cursor = await conn.execute("SELECT id FROM events")
    if {row["id"] for row in await cursor.fetchall()} != {fixture["event_id"]}:
        return False
    cursor = await conn.execute("SELECT id, event_id FROM sessions")
    sessions = await cursor.fetchall()
    if len(sessions) != ROOM_COUNT or {row["id"] for row in sessions} != room_ids:
        return False
    if any(row["event_id"] != fixture["event_id"] for row in sessions):
        return False

    cursor = await conn.execute("SELECT event_id, role FROM participants")
    if any(row["event_id"] != fixture["event_id"] or row["role"] != "audience" for row in await cursor.fetchall()):
        return False
    cursor = await conn.execute("SELECT session_id FROM questions")
    if any(row["session_id"] not in room_ids for row in await cursor.fetchall()):
        return False
    cursor = await conn.execute("SELECT room_id FROM speaker_invites")
    if any(row["room_id"] not in room_ids for row in await cursor.fetchall()):
        return False

    cursor = await conn.execute("SELECT role, event_id, room_id, participant_id, invite_id FROM access_sessions")
    for row in await cursor.fetchall():
        if row["role"] == "admin":
            if any(row[key] is not None for key in ("event_id", "room_id", "participant_id", "invite_id")):
                return False
        elif row["role"] == "speaker":
            if row["room_id"] not in room_ids or row["event_id"] != fixture["event_id"] or row["participant_id"] is not None:
                return False
        elif row["role"] == "audience":
            if row["event_id"] != fixture["event_id"] or row["room_id"] is not None or row["participant_id"] is None:
                return False
        else:
            return False

    for table in ("room_control", "room_sources"):
        cursor = await conn.execute(f"SELECT room_id FROM {table}")
        if {row["room_id"] for row in await cursor.fetchall()} != room_ids:
            return False
    return True


@_LOAD_API.get("/identity")
async def load_identity(request: Request) -> dict[str, object]:
    async with request.app.state.db_lock:
        await _actor(request, ("admin",))
        if not await _fixture_is_owned(request.app):
            raise HTTPException(409, detail={"code": "load_fixture_not_owned"})
        config = request.app.state.load_settings
        fixture = request.app.state.load_fixture
        return {
            "test_fixture": True,
            "isolation": "fresh-in-memory-disposable",
            "run_id": config.run_id,
            "provider_mode": config.provider_mode,
            "source_language": config.source_language,
            "listener_languages": ["en", "ko"],
            "tone_expectations_hz": tone_expectations(fixture["room_ids"]) if config.provider_mode == "mock" else None,
            "join_token_handling": "Fetch GET /api/events/{event_id} as admin; keep join_token in memory, never in reports or telemetry",
            "event_id": fixture["event_id"],
            "room_ids": list(fixture["room_ids"]),
            "api_origin": config.api_origin.rstrip("/"),
            "livekit_public_url": config.livekit_public_url,
            "max_active_source_seconds": config.max_active_source_seconds,
            "source_time_budget_scope": "per-room cumulative microphone connection lifetime, including stopped input, warmup, processing and drain; reconnection does not reset it",
            "approved_receiver_steady_seconds": 1800,
            "max_additional_source_seconds": 300,
            "source_time_budget_requirement": "driver must explicitly approve and verify source cap >= planned warmup + 1800 receiver steady + planned drain before source claim; no automatic increase",
            "source_watchdog_interval_seconds": 1,
            "max_provider_calls": config.provider_call_budget,
            "authorized_audio_fixture_sha256": request.app.state.authorized_audio_fixture_sha256,
        }


@_LOAD_API.get("/telemetry")
async def load_telemetry(request: Request) -> dict[str, object]:
    async with request.app.state.db_lock:
        await _actor(request, ("admin",))
        if not await _fixture_is_owned(request.app):
            raise HTTPException(409, detail={"code": "load_fixture_not_owned"})
        audio = request.app.state.audio
        active = list(audio.inputs.values())
        queue_depths = {source.room_id: source.queue.qsize() for source in active}
        queue_capacities = {source.room_id: source.queue.maxsize for source in active}
        return {
            "provider": request.app.state.provider_telemetry.snapshot(
                request.app.state.load_settings.provider_call_budget
            ),
            "source": request.app.state.source_telemetry.snapshot(),
            "source_input_queue": {
                "scope": "AudioRuntime.MicrophoneInput.queue only; excludes provider tasks and LiveKit publisher queues",
                "active_rooms": len(active),
                "queued_chunks": sum(queue_depths.values()),
                "queue_capacity": sum(queue_capacities.values()),
                "max_room_depth": max(queue_depths.values(), default=0),
                "per_room": {
                    room_id: {"queued_chunks": queue_depths[room_id], "capacity": queue_capacities[room_id]}
                    for room_id in queue_depths
                },
            },
            "prepared_playout": {
                "scope": "runtime outstanding whole chunks and ordered language queues; not a summed total backlog",
                "per_room": {
                    source.room_id: {
                        "outstanding_chunks": len(source.outstanding_chunks),
                        "language_queues": {
                            language: {"depth": queue.qsize(), "capacity": queue.maxsize}
                            for language, queue in source.playout_queues.items()
                        },
                        "active_publish_tasks": sum(not task.done() for task in source.playout_publish_tasks.values()),
                    } for source in active
                },
            },
        }


class CleanupOwnedAudienceSessions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    participant_ids: list[str] = Field(default_factory=list, max_length=ROOM_COUNT * 150)


@_LOAD_API.post("/cleanup")
async def cleanup_owned_audience_sessions(
    body: CleanupOwnedAudienceSessions,
    request: Request,
) -> dict[str, int]:
    app = request.app
    fixture = app.state.load_fixture
    async with app.state.db_lock:
        await _actor(request, ("admin",), mutation=True)
        if not await _fixture_is_owned(app):
            raise HTTPException(409, detail={"code": "load_fixture_not_owned"})
        if len(body.participant_ids) != len(set(body.participant_ids)):
            raise HTTPException(422, detail={"code": "duplicate_participant_id"})
        if any(room_id in app.state.audio.inputs for room_id in fixture["room_ids"]):
            raise HTTPException(409, detail={"code": "owned_sources_still_active"})
        cursor = await app.state.db.execute(
            "SELECT id FROM sessions WHERE id IN (?,?,?) AND event_id=?",
            (*fixture["room_ids"], fixture["event_id"]),
        )
        rooms = {row["id"] for row in await cursor.fetchall()}
        if rooms != set(fixture["room_ids"]):
            raise HTTPException(409, detail={"code": "load_fixture_not_owned"})

        if body.participant_ids:
            placeholders = ",".join("?" for _ in body.participant_ids)
            cursor = await app.state.db.execute(
                f"SELECT id, event_id, role FROM participants WHERE id IN ({placeholders})",
                tuple(body.participant_ids),
            )
            participants = await cursor.fetchall()
            if (
                len(participants) != len(body.participant_ids)
                or any(row["event_id"] != fixture["event_id"] or row["role"] != "audience" for row in participants)
            ):
                raise HTTPException(403, detail={"code": "participant_not_owned"})
            cursor = await app.state.db.execute(
                f"UPDATE access_sessions SET revoked_at=COALESCE(revoked_at, ?) "
                f"WHERE participant_id IN ({placeholders}) AND revoked_at IS NULL",
                (app.state.timestamp_now(), *body.participant_ids),
            )
            revoked = max(0, cursor.rowcount)
            await app.state.db.commit()
        else:
            revoked = 0

    return {"audience_sessions_revoked": revoked}


class SourceTelemetry:
    def __init__(self) -> None:
        self.opened = 0
        self.closed = 0
        self.active: dict[str, int] = {}
        self.peak_active = 0
        self.source_timeouts = 0
        self.cleanup_errors: Counter[str] = Counter()
        self.elapsed_by_room: dict[str, float] = defaultdict(float)
        self.opened_at_by_room: dict[str, float] = {}

    def opened_source(self, room_id: str) -> None:
        self.opened += 1
        self.active[room_id] = self.active.get(room_id, 0) + 1
        self.peak_active = max(self.peak_active, sum(self.active.values()))
        self.opened_at_by_room[room_id] = time.monotonic()

    def closed_source(self, room_id: str) -> None:
        if self.active.get(room_id, 0) <= 0:
            return
        self.active[room_id] -= 1
        if not self.active[room_id]:
            del self.active[room_id]
            self.opened_at_by_room.pop(room_id, None)
        self.closed += 1

    def snapshot(self) -> dict[str, object]:
        return {
            "opened": self.opened,
            "closed": self.closed,
            "active": sum(self.active.values()),
            "peak_active": self.peak_active,
            "active_by_room": dict(self.active),
            "source_timeouts": self.source_timeouts,
            "cleanup_errors_by_type": dict(self.cleanup_errors),
            "closed_source_connection_seconds_by_room": dict(self.elapsed_by_room),
            "cumulative_source_connection_seconds_by_room": {
                room: self.elapsed_by_room[room] + (time.monotonic() - self.opened_at_by_room[room]
                                                   if room in self.opened_at_by_room else 0)
                for room in self.elapsed_by_room.keys() | self.opened_at_by_room.keys()
            },
            "time_scope": "server monotonic microphone connection lifecycle, not validated receiver steady-state",
        }


def _install_source_telemetry(audio: AudioRuntime, telemetry: SourceTelemetry, limit: int) -> None:
    original_open = audio.open_input
    original_close = audio.close_input
    original_feed = audio.feed
    tracked: set[int] = set()

    async def tracked_open(room_id, actor, generation, sample_rate, close_socket):
        if telemetry.elapsed_by_room[room_id] >= limit:
            raise ValueError("Owned room source-time budget exhausted.")
        source = await original_open(room_id, actor, generation, sample_rate, close_socket)
        tracked.add(id(source))
        telemetry.opened_source(room_id)
        return source

    async def tracked_close(source, *, close_socket=False):
        try:
            result = await original_close(source, close_socket=close_socket)
        except Exception as error:
            telemetry.cleanup_errors[type(error).__name__] += 1
            raise
        if id(source) in tracked:
            tracked.remove(id(source))
            telemetry.elapsed_by_room[source.room_id] += time.monotonic() - source.opened_at
            telemetry.closed_source(source.room_id)
        return result

    async def tracked_feed(source, message):
        if time.monotonic() - source.opened_at + telemetry.elapsed_by_room[source.room_id] >= limit:
            telemetry.source_timeouts += 1
            raise ValueError("Owned room source-time budget exhausted.")
        return await original_feed(source, message)

    audio.open_input = tracked_open
    audio.close_input = tracked_close
    audio.feed = tracked_feed


async def _source_watchdog(app: FastAPI) -> None:
    limit = app.state.load_settings.max_active_source_seconds
    while True:
        await asyncio.sleep(1)
        now = time.monotonic()
        for source in list(app.state.audio.inputs.values()):
            used = app.state.source_telemetry.elapsed_by_room[source.room_id]
            if now - source.opened_at + used < limit:
                continue
            app.state.source_telemetry.source_timeouts += 1
            try:
                await asyncio.wait_for(source.close_socket(), timeout=3)
            except Exception as error:
                app.state.source_telemetry.cleanup_errors[type(error).__name__] += 1
            if app.state.audio.inputs.get(source.room_id) is source:
                try:
                    await asyncio.wait_for(app.state.audio.close_input(source), timeout=8)
                    await app.state.rooms.release_source(source.room_id, source.actor_id, source.generation)
                except Exception as error:
                    app.state.source_telemetry.cleanup_errors[type(error).__name__] += 1


def _timestamp_now() -> str:
    from datetime import UTC, datetime

    return datetime.now(UTC).isoformat(timespec="microseconds")


def _bind_environment(settings: LoadAppSettings) -> dict[str, str | None]:
    """Actual auth/Origin routers use process environment, not cached Settings.

    Dedicated test process required. Refuse overlapping fixture lifespans rather
    than silently changing another fixture's active credentials or public origin.
    """
    if not _ENVIRONMENT_OWNER.acquire(blocking=False):
        raise LoadAppConfigError("one isolated fixture lifespan per process is required")
    values = {"PARRO_ADMIN_USERNAME": settings.admin_username,
              "PARRO_ADMIN_PASSWORD_HASH": settings.admin_password_hash,
              "PARRO_PUBLIC_URL": settings.api_origin.rstrip("/"),
              "PARRO_LIVEKIT_PUBLIC_URL": settings.livekit_public_url}
    previous = {key: os.environ.get(key) for key in values}
    os.environ.update(values)
    return previous


def _restore_environment(previous: dict[str, str | None]) -> None:
    for key, value in previous.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    _ENVIRONMENT_OWNER.release()


async def _teardown(watchdog, audio, provider, qna, conn) -> None:
    async def stop_watchdog():
        watchdog.cancel()
        try:
            await watchdog
        except asyncio.CancelledError:
            if not watchdog.cancelled():
                raise

    actions = []
    if watchdog is not None:
        actions.append(("source watchdog", stop_watchdog))
    if audio is not None:
        actions.append(("audio runtime", audio.close))
    elif provider is not None:
        actions.append(("timed provider", provider.close))
    if qna is not None:
        actions.append(("question worker", qna.close))
    if conn is not None:
        actions.append(("SQLite", conn.close))
    try:
        await finalize_resources(actions)
    except asyncio.CancelledError:
        raise
    except BaseException as error:
        raise RuntimeError("load fixture teardown could not close all owned resources") from error


def create_load_app(settings: LoadAppSettings | None = None) -> FastAPI:
    """Build a fresh three-room app with test-only providers and telemetry.

    The database path is deliberately not an argument: every instance owns a
    new in-memory database, and its records are removed only by process teardown.
    """
    load_settings = settings or settings_from_environment()
    fixture_digest = validate_app_settings(load_settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        previous_environment = _bind_environment(load_settings)
        conn = None
        qna = None
        audio = None
        provider = None
        original = None
        telemetry = ProviderTelemetry()
        source_telemetry = SourceTelemetry()
        watchdog = None
        try:
            conn = await db.connect(":memory:")
            if not await _tables_are_empty(conn):
                raise RuntimeError("fresh load fixture database was not empty")
            lock = asyncio.Lock()
            app.state.db = conn
            app.state.db_lock = lock
            app.state.sessions = SessionService(conn)
            app.state.access_attempts = {}
            app.state.rooms = RoomService(conn, lock)
            await app.state.rooms.reset_after_restart()
            fixture_data = await repo.create_event_with_rooms(
                conn,
                f"Capacity test {load_settings.run_id}",
                "en",
                "ko",
                [f"Capacity room {index + 1}" for index in range(ROOM_COUNT)],
            )
            app.state.load_fixture = {
                "event_id": fixture_data["id"],
                "room_ids": tuple(room["id"] for room in fixture_data["rooms"]),
            }
            if len(app.state.load_fixture["room_ids"]) != ROOM_COUNT:
                raise RuntimeError("load fixture did not create exactly three rooms")
            await app.state.rooms.reset_after_restart()

            if load_settings.provider_mode == "mock":
                raw_provider = MockTimedInterpreter(
                    load_settings.run_id,
                    set(app.state.load_fixture["room_ids"]),
                    load_settings.source_language,
                )
            else:
                raw_provider = await _live_interpreter(load_settings, telemetry)
            provider = InstrumentedTimedProvider(raw_provider, telemetry)
            audio = AudioRuntime(
                app.state.rooms,
                provider,
                load_settings.livekit_url,
                load_settings.livekit_api_key,
                load_settings.livekit_api_secret,
            )
            app.state.audio = audio
            app.state.qna = qna = QnAService(conn, None, lock)
            await qna.start()
            _install_source_telemetry(audio, source_telemetry, load_settings.max_active_source_seconds)
            app.state.provider_telemetry = telemetry
            app.state.source_telemetry = source_telemetry
            app.state.load_settings = load_settings
            app.state.authorized_audio_fixture_sha256 = fixture_digest
            app.state.timestamp_now = _timestamp_now
            app.state.load_started_at = time.monotonic()
            watchdog = asyncio.create_task(_source_watchdog(app), name=f"load-source-watchdog-{load_settings.run_id}")
            app.state.source_watchdog_task = watchdog
            yield
        except BaseException as error:
            original = error
            raise
        finally:
            cleanup = asyncio.create_task(_teardown(watchdog, audio, provider, qna, conn))
            try:
                await await_finalization(cleanup, original=original)
            finally:
                _restore_environment(previous_environment)

    app = FastAPI(title="Parro isolated load fixture", version="0.1.0", lifespan=lifespan)
    app.include_router(api_router)
    app.include_router(audio_router)
    app.include_router(_LOAD_API)

    @app.middleware("http")
    async def response_security(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz() -> dict[str, object]:
        return {
            "status": "ok",
            "test_fixture": True,
            "run_id": load_settings.run_id,
            "provider_mode": load_settings.provider_mode,
        }

    return app


def create_load_app_from_environment() -> FastAPI:
    return create_load_app(settings_from_environment())


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(create_load_app_from_environment(), host="127.0.0.1", port=8787)
