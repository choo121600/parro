"""Live draft-caption latency measurement on the stored synthetic talk corpus.

Compares the product draft stream (``CumulativeDraftStream`` with batch
requests) with the two alternatives measured for issue #7, which live here
only for this comparison: independent one-second windows concatenated
(``WindowedDraftStream``) and an OpenAI Realtime transcription session
(``RealtimeTranscriber``).

Plays each corpus file in real time (20 ms frames), segments it exactly like
the room runtime, and feeds every draft stream variant concurrently. Paid
OpenAI calls: run only with explicit authorization.

    PARRO_DRAFT_LATENCY_LIVE=1 uv run --offline python -m tests.draft_latency \
        ../artifacts/g017-streaming-stt/corpus ../artifacts/g017-streaming-stt/results.json

Per utterance it records, against the audio clock of the talk:
- first_text_s: first draft text after the utterance's first voiced frame;
- at_end_cer: character error rate of the draft shown when the speaker
  finished the utterance (what the audience sees at that moment);
- final_cer / settle_s: the last draft text and how long after the end it came.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import statistics
import sys
import time
import wave
from collections.abc import Sequence
from pathlib import Path
from typing import AsyncIterator, Awaitable, Callable, Protocol

import numpy as np

from app.rooms.runtime import PRE_ROLL_SAMPLES, RATE, VOICED_RMS, utterance_ends
from app.rooms.drafts import DraftUpdate
from app.translation.draft_stream import DRAFT_MIN_RMS, CumulativeDraftStream, _rms
from app.translation.providers.openai_timed import OpenAITimedInterpreter
from app.translation.timed import SAMPLE_RATE, SAMPLE_WIDTH_BYTES

log = logging.getLogger(__name__)
FRAME = RATE // 50
DRAFT_WINDOW_SAMPLES = SAMPLE_RATE
DRAFT_PROMPT_CHARS = 200
TranscribeWindow = Callable[[bytes, str], Awaitable[str]]
REALTIME_URL = "wss://api.openai.com/v1/realtime?intent=transcription"


class WindowedDraftStream:
    def __init__(self, transcribe_window: TranscribeWindow, *, window_samples: int = DRAFT_WINDOW_SAMPLES,
                 start_utterance: int = 0) -> None:
        self._transcribe = transcribe_window
        self._window_bytes = window_samples * SAMPLE_WIDTH_BYTES
        self._utterance = start_utterance
        self._pending = bytearray()
        self._windows: list[tuple[int, bytes]] = []
        self._ready = asyncio.Event()
        self._closed = False
        self._texts: dict[int, str] = {}

    async def push(self, pcm: bytes, min_rms: float = 0.0) -> None:
        self._pending.extend(pcm)
        while len(self._pending) >= self._window_bytes:
            self._windows.append((self._utterance, bytes(self._pending[:self._window_bytes])))
            del self._pending[:self._window_bytes]
            self._ready.set()

    async def commit(self) -> None:
        # The remainder (< one window) is left to the confirmed caption.
        self._pending.clear()
        self._texts.pop(self._utterance, None)
        self._utterance += 1
        self._windows = [window for window in self._windows if window[0] >= self._utterance]

    async def flush(self) -> None:
        pass  # Windows are fixed: a pause does not start a request.

    async def updates(self) -> AsyncIterator[DraftUpdate]:
        while not self._closed:
            await self._ready.wait()
            self._ready.clear()
            windows = [window for window in self._windows if window[0] == self._utterance]
            self._windows = []
            if not windows:
                continue
            utterance = windows[0][0]
            pcm = b"".join(window for _, window in windows)
            if _rms(pcm) < DRAFT_MIN_RMS:
                continue
            context = self._texts.get(utterance, "")
            try:
                text = (await self._transcribe(pcm, context[-DRAFT_PROMPT_CHARS:])).strip()
            except Exception as error:  # One slow or failed window must not end drafts.
                log.info("Draft window skipped (%s)", type(error).__name__)
                continue
            if utterance != self._utterance or not text:
                continue  # Committed meanwhile: the confirmed caption supersedes it.
            combined = f"{context} {text}".strip()
            self._texts[utterance] = combined
            yield DraftUpdate(utterance, combined)

    async def close(self) -> None:
        self._closed = True
        self._ready.set()


REALTIME_CONNECT_TIMEOUT_SECONDS = 5.0
REALTIME_TRANSCRIBE_TIMEOUT_SECONDS = 5.0


class RealtimeSocket(Protocol):
    async def send(self, message: str) -> None: ...

    def __aiter__(self) -> AsyncIterator[str | bytes]: ...

    async def close(self) -> None: ...


ConnectRealtime = Callable[[], Awaitable[RealtimeSocket]]
Vocabulary = Callable[[], Sequence[str]]


def vocabulary_prompt(vocabulary: Sequence[str]) -> str:
    return f"Glossary: {', '.join(vocabulary)}." if vocabulary else ""


class RealtimeTranscriber:
    """Transcribe audio over a persistent OpenAI Realtime transcription session.

    The session has server turn detection off; each call appends its audio,
    commits it as one item and waits for that item's completed transcript.
    Keeping the connection open avoids a new HTTPS request per draft. Calls
    are serialized; a lost connection fails the waiting call and the next call
    reconnects.
    """

    def __init__(self, connect: ConnectRealtime, *, model: str, vocabulary: Vocabulary | None = None) -> None:
        self._connect = connect
        self._model = model
        self._vocabulary = vocabulary or (lambda: ())
        self._lock = asyncio.Lock()
        self._socket: RealtimeSocket | None = None
        self._reader: asyncio.Task | None = None
        self._prompt: str | None = None
        self._committing: asyncio.Future | None = None
        self._items: dict[str, asyncio.Future] = {}

    def _session(self, prompt: str) -> str:
        transcription: dict = {"model": self._model}
        if prompt:
            transcription["prompt"] = prompt
        return json.dumps({"type": "session.update", "session": {"type": "transcription", "audio": {"input": {
            "format": {"type": "audio/pcm", "rate": SAMPLE_RATE},
            "transcription": transcription,
            "turn_detection": None,
        }}}})

    async def _open(self) -> RealtimeSocket:
        if self._socket is None:
            self._socket = await asyncio.wait_for(self._connect(), REALTIME_CONNECT_TIMEOUT_SECONDS)
            self._prompt = None
            self._reader = asyncio.create_task(self._read(self._socket), name="parro-realtime-transcribe-read")
        return self._socket

    async def _read(self, socket: RealtimeSocket) -> None:
        failure: BaseException = ConnectionError("realtime transcription connection closed")
        try:
            async for raw in socket:
                self._handle(json.loads(raw))
        except asyncio.CancelledError:
            raise
        except Exception as error:
            failure = error
        finally:
            if self._socket is socket:
                self._socket = None
            for future in [self._committing, *self._items.values()]:
                if future is not None and not future.done():
                    future.set_exception(ConnectionError(str(failure)))
            self._committing = None
            self._items.clear()

    def _handle(self, event: dict) -> None:
        kind = event.get("type")
        if kind == "input_audio_buffer.committed" and self._committing is not None:
            self._items[str(event.get("item_id"))] = self._committing
            self._committing = None
        elif kind == "conversation.item.input_audio_transcription.completed":
            future = self._items.pop(str(event.get("item_id")), None)
            if future is not None and not future.done():
                future.set_result(str(event.get("transcript") or ""))
        elif kind == "conversation.item.input_audio_transcription.failed":
            future = self._items.pop(str(event.get("item_id")), None)
            if future is not None and not future.done():
                future.set_exception(RuntimeError("realtime transcription failed"))
        elif kind == "error":
            error = event.get("error") or {}
            log.info("Realtime transcription error (%s)", error.get("code") or error.get("type") or "unknown")
            if self._committing is not None and not self._committing.done():
                self._committing.set_exception(RuntimeError("realtime request rejected"))
                self._committing = None

    async def __call__(self, pcm: bytes) -> str:
        async with self._lock:
            socket = await self._open()
            prompt = vocabulary_prompt(tuple(self._vocabulary()))
            if prompt != self._prompt:
                await socket.send(self._session(prompt))
                self._prompt = prompt
            result: asyncio.Future = asyncio.get_running_loop().create_future()
            self._committing = result
            await socket.send(json.dumps({
                "type": "input_audio_buffer.append", "audio": base64.b64encode(pcm).decode("ascii"),
            }))
            await socket.send(json.dumps({"type": "input_audio_buffer.commit"}))
            try:
                return await asyncio.wait_for(asyncio.shield(result), REALTIME_TRANSCRIBE_TIMEOUT_SECONDS)
            finally:
                # A late transcript of an abandoned request is dropped.
                if self._committing is result:
                    self._committing = None
                for item, future in list(self._items.items()):
                    if future is result:
                        del self._items[item]

    async def close(self) -> None:
        socket, reader = self._socket, self._reader
        self._socket = None
        if reader is not None:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
        if socket is not None:
            await socket.close()


async def connect_realtime():
    import websockets

    return await websockets.connect(
        REALTIME_URL, additional_headers={"Authorization": f"Bearer {os.environ['OPENAI_API_KEY']}"}, max_size=2**22,
    )

SETTLE_SECONDS = 4.0


REQUESTS: dict[str, list[float]] = {}
CLOSE: list[Callable[[], Awaitable[None]]] = []


def timed(variant: str, transcribe):
    """Record each transcription request's duration for the variant."""
    async def call(*args):
        began = time.monotonic()
        try:
            return await transcribe(*args)
        finally:
            REQUESTS.setdefault(variant, []).append(time.monotonic() - began)

    return call


