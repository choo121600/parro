"""Phase 1 key-independent translation-core tests (no provider credentials).

Covers the emission state machine, meaning-safety hold, glossary enforcement,
the translate-once invariant, and the deterministic MockProvider. This is the
targeted-verification evidence for G002's key-independent scope.
"""

from __future__ import annotations

import pytest

from app.translation.base import Direction, EventType, TranslationEvent
from app.translation.emission import (
    AudioCue,
    CaptionUpdate,
    EmissionController,
    OriginalCaption,
)
from app.translation.glossary import Glossary
from app.translation.providers.mock import MockProvider
from app.translation.segment import SegmentState, TranslationSegment, is_high_risk
from app.translation.session_registry import SessionRegistry


# --- meaning-safety heuristic (Critic C3) ---------------------------------

def test_high_risk_holds_negation_and_incomplete_but_not_stable():
    d = Direction.EN_TO_KO
    assert is_high_risk("다음 릴리스에서는 지원하지 않", d, stable=False) is True   # negation marker
    assert is_high_risk("다음 릴리스에서", d, stable=False) is True                # mid-clause (no terminal)
    assert is_high_risk("다음 릴리스에서.", d, stable=False) is False              # clause-complete, no negation
    assert is_high_risk("지원하지 않습니다.", d, stable=True) is False             # stable is never high-risk


def test_en_negation_detected_for_ko_to_en():
    d = Direction.KO_TO_EN
    assert is_high_risk("we will not support", d, stable=False) is True
    assert is_high_risk("we will ship it.", d, stable=False) is False


# --- segment state machine ------------------------------------------------

def test_segment_low_risk_partial_shown_high_risk_held_then_confirmed():
    seg = TranslationSegment("s1", Direction.EN_TO_KO)

    shown = seg.on_partial("다음 릴리스에서.", stable=False)
    assert isinstance(shown, CaptionUpdate) and shown.confirmed is False
    assert seg.state is SegmentState.PARTIAL

    held = seg.on_partial("다음 릴리스에서는 지원하지 않", stable=False)
    assert held is None                       # meaning-safety hold
    assert seg.state is SegmentState.HOLD

    caption, cue = seg.on_final("다음 릴리스에서는 X를 지원하지 않습니다.")
    assert caption.confirmed is True
    assert isinstance(cue, AudioCue) and cue.text == caption.text
    assert seg.state is SegmentState.TTS_EMITTED


# --- glossary enforcement (Critic C6) -------------------------------------

def test_glossary_enforces_terms_longest_first_on_confirmed_text():
    g = Glossary()
    g.add("scheduler", "스케줄러")
    g.add("Dag", "Dag")            # keep untranslated
    out = g.enforce("The scheduler runs the Dag")
    assert out == "The 스케줄러 runs the Dag"
    assert "Use these exact terminology mappings" in g.as_instruction()


def test_glossary_applied_via_segment_final():
    g = Glossary(terms={"scheduler": "스케줄러"})
    seg = TranslationSegment("s2", Direction.KO_TO_EN)
    caption, _ = seg.on_final("the scheduler restarts", g)
    assert "스케줄러" in caption.text


# --- translate-once invariant (ADR-7) -------------------------------------

def test_session_registry_single_session_per_key():
    reg = SessionRegistry()
    calls = {"n": 0}

    def factory():
        calls["n"] += 1
        return MockProvider()

    a = reg.get_or_create("ev1", Direction.EN_TO_KO, factory)
    b = reg.get_or_create("ev1", Direction.EN_TO_KO, factory)
    assert a is b                       # same session reused -> translate-once
    assert calls["n"] == 1              # provider created exactly once

    reg.get_or_create("ev1", Direction.KO_TO_EN, factory)  # different direction
    assert reg.active_session_count() == 2

    # fan-out to many subscribers does not create new sessions
    for _ in range(150):
        reg.add_subscriber("ev1", Direction.EN_TO_KO)
    assert a.subscriber_count == 150
    assert reg.active_session_count() == 2


# --- emission controller end-to-end via mock ------------------------------

@pytest.mark.asyncio
async def test_emission_controller_drives_mock_script():
    controller = EmissionController(Direction.EN_TO_KO, glossary=Glossary(terms={"X": "엑스"}))
    provider = MockProvider(MockProvider.default_en_to_ko_script("s1"))
    await provider.start_session(Direction.EN_TO_KO)

    emissions: list = []
    async for event in provider.receive_translation():
        emissions.extend(controller.handle(event))

    original = [e for e in emissions if isinstance(e, OriginalCaption)]
    captions = [e for e in emissions if isinstance(e, CaptionUpdate)]
    cues = [e for e in emissions if isinstance(e, AudioCue)]

    assert len(original) == 1                                   # partial_transcript
    # one low-risk partial shown + one confirmed; the high-risk partial was held
    assert [c.confirmed for c in captions] == [False, True]
    assert len(cues) == 1                                       # TTS only on confirmed
    # glossary enforced on the confirmed caption
    assert "엑스" in captions[-1].text
    assert cues[0].text == captions[-1].text


@pytest.mark.asyncio
async def test_mock_provider_requires_started_session():
    provider = MockProvider()
    with pytest.raises(RuntimeError):
        await provider.send_audio(b"\x00")
