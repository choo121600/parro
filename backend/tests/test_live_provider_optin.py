"""Exercise actual pytest module guards with fake providers and dummy keys only."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


# A fresh pytest process evaluates real module skip marks under each environment.
# Provider modules are replaced BEFORE collection; even a broken guard cannot
# instantiate an SDK or perform a provider/network call in this boundary probe.
_PROBE = r'''
import json
import os
import sys
import types
import pytest

calls = []
allowed = os.getenv("PARRO_RUN_LIVE_PROVIDER_TESTS") == "1" and bool(os.getenv("OPENAI_API_KEY", "").strip())

def record(name):
    calls.append(name)
    if not allowed:
        raise AssertionError("provider invoked without explicit opt-in")

class TTS:
    def __init__(self, key):
        record("tts_constructor")
        assert key == "dummy-offline-key"
    async def synthesize(self, *args):
        record("tts_call")
        return b"ID3" + b"x" * 1100

class STT:
    def __init__(self, key):
        record("stt_constructor")
        assert key == "dummy-offline-key"
    async def transcribe(self, *args, **kwargs):
        record("stt_call")
        return "offline transcript"

class Translator:
    def __init__(self, key, **kwargs):
        record("text_constructor")
        assert key == "dummy-offline-key"
    async def translate(self, *args):
        record("text_call")
        return types.SimpleNamespace(text="offline translation", exposed_text=True,
                                     total_seconds=.2, time_to_first_token=.1)

audio = types.ModuleType("app.translation.providers.openai_audio")
audio.OpenAISTT, audio.OpenAITTS = STT, TTS
text = types.ModuleType("app.translation.providers.openai_text")
text.OpenAITextTranslator = Translator
sys.modules[audio.__name__] = audio
sys.modules[text.__name__] = text

class Results:
    def __init__(self):
        self.outcomes = []
    def pytest_runtest_logreport(self, report):
        if report.skipped or report.when == "call":
            self.outcomes.append(report.outcome)

results = Results()
code = pytest.main(["-q", "-o", "addopts=", "tests/test_openai_audio_live.py",
                    "tests/test_openai_live.py"], plugins=[results])
print("OPTIN_RECEIPT=" + json.dumps({"code": int(code), "calls": calls, "outcomes": results.outcomes}))
sys.exit(int(code))
'''


@pytest.mark.parametrize("flag,key,allowed", [
    (None, "dummy-offline-key", False),
    ("", "dummy-offline-key", False),
    ("0", "dummy-offline-key", False),
    ("false", "dummy-offline-key", False),
    ("true", "dummy-offline-key", False),
    ("01", "dummy-offline-key", False),
    (" 1 ", "dummy-offline-key", False),
    ("1", None, False),
    ("1", "", False),
    ("1", " \t\n", False),
    ("1", "dummy-offline-key", True),
])
def test_actual_live_modules_require_explicit_optin_before_provider_construction(flag, key, allowed):
    environment = dict(os.environ)
    for name, value in (("PARRO_RUN_LIVE_PROVIDER_TESTS", flag), ("OPENAI_API_KEY", key)):
        environment.pop(name, None)
        if value is not None:
            environment[name] = value
    environment.pop("PYTEST_ADDOPTS", None)
    result = subprocess.run(
        [sys.executable, "-c", _PROBE], cwd=Path(__file__).resolve().parents[1],
        env=environment, capture_output=True, text=True, timeout=30, check=False,
    )
    receipts = [line.removeprefix("OPTIN_RECEIPT=") for line in result.stdout.splitlines()
                if line.startswith("OPTIN_RECEIPT=")]
    assert result.returncode == 0, result.stdout + result.stderr
    assert len(receipts) == 1
    receipt = json.loads(receipts[0])
    assert receipt["code"] == 0
    if allowed:
        assert receipt["outcomes"] == ["passed", "passed"]
        assert receipt["calls"] == ["tts_constructor", "tts_call", "stt_constructor", "stt_call",
                                    "text_constructor", "text_call"]
    else:
        assert receipt["outcomes"] == ["skipped", "skipped"]
        assert receipt["calls"] == []