def normalize(text: str) -> str:
    return re.sub(r"[\W_]+", "", text.casefold())


def cer(hypothesis: str, reference: str) -> float:
    hyp, ref = normalize(hypothesis), normalize(reference)
    if not ref:
        return 0.0 if not hyp else 1.0
    previous = list(range(len(hyp) + 1))
    for i, r in enumerate(ref, 1):
        current = [i]
        for j, h in enumerate(hyp, 1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (r != h)))
        previous = current
    return previous[-1] / len(ref)


def segment(pcm: bytes) -> list[tuple[int, int]]:
    """(first voiced sample, end sample) per utterance, as the runtime cuts them."""
    utterances, start, buffered, silence, speech, pre_roll = [], None, 0, 0, 0, 0
    for offset in range(0, len(pcm) // 2, FRAME):
        frame = np.frombuffer(pcm[offset * 2:(offset + FRAME) * 2], dtype="<i2").astype(np.float32)
        voiced = float(np.sqrt(np.mean(frame * frame))) >= VOICED_RMS
        if start is None:
            if not voiced:
                pre_roll = min(pre_roll + FRAME, PRE_ROLL_SAMPLES)
                continue
            start, buffered, pre_roll = offset, pre_roll, 0
        buffered += FRAME
        silence = 0 if voiced else silence + FRAME
        speech += FRAME if voiced else 0
        if utterance_ends(silence, speech, buffered):
            utterances.append((start, offset + FRAME))
            start, buffered, silence, speech = None, 0, 0, 0
    if start is not None:
        utterances.append((start, len(pcm) // 2))
    return utterances


def reference_for(entries: list[dict], start: float, end: float) -> str:
    return " ".join(entry["text"] for entry in entries if entry["start"] < end and entry["end"] > start)


async def play(name: str, stream, pcm: bytes, cuts: list[tuple[int, int]]) -> list[tuple[float, int, str]]:
    updates: list[tuple[float, int, str]] = []
    began = time.monotonic()

    async def receive():
        async for update in stream.updates():
            updates.append((time.monotonic() - began, update.utterance, update.text))

    receiver = asyncio.create_task(receive())
    utterance, open_at = 0, None
    starts = {start for start, _ in cuts}
    ends = {end: index for index, (_, end) in enumerate(cuts)}
    for offset in range(0, len(pcm) // 2, FRAME):
        delay = began + (offset + FRAME) / RATE - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        if receiver.done():
            receiver.result()
        if offset in starts:
            open_at = offset
        if open_at is not None:
            await stream.push(pcm[offset * 2:(offset + FRAME) * 2])
        if offset + FRAME in ends:
            await stream.commit()
            utterance, open_at = utterance + 1, None
    await asyncio.sleep(SETTLE_SECONDS)
    receiver.cancel()
    await asyncio.gather(receiver, return_exceptions=True)
    await stream.close()
    print(f"  {name}: {len(updates)} updates", file=sys.stderr)
    return updates


def score(updates, cuts, entries) -> list[dict]:
    rows = []
    for index, (start, end) in enumerate(cuts):
        start_s, end_s = start / RATE, end / RATE
        own = [(at, text) for at, utterance, text in updates if utterance == index]
        reference = reference_for(entries, start_s, end_s)
        shown_at_end = [text for at, text in own if at <= end_s]
        rows.append({
            "utterance": index, "start_s": round(start_s, 2), "end_s": round(end_s, 2), "reference": reference,
            "updates": len(own),
            "first_text_s": round(own[0][0] - start_s, 2) if own else None,
            "at_end_cer": round(cer(shown_at_end[-1] if shown_at_end else "", reference), 3),
            "final_text": own[-1][1] if own else "",
            "final_cer": round(cer(own[-1][1] if own else "", reference), 3),
            "settle_s": round(own[-1][0] - end_s, 2) if own else None,
        })
    return rows


def summarize(rows: list[dict]) -> dict:
    def pct(values, q):
        values = sorted(v for v in values if v is not None)
        return round(values[min(len(values) - 1, int(q * len(values)))], 2) if values else None

    first = [row["first_text_s"] for row in rows]
    return {
        "utterances": len(rows),
        "without_draft": sum(value is None for value in first),
        "first_text_p50_s": pct(first, 0.5), "first_text_p95_s": pct(first, 0.95),
        "at_end_cer_mean": round(statistics.fmean(row["at_end_cer"] for row in rows), 3),
        "final_cer_mean": round(statistics.fmean(row["final_cer"] for row in rows), 3),
        "settle_p50_s": pct([row["settle_s"] for row in rows], 0.5),
        "updates_per_utterance": round(statistics.fmean(row["updates"] for row in rows), 1),
    }


async def main(corpus: Path, output: Path) -> None:
    if os.getenv("PARRO_DRAFT_LATENCY_LIVE") != "1":
        raise SystemExit("Set PARRO_DRAFT_LATENCY_LIVE=1 to authorize paid OpenAI calls.")
    interpreter = OpenAITimedInterpreter(os.environ["OPENAI_API_KEY"])
    def realtime(variant: str, model: str):
        transcriber = RealtimeTranscriber(connect_realtime, model=model)
        CLOSE.append(transcriber.close)
        return CumulativeDraftStream(timed(variant, transcriber))

    def batch(variant: str, model: str):
        async def transcribe(pcm: bytes) -> str:
            return await interpreter._transcribe_draft(pcm, "", model)

        return CumulativeDraftStream(timed(variant, transcribe))

    variants = {
        "windowed-mini-1.0s": lambda: WindowedDraftStream(timed(
            "windowed-mini-1.0s", lambda pcm, prompt: interpreter._transcribe_draft(pcm, prompt, "gpt-4o-mini-transcribe"),
        )),
        "cumulative-realtime-4o": lambda: realtime("cumulative-realtime-4o", "gpt-4o-transcribe"),
        "cumulative-realtime-mini": lambda: realtime("cumulative-realtime-mini", "gpt-4o-mini-transcribe"),
        "cumulative-batch-4o": lambda: batch("cumulative-batch-4o", "gpt-4o-transcribe"),
        "cumulative-batch-mini": lambda: batch("cumulative-batch-mini", "gpt-4o-mini-transcribe"),
    }
    files = json.loads((corpus / "transcript.json").read_text())["files"]
    results: dict = {"variants": {}, "corpus": str(corpus.name), "frame_ms": 1000 * FRAME // RATE}
    for name, entries in files.items():
        with wave.open(str(corpus / name)) as audio:
            pcm = audio.readframes(audio.getnframes())
        cuts = segment(pcm)
        print(f"{name}: {len(cuts)} utterances", file=sys.stderr)
        played = await asyncio.gather(*(play(variant, make(), pcm, cuts) for variant, make in variants.items()))
        for variant, updates in zip(variants, played):
            results["variants"].setdefault(variant, {"files": {}})["files"][name] = score(updates, cuts, entries)
    for variant, data in results["variants"].items():
        data["summary"] = summarize([row for rows in data["files"].values() for row in rows])
        durations = sorted(REQUESTS.get(variant, []))
        if durations:
            data["summary"].update({
                "requests": len(durations),
                "request_p50_s": round(durations[len(durations) // 2], 2),
                "request_p95_s": round(durations[min(len(durations) - 1, int(0.95 * len(durations)))], 2),
            })
    for close in CLOSE:
        await close()
    output.write_text(json.dumps(results, ensure_ascii=False, indent=1))
    for variant, data in results["variants"].items():
        print(variant, json.dumps(data["summary"]))


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1]), Path(sys.argv[2])))
