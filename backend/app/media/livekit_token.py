"""Server-side LiveKit access-token minting (ADR-2 / A5).

Tokens are minted on the server (API secret never leaves the backend); audience
tokens are subscribe-only (cannot publish). LiveKit uses an HS256 JWT with a
`video` grant. Implemented with the stdlib (no extra dependency) so it is
unit-testable with a test secret — no running LiveKit server required.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(segment: str) -> bytes:
    pad = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + pad)


def mint_access_token(
    api_key: str,
    api_secret: str,
    *,
    room: str,
    identity: str,
    can_publish: bool,
    can_subscribe: bool = True,
    ttl_seconds: int = 3600,
    now: int | None = None,
) -> str:
    """Mint an HS256 LiveKit JWT. Audience clients pass ``can_publish=False``
    (subscribe-only); the speaker/server publishes the translated audio track."""
    if not api_key or not api_secret:
        raise ValueError("LiveKit api_key and api_secret are required (server-side only)")
    issued = now if now is not None else int(time.time())
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "iss": api_key,
        "sub": identity,
        "nbf": issued,
        "iat": issued,
        "exp": issued + ttl_seconds,
        "video": {
            "room": room,
            "roomJoin": True,
            "canPublish": can_publish,
            "canSubscribe": can_subscribe,
        },
    }
    signing_input = f"{_b64url(json.dumps(header, separators=(',', ':')).encode())}." \
                    f"{_b64url(json.dumps(payload, separators=(',', ':')).encode())}"
    sig = hmac.new(api_secret.encode(), signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{_b64url(sig)}"


def decode_verify(token: str, api_secret: str) -> dict:
    """Verify signature and return the payload (used by tests / diagnostics)."""
    try:
        header_b64, payload_b64, sig_b64 = token.split(".")
    except ValueError as e:
        raise ValueError("malformed JWT") from e
    expected = hmac.new(api_secret.encode(), f"{header_b64}.{payload_b64}".encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(expected, _b64url_decode(sig_b64)):
        raise ValueError("bad signature")
    return json.loads(_b64url_decode(payload_b64))
