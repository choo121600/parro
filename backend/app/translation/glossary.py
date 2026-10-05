"""Per-event glossary (fact-glossary-injection / fact-glossary-scope).

Two-stage injection:
  1. As provider *instruction* context (passed to ``start_session``) so the model
     prefers the registered terms (best-effort).
  2. As deterministic *post-processing* correction applied ONLY to confirmed
     segments (Critic C6): literal term enforcement so registered terminology is
     not silently mistranslated. terminology accuracy is a best-effort quality
     goal, NOT a binary pass/fail gate (fact-glossary-scope).

MVP: organizer registers terms manually (no CSV/YAML/JSON import yet).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field


@dataclass(slots=True)
class Glossary:
    #: mapping of a term (source or a wrong variant) -> canonical target term.
    terms: dict[str, str] = field(default_factory=dict)

    def add(self, term: str, target: str) -> None:
        if not term:
            raise ValueError("glossary term must be non-empty")
        self.terms[term] = target

    def as_instruction(self) -> str:
        """Instruction fragment passed to the provider (stage 1)."""
        if not self.terms:
            return ""
        pairs = ", ".join(f"{k} -> {v}" for k, v in sorted(self.terms.items()))
        return f"Use these exact terminology mappings when translating: {pairs}."

    def enforce(self, confirmed_text: str) -> str:
        """Stage-2 post-processing: enforce registered terminology on a CONFIRMED
        segment only. Longest keys first so overlapping terms resolve deterministically.
        This never runs on unstable partials (meaning-safety)."""
        out = confirmed_text
        for term in sorted(self.terms, key=len, reverse=True):
            out = out.replace(term, self.terms[term])
        return out


#: Limits for an event's live caption glossary.
MAX_GLOSSARY_ENTRIES = 200
MAX_GLOSSARY_TERM_CHARS = 100


def caption_glossary_instruction(entries: Sequence[Mapping[str, str]]) -> str:
    """Translation instruction for an event's live caption glossary.

    An entry without a translation is a name or term kept as written in both
    languages (e.g. product names); otherwise the translation is required.
    """
    keep = [entry["term"] for entry in entries if not entry.get("translation")]
    pairs = [f'"{entry["term"]}" -> "{entry["translation"]}"' for entry in entries if entry.get("translation")]
    parts = []
    if pairs:
        parts.append("Always render these terms with the given translation (in either direction): " + "; ".join(pairs) + ".")
    if keep:
        parts.append("Keep these names and terms exactly as written, untranslated: " + ", ".join(f'"{term}"' for term in keep) + ".")
    return " ".join(parts)


def glossary_vocabulary(entries: Sequence[Mapping[str, str]]) -> list[str]:
    """Spellings to bias speech recognition toward (terms and their translations)."""
    words: list[str] = []
    for entry in entries:
        for word in (entry["term"], entry.get("translation") or ""):
            if word and word not in words:
                words.append(word)
    return words
