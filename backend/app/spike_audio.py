"""Composable AUDIO pipeline spike (runnable).

Run:  cd backend && set -a && . ../.env && set +a && uv run python -m app.spike_audio

Demonstrates the real "speaker speaks -> everyone hears the translation" flow end
to end with OpenAI, WITHOUT a mic or LiveKit:
  1. TTS synthesizes a Korean utterance (stands in for the speaker's audio).
  2. The pipeline runs that audio through STT (Whisper) -> translation -> TTS,
     producing English text + English speech, timing each stage.
The translated audio is written to a temp file so you can listen to it.
"""

from __future__ import annotations

import asyncio
import os
import time

from app.config import settings
from app.translation.base import Direction

_OUT = "/tmp/parro_spike_audio_out.mp3"


async def main() -> int:
    if not settings.provider_credentials_available():
        print("human_blocked: no provider credentials. Set OPENAI_API_KEY and re-run.")
        return 2

    from app.translation.pipeline import AudioTranslationPipeline
    from app.translation.providers.openai_audio import OpenAISTT, OpenAITTS
    from app.translation.providers.openai_text import OpenAITextTranslator

    key = settings.openai_api_key or ""
    stt = OpenAISTT(key)
    tts = OpenAITTS(key)
    translator = OpenAITextTranslator(key, model=os.getenv("OPENAI_TRANSLATION_MODEL", "gpt-4o-mini"))

    async def translate(text: str, direction: Direction, glossary_instruction: str) -> str:
        return (await translator.translate(text, direction, glossary_instruction)).text

    pipeline = AudioTranslationPipeline(stt, tts, translate)

    ko_text = "다음 릴리스에서는 새로운 실시간 통역 기능을 지원합니다."
    print("Parro composable AUDIO spike (OpenAI: whisper-1 STT + gpt-4o-mini MT + tts-1 TTS)\n")

    try:
        t0 = time.perf_counter()
        speaker_audio = await tts.synthesize(ko_text, "ko")   # stand-in for the mic
        t_synth = time.perf_counter() - t0
        print(f"[speaker audio] synthesized KO input: {len(speaker_audio)} bytes ({t_synth:.2f}s)")
        print(f"  (source sentence: {ko_text})\n")

        t0 = time.perf_counter()
        result = await pipeline.process_chunk(speaker_audio, Direction.KO_TO_EN)
        t_pipe = time.perf_counter() - t0
    except Exception as exc:  # surface real API errors, never fabricate
        print(f"API ERROR: {type(exc).__name__}: {exc}")
        return 1

    print(f"[STT  ko] transcript: {result.original_text}")
    print(f"[MT ko->en] translated: {result.translated_text}")
    print(f"[TTS en] output audio: {len(result.translated_audio)} bytes")
    print(f"[pipeline total] {t_pipe:.2f}s (STT + translate + TTS)\n")

    with open(_OUT, "wb") as f:
        f.write(result.translated_audio)
    print(f"Wrote translated English speech -> {_OUT}  (play it to hear the interpretation)")
    print("Composable audio path works: source speech -> STT -> translate -> TTS -> target speech.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
