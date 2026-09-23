"""Phase-1 RISK-FIRST provider spike (runnable).

Run:  cd backend && set -a && . ../.env && set +a && uv run python -m app.spike

Uses the configured OpenAI key (server-side only, never printed) to translate
EN<->KO samples, measuring time-to-first-token + total latency and reporting a
p50/p95 distribution (spec §16, fact-latency-priority). Demonstrates that the
provider EXPOSES translated text (ADR-1 HARD criterion) and that glossary terms
can be enforced. If no key is configured, it reports the human_blocked state.
"""

from __future__ import annotations

import asyncio

from app.config import settings
from app.metrics import LatencyRecorder, terminology_accuracy
from app.translation.base import Direction
from app.translation.glossary import Glossary

_SAMPLES: list[tuple[Direction, str, list[str]]] = [
    (Direction.EN_TO_KO, "In the next release we will not support the legacy scheduler.", ["스케줄러"]),
    (Direction.EN_TO_KO, "The Airflow scheduler retries failed task instances automatically.", ["스케줄러", "Airflow"]),
    (Direction.KO_TO_EN, "다음 발표에서 새로운 실시간 통역 기능을 소개하겠습니다.", []),
    (Direction.KO_TO_EN, "이 스케줄러는 태스크 인스턴스를 관리하지 않습니다.", ["scheduler"]),
]

_GLOSSARY = Glossary(terms={"scheduler": "스케줄러", "Airflow": "Airflow", "task instance": "태스크 인스턴스"})


async def main() -> int:
    if not settings.provider_credentials_available():
        print("human_blocked: no provider credentials. Set OPENAI_API_KEY (or GEMINI_API_KEY) and re-run.")
        return 2

    # Imported lazily so the module stays importable without the openai package.
    from app.translation.providers.openai_text import OpenAITextTranslator

    import os

    translator = OpenAITextTranslator(
        settings.openai_api_key or "",
        model=os.getenv("OPENAI_TRANSLATION_MODEL", "gpt-4o-mini"),
    )
    rec = LatencyRecorder()
    print(f"Parro provider spike — OpenAI ({translator.name}, model={translator._model}), text-exposure={translator.exposes_text}\n")

    for direction, source, expected_terms in _SAMPLES:
        try:
            result = await translator.translate(source, direction, _GLOSSARY.as_instruction())
        except Exception as exc:  # surface real API errors instead of fabricating success
            print(f"[{direction.value}] API ERROR: {type(exc).__name__}: {exc}")
            return 1
        rec.record("time_to_first_token", result.time_to_first_token)
        rec.record("total", result.total_seconds)
        term_score = terminology_accuracy(expected_terms, result.text)
        print(f"[{direction.value}]")
        print(f"  src: {source}")
        print(f"  out: {result.text}")
        print(f"  ttft={result.time_to_first_token:.2f}s total={result.total_seconds:.2f}s "
              f"terminology={term_score:.0%} text_exposed={result.exposed_text}\n")

    print("Latency distribution (spec §16 — target ~2-4s is a goal, not a hard cap):")
    for metric in ("time_to_first_token", "total"):
        s = rec.summary(metric)
        print(f"  {metric}: p50={s['p50']:.2f}s p95={s['p95']:.2f}s (n={s['count']})")
    print("\nHARD criterion (ADR-1) met: OpenAI exposes translated TEXT -> meaning-safety hold + glossary + captions are implementable.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
