"""Application-integrated Parro capacity-test helpers.

This package is intentionally test-only. Its PCM marker identifies synthetic
input in memory; it carries no text, credentials, or audio payload.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

import numpy as np

MOCK_MARKER_MAGIC = b"PROADLT1"
MOCK_MARKER_BYTES = 40
_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{7,63}$")
_ROOM_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_LANGUAGE_TO_CODE = {"en": 1, "ko": 2}
_CODE_TO_LANGUAGE = {value: key for key, value in _LANGUAGE_TO_CODE.items()}


class MarkerError(ValueError):
    """A load-test PCM marker is absent or malformed."""


@dataclass(frozen=True, slots=True)
class MockMarker:
    run_fingerprint: str
    room_fingerprint: str
    language: str
    sequence: int


def valid_run_id(value: str) -> bool:
    return isinstance(value, str) and _RUN_ID.fullmatch(value) is not None


def valid_room_id(value: str) -> bool:
    return isinstance(value, str) and _ROOM_ID.fullmatch(value) is not None


def _fingerprint(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()[:8]


def encode_mock_marker(run_id: str, room_id: str, language: str, sequence: int) -> bytes:
    """Encode a deterministic identity marker as 20 little-endian PCM samples."""
    if not valid_run_id(run_id) or not valid_room_id(room_id):
        raise MarkerError("Invalid load marker identity.")
    if language not in _LANGUAGE_TO_CODE:
        raise MarkerError("Invalid load marker language.")
    if isinstance(sequence, bool) or not isinstance(sequence, int) or not 0 <= sequence <= 0xFFFFFFFF:
        raise MarkerError("Invalid load marker sequence.")

    body = (
        MOCK_MARKER_MAGIC
        + _fingerprint(run_id)
        + _fingerprint(room_id)
        + bytes((_LANGUAGE_TO_CODE[language], 0, 0, 0))
        + sequence.to_bytes(4, "big")
    )
    return body + hashlib.sha256(body).digest()[:8]


def decode_mock_marker(pcm: bytes) -> MockMarker:
    """Decode ingestion PCM only. The raw marker does not survive lossy Opus."""
    if not isinstance(pcm, bytes) or len(pcm) % 2:
        raise MarkerError("Invalid load-test PCM.")
    offset = pcm.find(MOCK_MARKER_MAGIC)
    if offset < 0 or offset + MOCK_MARKER_BYTES > len(pcm):
        raise MarkerError("Load-test PCM marker is missing.")
    if offset % 2:
        raise MarkerError("Load-test PCM marker is not sample aligned.")

    raw = pcm[offset : offset + MOCK_MARKER_BYTES]
    body, checksum = raw[:-8], raw[-8:]
    if hashlib.sha256(body).digest()[:8] != checksum:
        raise MarkerError("Load-test PCM marker checksum is invalid.")
    language_code = body[24]
    language = _CODE_TO_LANGUAGE.get(language_code)
    if language is None or body[25:28] != b"\0\0\0":
        raise MarkerError("Load-test PCM marker fields are invalid.")

    return MockMarker(
        run_fingerprint=body[8:16].hex(),
        room_fingerprint=body[16:24].hex(),
        language=language,
        sequence=int.from_bytes(body[28:32], "big"),
    )


def tone_expectations(room_ids: list[str] | tuple[str, ...]) -> dict[str, dict[str, int]]:
    """Six well-separated identities; both languages exist in every room."""
    if len(room_ids) != 3 or len(set(room_ids)) != 3 or not all(valid_room_id(room) for room in room_ids):
        raise MarkerError("Exactly three unique room identities are required.")
    return {room: {"en": 480 + index * 480, "ko": 720 + index * 480}
            for index, room in enumerate(sorted(room_ids))}


def sine_pcm(frequency_hz: int, samples: int = 12000, sample_rate: int = 24000) -> bytes:
    """Generate bounded, zero-mean, signed-16 mono audio, never stored on disk."""
    if (type(samples) is not int or not 1 <= samples <= sample_rate * 8
            or type(sample_rate) is not int or sample_rate != 24000
            or type(frequency_hz) is not int or not 100 <= frequency_hz <= 3000):
        raise MarkerError("Invalid tone bounds.")
    phase = np.arange(samples) * (2 * np.pi * frequency_hz / sample_rate)
    return (np.sin(phase) * 6000).astype("<i2").tobytes()


def classify_tone(pcm: bytes, expectations: dict[str, dict[str, int]], sample_rate: int = 24000) -> tuple[str, str]:
    """Identify a >=100 ms decoded tone by spectrum, not raw-byte equality.

    Tolerates phase, gain, small frequency drift and noise. This is a synthetic
    identity detector, not an Opus quality or physical-playback measurement.
    Reject silence, ambiguity and audio lacking a dominant expected tone.
    """
    if not isinstance(pcm, bytes) or len(pcm) % 2 or sample_rate != 24000:
        raise MarkerError("Invalid decoded PCM format.")
    signal = np.frombuffer(pcm, dtype="<i2").astype(np.float64)
    if not sample_rate // 10 <= len(signal) <= sample_rate * 8:
        raise MarkerError("Decoded identity window must be 100 ms to 8 seconds.")
    signal -= signal.mean()
    if np.sqrt(np.mean(signal * signal)) < 100:
        raise MarkerError("Decoded audio has no positive tone energy.")
    power = np.abs(np.fft.rfft(signal * np.hanning(len(signal)))) ** 2
    frequencies = np.fft.rfftfreq(len(signal), 1 / sample_rate)
    total = power.sum()
    matches = [(room, language) for room, languages in expectations.items()
               for language, frequency in languages.items()
               if power[np.abs(frequencies - frequency) <= 35].sum() / total >= 0.65]
    if len(matches) != 1:
        raise MarkerError("Decoded tone identity is missing or ambiguous.")
    return matches[0]


def mock_source_pcm(run_id: str, room_id: str, source_language: str, sequence: int,
                    expectations: dict[str, dict[str, int]], samples: int = 12000) -> bytes:
    """Ingestion marker followed by the source-room/language tone.

    Caller must pace at 24 kHz and append >=1.5 s silence to flush a short utterance
    (runtime.utterance_ends).
    Source and translated tracks are identified spectrally after lossy decoding.
    """
    return (encode_mock_marker(run_id, room_id, source_language, sequence)
            + sine_pcm(expectations[room_id][source_language], samples))


__all__ = [
    "MOCK_MARKER_BYTES",
    "MOCK_MARKER_MAGIC",
    "MarkerError",
    "MockMarker",
    "decode_mock_marker",
    "encode_mock_marker",
    "valid_room_id",
    "valid_run_id",
    "tone_expectations",
    "sine_pcm",
    "classify_tone",
    "mock_source_pcm",
]
