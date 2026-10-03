"""LiveKit listener-token claims and signature tests."""

from __future__ import annotations

import datetime
import time

import jwt
import pytest
from livekit import api

from app.media.livekit_token import mint_listener_token


def test_listener_token_has_only_subscribe_permissions_and_short_expiry():
    token = mint_listener_token("devkey", "secret", room="ev1", identity="aud-1")
    verified = api.TokenVerifier(
        "devkey", "secret", leeway=datetime.timedelta(seconds=0)
    ).verify(token)
    claims = jwt.decode(token, "secret", algorithms=["HS256"], issuer="devkey")

    assert claims["sub"] == "aud-1"
    assert verified.video is not None
    grants = verified.video
    assert grants.room == "ev1"
    assert grants.room_join is True
    assert grants.can_publish is False
    assert grants.can_subscribe is True
    assert grants.can_publish_data is False
    assert grants.can_update_own_metadata is False
    assert grants.room_admin is None
    assert grants.room_create is None
    assert grants.room_list is None
    assert grants.room_record is None
    assert grants.ingress_admin is None
    assert grants.agent is None
    assert 60 <= claims["exp"] - claims["nbf"] <= 61


def test_signature_and_expiry_are_verified_by_livekit_and_pyjwt():
    token = mint_listener_token(
        "devkey", "secret", room="r", identity="i", ttl_seconds=120
    )
    verifier = api.TokenVerifier(
        "devkey", "secret", leeway=datetime.timedelta(seconds=0)
    )
    assert verifier.verify(token).identity == "i"
    claims = jwt.decode(token, "secret", algorithms=["HS256"], issuer="devkey")
    assert claims["exp"] > int(time.time())
    assert 120 <= claims["exp"] - claims["nbf"] <= 121

    expired_claims = jwt.decode(
        token,
        "secret",
        algorithms=["HS256"],
        issuer="devkey",
        options={"verify_exp": False},
    )
    expired_claims["exp"] = int(time.time()) - 1
    expired = jwt.encode(expired_claims, "secret", algorithm="HS256")
    with pytest.raises(jwt.ExpiredSignatureError):
        verifier.verify(expired)

    with pytest.raises(jwt.InvalidSignatureError):
        api.TokenVerifier("devkey", "wrong-secret").verify(token)


def test_listener_token_rejects_missing_credentials_and_invalid_ttl():
    with pytest.raises(ValueError):
        mint_listener_token("devkey", "", room="r", identity="i")
    with pytest.raises(ValueError):
        mint_listener_token("devkey", "secret", room="", identity="i")
    with pytest.raises(ValueError):
        mint_listener_token("devkey", "secret", room="r", identity="i", ttl_seconds=0)
    with pytest.raises(ValueError):
        mint_listener_token("devkey", "secret", room="r", identity="i", ttl_seconds=True)
