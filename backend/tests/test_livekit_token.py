"""LiveKit token minting tests (key-independent, test secret; A5)."""

from __future__ import annotations

import pytest

from app.media.livekit_token import decode_verify, mint_access_token


def test_audience_token_is_subscribe_only():
    tok = mint_access_token("devkey", "secret", room="ev1", identity="aud-1", can_publish=False, now=1000)
    claims = decode_verify(tok, "secret")
    assert claims["iss"] == "devkey" and claims["sub"] == "aud-1"
    assert claims["video"]["room"] == "ev1"
    assert claims["video"]["canPublish"] is False        # audience cannot publish
    assert claims["video"]["canSubscribe"] is True
    assert claims["exp"] == 1000 + 3600


def test_speaker_token_can_publish():
    tok = mint_access_token("devkey", "secret", room="ev1", identity="spk", can_publish=True, now=1000)
    assert decode_verify(tok, "secret")["video"]["canPublish"] is True


def test_signature_is_verified_and_secret_required():
    tok = mint_access_token("devkey", "secret", room="r", identity="i", can_publish=False)
    with pytest.raises(ValueError):
        decode_verify(tok, "wrong-secret")               # tamper/secret mismatch rejected
    with pytest.raises(ValueError):
        mint_access_token("devkey", "", room="r", identity="i", can_publish=False)
