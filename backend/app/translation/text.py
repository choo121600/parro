"""Deterministic text translator helper for the text-Q&A path.

Text questions are translated through the same glossary enforcement as the audio
pipeline. A real deployment routes text through the configured provider; this
helper gives a provider-independent, deterministic translator (identity +
glossary term enforcement) so the text-Q&A gate is testable without credentials.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from app.translation.glossary import Glossary


def make_translator(glossary_terms: dict[str, str]) -> Callable[[str], Awaitable[str]]:
    glossary = Glossary(terms=dict(glossary_terms))

    async def translate(text: str) -> str:
        # Provider-independent stand-in: enforce registered terminology. A live
        # provider replaces the identity core with real EN<->KO translation while
        # keeping the same glossary enforcement step. Async to match the live path.
        return glossary.enforce(text)

    return translate
