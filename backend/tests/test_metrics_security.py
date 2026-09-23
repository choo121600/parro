"""Phase 5 measurement + security tests (key-independent)."""

from __future__ import annotations

import pytest

from app.config import Settings
from app.metrics import LatencyRecorder, terminology_accuracy


def test_latency_percentiles_and_summary():
    rec = LatencyRecorder()
    for s in [1.0, 2.0, 3.0, 4.0, 5.0]:
        rec.record("time_to_first_audio", s)
    assert rec.percentile("time_to_first_audio", 50) == 3.0
    assert rec.percentile("time_to_first_audio", 95) == pytest.approx(4.8)
    summ = rec.summary("time_to_first_audio")
    assert summ["count"] == 5 and summ["p50"] == 3.0


def test_latency_guards():
    rec = LatencyRecorder()
    with pytest.raises(ValueError):
        rec.record("m", -1.0)
    with pytest.raises(KeyError):
        rec.percentile("missing", 50)


def test_terminology_accuracy_is_fractional_and_best_effort():
    assert terminology_accuracy(["스케줄러", "Dag"], "The 스케줄러 runs the Dag") == 1.0
    assert terminology_accuracy(["스케줄러", "태스크"], "only 스케줄러 here") == 0.5
    assert terminology_accuracy([], "anything") == 1.0     # no registered terms


def test_security_defaults_compliant_and_detect_violations():
    assert Settings().security_selfcheck() == []           # defaults compliant
    bad = Settings(audience_mic_default_off=False, store_audio=True, recording_opt_in=False)
    violations = bad.security_selfcheck()
    assert len(violations) == 3
    assert any("microphones must be OFF" in v for v in violations)
    assert any("audio must not be stored" in v for v in violations)
    assert any("recording must be opt-in" in v for v in violations)
