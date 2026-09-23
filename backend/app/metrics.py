"""Measurement harness (Phase 5 / spec §16).

Provider-independent, unit-testable now. RUNNING it against a live event is the
operator-gated part; the aggregation + scoring logic is verifiable on synthetic
samples. Latency targets (~2-4s) are reported as a distribution (p50/p95), not a
binary pass/fail (fact-latency-priority, Critic C4). terminology accuracy is a
best-effort quality signal (fact-glossary-scope), not a gate.
"""

from __future__ import annotations

import math
from collections import defaultdict


class LatencyRecorder:
    """Collects samples for metrics like time-to-first-caption / time-to-first-audio
    / time-to-stable-sentence and reports percentiles."""

    def __init__(self) -> None:
        self._samples: dict[str, list[float]] = defaultdict(list)

    def record(self, metric: str, seconds: float) -> None:
        if seconds < 0:
            raise ValueError("latency sample must be non-negative")
        self._samples[metric].append(seconds)

    def percentile(self, metric: str, p: float) -> float:
        if not 0 <= p <= 100:
            raise ValueError("p must be in [0, 100]")
        data = sorted(self._samples.get(metric, []))
        if not data:
            raise KeyError(metric)
        if len(data) == 1:
            return data[0]
        rank = (p / 100) * (len(data) - 1)
        lo = math.floor(rank)
        hi = math.ceil(rank)
        if lo == hi:
            return data[lo]
        return data[lo] + (data[hi] - data[lo]) * (rank - lo)

    def summary(self, metric: str) -> dict:
        return {
            "count": len(self._samples.get(metric, [])),
            "p50": self.percentile(metric, 50),
            "p95": self.percentile(metric, 95),
        }


def terminology_accuracy(expected_terms: list[str], output_text: str) -> float:
    """Best-effort terminology signal: fraction of registered target terms that
    appear in the output. Not a pass/fail gate."""
    if not expected_terms:
        return 1.0
    present = sum(1 for term in expected_terms if term in output_text)
    return present / len(expected_terms)
