"""OpenAI text translation adapter (composable pipeline: the translation-LLM stage).

This is the RISK-FIRST Phase-1 spike made runnable: it uses OpenAI to translate
EN<->KO at the TEXT level, which satisfies ADR-1's HARD criterion (translated text
is exposed, so meaning-safety hold + glossary + captions are all possible on top).
Streaming yields a real time-to-first-token latency signal (spec §16).

The API key is read server-side only (never sent to a client).
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from openai import AsyncOpenAI

from app.translation.base import Direction

_SYSTEM = {
    Direction.EN_TO_KO: (
        "You are a professional live conference interpreter. Translate the user's "
        "English into natural, fluent Korean suitable for a technical audience. "
        "Output ONLY the Korean translation, no notes."
    ),
    Direction.KO_TO_EN: (
        "You are a professional live conference interpreter. Translate the user's "
        "Korean into natural, fluent English suitable for a technical audience. "
        "Output ONLY the English translation, no notes."
    ),
}


@dataclass(slots=True)
class TranslationResult:
    text: str
    time_to_first_token: float
    total_seconds: float
    exposed_text: bool = True


class OpenAITextTranslator:
    #: Whether translated text is exposed (HARD criterion, ADR-1). True by design.
    exposes_text = True
    name = "openai-text"

    def __init__(self, api_key: str, model: str = "gpt-4o-mini") -> None:
        if not api_key:
            raise ValueError("OpenAITextTranslator requires an API key (OPENAI_API_KEY).")
        self._client = AsyncOpenAI(api_key=api_key)
        self._model = model

    async def translate(self, text: str, direction: Direction, glossary_instruction: str = "") -> TranslationResult:
        system = _SYSTEM[direction]
        if glossary_instruction:
            system = f"{system}\n{glossary_instruction}"
        start = time.perf_counter()
        first: float | None = None
        chunks: list[str] = []
        stream = await self._client.chat.completions.create(
            model=self._model,
            temperature=0.2,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": text},
            ],
            stream=True,
        )
        async for event in stream:
            delta = event.choices[0].delta.content if event.choices else None
            if delta:
                if first is None:
                    first = time.perf_counter() - start
                chunks.append(delta)
        total = time.perf_counter() - start
        return TranslationResult(
            text="".join(chunks).strip(),
            time_to_first_token=first if first is not None else total,
            total_seconds=total,
        )
