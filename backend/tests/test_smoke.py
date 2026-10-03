"""Phase 0 smoke tests: the skeleton imports and the app exposes health/ready.

These are key-independent (no provider credentials required) and are the
targeted-verification evidence for the G001 checkpoint.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app
from app.translation.base import Direction, EventType, TranslationProvider

client = TestClient(app)


def test_healthz() -> None:
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_readyz_reports_provider_availability_without_leaking_keys() -> None:
    r = client.get("/readyz")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert "provider_credentials_available" in body
    # Never leak the actual secret material to a client.
    assert "openai_api_key" not in body
    assert "api_key" not in body


def test_translation_contract_shape() -> None:
    # The common event contract (A6) exists and is provider-neutral.
    assert {e.value for e in EventType} == {
        "partial_transcript",
        "translated_partial",
        "translated_final",
        "audio_chunk",
    }
    assert {d.value for d in Direction} == {"en->ko", "ko->en"}
    # The interface is abstract and cannot be instantiated directly.
    assert getattr(TranslationProvider, "__abstractmethods__")


def test_environment_configuration_uses_values_not_slot_descriptors(monkeypatch) -> None:
    from app.config import Settings

    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("PARRO_SOURCE_LANGUAGE", "ko")
    monkeypatch.setenv("PARRO_TARGET_LANGUAGE", "en")
    config = Settings.from_env()
    assert isinstance(config.database_url, str)
    assert config.source_language == "ko"
    assert config.target_language == "en"
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite:////tmp/custom-parro.sqlite3")
    assert Settings.from_env().database_url.endswith("/tmp/custom-parro.sqlite3")
