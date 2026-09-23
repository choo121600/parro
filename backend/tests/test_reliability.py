"""Phase 5 reliability tests (key-independent): backoff, status, degradation."""

from __future__ import annotations

import pytest

from app.reliability import (
    ConnectionStatus,
    DegradationController,
    Mode,
    ReconnectPolicy,
    StatusBoard,
)


def test_exponential_backoff_schedule_capped():
    p = ReconnectPolicy(base_delay=0.5, factor=2.0, max_delay=4.0, max_attempts=6)
    assert p.delay_for(1) == 0.5
    assert p.delay_for(2) == 1.0
    assert p.delay_for(3) == 2.0
    assert p.delay_for(4) == 4.0
    assert p.delay_for(5) == 4.0            # capped at max_delay
    assert p.schedule() == [0.5, 1.0, 2.0, 4.0, 4.0, 4.0]


def test_retry_ceiling():
    p = ReconnectPolicy(max_attempts=3)
    assert p.should_retry(3) is True
    assert p.should_retry(4) is False
    with pytest.raises(ValueError):
        p.delay_for(0)


def test_graceful_degradation_audio_fail_keeps_captions():
    assert DegradationController.mode(audio_ok=True, captions_ok=True) is Mode.FULL
    assert DegradationController.mode(audio_ok=False, captions_ok=True) is Mode.TEXT_ONLY  # degrade, not dark
    assert DegradationController.mode(audio_ok=False, captions_ok=False) is Mode.DOWN


def test_status_board_serialization():
    board = StatusBoard(
        microphone=ConnectionStatus.CONNECTED,
        ai_provider=ConnectionStatus.RECONNECTING,
        media_server=ConnectionStatus.CONNECTED,
        audience_count=87,
    )
    d = board.as_dict()
    assert d == {
        "microphone": "connected",
        "ai_provider": "reconnecting",
        "media_server": "connected",
        "audience_count": 87,
    }
